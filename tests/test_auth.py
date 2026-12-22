"""Tests for auth helpers (bearer JWT and legacy principal parsing utils)."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from treesight.security.auth import auth_enabled, parse_bearer_token


def _encode_principal(
    user_id: str = "abc-123",
    user_details: str = "user@example.com",
    identity_provider: str = "aad",
    user_roles: list[str] | None = None,
) -> str:
    """Build a Base64-encoded X-MS-CLIENT-PRINCIPAL value."""
    principal = {
        "identityProvider": identity_provider,
        "userId": user_id,
        "userDetails": user_details,
        "userRoles": user_roles or ["anonymous", "authenticated"],
    }
    return base64.b64encode(json.dumps(principal).encode()).decode()


# ---------------------------------------------------------------------------
# auth_enabled
# ---------------------------------------------------------------------------


class TestAuthEnabled:
    def test_always_returns_true(self):
        assert auth_enabled() is True


class TestParseBearerToken:
    def test_extracts_token(self):
        assert parse_bearer_token("Bearer abc.def.ghi") == "abc.def.ghi"

    def test_extracts_token_with_lowercase_scheme(self):
        assert parse_bearer_token("bearer abc.def.ghi") == "abc.def.ghi"

    def test_returns_none_when_missing(self):
        assert parse_bearer_token("") is None

    def test_returns_none_on_non_bearer(self):
        assert parse_bearer_token("Basic abc123") is None

    def test_returns_none_on_non_string_header(self):
        assert parse_bearer_token(None) is None

    def test_raises_on_empty_bearer_value(self):
        with pytest.raises(ValueError, match="Missing bearer token"):
            parse_bearer_token("Bearer   ")


@pytest.mark.parametrize(
    "permission",
    [
        {},
        {"scp": "Other.Read"},
        {"scp": "User.Read.All"},
        {"scp": ["User.Read"]},
        {"roles": ["User.Read"], "idtyp": "app"},
        {"scp": "User.Read", "idtyp": "app"},
        {"scp": "User.Read"},
        {"scp": "Other.Read User.Read"},
        {"scp": "Other.Read\tUser.Read"},
        {"scp": "Other.Read\nUser.Read"},
        {"scp": "Other.Read\u00a0User.Read"},
        {"scp": "Other.Read  User.Read"},
        {"scp": 'Bad"Scope User.Read'},
        {"scp": "User.Read", "aud": "other-api"},
        {"scp": "User.Read", "iss": "https://other-issuer.example"},
        {"scp": "User.Read", "exp": datetime.now(UTC) - timedelta(days=1)},
        {"scp": "User.Read", "nbf": datetime.now(UTC) + timedelta(days=1)},
        {"scp": "User.Read", "invalid_signature": True},
    ],
)
def test_rejects_token_without_api_permission(permission):
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa

    from treesight.security.auth import verify_bearer_token

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(UTC)
    claims = {
        "tid": "tenant",
        "oid": "user",
        "ver": "2.0",
        "iss": "https://issuer.example",
        "aud": "api",
        "nbf": now,
        "exp": now + timedelta(minutes=5),
        **permission,
    }
    token = jwt.encode(claims, key, algorithm="RS256")
    if permission.get("invalid_signature"):
        parts = token.split(".")
        signature = parts[-1]
        parts[-1] = ("A" if signature[0] != "A" else "B") + signature[1:]
        token = ".".join(parts)
    with (
        patch("treesight.security.auth.CIAM_AUTHORITY", "https://issuer.example"),
        patch("treesight.security.auth.CIAM_TENANT_ID", "tenant"),
        patch("treesight.security.auth.CIAM_API_AUDIENCE", "api"),
        patch(
            "treesight.security.auth._oidc_metadata",
            return_value={"issuer": "https://issuer.example", "jwks_uri": "https://issuer.example/keys"},
        ),
        patch("treesight.security.auth._jwks_client") as jwks,
    ):
        jwks.return_value.get_signing_key_from_jwt.return_value = SimpleNamespace(key=key.public_key())
        if set(permission) == {"scp"} and permission.get("scp") in ("User.Read", "Other.Read User.Read"):
            assert verify_bearer_token(token)["oid"] == "user"
        else:
            with pytest.raises(ValueError, match=r"permission|Invalid bearer token"):
                verify_bearer_token(token)


class TestVerifyBearerToken:
    def test_rejects_when_config_missing(self):
        from treesight.security.auth import verify_bearer_token

        with patch("treesight.security.auth.CIAM_AUTHORITY", ""):
            with pytest.raises(ValueError, match="not configured"):
                verify_bearer_token("token")

    def test_verifies_token_with_expected_claims(self):
        from treesight.security.auth import verify_bearer_token

        fake_key_client = MagicMock()
        fake_key_client.get_signing_key_from_jwt.return_value = MagicMock(key="public-key")

        metadata = {"issuer": "https://issuer.example", "jwks_uri": "https://issuer.example/keys"}

        with patch("treesight.security.auth.CIAM_AUTHORITY", "https://issuer.example"):
            with patch("treesight.security.auth.CIAM_TENANT_ID", "tenant-id"):
                with patch("treesight.security.auth.CIAM_API_AUDIENCE", "audience-id"):
                    with patch("treesight.security.auth.CIAM_JWT_LEEWAY_SECONDS", 60):
                        with patch(
                            "treesight.security.auth._oidc_metadata",
                            return_value=metadata,
                        ):
                            with patch(
                                "treesight.security.auth._jwks_client",
                                return_value=fake_key_client,
                            ):
                                with patch("jwt.decode") as decode:
                                    decode.return_value = {
                                        "tid": "tenant-id",
                                        "oid": "object-id",
                                        "ver": "2.0",
                                        "nbf": 1,
                                        "exp": 2,
                                        "iss": "https://issuer.example",
                                        "aud": "audience-id",
                                        "scp": "User.Read",
                                    }

                                    claims = verify_bearer_token("abc.def.ghi")

        assert claims["oid"] == "object-id"
        decode.assert_called_once_with(
            "abc.def.ghi",
            key="public-key",
            algorithms=["RS256"],
            audience="audience-id",
            issuer="https://issuer.example",
            leeway=60,
            options={"require": ["exp", "iss", "aud", "nbf", "tid", "oid", "ver"]},
        )

    def test_rejects_when_subject_missing(self):
        from treesight.security.auth import verify_bearer_token

        fake_key_client = MagicMock()
        fake_key_client.get_signing_key_from_jwt.return_value = MagicMock(key="public-key")

        metadata = {"issuer": "https://issuer.example", "jwks_uri": "https://issuer.example/keys"}

        with patch("treesight.security.auth.CIAM_AUTHORITY", "https://issuer.example"):
            with patch("treesight.security.auth.CIAM_TENANT_ID", "tenant-id"):
                with patch("treesight.security.auth.CIAM_API_AUDIENCE", "audience-id"):
                    with patch("treesight.security.auth._oidc_metadata", return_value=metadata):
                        with patch(
                            "treesight.security.auth._jwks_client",
                            return_value=fake_key_client,
                        ):
                            with patch(
                                "jwt.decode",
                                return_value={
                                    "ver": "2.0",
                                    "nbf": 1,
                                    "exp": 2,
                                    "iss": "https://issuer.example",
                                    "aud": "audience-id",
                                },
                            ):
                                with pytest.raises(ValueError, match="missing subject"):
                                    verify_bearer_token("abc.def.ghi")

    def test_rejects_token_with_wrong_audience(self):
        """Token with wrong audience (e.g. Graph token) is rejected with 401 (#756)."""
        import jwt as pyjwt

        from treesight.security.auth import verify_bearer_token

        fake_key_client = MagicMock()
        fake_key_client.get_signing_key_from_jwt.return_value = MagicMock(key="public-key")

        metadata = {"issuer": "https://issuer.example", "jwks_uri": "https://issuer.example/keys"}

        with patch("treesight.security.auth.CIAM_AUTHORITY", "https://issuer.example"):
            with patch("treesight.security.auth.CIAM_TENANT_ID", "tenant-id"):
                with patch("treesight.security.auth.CIAM_API_AUDIENCE", "api://canopex"):
                    with patch("treesight.security.auth._oidc_metadata", return_value=metadata):
                        with patch(
                            "treesight.security.auth._jwks_client",
                            return_value=fake_key_client,
                        ):
                            with patch(
                                "jwt.decode",
                                side_effect=pyjwt.exceptions.InvalidAudienceError("Invalid audience"),
                            ):
                                with pytest.raises(ValueError, match="Invalid bearer token"):
                                    verify_bearer_token("graph.token.here")


# ---------------------------------------------------------------------------
# check_auth helper (from _helpers.py)
# ---------------------------------------------------------------------------


class TestCheckAuth:
    def test_returns_anonymous_when_no_header_and_auth_not_required(self):
        from blueprints._helpers import check_auth

        mock_req = MagicMock()
        mock_req.headers = {}

        with patch.dict("os.environ", {}, clear=False):
            # Ensure REQUIRE_AUTH is not set
            import os

            os.environ.pop("REQUIRE_AUTH", None)
            claims, user_id, active_org = check_auth(mock_req, org_policy="skip")
            assert claims == {}
            assert user_id == "anonymous"
            assert active_org is None

    @pytest.mark.parametrize("org_policy", ["required", "optional"])
    def test_requires_auth_for_non_skip_policy_when_auth_not_required(self, org_policy):
        from blueprints._helpers import check_auth

        mock_req = MagicMock()
        mock_req.headers = {}

        with patch.dict("os.environ", {}, clear=True):
            with pytest.raises(ValueError, match="Authentication required"):
                check_auth(mock_req, org_policy=org_policy)

    def test_raises_when_no_header_and_auth_required(self):
        from blueprints._helpers import check_auth

        mock_req = MagicMock()
        mock_req.headers = {}

        with patch.dict("os.environ", {"REQUIRE_AUTH": "1"}):
            with pytest.raises(ValueError, match="Authentication required"):
                check_auth(mock_req, org_policy="skip")

    def test_accepts_valid_bearer_token(self):
        """check_auth accepts bearer JWT when verification succeeds (#709)."""
        from blueprints._helpers import check_auth

        mock_req = MagicMock()
        mock_req.headers = {
            "Authorization": "Bearer valid.jwt.token",
        }

        with patch("blueprints._helpers.verify_bearer_token") as verify:
            verify.return_value = {"tid": "tenant-id", "oid": "object-id", "ver": "2.0"}
            claims, user_id, active_org = check_auth(mock_req, org_policy="skip")

        assert claims["oid"] == "object-id"
        assert user_id == "tenant-id:object-id"
        assert active_org is None

    def test_rejects_invalid_bearer_token(self):
        """check_auth rejects invalid bearer JWT with a user-safe message (#709)."""
        from blueprints._helpers import check_auth

        mock_req = MagicMock()
        mock_req.headers = {
            "Authorization": "Bearer invalid.jwt.token",
        }

        with patch("blueprints._helpers.verify_bearer_token") as verify:
            verify.side_effect = ValueError("Invalid bearer token")
            with pytest.raises(ValueError, match="Invalid bearer token"):
                check_auth(mock_req, org_policy="skip")

    def test_returns_active_org_when_requested(self):
        from blueprints._helpers import check_auth

        mock_req = MagicMock()
        mock_req.headers = {}
        mock_req.params = {"org_id": "org-b"}

        with (
            patch("blueprints._helpers.parse_bearer_token", return_value="valid.jwt.token"),
            patch("blueprints._helpers.verify_bearer_token") as verify,
            patch("treesight.security.orgs.resolve_active_org_for_user") as resolve_org,
        ):
            verify.return_value = {"tid": "tenant-id", "oid": "object-id", "ver": "2.0"}
            resolve_org.return_value = {"org_id": "org-b"}
            claims, user_id, active_org = check_auth(mock_req, org_policy="optional")

        assert claims["oid"] == "object-id"
        assert user_id == "tenant-id:object-id"
        assert active_org == {"org_id": "org-b"}
        resolve_org.assert_called_once_with(
            "tenant-id:object-id", requested_org_id="org-b", verified_email="", raise_on_error=True
        )

    def test_required_org_policy_rejects_successful_empty_membership(self):
        from blueprints._helpers import OrgMembershipRequiredError, check_auth

        mock_req = MagicMock()
        mock_req.headers = {"Authorization": "Bearer valid.jwt.token"}
        mock_req.params = {}
        claims = {"tid": "tenant-id", "oid": "object-id", "ver": "2.0"}

        with (
            patch("blueprints._helpers.verify_bearer_token", return_value=claims),
            patch("blueprints._helpers._resolve_active_org", return_value=None) as resolve_org,
            pytest.raises(OrgMembershipRequiredError, match="Organisation membership required"),
        ):
            check_auth(mock_req, org_policy="required")

        resolve_org.assert_called_once_with(mock_req, "tenant-id:object-id", claims, raise_on_error=True)

    def test_required_org_policy_propagates_membership_lookup_failure(self):
        from blueprints._helpers import check_auth

        mock_req = MagicMock()
        mock_req.headers = {"Authorization": "Bearer valid.jwt.token"}
        claims = {"tid": "tenant-id", "oid": "object-id", "ver": "2.0"}

        with (
            patch("blueprints._helpers.verify_bearer_token", return_value=claims),
            patch("blueprints._helpers._resolve_active_org", side_effect=RuntimeError("membership unavailable")),
            pytest.raises(RuntimeError, match="membership unavailable"),
        ):
            check_auth(mock_req, org_policy="required")

    def test_org_lookup_value_error_is_not_treated_as_token_validation(self):
        from blueprints._helpers import check_auth
        from treesight.security.orgs import OrganizationMembershipLookupError

        mock_req = MagicMock()
        mock_req.headers = {"Authorization": "Bearer valid.jwt.token"}
        claims = {"tid": "tenant-id", "oid": "object-id", "ver": "2.0"}

        with (
            patch("blueprints._helpers.verify_bearer_token", return_value=claims),
            patch("blueprints._helpers._resolve_active_org", side_effect=ValueError("org read failed")),
            pytest.raises(OrganizationMembershipLookupError, match="lookup failed"),
        ):
            check_auth(mock_req, org_policy="required")

    def test_direct_route_maps_org_lookup_value_error_to_503(self):
        from blueprints.pipeline.annotations import _check_standard_guards

        mock_req = MagicMock()
        mock_req.headers = {"Authorization": "Bearer valid.jwt.token"}
        claims = {"tid": "tenant-id", "oid": "object-id", "ver": "2.0"}

        with (
            patch("blueprints._helpers.verify_bearer_token", return_value=claims),
            patch("blueprints._helpers._resolve_active_org", side_effect=ValueError("org read failed")),
        ):
            _, _, response = _check_standard_guards(mock_req, "analysis notes")

        assert response is not None
        assert response.status_code == 503

    def test_skip_org_policy_does_not_resolve_membership(self):
        from blueprints._helpers import check_auth

        mock_req = MagicMock()
        mock_req.headers = {"Authorization": "Bearer valid.jwt.token"}
        claims = {"tid": "tenant-id", "oid": "object-id", "ver": "2.0"}

        with (
            patch("blueprints._helpers.verify_bearer_token", return_value=claims),
            patch("blueprints._helpers._resolve_active_org") as resolve_org,
        ):
            result = check_auth(mock_req, org_policy="skip")

        assert result == (claims, "tenant-id:object-id", None)
        resolve_org.assert_not_called()

    def test_rejects_test_principal_when_auth_required(self):
        from blueprints._helpers import check_auth

        mock_req = MagicMock()
        mock_req.headers = {
            "X-MS-CLIENT-PRINCIPAL": _encode_principal(user_id="forged-user"),
        }
        mock_req.params = {}

        with patch.dict("os.environ", {"CANOPEX_TEST_MODE": "1", "REQUIRE_AUTH": "1"}):
            with pytest.raises(ValueError, match="Authentication required"):
                check_auth(mock_req, org_policy="skip")

    def test_accepts_test_principal_via_allow_test_principal_without_test_mode(self):
        """CANOPEX_ALLOW_TEST_PRINCIPAL accepts X-MS-CLIENT-PRINCIPAL independently of
        CANOPEX_TEST_MODE (#1379) — real_acquisition_runner.py needs to authenticate its
        own export-fetch calls while CANOPEX_TEST_MODE stays unset (real imagery)."""
        from blueprints._helpers import check_auth

        mock_req = MagicMock()
        mock_req.headers = {
            "X-MS-CLIENT-PRINCIPAL": _encode_principal(user_id="real-acquisition-runner"),
        }
        mock_req.params = {}

        with patch.dict("os.environ", {"CANOPEX_ALLOW_TEST_PRINCIPAL": "1"}, clear=False):
            import os

            os.environ.pop("CANOPEX_TEST_MODE", None)
            os.environ.pop("REQUIRE_AUTH", None)
            claims, user_id, active_org = check_auth(mock_req, org_policy="skip")

        assert user_id == "real-acquisition-runner"
        assert claims["auth_path"] == "test_principal"
        assert active_org is None

    def test_ignores_test_principal_when_neither_flag_set(self):
        """Without CANOPEX_TEST_MODE or CANOPEX_ALLOW_TEST_PRINCIPAL, the
        X-MS-CLIENT-PRINCIPAL header must be ignored (falls back to anonymous)."""
        from blueprints._helpers import check_auth

        mock_req = MagicMock()
        mock_req.headers = {
            "X-MS-CLIENT-PRINCIPAL": _encode_principal(user_id="forged-user"),
        }
        mock_req.params = {}

        with patch.dict("os.environ", {}, clear=False):
            import os

            os.environ.pop("CANOPEX_TEST_MODE", None)
            os.environ.pop("CANOPEX_ALLOW_TEST_PRINCIPAL", None)
            os.environ.pop("REQUIRE_AUTH", None)
            claims, user_id, active_org = check_auth(mock_req, org_policy="skip")

        assert user_id == "anonymous"
        assert claims == {}
        assert active_org is None


# ---------------------------------------------------------------------------
# require_auth decorator
# ---------------------------------------------------------------------------


class TestRequireAuth:
    def test_skip_policy_does_not_resolve_active_org(self):
        import azure.functions as func

        from blueprints._helpers import require_auth

        handler = MagicMock(return_value=func.HttpResponse("OK"))

        def endpoint(req, *, auth_claims, user_id, active_org=None):
            return handler(req, active_org=active_org)

        req = func.HttpRequest(
            method="GET",
            url="https://example.test/api/profile",
            headers={"Authorization": "Bearer valid.jwt.token"},
            body=b"",
        )
        with (
            patch("blueprints._helpers.verify_bearer_token", return_value={"tid": "tenant", "oid": "user"}),
            patch(
                "blueprints._helpers._resolve_active_org",
                side_effect=AssertionError("unexpected org lookup"),
            ) as resolve,
        ):
            response = require_auth(policy="skip")(endpoint)(req)

        assert response.status_code == 200
        handler.assert_called_once_with(req, active_org=None)
        resolve.assert_not_called()

    @pytest.mark.parametrize(
        ("policy", "expected_status", "expected_calls"), [("required", 403, 0), ("optional", 200, 1)]
    )
    def test_membership_policy_distinguishes_empty_membership(self, policy, expected_status, expected_calls):
        import azure.functions as func

        from blueprints._helpers import require_auth

        handler = MagicMock(return_value=func.HttpResponse("OK"))

        def endpoint(req, *, auth_claims, user_id, active_org=None):
            return handler(req, active_org=active_org)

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
            response = require_auth(policy=policy)(endpoint)(req)

        assert response.status_code == expected_status
        assert resolve.call_args.kwargs["raise_on_error"] is True
        assert handler.call_count == expected_calls
        if expected_calls:
            handler.assert_called_once_with(req, active_org=None)

    @pytest.mark.parametrize("policy", ["required", "optional"])
    def test_membership_lookup_failure_returns_503_for_lookup_policies(self, policy):
        import azure.functions as func

        from blueprints._helpers import require_auth

        handler = MagicMock(return_value=func.HttpResponse("OK"))

        def endpoint(req, *, auth_claims, user_id):
            return handler(req)

        req = func.HttpRequest(
            method="GET",
            url="https://example.test/api/org",
            headers={"Authorization": "Bearer valid.jwt.token"},
            body=b"",
        )
        with (
            patch("blueprints._helpers.verify_bearer_token", return_value={"tid": "tenant", "oid": "user"}),
            patch("blueprints._helpers._resolve_active_org", side_effect=RuntimeError("membership unavailable")),
        ):
            response = require_auth(policy=policy)(endpoint)(req)

        assert response.status_code == 503
        assert json.loads(response.get_body()) == {"error": "Organisation lookup unavailable"}
        handler.assert_not_called()

    @pytest.mark.parametrize("policy", ["required", "optional"])
    def test_lookup_policies_require_an_authenticated_principal(self, policy):
        import azure.functions as func

        from blueprints._helpers import require_auth

        handler = MagicMock(return_value=func.HttpResponse("OK"))

        def endpoint(req, *, auth_claims, user_id):
            return handler(req)

        req = func.HttpRequest(method="GET", url="https://example.test/api/org", headers={}, body=b"")
        with (
            patch.dict("os.environ", {"REQUIRE_AUTH": ""}),
            patch("blueprints._helpers._resolve_active_org") as resolve,
        ):
            response = require_auth(policy=policy)(endpoint)(req)

        assert response.status_code == 401
        handler.assert_not_called()
        resolve.assert_not_called()

    @pytest.mark.parametrize("accepts_active_org", [False, True])
    @pytest.mark.parametrize("requested_org", ["", "org-stale"])
    def test_membership_failure_is_fail_closed_for_both_handler_shapes(self, accepts_active_org, requested_org):
        import azure.functions as func

        from blueprints._helpers import require_auth
        from tests.conftest import TEST_ORIGIN

        handler = MagicMock(return_value=func.HttpResponse("OK"))
        if accepts_active_org:

            def endpoint(req, *, auth_claims, user_id, active_org=None):
                return handler(req, active_org=active_org)
        else:

            def endpoint(req, *, auth_claims, user_id):
                return handler(req)

        req = func.HttpRequest(
            method="GET",
            url="https://example.test/api/test",
            headers={"Authorization": "Bearer " + "valid.jwt.token", "Origin": TEST_ORIGIN},
            params={"org_id": requested_org},
            body=b"",
        )
        with (
            patch("blueprints._helpers.verify_bearer_token", return_value={"tid": "tenant", "oid": "user"}),
            patch("treesight.storage.cosmos.query_items", side_effect=RuntimeError("membership unavailable")),
            patch("treesight.storage.cosmos.read_item", return_value={"org_id": "org-stale"}) as read,
            patch("treesight.security.orgs.get_org", return_value={"org_id": "org-stale"}) as get_org,
            patch("treesight.security.orgs._heal_membership_from_verified_email") as heal,
        ):
            wrapped = require_auth(policy="required")(endpoint)
            response = wrapped(req)

        assert response.status_code == 503
        assert json.loads(response.get_body()) == {"error": "Organisation lookup unavailable"}
        assert response.headers["Access-Control-Allow-Origin"] == TEST_ORIGIN
        handler.assert_not_called()
        read.assert_not_called()
        get_org.assert_not_called()
        heal.assert_not_called()

    @pytest.mark.parametrize("route", ["org", "eudr/usage"])
    def test_org_and_eudr_routes_share_membership_failure_contract(self, route):
        import azure.functions as func

        from blueprints.eudr import eudr_usage_status
        from blueprints.org import org_endpoint

        endpoint = org_endpoint if route == "org" else eudr_usage_status
        req = func.HttpRequest(
            method="GET",
            url=f"https://example.test/api/{route}",
            headers={"Authorization": "Bearer " + "valid.jwt.token"},
            body=b"",
        )
        with (
            patch("blueprints._helpers.verify_bearer_token", return_value={"tid": "tenant", "oid": "user"}),
            patch("treesight.storage.cosmos.query_items", side_effect=RuntimeError("membership unavailable")),
            patch("treesight.storage.cosmos.read_item") as read,
        ):
            response = endpoint(req)

        assert response.status_code == 503
        assert json.loads(response.get_body()) == {"error": "Organisation lookup unavailable"}
        read.assert_not_called()

    @pytest.mark.parametrize("accepts_active_org", [False, True])
    @pytest.mark.parametrize(
        ("legacy_org", "requested_org", "expected_org"),
        [(False, "", None), (True, "", "org-legacy"), (True, "org-legacy", "org-legacy"), (True, "org-other", None)],
    )
    def test_explicit_policy_preserves_successful_empty_membership_resolution(
        self, accepts_active_org, legacy_org, requested_org, expected_org
    ):
        import inspect

        import azure.functions as func

        from blueprints._helpers import require_auth

        observed = []
        if accepts_active_org:

            def endpoint(req, *, auth_claims, user_id, active_org=None):
                observed.append(active_org)
                return func.HttpResponse("OK")
        else:

            def endpoint(req, *, auth_claims, user_id):
                return func.HttpResponse("OK")

        wrapped = require_auth(policy="optional")(endpoint)
        req = func.HttpRequest(
            method="GET",
            url="https://example.test/api/test",
            headers={"Authorization": "Bearer " + "valid.jwt.token"},
            params={"org_id": requested_org},
            body=b"",
        )
        with (
            patch("blueprints._helpers.verify_bearer_token", return_value={"tid": "tenant", "oid": "user"}),
            patch("treesight.storage.cosmos.query_items", return_value=[]),
            patch("treesight.storage.cosmos.read_item", return_value={"org_id": "org-legacy"} if legacy_org else {}),
            patch("treesight.security.orgs.get_org", return_value={"org_id": "org-legacy", "members": []}),
        ):
            response = wrapped(req)

        assert response.status_code == 200
        if accepts_active_org:
            assert (observed[0] or {}).get("org_id") == expected_org
        assert list(inspect.signature(wrapped).parameters) == ["req"]

    def test_passes_through_when_no_header_and_auth_not_required(self):
        from blueprints._helpers import require_auth

        @require_auth(policy="skip")
        def my_endpoint(req, auth_claims=None, user_id=None):
            import azure.functions as func

            return func.HttpResponse(json.dumps({"user": user_id}), mimetype="application/json")

        mock_req = MagicMock()
        mock_req.method = "POST"
        mock_req.headers = {}

        with patch.dict("os.environ", {}, clear=False):
            import os

            os.environ.pop("REQUIRE_AUTH", None)
            resp = my_endpoint(mock_req)
            body = json.loads(resp.get_body())
            assert body["user"] == "anonymous"

    def test_returns_401_when_no_header_and_auth_required(self):
        from blueprints._helpers import require_auth

        @require_auth(policy="skip")
        def my_endpoint(req, auth_claims=None, user_id=None):
            import azure.functions as func

            return func.HttpResponse("OK")

        mock_req = MagicMock()
        mock_req.method = "POST"
        mock_req.headers = {}

        with patch.dict("os.environ", {"REQUIRE_AUTH": "1"}):
            resp = my_endpoint(mock_req)
            assert resp.status_code == 401

    def test_handles_options_preflight(self):
        from blueprints._helpers import require_auth

        @require_auth(policy="skip")
        def my_endpoint(req, auth_claims=None, user_id=None):
            import azure.functions as func

            return func.HttpResponse("OK")

        mock_req = MagicMock()
        mock_req.method = "OPTIONS"

        resp = my_endpoint(mock_req)
        assert resp.status_code == 204

    def test_accepts_valid_bearer_token(self):
        from blueprints._helpers import require_auth

        @require_auth(policy="skip")
        def my_endpoint(req, auth_claims=None, user_id=None):
            import azure.functions as func

            return func.HttpResponse(
                json.dumps({"user": user_id, "subject": auth_claims.get("sub")}),
                mimetype="application/json",
            )

        mock_req = MagicMock()
        mock_req.method = "POST"
        mock_req.headers = {
            "Authorization": "Bearer valid.jwt.token",
        }

        with (
            patch("blueprints._helpers.verify_bearer_token") as verify,
            patch("treesight.storage.cosmos.query_items", return_value=[]),
            patch("treesight.storage.cosmos.read_item", return_value=None),
        ):
            verify.return_value = {"tid": "tenant-id", "oid": "object-id", "ver": "2.0"}
            resp = my_endpoint(mock_req)

        body = json.loads(resp.get_body())
        assert body["user"] == "tenant-id:object-id"
        assert body["subject"] is None

    def test_rejects_invalid_bearer_token(self):
        from blueprints._helpers import require_auth

        @require_auth(policy="skip")
        def my_endpoint(req, auth_claims=None, user_id=None):
            import azure.functions as func

            return func.HttpResponse("OK")

        mock_req = MagicMock()
        mock_req.method = "POST"
        mock_req.headers = {
            "Authorization": "Bearer invalid.jwt.token",
        }

        with patch("blueprints._helpers.verify_bearer_token") as verify:
            verify.side_effect = ValueError("Invalid bearer token")
            resp = my_endpoint(mock_req)

        assert resp.status_code == 401


# ---------------------------------------------------------------------------
# CORS headers include Authorization
# ---------------------------------------------------------------------------


class TestCorsHeaders:
    def test_authorization_in_allowed_headers(self):
        import azure.functions as func

        from blueprints._helpers import cors_headers

        req = func.HttpRequest(
            method="OPTIONS",
            url="/api/test",
            headers={"Origin": "https://canopex.hrdcrprwn.com"},
            body=b"",
        )
        headers = cors_headers(req)
        assert "Authorization" in headers["Access-Control-Allow-Headers"]

    def test_delete_and_patch_in_allowed_methods(self):
        """DELETE and PATCH must be advertised so account/org/monitoring preflights pass."""
        import azure.functions as func

        from blueprints._helpers import cors_headers

        req = func.HttpRequest(
            method="OPTIONS",
            url="/api/user",
            headers={"Origin": "https://canopex.hrdcrprwn.com"},
            body=b"",
        )
        headers = cors_headers(req)
        allowed = headers["Access-Control-Allow-Methods"]
        # DELETE: account deletion, member removal. PATCH: profile update, org update.
        assert "DELETE" in allowed
        assert "PATCH" in allowed

    def test_delete_account_endpoint_has_no_options_binding(self):
        """delete_account_endpoint must not declare OPTIONS.

        Both delete_account_endpoint and get_profile_endpoint bind route='user'.
        Azure Functions raises a conflict if both declare OPTIONS. The GET handler
        covers OPTIONS preflight for this route.
        """
        from blueprints.account import delete_account_endpoint

        # Azure Functions decorators store binding info on the function object
        bindings = getattr(delete_account_endpoint, "__bindings__", None) or []
        # Fall back to checking the trigger metadata attached by @bp.route
        trigger = getattr(delete_account_endpoint, "trigger", None)
        if trigger is not None:
            methods = getattr(trigger, "methods", []) or []
        else:
            # Read it from the raw decorator kwargs if bindings are stored differently
            methods = [m for b in bindings if hasattr(b, "methods") for m in (b.methods or [])]
        assert "OPTIONS" not in [m.upper() for m in methods], (
            "delete_account_endpoint must not declare OPTIONS — it conflicts with "
            "get_profile_endpoint on route='user'. OPTIONS is handled by the GET handler."
        )
