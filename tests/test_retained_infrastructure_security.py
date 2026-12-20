from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
INFRA = ROOT / "infra" / "tofu"
MAIN_TF = INFRA / "main.tf"
GUARD_MODULE = INFRA / "modules" / "cloud_activation_guard"
TRIVYIGNORE = ROOT / ".trivyignore"
DEPLOY_WORKFLOW = ROOT / ".github" / "workflows" / "deploy.yml"
RUNBOOK = ROOT / "docs" / "OPERATIONS_RUNBOOK.md"
MAKEFILE = ROOT / "Makefile"
NATIVE_GUARD_TEST = GUARD_MODULE / "tests" / "cloud_activation_guard.tftest.hcl"


def _block(source: str, header: str, indent: int = 0) -> str:
    spaces = " " * indent
    pattern = rf"^{spaces}{re.escape(header)}\s*\{{(?P<body>.*?)^{spaces}\}}"
    match = re.search(pattern, source, re.MULTILINE | re.DOTALL)
    assert match is not None, f"missing {header} block"
    return match.group("body")


def _resource(source: str, resource_type: str, name: str) -> str:
    return _block(source, f'resource "{resource_type}" "{name}"')


def _active_defender_hcl(source: str) -> str:
    return re.sub(
        r'"(?:\\.|[^"\\])*"|/\*.*?\*/|#[^\n]*|//[^\n]*',
        lambda match: match.group(0) if match.group(0).startswith('"') else "",
        source,
        flags=re.DOTALL,
    )


def _defender_foundations(source: str) -> None:
    source = _active_defender_hcl(source)
    resources = re.findall(r'^resource "(azapi_(?:update_)?resource)" "([^"]+)"', source, re.MULTILINE)
    assert sorted(resources) == [
        ("azapi_update_resource", "discovery"),
        ("azapi_update_resource", "foundational_cspm"),
    ]
    for name, plan in (("discovery", "Discovery"), ("foundational_cspm", "FoundationalCspm")):
        pricing = _resource(source, "azapi_update_resource", name)
        assert re.findall(r'^\s*type\s*=\s*"([^"]+)"\s*$', pricing, re.MULTILINE) == [
            "Microsoft.Security/pricings@2024-01-01"
        ]
        assert re.findall(r'^\s*resource_id\s*=\s*"([^"]+)"\s*$', pricing, re.MULTILINE) == [
            f"/subscriptions/${{var.subscription_id}}/providers/Microsoft.Security/pricings/{plan}"
        ]
        body = _block(pricing, "body =", indent=2)
        properties = _block(body, "properties =", indent=4)
        assert re.fullmatch(r'\s*pricingTier\s*=\s*"Standard"\s*', properties)


def test_defender_foundations_retain_exact_standard_only_arm_plans() -> None:
    _defender_foundations((INFRA / "defender.tf").read_text())


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ('pricingTier = "Standard"', 'pricingTier = "Free"'),
        ("/pricings/Discovery", "/pricings/CloudPosture"),
        ("/pricings/FoundationalCspm", "/pricings/CloudPosture"),
    ],
)
def test_defender_foundations_reject_cost_or_coverage_changes(before: str, after: str) -> None:
    source = (INFRA / "defender.tf").read_text()
    assert before in source
    with pytest.raises(AssertionError):
        _defender_foundations(source.replace(before, after))


@pytest.mark.parametrize("resource_type", ["azapi_resource", "azapi_update_resource"])
def test_defender_foundations_reject_an_additional_paid_azapi_plan(resource_type: str) -> None:
    source = (INFRA / "defender.tf").read_text()
    extra_plan = f'''
resource "{resource_type}" "paid_posture" {{
  type        = "Microsoft.Security/pricings@2024-01-01"
  resource_id = "/subscriptions/${{var.subscription_id}}/providers/Microsoft.Security/pricings/CloudPosture"
  body = {{
    properties = {{
      pricingTier = "Standard"
    }}
  }}
}}
'''
    with pytest.raises(AssertionError):
        _defender_foundations(source + extra_plan)


@pytest.mark.parametrize(
    ("assignment", "replacement"),
    [
        (
            '  type        = "Microsoft.Security/pricings@2024-01-01"',
            '  type        = "Microsoft.Security/pricings@2023-01-01"',
        ),
        (
            '  resource_id = "/subscriptions/${var.subscription_id}/providers/Microsoft.Security/pricings/Discovery"',
            '  resource_id = "/subscriptions/${var.subscription_id}'
            '/providers/Microsoft.Security/pricings/CloudPosture"',
        ),
    ],
)
def test_defender_foundations_reject_comment_only_correct_assignments(assignment: str, replacement: str) -> None:
    source = (INFRA / "defender.tf").read_text()
    assert assignment in source
    with pytest.raises(AssertionError):
        _defender_foundations(source.replace(assignment, f"  # {assignment.strip()}\n{replacement}", 1))


@pytest.mark.parametrize("name", ["discovery", "foundational_cspm"])
def test_defender_foundations_reject_a_block_commented_resource(name: str) -> None:
    source = (INFRA / "defender.tf").read_text()
    body = _resource(source, "azapi_update_resource", name)
    block = f'resource "azapi_update_resource" "{name}" {{{body}}}'
    assert block in source
    with pytest.raises(AssertionError):
        _defender_foundations(source.replace(block, f"/*\n{block}\n*/", 1))


def test_ci_validates_the_locked_retained_root_separately_from_the_activation_guard() -> None:
    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())
    steps = workflow["jobs"]["lint"]["steps"]
    root = next(step for step in steps if step.get("name") == "Validate retained root with locked providers")
    assert root["run"].splitlines() == [
        "tofu -chdir=infra/tofu init -backend=false -input=false -lockfile=readonly",
        "tofu -chdir=infra/tofu validate -no-color",
    ]
    assert "if" not in root
    guard = next(step for step in steps if step.get("name") == "Validate retained infrastructure activation guard")
    assert guard["run"] == "make test-retained-infra"


def _defender_workloads(source: str) -> None:
    source = _active_defender_hcl(source)
    actual = {}
    for match in re.finditer(
        r'^resource "azurerm_security_center_subscription_pricing" "([^"]+)"', source, re.MULTILINE
    ):
        pricing = _resource(source, "azurerm_security_center_subscription_pricing", match.group(1))
        plan = re.search(r'^\s*resource_type\s*=\s*"([^"]+)"\s*$', pricing, re.MULTILINE)
        tier = re.search(r'^\s*tier\s*=\s*"([^"]+)"\s*$', pricing, re.MULTILINE)
        subplan = re.search(r'^\s*subplan\s*=\s*"([^"]+)"\s*$', pricing, re.MULTILINE)
        assert plan is not None and tier is not None
        assert plan.group(1) not in actual
        actual[plan.group(1)] = (tier.group(1), subplan.group(1) if subplan else None)
    expected = dict.fromkeys(
        (
            "VirtualMachines",
            "SqlServers",
            "SqlServerVirtualMachines",
            "KubernetesService",
            "ContainerRegistry",
            "Arm",
            "Dns",
            "OpenSourceRelationalDatabases",
            "Containers",
            "CosmosDbs",
            "Api",
        ),
        ("Free", None),
    )
    expected.update(
        AppServices=("Standard", None),
        StorageAccounts=("Standard", "PerTransaction"),
        KeyVaults=("Standard", "PerTransaction"),
    )
    assert actual == expected


def test_defender_workload_pricing_preserves_paid_coverage_and_free_unused_plans() -> None:
    _defender_workloads((INFRA / "defender.tf").read_text())


@pytest.mark.parametrize(
    ("name", "attribute", "before", "after"),
    [
        ("virtual_machines", "tier", "Free", "Standard"),
        ("virtual_machines", "resource_type", "VirtualMachines", "CloudPosture"),
        ("storage_accounts", "subplan", "PerTransaction", "DefenderForStorageV2"),
    ],
)
def test_defender_workloads_reject_comment_only_correct_assignments(
    name: str, attribute: str, before: str, after: str
) -> None:
    source = (INFRA / "defender.tf").read_text()
    body = _resource(source, "azurerm_security_center_subscription_pricing", name)
    incorrect = re.sub(
        rf'^  {attribute}\s*=\s*"{before}"',
        f'  # {attribute} = "{before}"\n  {attribute} = "{after}"',
        body,
        count=1,
        flags=re.MULTILINE,
    )
    assert incorrect != body
    with pytest.raises(AssertionError):
        _defender_workloads(source.replace(body, incorrect, 1))


def _storage_network_policy(source: str) -> None:
    storage = _resource(source, "azurerm_storage_account", "main")
    rules = _block(storage, "network_rules", indent=2)
    assert re.search(r'^\s*default_action\s*=\s*"Deny"\s*$', rules, re.MULTILINE)
    assert re.search(r'^\s*bypass\s*=\s*\[\s*"AzureServices"\s*\]\s*$', rules, re.MULTILINE)
    assert re.search(r"^\s*ip_rules\s*=\s*\[\s*\]\s*$", rules, re.MULTILINE)
    assert re.search(r"^\s*virtual_network_subnet_ids\s*=\s*\[\s*\]\s*$", rules, re.MULTILINE)

    vault = _resource(source, "azurerm_key_vault", "main")
    acls = _block(vault, "network_acls", indent=2)
    assert re.search(r'^\s*default_action\s*=\s*"Deny"\s*$', acls, re.MULTILINE)
    assert re.search(r'^\s*bypass\s*=\s*"None"\s*$', acls, re.MULTILINE)
    assert re.search(r"^\s*ip_rules\s*=\s*\[\s*\]\s*$", acls, re.MULTILINE)
    assert re.search(r"^\s*virtual_network_subnet_ids\s*=\s*\[\s*\]\s*$", acls, re.MULTILINE)


def _used_service_logging(source: str) -> None:
    storage = _resource(source, "azurerm_storage_account", "main")
    queue_properties = _block(storage, "queue_properties", indent=2)
    legacy_queue_logging = _block(queue_properties, "logging", indent=4)
    for attribute in ("delete", "read", "write"):
        assert re.search(rf"^\s*{attribute}\s*=\s*true\s*$", legacy_queue_logging, re.MULTILINE)
    assert re.search(r'^\s*version\s*=\s*"1\.0"\s*$', legacy_queue_logging, re.MULTILINE)
    assert re.search(r"^\s*retention_policy_days\s*=\s*[1-9]\d*\s*$", legacy_queue_logging, re.MULTILINE)

    for service in ("blob", "queue", "table"):
        diagnostics = _resource(source, "azurerm_monitor_diagnostic_setting", f"storage_{service}")
        expected = {"StorageRead", "StorageWrite", "StorageDelete"}
        categories = set(re.findall(r'enabled_log\s*\{\s*category\s*=\s*"([^"]+)"', diagnostics))
        assert categories == expected, f"{service} diagnostics must retain read/write/delete coverage"
        assert "azurerm_log_analytics_workspace.main.id" in diagnostics

    vault_diagnostics = _resource(source, "azurerm_monitor_diagnostic_setting", "key_vault")
    assert re.search(r'enabled_log\s*\{\s*category\s*=\s*"AuditEvent"\s*\}', vault_diagnostics)
    assert "azurerm_log_analytics_workspace.main.id" in vault_diagnostics


def test_root_cloud_activation_guard_is_unconditionally_closed() -> None:
    root_source = MAIN_TF.read_text()
    module = _block(root_source, 'module "cloud_activation_guard"')
    assert re.fullmatch(r'\s*source\s*=\s*"\./modules/cloud_activation_guard"\s*', module)

    source = (GUARD_MODULE / "main.tf").read_text()
    assert not re.search(r"^\s*variable\s+", source, re.MULTILINE)
    guard = _resource(source, "terraform_data", "cloud_activation_guard")
    lifecycle = _block(guard, "lifecycle", indent=2)
    precondition = _block(lifecycle, "precondition", indent=4)
    assert re.search(
        r"^\s*condition\s*=\s*local\.cloud_activation_approved\s*$",
        precondition,
        re.MULTILINE,
    )
    locals_source = source
    assert re.search(
        r"^\s*cloud_activation_approved\s*=\s*false\s*$",
        locals_source,
        re.MULTILINE,
    )
    assert "approved viable caller connectivity and recorded live proof" in precondition
    native_test = NATIVE_GUARD_TEST.read_text()
    assert re.search(r"^\s*command\s*=\s*plan\s*$", native_test, re.MULTILINE)
    assert "terraform_data.cloud_activation_guard" in native_test
    makefile = MAKEFILE.read_text()
    assert "test-retained-infra:" in makefile
    assert re.search(
        r"\$\(TOFU\) -chdir=infra/tofu/modules/cloud_activation_guard "
        r"apply -auto-approve -input=false -no-color",
        makefile,
    )
    assert 'grep -Fq "Cloud activation is blocked pending"' in makefile
    runbook = RUNBOOK.read_text()
    assert "precondition in the root-called activation module blocks an" in runbook
    assert "do not bypass the guard by invoking `tofu apply` directly" in runbook


def _cloud_activation_guard(workflow: dict[str, object]) -> dict[str, object]:
    jobs = workflow["jobs"]
    assert isinstance(jobs, dict)
    preflight = jobs["preflight"]
    assert isinstance(preflight, dict)
    steps = preflight["steps"]
    assert isinstance(steps, list)
    gate_index = next(index for index, step in enumerate(steps) if step.get("name") == "Evaluate deploy gate")
    guard_index = next(
        index
        for index, step in enumerate(steps)
        if step.get("name") == "Block cloud deployment pending caller connectivity proof"
    )
    guard = steps[guard_index]
    assert gate_index < guard_index
    assert guard.get("if") == "${{ steps.gate.outputs.proceed == 'true' }}"
    run = guard.get("run")
    assert isinstance(run, str)
    assert "Cloud deployment is blocked" in run
    assert "approved caller connectivity and live proof" in run
    assert run.rstrip().endswith("exit 1")
    assert "connectivity_verified" not in run.lower()
    return guard


def test_storage_network_rules_deny_by_default_without_caller_allowlists() -> None:
    _storage_network_policy(MAIN_TF.read_text())


def test_pipeline_claims_share_the_seven_day_offloaded_payload_lifecycle() -> None:
    policy = _resource(MAIN_TF.read_text(), "azurerm_storage_management_policy", "main")
    rule = _block(policy, "rule", indent=2)
    assert 'name    = "delete-offloaded-payloads-7d"' in rule

    filters = _block(rule, "filters", indent=4)
    prefixes = re.search(r"prefix_match\s*=\s*\[(.*?)\]", filters, re.DOTALL)
    assert prefixes is not None
    assert set(re.findall(r'"([^"]+)"', prefixes.group(1))) == {
        "pipeline-payloads/payloads/",
        "pipeline-payloads/claims/",
    }
    inventory_path = "kml-output/metadata/farm/20261216T000000Z/summary_details/run-1/download_results_0.json"
    assert not any(inventory_path.startswith(prefix) for prefix in re.findall(r'"([^"]+)"', prefixes.group(1)))

    actions = _block(rule, "actions", indent=4)
    base_blob = _block(actions, "base_blob", indent=6)
    assert re.search(r"delete_after_days_since_modification_greater_than\s*=\s*7", base_blob)


def test_storage_network_policy_rejects_an_allow_default_negative_control() -> None:
    source = MAIN_TF.read_text()
    storage = _resource(source, "azurerm_storage_account", "main")
    insecure_storage = re.sub(r'default_action\s*=\s*"Deny"', 'default_action = "Allow"', storage, count=1)
    insecure = source.replace(storage, insecure_storage, 1)
    with pytest.raises(AssertionError, match=r"default_action|missing network_rules block"):
        _storage_network_policy(insecure)


def test_key_vault_network_policy_rejects_an_allow_default_negative_control() -> None:
    source = MAIN_TF.read_text()
    vault = _resource(source, "azurerm_key_vault", "main")
    insecure_vault = re.sub(r'default_action\s*=\s*"Deny"', 'default_action = "Allow"', vault, count=1)
    insecure = source.replace(vault, insecure_vault, 1)
    with pytest.raises(AssertionError, match="default_action"):
        _storage_network_policy(insecure)


def test_used_storage_services_and_key_vault_have_audit_logging() -> None:
    _used_service_logging(MAIN_TF.read_text())


def test_used_service_logging_rejects_a_missing_queue_log_negative_control() -> None:
    source = MAIN_TF.read_text()
    insecure = source.replace('resource "azurerm_monitor_diagnostic_setting" "storage_queue" {', "", 1)
    with pytest.raises(AssertionError, match=r"storage_queue|missing queue_properties block"):
        _used_service_logging(insecure)


def test_used_service_logging_rejects_missing_legacy_queue_logging_negative_control() -> None:
    source = MAIN_TF.read_text()
    storage = _resource(source, "azurerm_storage_account", "main")
    queue_properties = _block(storage, "queue_properties", indent=2)
    queue_without_logging = re.sub(
        r"^ {4}logging\s*\{.*?^ {4}\}", "", queue_properties, count=1, flags=re.MULTILINE | re.DOTALL
    )
    insecure_storage = storage.replace(queue_properties, queue_without_logging, 1)
    insecure = source.replace(storage, insecure_storage, 1)
    with pytest.raises(AssertionError, match="missing logging block"):
        _used_service_logging(insecure)


def test_expired_root_network_and_logging_exceptions_are_removed() -> None:
    ignorefile = TRIVYIGNORE.read_text()
    for finding in ("AZU-0012", "AZU-0013", "AZU-0057", "AVD-AZU-0057"):
        assert not re.search(rf"^\s*{finding}\b", ignorefile, re.MULTILINE)


def test_cloud_deploys_fail_closed_until_connectivity_is_proven() -> None:
    workflow = yaml.safe_load(DEPLOY_WORKFLOW.read_text())
    guard = _cloud_activation_guard(workflow)
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", guard["run"]],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert result.returncode != 0
    assert "Cloud deployment is blocked" in result.stderr + result.stdout


def test_all_deployment_jobs_require_the_successful_preflight_chain() -> None:
    workflow = yaml.safe_load(DEPLOY_WORKFLOW.read_text())
    jobs = workflow["jobs"]

    build = jobs["build-image"]
    assert build.get("needs") == "preflight"
    assert "needs.preflight.outputs.proceed == 'true'" in build.get("if", "")

    infra = jobs["deploy-infra"]
    assert infra.get("needs") == "build-image"
    assert "if" not in infra

    website = jobs["deploy-website"]
    assert website.get("needs") == "deploy-infra"
    assert "if" not in website


def test_deploy_pause_guidance_does_not_claim_cloud_deployments_can_resume() -> None:
    workflow = yaml.safe_load(DEPLOY_WORKFLOW.read_text())
    preflight = workflow["jobs"]["preflight"]
    gate = next(step for step in preflight["steps"] if step.get("name") == "Evaluate deploy gate")
    assert "only passes this pause check" in gate["run"]
    assert "connectivity-proof guard still blocks cloud deployment" in gate["run"]

    runbook = RUNBOOK.read_text()
    assert "passes only this pause check" in runbook
    assert "connectivity-proof guard still fails before build" in runbook


def test_cloud_activation_guard_rejects_a_successful_negative_control() -> None:
    workflow = yaml.safe_load(DEPLOY_WORKFLOW.read_text())
    guard = _cloud_activation_guard(workflow)
    guard["run"] = "echo cloud deployment allowed\nexit 0"
    with pytest.raises((AssertionError, StopIteration)):
        _cloud_activation_guard(workflow)
