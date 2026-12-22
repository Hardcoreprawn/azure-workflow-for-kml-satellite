"""Route-level organization lookup policy contract."""

import ast
import inspect
from pathlib import Path
from unittest.mock import patch

import azure.functions as func
import pytest

from blueprints._decorators import authenticated_http_route
from blueprints._helpers import require_auth


def _decorator_name(decorator: ast.expr) -> str | None:
    candidate = decorator.func if isinstance(decorator, ast.Call) else decorator
    if isinstance(candidate, ast.Name):
        return candidate.id
    if isinstance(candidate, ast.Attribute):
        return candidate.attr
    return None


def _protected_route_policies() -> dict[tuple[str, tuple[str, ...]], str | None]:
    blueprint_dir = Path(__file__).parents[1] / "blueprints"
    policies: dict[tuple[str, tuple[str, ...]], str | None] = {}
    for source_path in blueprint_dir.glob("*.py"):
        module = ast.parse(source_path.read_text())
        for node in ast.walk(module):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            auth_decorator = next(
                (decorator for decorator in node.decorator_list if _decorator_name(decorator) == "require_auth"),
                None,
            )
            if auth_decorator is None:
                continue
            route_decorator = next(
                (
                    decorator
                    for decorator in node.decorator_list
                    if isinstance(decorator, ast.Call)
                    and isinstance(decorator.func, ast.Attribute)
                    and decorator.func.attr == "route"
                ),
                None,
            )
            assert route_decorator is not None, f"Protected handler {node.name} has no route"
            route = next(keyword.value.value for keyword in route_decorator.keywords if keyword.arg == "route")
            methods = next(keyword.value.elts for keyword in route_decorator.keywords if keyword.arg == "methods")
            policy = None
            if isinstance(auth_decorator, ast.Call):
                policy_keyword = next((keyword for keyword in auth_decorator.keywords if keyword.arg == "policy"), None)
                if policy_keyword and isinstance(policy_keyword.value, ast.Constant):
                    policy = policy_keyword.value.value
            policies[(route, tuple(method.value for method in methods if isinstance(method, ast.Constant)))] = policy
    return policies


def _direct_auth_call_policies() -> dict[tuple[str, str], tuple[str | None, ...]]:
    blueprint_dir = Path(__file__).parents[1] / "blueprints"
    policies: dict[tuple[str, str], tuple[str | None, ...]] = {}
    for source_path in blueprint_dir.rglob("*.py"):
        module = ast.parse(source_path.read_text())
        for node in ast.walk(module):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            auth_calls = [
                child
                for child in ast.walk(node)
                if isinstance(child, ast.Call) and isinstance(child.func, ast.Name) and child.func.id == "check_auth"
            ]
            if not auth_calls:
                continue
            call_policies = []
            for auth_call in auth_calls:
                assert not any(keyword.arg == "include_active_org" for keyword in auth_call.keywords), (
                    f"{source_path.relative_to(blueprint_dir.parent)}:{node.name} uses legacy include_active_org"
                )
                policy_keyword = next(
                    (keyword for keyword in auth_call.keywords if keyword.arg == "org_policy"),
                    None,
                )
                policy = (
                    policy_keyword.value.value
                    if policy_keyword and isinstance(policy_keyword.value, ast.Constant)
                    else None
                )
                call_policies.append(policy)
            policies[(source_path.relative_to(blueprint_dir.parent).as_posix(), node.name)] = tuple(call_policies)
    return policies


_DIRECT_AUTH_ROUTE_CONTRACT = (
    (
        "blueprints/eudr.py",
        "convert-coordinates",
        "POST",
        "convert_coordinates",
        ("_validate_convert_request",),
        "skip",
    ),
    (
        "blueprints/eudr.py",
        "eudr/summary-export",
        "GET",
        "eudr_summary_export",
        ("_eudr_summary_export", "_summary_export_auth_context"),
        "required",
    ),
    (
        "blueprints/pipeline/diagnostics.py",
        "orchestrator/{instance_id}",
        "GET",
        "orchestrator_status",
        ("_build_orchestrator_status_response",),
        "required",
    ),
    (
        "blueprints/pipeline/diagnostics.py",
        "analysis/history",
        "GET",
        "analysis_history",
        ("_build_analysis_history_route_response",),
        "required",
    ),
    (
        "blueprints/pipeline/annotations.py",
        "analysis/notes",
        "POST",
        "analysis_notes",
        ("_check_standard_guards",),
        "required",
    ),
    (
        "blueprints/pipeline/annotations.py",
        "analysis/override",
        "POST",
        "analysis_override",
        ("_check_standard_guards",),
        "required",
    ),
    (
        "blueprints/pipeline/annotations.py",
        "analysis/{instance_id}/review",
        "GET",
        "analysis_review_list",
        ("_check_standard_guards",),
        "required",
    ),
    (
        "blueprints/pipeline/annotations.py",
        "analysis/{instance_id}/parcel/{aoi_index}/review",
        "POST",
        "analysis_parcel_review",
        ("_check_standard_guards",),
        "required",
    ),
    (
        "blueprints/pipeline/enrichment.py",
        "timelapse-data/{instance_id}",
        "GET",
        "timelapse_data",
        (("blueprints/_helpers.py", "fetch_enrichment_manifest"),),
        "required",
    ),
    (
        "blueprints/pipeline/enrichment.py",
        "timelapse-analysis-save",
        "POST",
        "timelapse_analysis_save",
        (),
        "required",
    ),
    (
        "blueprints/pipeline/enrichment.py",
        "timelapse-analysis-load/{instance_id}",
        "GET",
        "timelapse_analysis_load",
        (),
        "required",
    ),
    (
        "blueprints/pipeline/submission.py",
        "analysis/submit",
        "POST",
        "analysis_submit",
        ("_submit_analysis_request", "_submission_auth_context"),
        "required",
    ),
)


def _function_body_calls(function: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    class DirectCalls(ast.NodeVisitor):
        calls: list[ast.Call]

        def __init__(self):
            self.calls = []

        def visit_Call(self, node: ast.Call):
            self.calls.append(node)
            self.generic_visit(node)

        def visit_FunctionDef(self, node: ast.FunctionDef):
            return

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef):
            return

        def visit_Lambda(self, node: ast.Lambda):
            return

    visitor = DirectCalls()
    for statement in function.body:
        visitor.visit(statement)
    return visitor.calls


def test_direct_auth_routes_reach_their_explicit_policy_guard():
    blueprint_dir = Path(__file__).parents[1] / "blueprints"
    parsed_modules: dict[str, ast.Module] = {}

    for relative_path, route, method, handler_name, delegation, expected_policy in _DIRECT_AUTH_ROUTE_CONTRACT:
        module = parsed_modules.setdefault(
            relative_path,
            ast.parse((blueprint_dir.parent / relative_path).read_text()),
        )
        functions = {
            node.name: node for node in ast.walk(module) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        handler = functions[handler_name]
        route_decorator = next(
            decorator
            for decorator in handler.decorator_list
            if isinstance(decorator, ast.Call) and _decorator_name(decorator) == "route"
        )
        route_keyword = next(keyword for keyword in route_decorator.keywords if keyword.arg == "route")
        methods_keyword = next(keyword for keyword in route_decorator.keywords if keyword.arg == "methods")
        assert isinstance(route_keyword.value, ast.Constant)
        assert route_keyword.value.value == route
        assert isinstance(methods_keyword.value, ast.List)
        assert method in {item.value for item in methods_keyword.value.elts if isinstance(item, ast.Constant)}

        guard = handler
        for delegated_target in delegation:
            if isinstance(delegated_target, tuple):
                delegated_path, delegated_name = delegated_target
            else:
                delegated_path, delegated_name = relative_path, delegated_target
            called_names = {call.func.id for call in _function_body_calls(guard) if isinstance(call.func, ast.Name)}
            assert delegated_name in called_names, (
                f"{relative_path}:{guard.name} must call {delegated_name} for {method} /api/{route}"
            )
            delegated_module = parsed_modules.setdefault(
                delegated_path,
                ast.parse((blueprint_dir.parent / delegated_path).read_text()),
            )
            guard = next(
                node
                for node in ast.walk(delegated_module)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == delegated_name
            )

        auth_calls = [
            call
            for call in _function_body_calls(guard)
            if isinstance(call.func, ast.Name) and call.func.id == "check_auth"
        ]
        assert len(auth_calls) == 1, f"{relative_path}:{guard.name} must call check_auth exactly once"
        policy_keyword = next((keyword for keyword in auth_calls[0].keywords if keyword.arg == "org_policy"), None)
        assert policy_keyword is not None and isinstance(policy_keyword.value, ast.Constant)
        assert policy_keyword.value.value == expected_policy, (
            f"{method} /api/{route} must use org_policy={expected_policy!r} in {guard.name}"
        )


def test_authenticated_routes_declare_their_org_policy():
    assert _protected_route_policies() == {
        ("user", ("GET", "OPTIONS")): "skip",
        ("user/profile", ("PATCH", "OPTIONS")): "skip",
        ("user", ("DELETE",)): "optional",
        ("org", ("GET", "POST", "OPTIONS")): "optional",
        ("org", ("PATCH",)): "required",
        ("org/invite", ("POST", "OPTIONS")): "required",
        ("org/members", ("GET", "OPTIONS")): "required",
        ("org/members/{member_id}", ("DELETE", "PATCH", "OPTIONS")): "required",
        ("org/invites", ("GET", "OPTIONS")): "required",
        ("org/invites/{email}/revoke", ("PATCH", "OPTIONS")): "required",
        ("org/invites/{token}/accept", ("POST", "OPTIONS")): "optional",
        ("monitoring", ("GET", "POST", "OPTIONS")): "skip",
        ("monitoring/{monitor_id}", ("GET", "PATCH", "DELETE", "OPTIONS")): "skip",
        ("upload/token", ("POST", "OPTIONS")): "required",
        ("upload/status/{submission_id}", ("GET", "OPTIONS")): "required",
        ("eudr/usage", ("GET", "OPTIONS")): "required",
        ("eudr/billing", ("GET", "OPTIONS")): "required",
        ("eudr/subscribe", ("POST", "OPTIONS")): "required",
        ("catalogue", ("GET", "OPTIONS")): "skip",
        ("catalogue/{entryId}", ("GET", "OPTIONS")): "skip",
        ("catalogue/run/{runId}", ("GET", "OPTIONS")): "skip",
        ("catalogue/aoi/{aoiName}", ("GET", "OPTIONS")): "skip",
        ("billing/checkout", ("POST", "OPTIONS")): "skip",
        ("billing/portal", ("POST", "OPTIONS")): "skip",
        ("billing/status", ("GET", "OPTIONS")): "required",
        ("billing/emulation", ("POST", "OPTIONS")): "required",
        ("billing/interest", ("POST", "OPTIONS")): "skip",
        ("billing/pool-status", ("GET", "OPTIONS")): "required",
        ("timelapse-analysis", ("POST", "OPTIONS")): "skip",
        ("eudr-assessment", ("POST", "OPTIONS")): "required",
    }


def test_auth_decorators_require_an_explicit_policy_argument():
    assert inspect.signature(require_auth).parameters["policy"].default is inspect.Parameter.empty
    assert inspect.signature(authenticated_http_route).parameters["policy"].default is inspect.Parameter.empty
    from blueprints._helpers import check_auth

    assert inspect.signature(check_auth).parameters["org_policy"].default is inspect.Parameter.empty


def test_direct_auth_callers_declare_org_policy_without_legacy_selector():
    assert _direct_auth_call_policies() == {
        ("blueprints/_helpers.py", "fetch_enrichment_manifest"): ("required",),
        ("blueprints/eudr.py", "_validate_convert_request"): ("skip",),
        ("blueprints/eudr.py", "_summary_export_auth_context"): ("required",),
        ("blueprints/pipeline/annotations.py", "_check_standard_guards"): ("required",),
        ("blueprints/pipeline/diagnostics.py", "_build_orchestrator_status_response"): ("required",),
        ("blueprints/pipeline/diagnostics.py", "_build_analysis_history_route_response"): ("required",),
        ("blueprints/pipeline/enrichment.py", "timelapse_analysis_save"): ("required",),
        ("blueprints/pipeline/enrichment.py", "timelapse_analysis_load"): ("required",),
        ("blueprints/pipeline/submission.py", "_submission_auth_context"): ("required",),
    }


@pytest.mark.parametrize(
    ("module_name", "handler_name", "method"),
    [
        ("blueprints.org", "org_update_endpoint", "PATCH"),
        ("blueprints.eudr", "eudr_billing_status", "GET"),
        ("blueprints.billing", "billing_status", "GET"),
    ],
)
def test_required_org_routes_deny_successful_empty_membership(module_name, handler_name, method):
    import importlib

    endpoint = getattr(importlib.import_module(module_name), handler_name)
    req = func.HttpRequest(
        method=method,
        url="https://example.test/api/policy-test",
        headers={"Authorization": "Bearer valid.jwt.token"},
        body=b"",
    )
    with (
        patch("blueprints._helpers.verify_bearer_token", return_value={"tid": "tenant", "oid": "user"}),
        patch("blueprints._helpers._resolve_active_org", return_value=None) as resolve,
    ):
        response = endpoint(req)

    assert response.status_code == 403
    resolve.assert_called_once()
    assert resolve.call_args.kwargs["raise_on_error"] is True


def test_org_discovery_allows_successful_empty_membership():
    from blueprints.org import org_endpoint

    req = func.HttpRequest(
        method="GET",
        url="https://example.test/api/org",
        headers={"Authorization": "Bearer valid.jwt.token"},
        body=b"",
    )
    with (
        patch("blueprints._helpers.verify_bearer_token", return_value={"tid": "tenant", "oid": "user"}),
        patch("blueprints._helpers._resolve_active_org", return_value=None) as resolve,
    ):
        response = org_endpoint(req)

    assert response.status_code == 200
    assert response.get_body() == b'{"org": null}'
    resolve.assert_called_once()


def test_account_deletion_allows_successful_empty_membership():
    from blueprints.account import delete_account_endpoint

    req = func.HttpRequest(
        method="DELETE",
        url="https://example.test/api/user",
        headers={"Authorization": "Bearer valid.jwt.token"},
        body=b"",
    )
    with (
        patch("blueprints._helpers.verify_bearer_token", return_value={"tid": "tenant", "oid": "user"}),
        patch("blueprints._helpers.get_user_id_from_bearer_claims", return_value="user"),
        patch("blueprints._helpers._resolve_active_org", return_value=None) as resolve,
        patch("treesight.security.users.delete_user") as delete_user,
    ):
        response = delete_account_endpoint(req)

    assert response.status_code == 204
    resolve.assert_called_once()
    assert resolve.call_args.kwargs["raise_on_error"] is True
    delete_user.assert_called_once_with("user", transfer_to_user_id=None)


def test_account_deletion_returns_503_when_membership_lookup_fails():
    from blueprints.account import delete_account_endpoint

    req = func.HttpRequest(
        method="DELETE",
        url="https://example.test/api/user",
        headers={"Authorization": "Bearer valid.jwt.token"},
        body=b"",
    )
    with (
        patch("blueprints._helpers.verify_bearer_token", return_value={"tid": "tenant", "oid": "user"}),
        patch("blueprints._helpers._resolve_active_org", side_effect=RuntimeError("membership store unavailable")),
        patch("treesight.security.users.delete_user") as delete_user,
    ):
        response = delete_account_endpoint(req)

    assert response.status_code == 503
    delete_user.assert_not_called()


def test_account_deletion_returns_503_when_erasure_membership_query_fails():
    from blueprints.account import delete_account_endpoint

    req = func.HttpRequest(
        method="DELETE",
        url="https://example.test/api/user",
        headers={"Authorization": "Bearer valid.jwt.token"},
        body=b"",
    )
    membership_queries = 0

    def query_items(container, query, **kwargs):
        nonlocal membership_queries
        if container == "orgs":
            membership_queries += 1
            if membership_queries == 1:
                return []
            raise RuntimeError("membership store unavailable during erasure")
        return []

    with (
        patch("blueprints._helpers.verify_bearer_token", return_value={"tid": "tenant", "oid": "user"}),
        patch("blueprints._helpers.get_user_id_from_bearer_claims", return_value="user"),
        patch("treesight.storage.cosmos.cosmos_available", return_value=True),
        patch("treesight.storage.cosmos.read_item", return_value=None),
        patch("treesight.storage.cosmos.query_items", side_effect=query_items),
        patch("treesight.storage.cosmos.delete_item") as delete_item,
        patch("treesight.storage.cosmos.upsert_item") as upsert_item,
    ):
        response = delete_account_endpoint(req)

    assert response.status_code == 503
    assert membership_queries == 2
    delete_item.assert_not_called()
    upsert_item.assert_not_called()


@pytest.mark.parametrize("route_kind", ["profile", "catalogue", "billing_checkout"])
def test_org_independent_routes_do_not_resolve_active_org(route_kind):
    from blueprints.account import get_profile_endpoint
    from blueprints.billing import billing_checkout
    from blueprints.catalogue import catalogue_list

    endpoints = {
        "profile": (get_profile_endpoint, "GET", "https://example.test/api/user"),
        "catalogue": (catalogue_list, "GET", "https://example.test/api/catalogue"),
        "billing_checkout": (billing_checkout, "POST", "https://example.test/api/billing/checkout"),
    }
    endpoint, method, url = endpoints[route_kind]
    req = func.HttpRequest(
        method=method,
        url=url,
        headers={"Authorization": "Bearer valid.jwt.token"},
        body=b"",
    )
    with (
        patch("blueprints._helpers.verify_bearer_token", return_value={"tid": "tenant", "oid": "user"}),
        patch(
            "blueprints._helpers._resolve_active_org", side_effect=AssertionError("unexpected org lookup")
        ) as resolve,
        patch("treesight.security.users.get_user_strict", return_value={"user_id": "user"}),
        patch("blueprints.catalogue.list_entries", return_value=([], 0)),
        patch("treesight.security.feature_gate.billing_allowed", return_value=False),
    ):
        response = endpoint(req)

    assert response.status_code in {200, 403}
    resolve.assert_not_called()


@pytest.mark.parametrize(("lookup_failure", "expected_status"), [(False, 403), (True, 503)])
def test_annotation_route_requires_membership_before_run_lookup(lookup_failure, expected_status):
    from blueprints.pipeline.annotations import analysis_notes

    req = func.HttpRequest(
        method="POST",
        url="https://example.test/api/analysis/notes",
        headers={"Authorization": "Bearer valid.jwt.token"},
        body=b"{}",
    )
    with (
        patch("blueprints._helpers.verify_bearer_token", return_value={"tid": "tenant", "oid": "user"}),
        patch(
            "blueprints._helpers._resolve_active_org",
            side_effect=RuntimeError("membership store unavailable") if lookup_failure else None,
            return_value=None,
        ) as resolve,
        patch("blueprints.pipeline.annotations.get_run_record_by_instance_id") as get_run,
    ):
        response = analysis_notes(req)

    assert response.status_code == expected_status
    resolve.assert_called_once()
    assert resolve.call_args.kwargs["raise_on_error"] is True
    get_run.assert_not_called()


@pytest.mark.parametrize(
    ("handler_name", "method"),
    [("org_update_endpoint", "PATCH"), ("org_endpoint", "GET")],
)
def test_verified_email_lookup_failure_is_503_without_legacy_fallback(handler_name, method):
    from blueprints import org as org_blueprint

    handler = getattr(org_blueprint, handler_name)
    req = func.HttpRequest(
        method=method,
        url="https://example.test/api/org",
        headers={"Authorization": "Bearer valid.jwt.token"},
        body=b"{}",
    )
    query_count = 0

    def query_items(_container, query, **_kwargs):
        nonlocal query_count
        query_count += 1
        if "ARRAY_CONTAINS" in query:
            return []
        raise RuntimeError("verified email lookup unavailable")

    with (
        patch(
            "blueprints._helpers.verify_bearer_token",
            return_value={
                "tid": "tenant",
                "oid": "user",
                "email": "user@example.com",
                "email_verified": True,
            },
        ),
        patch("treesight.storage.cosmos.query_items", side_effect=query_items),
        patch("treesight.storage.cosmos.read_item", return_value={"org_id": "stale-org"}) as read_item,
    ):
        response = handler(req)

    assert response.status_code == 503
    assert query_count == 2
    read_item.assert_not_called()
