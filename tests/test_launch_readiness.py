"""Launch-readiness regression tests.

These tests ensure that the hardening fixes for public launch are not
accidentally removed or misconfigured.  They cover:

1. Container Apps scaling limits (maxReplicas)
2. App Insights browser analytics on all pages
3. Auth enforcement on pipeline submission endpoint
4. REQUIRE_AUTH unconditionally enabled for all deployed environments
5. Log Analytics daily ingestion cap
6. detect-secrets in CI security workflow
7. App Insights availability test (URL ping)
8. CSP allows App Insights SDK
9. Deploy workflow settings (sensitive outputs)
10. Event Grid wiring (trigger name and webhook key)
11. Trivy signal quality and exception discipline
12. (removed — CIAM replaced with SWA pre-configured providers in #495)
13. Bearer-only CIAM auth (single path, no legacy fallbacks)
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
import typing
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from xml.etree import ElementTree

import pytest
import yaml
from coverage import CoverageData

from scripts.backlog_autopilot import AgentPrCapacity, IssueCandidate, select_issues
from scripts.backlog_autopilot import main as backlog_autopilot_main
from scripts.pr_watchdog import PRSummary, ReviewThread, _process_pr, render_comment, should_auto_promote
from treesight.security.url import csp_token_matches_host as _csp_token_matches_host

# ---------------------------------------------------------------------------
# Path constants
# ---------------------------------------------------------------------------

ROOT = Path(__file__).resolve().parent.parent
WEBSITE = ROOT / "website"
INFRA = ROOT / "infra" / "tofu"
README_MD = ROOT / "README.md"
COPILOT_INSTRUCTIONS = ROOT / ".github" / "copilot-instructions.md"
MAIN_TF = INFRA / "main.tf"
VARIABLES_TF = INFRA / "variables.tf"
DEV_TFVARS = INFRA / "environments" / "dev.tfvars"
PRD_TFVARS = INFRA / "environments" / "prd.tfvars"
HOST_JSON = ROOT / "host.json"
SECURITY_YML = ROOT / ".github" / "workflows" / "security.yml"
CI_YML = ROOT / ".github" / "workflows" / "ci.yml"
CODEQL_YML = ROOT / ".github" / "workflows" / "codeql.yml"
ACTIONLINT_YML = ROOT / ".github" / "workflows" / "actionlint.yml"
DEPLOY_YML = ROOT / ".github" / "workflows" / "deploy.yml"
BASE_IMAGE_YML = ROOT / ".github" / "workflows" / "base-image.yml"
DEV_IMAGE_YML = ROOT / ".github" / "workflows" / "dev-image.yml"
INFRACOST_YML = ROOT / ".github" / "workflows" / "infracost.yml"
REQUIRE_LINKED_ISSUE_YML = ROOT / ".github" / "workflows" / "require-linked-issue.yml"
PREVIEW_SITE_YML = ROOT / ".github" / "workflows" / "preview-site.yml"
PREVIEW_SITE_TTL_SWEEP_YML = ROOT / ".github" / "workflows" / "preview-site-ttl-sweep.yml"
INFRACOST_USAGE = INFRA / "infracost-usage.yml"
TRIVY_IGNORE = ROOT / ".trivyignore"
MAKEFILE = ROOT / "Makefile"
COMPOSE_YML = ROOT / "docker-compose.yml"
DEPENDABOT_YML = ROOT / ".github" / "dependabot.yml"
TRIVY_SCAN_ACTION = ROOT / ".github" / "actions" / "trivy-scan" / "action.yml"
SWA_CONFIG = WEBSITE / "staticwebapp.config.json"
API_INTERFACE_REFERENCE = ROOT / "docs" / "API_INTERFACE_REFERENCE.md"
OPENAPI_YAML = ROOT / "docs" / "openapi.yaml"
PULL_REQUEST_TEMPLATE = ROOT / ".github" / "pull_request_template.md"

HTML_PAGES = [
    WEBSITE / "index.html",
    WEBSITE / "docs" / "index.html",
    WEBSITE / "docs" / "kml-guide.html",
    WEBSITE / "privacy.html",
    WEBSITE / "terms.html",
    WEBSITE / "docs" / "eudr-methodology.html",
]


class TestEudrLaunchDocs:
    """Keep launch guidance distinct from historical plans and release proof."""

    def test_active_guidance_is_eudr_first(self) -> None:
        guidance = (ROOT / ".github/instructions/persona-product.instructions.md").read_text()
        assert "/eudr/" in guidance
        assert "reusable infrastructure" in guidance
        assert "mothballed" in guidance
        assert "5 real analyses/month" not in guidance
        assert '"Start Free" CTA → `/app/`' not in guidance

    def test_readme_describes_current_identity_accounting_and_execution(self) -> None:
        readme = README_MD.read_text()
        assert "CIAM" in readme and "bearer" in readme
        assert "organisation-owned" in readme
        assert "check_order_status" in readme and "Durable timers" in readme
        assert "Both currently register HTTP" not in readme
        assert "Diagnostics currently allow\nanonymous" not in readme
        assert "AzureStorage" in readme and "Microsoft.Web" in readme
        assert "ADR 0008" in readme

    def test_release_evidence_separates_implemented_proposed_and_manual(self) -> None:
        runbook = (ROOT / "docs/OPERATIONS_RUNBOOK.md").read_text()
        evidence = runbook.split("### Workflow Evidence", 1)[1].split("## Smoke Tests", 1)[0]
        assert "Implemented checks" in evidence
        assert "Proposed release gate" in evidence
        assert "Manual evidence" in evidence
        assert "not invoked" in evidence and "e2e_smoke_gate.py" in evidence
        assert "#1013" in evidence and "#708" in evidence
        assert "Stage completion is not production readiness" in evidence
        rollout = (ROOT / "docs/PRODUCTION_ROLLOUT_SPEC.md").read_text()
        assert "#1013" in rollout and "#708" in rollout
        assert "Stage 2E" in rollout

    def test_journeys_inventory_conversion_and_draft_dds_without_certification(self) -> None:
        journeys = (ROOT / "docs/EUDR_USER_JOURNEYS.md").read_text()
        assert "parse_csv" in journeys and "convertCSVToKml" in journeys
        assert "eudr-dds" in journeys
        assert "browser integration" in journeys
        assert "not legal certification" in journeys
        assert "not TRACES submission" in journeys
        assert "**No formal due diligence statement template.**" not in journeys
        assert "**No CSV upload in the frontend.**" not in journeys

    def test_journeys_preserve_existing_org_summary_without_claiming_completeness(self) -> None:
        journeys = (ROOT / "docs/EUDR_USER_JOURNEYS.md").read_text()
        assert "organisation-level run/parcel counts" in journeys
        assert "/api/eudr/summary-export" in journeys
        assert "bounded recent-run export" in journeys
        assert "not a complete supplier-risk portfolio" in journeys
        assert "**No supplier portfolio view.**" not in journeys

    @pytest.mark.parametrize("filename", ["PID.md", "PERSONA_DEEP_DIVE.md"])
    def test_historical_research_points_to_current_direction(self, filename: str) -> None:
        introduction = (ROOT / "docs" / filename).read_text().split("## Table of Contents", 1)[0]
        assert "ROADMAP.md" in introduction
        assert "/eudr/" in introduction
        assert "mothballed" in introduction


# ---------------------------------------------------------------------------
# 1. Container Apps scaling limits
# ---------------------------------------------------------------------------


class TestContainerAppsScaling:
    """Ensure the Function App has a maximum instance cap to prevent runaway costs."""

    @pytest.fixture()
    def main_tf(self):
        return MAIN_TF.read_text()

    @pytest.fixture()
    def variables_tf(self):
        return VARIABLES_TF.read_text()

    def test_function_app_config_has_max_instance_count(self, main_tf):
        assert "maximumInstanceCount" in main_tf, (
            "main.tf must set maximumInstanceCount in functionAppConfig to cap Container Apps scaling"
        )

    def test_max_instances_variable_exists(self, variables_tf):
        assert "function_max_instances" in variables_tf, "variables.tf must define function_max_instances variable"

    def test_max_instances_default_is_reasonable(self, variables_tf):
        match = re.search(
            r'variable\s+"function_max_instances".*?default\s*=\s*(\d+)',
            variables_tf,
            re.DOTALL,
        )
        assert match, "function_max_instances variable must have a default"
        default = int(match.group(1))
        assert 1 <= default <= 10, (
            f"function_max_instances default is {default} — should be between 1 and 10 for cost safety"
        )


# ---------------------------------------------------------------------------
# 2. App Insights browser analytics
# ---------------------------------------------------------------------------


class TestBrowserAnalytics:
    """Ensure every public HTML page loads the analytics script."""

    @pytest.mark.parametrize("page", HTML_PAGES, ids=lambda p: p.name)
    def test_analytics_script_tag_present(self, page):
        content = page.read_text()
        assert "/js/analytics.js" in content, (
            f'{page.name} must include <script src="/js/analytics.js"> for App Insights browser telemetry'
        )

    @pytest.mark.parametrize("page", HTML_PAGES, ids=lambda p: p.name)
    def test_ai_connection_string_meta_tag(self, page):
        content = page.read_text()
        assert 'name="ai-connection-string"' in content, (
            f'{page.name} must include <meta name="ai-connection-string"> for the analytics SDK to read at runtime'
        )

    def test_analytics_js_exists(self):
        js = WEBSITE / "js" / "analytics.js"
        assert js.exists(), "website/js/analytics.js must exist"
        content = js.read_text()
        assert "trackPageView" in content, "analytics.js must call trackPageView for page-level telemetry"

    def test_analytics_disables_cookies(self):
        """GDPR: analytics must not set cookies."""
        content = (WEBSITE / "js" / "analytics.js").read_text()
        assert "disableCookiesUsage" in content, "analytics.js must set disableCookiesUsage for GDPR compliance"


# ---------------------------------------------------------------------------
# 3. Submission auth enforcement
# ---------------------------------------------------------------------------


class TestSubmissionAuthRequirement:
    """Ensure pipeline execution cannot proceed anonymously."""

    def test_submission_imports_auth_check(self):
        src = (ROOT / "blueprints" / "pipeline" / "submission.py").read_text()
        assert "check_auth" in src, "submission.py must import check_auth so pipeline submission requires sign-in"

    def test_analysis_submit_routes_to_signed_in_handler(self):
        src = (ROOT / "blueprints" / "pipeline" / "submission.py").read_text()
        func_match = re.search(
            r"def analysis_submit\(.*?\n(.*?)(?=\ndef |\Z)",
            src,
            re.DOTALL,
        )
        assert func_match, "analysis_submit function not found"
        body = func_match.group(1)
        assert "_submit_analysis_request" in body, "analysis_submit must delegate to the signed-in submission handler"

    def test_no_anonymous_submit_handler_remains(self):
        src = (ROOT / "blueprints" / "pipeline" / "submission.py").read_text()
        assert "_submit_demo_request" not in src, "submission.py must not keep an anonymous pipeline submission path"


# ---------------------------------------------------------------------------
# 4. REQUIRE_AUTH in all deployed environments
# ---------------------------------------------------------------------------


class TestRequireAuth:
    """Ensure REQUIRE_AUTH is unconditionally enabled for all deployed environments."""

    def test_require_auth_in_app_settings(self):
        tf = MAIN_TF.read_text()
        assert "REQUIRE_AUTH" in tf, (
            "main.tf must include REQUIRE_AUTH in appSettings "
            "to prevent silent anonymous fallback in deployed environments"
        )

    def test_require_auth_unconditional(self):
        """REQUIRE_AUTH must be 'true' unconditionally — no per-env conditional."""
        tf = MAIN_TF.read_text()
        match = re.search(
            r"REQUIRE_AUTH\s*=\s*(.+)",
            tf,
        )
        assert match, "REQUIRE_AUTH app setting not found"
        value_expr = match.group(1).strip()
        assert value_expr == '"true"', f"REQUIRE_AUTH must be unconditionally '\"true\"', got: {value_expr}"


# ---------------------------------------------------------------------------
# 5. Log Analytics daily cap
# ---------------------------------------------------------------------------


class TestLogAnalyticsCap:
    """Ensure Log Analytics has a daily ingestion cap to prevent cost surprises."""

    def test_daily_quota_gb_in_workspace(self):
        tf = MAIN_TF.read_text()
        assert "daily_quota_gb" in tf, (
            "main.tf must set daily_quota_gb on the Log Analytics workspace to cap ingestion costs"
        )

    def test_log_daily_cap_variable_exists(self):
        tf = VARIABLES_TF.read_text()
        assert "log_daily_cap_gb" in tf, "variables.tf must define log_daily_cap_gb variable"

    def test_dev_daily_cap_is_tight(self):
        tfvars = DEV_TFVARS.read_text()
        match = re.search(r"log_daily_cap_gb\s*=\s*([0-9.]+)", tfvars)
        assert match, "dev.tfvars must set log_daily_cap_gb explicitly"
        daily_cap_gb = float(match.group(1))
        assert daily_cap_gb <= 0.1, (
            f"dev log_daily_cap_gb is {daily_cap_gb} — keep it at 0.1 GB/day or lower "
            "until Log Analytics proves its value"
        )

    @staticmethod
    def _extract_custom_domain(tfvars_path: Path) -> str:
        match = re.search(r'^custom_domain\s*=\s*"([^"]*)"', tfvars_path.read_text(), re.MULTILINE)
        assert match, f"{tfvars_path.name} must set custom_domain explicitly"
        return match.group(1).strip()

    def test_prd_custom_domain_is_set(self):
        prd_domain = self._extract_custom_domain(PRD_TFVARS)
        assert prd_domain != "", "prd.tfvars must define the production custom domain explicitly"

    def test_dev_and_prd_custom_domains_do_not_collide(self):
        dev_domain = self._extract_custom_domain(DEV_TFVARS)
        prd_domain = self._extract_custom_domain(PRD_TFVARS)
        assert dev_domain != prd_domain, (
            "dev.tfvars and prd.tfvars must not claim the same custom_domain; use separate hostnames or a"
            " workflow-gated transfer operation"
        )


# ---------------------------------------------------------------------------
# 5a. Static Web App cost controls
# ---------------------------------------------------------------------------


class TestStaticWebAppCostControls:
    """Ensure the Static Web App SKU stays on Free tier."""

    @staticmethod
    def _static_web_app_main_body(tf: str) -> str:
        match = re.search(
            r'resource\s+"azurerm_static_web_app"\s+"main"\s*\{(?P<body>.*?)\n\}',
            tf,
            re.DOTALL,
        )
        assert match, "main.tf must define azurerm_static_web_app.main"
        return match.group("body")

    def test_static_web_app_sku_tier_is_free(self):
        body = self._static_web_app_main_body(MAIN_TF.read_text())
        assert 'sku_tier = "Free"' in body, (
            'azurerm_static_web_app.main must keep sku_tier="Free" to preserve the agreed SWA cost reduction'
        )

    def test_static_web_app_sku_size_is_free(self):
        body = self._static_web_app_main_body(MAIN_TF.read_text())
        assert 'sku_size = "Free"' in body, (
            'azurerm_static_web_app.main must keep sku_size="Free" to preserve the agreed SWA cost reduction'
        )


# ---------------------------------------------------------------------------
# 5a-2. Preview-site workflow graceful degradation
# ---------------------------------------------------------------------------


class TestPreviewSiteGracefulDegradation:
    """Ensure Deploy Preview cannot block merges when the SWA token is missing/invalid.

    The deploy step must be guarded by a token-presence check so that an absent
    or expired SWA_DEPLOYMENT_TOKEN causes a warning rather than a job failure.
    """

    @pytest.fixture()
    def deploy_steps(self) -> list[dict]:
        """Return the steps list from the deploy-preview job."""
        workflow = yaml.safe_load(PREVIEW_SITE_YML.read_text())
        return workflow["jobs"]["deploy-preview"]["steps"]

    def _find_step(
        self, steps: list[dict], step_id: str | None = None, name_fragment: str | None = None
    ) -> dict | None:
        for step in steps:
            if step_id and step.get("id") == step_id:
                return step
            if name_fragment and name_fragment.lower() in (step.get("name") or "").lower():
                return step
        return None

    def test_token_check_step_exists_and_sets_output(self, deploy_steps):
        step = self._find_step(deploy_steps, step_id="check-token")
        assert step is not None, (
            "preview-site.yml deploy-preview job must contain a step with "
            "id: check-token that probes SWA_DEPLOYMENT_TOKEN availability"
        )
        run_script = step.get("run", "")
        assert "GITHUB_OUTPUT" in run_script, "check-token step must write 'available' to GITHUB_OUTPUT"
        assert "available=false" in run_script or "available=true" in run_script, (
            "check-token step must emit an 'available' output so downstream steps can conditionally skip the deploy"
        )

    def test_deploy_step_gated_on_token_check(self, deploy_steps):
        step = self._find_step(deploy_steps, name_fragment="Deploy to SWA")
        assert step is not None, "preview-site.yml must contain a 'Deploy to SWA staging environment' step"
        condition = step.get("if", "")
        assert "steps.check-token.outputs.available" in condition, (
            "The 'Deploy to SWA staging environment' step must be gated on "
            "steps.check-token.outputs.available so it skips when the token is absent"
        )

    def test_deploy_step_has_continue_on_error(self, deploy_steps):
        step = self._find_step(deploy_steps, name_fragment="Deploy to SWA")
        assert step is not None, "preview-site.yml must contain a 'Deploy to SWA staging environment' step"
        assert step.get("continue-on-error") is True, (
            "The 'Deploy to SWA staging environment' step must set "
            "continue-on-error: true so an invalid/expired token does not fail the "
            "job and block the PR"
        )


class TestPreviewSiteTTLSweep:
    """Ensure stale website previews auto-expire independent of PR close (#1011).

    preview-site.yml's close-preview job only fires on PR close; a preview
    left open with no activity would otherwise linger indefinitely with no
    TTL. This is the scheduled, self-contained sweep half of that gap for
    the website-only preview tier (full-stack ephemeral envs remain
    tracked separately in #1011 and blocked on #846).
    """

    @pytest.fixture()
    def workflow(self) -> dict:
        return yaml.safe_load(PREVIEW_SITE_TTL_SWEEP_YML.read_text())

    def test_runs_on_a_schedule(self, workflow):
        assert "schedule" in workflow[True], (
            "preview-site-ttl-sweep.yml must run on a schedule, not only on demand, "
            "so TTL expiry doesn't depend on someone remembering to trigger it"
        )

    def test_default_ttl_is_within_one_to_three_days(self, workflow):
        ttl_input = workflow[True]["workflow_dispatch"]["inputs"]["ttl_days"]
        assert 1 <= int(ttl_input["default"]) <= 3, "default TTL must be within the 1-3 day range #1011 specifies"

    def test_teardown_reuses_the_same_swa_close_action(self, workflow):
        steps = workflow["jobs"]["teardown-stale"]["steps"]
        close_step = next(
            (s for s in steps if s.get("uses", "").startswith("Azure/static-web-apps-deploy")),
            None,
        )
        assert close_step is not None, (
            "teardown-stale job must reuse the Azure/static-web-apps-deploy action "
            "(same teardown path as preview-site.yml's close-preview job)"
        )
        assert close_step["with"]["action"] == "close"
        assert close_step.get("continue-on-error") is True, (
            "closing an already-gone preview must not fail the sweep job"
        )

    def test_teardown_only_runs_when_stale_prs_found(self, workflow):
        job = workflow["jobs"]["teardown-stale"]
        assert job["if"] == "needs.find-stale.outputs.stale_prs != '[]'", (
            "teardown-stale must be gated on a non-empty stale-PR list, not run unconditionally every schedule tick"
        )

    def test_out_of_scope_for_full_stack_envs(self, workflow):
        content = PREVIEW_SITE_TTL_SWEEP_YML.read_text()
        assert "#846" in content, (
            "the sweeper must document its dependency on #846 (hosting right-size) "
            "so it isn't silently extended to full-stack teardown before that lands"
        )


class TestClosePreviewGracefulDegradation:
    """Ensure Close Preview cannot register as a failing check when there was
    never a preview environment to tear down (#1265).

    deploy-preview skips (or best-effort-fails) when the token is absent or
    the deploy itself errors — either way, close-preview then tries to
    delete an environment that was never created, and the SWA API
    correctly rejects that with "No matching static site found". That's an
    expected no-op, not a real failure, and shouldn't paint the PR red.
    """

    @pytest.fixture()
    def close_steps(self) -> list[dict]:
        """Return the steps list from the close-preview job."""
        workflow = yaml.safe_load(PREVIEW_SITE_YML.read_text())
        return workflow["jobs"]["close-preview"]["steps"]

    def test_close_step_has_continue_on_error(self, close_steps):
        step = next((s for s in close_steps if "Tear down" in (s.get("name") or "")), None)
        assert step is not None, "preview-site.yml must contain a 'Tear down staging environment' step"
        assert step.get("continue-on-error") is True, (
            "The 'Tear down staging environment' step must set continue-on-error: "
            "true so tearing down a preview that was never deployed doesn't fail "
            "the job"
        )


# ---------------------------------------------------------------------------
# 5b. Host logging cost controls
# ---------------------------------------------------------------------------


class TestHostLoggingCostControls:
    """Ensure low-value host/runtime telemetry is aggressively reduced."""

    @pytest.fixture()
    def host_config(self):
        return json.loads(HOST_JSON.read_text())

    def test_default_log_level_is_warning(self, host_config):
        levels = host_config["logging"]["logLevel"]
        assert levels["default"] == "Warning", (
            "host.json should default runtime logging to Warning to reduce console log ingest"
        )

    def test_durable_task_logs_are_information(self, host_config):
        levels = host_config["logging"]["logLevel"]
        assert levels["Host.Triggers.DurableTask"] == "Information", (
            "DurableTask must be at Information level so activity scheduling "
            "events appear in Log Analytics for pipeline debugging"
        )

    def test_sampling_keeps_exceptions_unsampled(self, host_config):
        sampling = host_config["logging"]["applicationInsights"]["samplingSettings"]
        assert sampling["isEnabled"] is True
        assert sampling["excludedTypes"] == "Exception", (
            "App Insights sampling should preserve exceptions, not every request"
        )


# ---------------------------------------------------------------------------
# 6. detect-secrets in CI
# ---------------------------------------------------------------------------


class TestDetectSecretsCi:
    """Ensure detect-secrets runs in CI, not just as a pre-commit hook."""

    def test_security_workflow_has_detect_secrets(self):
        yml = SECURITY_YML.read_text()
        assert "detect-secrets" in yml, (
            "security.yml must include a detect-secrets job — pre-commit hooks can be bypassed with --no-verify"
        )

    def test_detect_secrets_is_a_job(self):
        yml = SECURITY_YML.read_text()
        assert re.search(r"^\s+detect-secrets:", yml, re.MULTILINE), (
            "detect-secrets must be a named job in security.yml"
        )

    def test_detect_secrets_uses_committed_baseline(self):
        yml = SECURITY_YML.read_text()
        assert "--baseline" in yml, (
            "detect-secrets CI must use a committed .secrets.baseline "
            "so new secrets are caught (not a fresh baseline each run)"
        )

    def test_secrets_baseline_file_exists(self):
        baseline = ROOT / ".secrets.baseline"
        assert baseline.exists(), ".secrets.baseline must be committed for the detect-secrets CI job"


# ---------------------------------------------------------------------------
# 7. App Insights availability test
# ---------------------------------------------------------------------------


class TestAvailabilityTest:
    """Ensure an availability/ping test monitors site uptime."""

    def test_web_test_resource_exists(self):
        tf = MAIN_TF.read_text()
        assert "application_insights_standard_web_test" in tf, (
            "main.tf must include an Application Insights web test for uptime monitoring"
        )

    def test_web_test_has_geo_locations(self):
        tf = MAIN_TF.read_text()
        assert "geo_locations" in tf, "The web test must specify at least one geographic location"


# ---------------------------------------------------------------------------
# 8. CSP allows App Insights SDK
# ---------------------------------------------------------------------------


class TestCspAppInsights:
    """Ensure CSP permits the App Insights JavaScript SDK and telemetry endpoint."""

    @pytest.fixture()
    def csp(self):
        config = json.loads(SWA_CONFIG.read_text())
        return config["globalHeaders"]["Content-Security-Policy"]

    def test_script_src_allows_monitor_cdn(self, csp):
        script_match = re.search(r"script-src\s+([^;]+)", csp)
        assert script_match, "CSP missing script-src"
        sources = script_match.group(1).split()
        assert any(_csp_token_matches_host(src, "js.monitor.azure.com") for src in sources), (
            "CSP script-src must allow js.monitor.azure.com for the App Insights SDK"
        )

    def test_connect_src_allows_telemetry_endpoint(self, csp):
        connect_match = re.search(r"connect-src\s+([^;]+)", csp)
        assert connect_match, "CSP missing connect-src"
        sources = connect_match.group(1).split()
        assert any(
            _csp_token_matches_host(src, "applicationinsights.azure.com")
            or _csp_token_matches_host(src, "visualstudio.com")
            for src in sources
        ), "CSP connect-src must allow App Insights telemetry ingestion endpoint"

    def test_connect_src_allows_monitor_config(self, csp):
        """Azure Monitor SDK fetches config from js.monitor.azure.com at runtime."""
        connect_match = re.search(r"connect-src\s+([^;]+)", csp)
        assert connect_match, "CSP missing connect-src"
        sources = connect_match.group(1).split()
        assert any(_csp_token_matches_host(src, "js.monitor.azure.com") for src in sources), (
            "CSP connect-src must allow js.monitor.azure.com for App Insights config fetch"
        )

    def test_no_inline_event_handlers_in_app_html(self):
        """CSP without unsafe-inline in script-src blocks onclick= handlers."""
        html = (ROOT / "website" / "app" / "index.html").read_text()
        inline_pattern = re.compile(r'\bon\w+\s*=\s*["\']', re.IGNORECASE)
        matches = inline_pattern.findall(html)
        assert not matches, f"Found inline event handler(s) in app/index.html that CSP will block: {matches}"

    def test_no_inline_executable_scripts_in_eudr_html(self):
        """CSP without unsafe-inline in script-src blocks inline executable scripts."""
        html = (ROOT / "website" / "eudr" / "index.html").read_text()

        class _InlineScriptParser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.disallowed_inline = []
                self._disallowed_candidate = False
                self._candidate_has_code = False
                self._candidate_attrs = "<script>"

            def handle_starttag(self, tag, attrs):
                if tag.lower() != "script":
                    return
                attr_map = {(name or "").lower(): (value or "").strip().lower() for name, value in attrs}
                has_src = bool(attr_map.get("src"))
                is_json_data_tag = attr_map.get("type") == "application/json"
                self._disallowed_candidate = not has_src and not is_json_data_tag
                self._candidate_has_code = False
                attrs_text = " ".join(
                    f'{name}="{value}"' if value is not None else str(name) for name, value in attrs
                ).strip()
                self._candidate_attrs = f"<script {attrs_text}>".strip() if attrs_text else "<script>"

            def handle_data(self, data):
                if self._disallowed_candidate and data.strip():
                    self._candidate_has_code = True

            def handle_endtag(self, tag):
                if tag.lower() != "script":
                    return
                if self._disallowed_candidate and self._candidate_has_code:
                    self.disallowed_inline.append(self._candidate_attrs)
                self._disallowed_candidate = False
                self._candidate_has_code = False

        parser = _InlineScriptParser()
        parser.feed(html)

        assert not parser.disallowed_inline, (
            "Found inline executable <script> blocks in eudr/index.html that CSP will block: "
            f"{parser.disallowed_inline}"
        )

    def test_connect_src_covers_cdn_domains_for_source_maps(self, csp):
        """CDN domains in script-src/style-src must also appear in connect-src.

        Browsers fetch source maps (e.g. leaflet.js.map) via connect-src.
        If a CDN is trusted for scripts but missing from connect-src, the
        source-map fetch is blocked — polluting DevTools with CSP errors.
        """
        skip = {"'self'", "'unsafe-inline'", "'none'"}
        connect_match = re.search(r"connect-src\s+([^;]+)", csp)
        assert connect_match, "CSP missing connect-src"
        connect_sources = connect_match.group(1).split()

        for directive in ("script-src", "style-src"):
            dir_match = re.search(rf"{directive}\s+([^;]+)", csp)
            if not dir_match:
                continue
            for src in dir_match.group(1).split():
                if src in skip or not src.startswith("https://"):
                    continue
                host = src.split("//", 1)[1].rstrip("/")
                assert any(_csp_token_matches_host(cs, host) for cs in connect_sources), (
                    f"CSP {directive} allows {src} but connect-src does not — source-map fetches will be blocked"
                )


# ---------------------------------------------------------------------------
# 9. Deploy workflow applies CLI-managed settings
# ---------------------------------------------------------------------------


class TestDeployWorkflowSettings:
    """Ensure the deploy workflow applies settings that bypass tofu ignore_changes."""

    @pytest.fixture()
    def deploy_yml(self):
        return DEPLOY_YML.read_text()

    def test_deploy_captures_tofu_outputs_once(self, deploy_yml):
        assert deploy_yml.count("TOFU_OUTPUTS=$(tofu output -json)") == 1, (
            "deploy.yml must capture all tofu outputs once via a single json read"
        )
        assert "Capture Tofu outputs" in deploy_yml, (
            "deploy.yml must include a dedicated step that captures tofu outputs into env vars"
        )
        assert "id: tofu-outputs" in deploy_yml, (
            "deploy.yml must expose deploy-infra outputs from the single tofu outputs capture step"
        )
        assert "=$(tofu output -raw " not in deploy_yml, (
            "deploy.yml should not repeatedly call tofu output -raw in deploy steps"
        )

    def test_deploy_sets_app_settings_via_cli(self, deploy_yml):
        assert "az webapp config appsettings set" in deploy_yml, (
            "deploy.yml must still apply Function App settings via az CLI while body is ignore_changes in tofu"
        )
        assert "Settings unchanged — skipping update" in deploy_yml, (
            "deploy.yml should skip app settings writes when current settings already match"
        )

    def test_deploy_skips_function_app_patch_when_cors_and_scaling_match(self, deploy_yml):
        assert "CORS/scaling unchanged — skipping PATCH" in deploy_yml, (
            "deploy.yml should skip Function App PATCH when CORS/scaling already match desired values"
        )
        assert "Orchestrator CORS/scaling unchanged — skipping PATCH" in deploy_yml, (
            "deploy.yml should also skip Orchestrator Function App PATCH when values are unchanged"
        )

    def test_deploy_sets_max_instances_via_cli(self, deploy_yml):
        assert "maximumInstanceCount" in deploy_yml, (
            "deploy.yml must apply maximumInstanceCount via az CLI because body is ignore_changes in tofu"
        )

    def test_deploy_updates_container_app_scale_rules_via_patch(self, deploy_yml):
        patch_call = 'az rest --method PATCH \\\n              --url "${CONTAINER_APP_ID}?api-version=2024-03-01"'
        assert patch_call in deploy_yml, (
            "deploy.yml must use PATCH (not PUT) when wiring KEDA scale rules on the backing Container App"
        )
        assert "az rest --method PUT" not in deploy_yml, (
            "deploy.yml must not replace the entire Container App resource when updating scale rules"
        )

    def test_deploy_sources_cli_managed_function_settings_from_tofu_outputs(self, deploy_yml):
        assert "TOFU_FUNCTION_APP_CLI_APP_SETTINGS_JSON" in deploy_yml, (
            "deploy.yml must source CLI-managed Function App app settings from tofu outputs "
            "to avoid drifting away from Terraform"
        )
        assert "TOFU_FUNCTION_APP_CLI_MAXIMUM_INSTANCE_COUNT" in deploy_yml, (
            "deploy.yml must source the CLI-managed scale cap from tofu outputs to avoid reparsing tfvars"
        )
        assert "grep 'ciam_tenant_name' environments/dev.tfvars" not in deploy_yml, (
            "deploy.yml should not reference CIAM settings (removed in #495)"
        )

    def test_deploy_injects_analytics_connection_string(self, deploy_yml):
        assert "ai-connection-string" in deploy_yml, (
            "deploy.yml must inject the App Insights connection string into HTML meta tags before SWA upload"
        )

    def test_swa_app_settings_not_managed_by_cli(self, deploy_yml):
        assert "az staticwebapp appsettings set" not in deploy_yml, (
            "deploy.yml must NOT configure SWA app settings via CLI"
        )

    def test_deploy_smoke_checks_container_apps_fa(self, deploy_yml):
        """Deploy must smoke-check the Container Apps FA health endpoint."""
        assert "Smoke-check Container Apps Function App" in deploy_yml, (
            "deploy.yml must have a named smoke check step targeting Container Apps FA"
        )
        assert "function_app_orch_hostname" in deploy_yml, (
            "deploy.yml smoke check must use explicit orchestrator hostname output"
        )
        assert '"apiBase": "https://${{ needs.deploy-infra.outputs.function_app_orch_hostname }}"' in deploy_yml, (
            "deploy.yml api-config injection must source orchestrator hostname output"
        )
        assert 'FA_HOSTNAME="${{ needs.deploy-infra.outputs.function_app_orch_hostname }}"' in deploy_yml, (
            "deploy.yml smoke-check step must target orchestrator hostname output"
        )
        assert "/api/health" in deploy_yml, "deploy.yml smoke check must test /api/health on the Container Apps FA"
        assert "curl" in deploy_yml, "deploy.yml smoke check must curl the FA health endpoint"

    def test_verify_runtime_readiness_checks_both_function_apps(self, deploy_yml):
        assert 'COMPUTE_HOSTNAME="${TOFU_FUNCTION_APP_DEFAULT_HOSTNAME}"' in deploy_yml, (
            "deploy.yml readiness verification must check compute app hostname"
        )
        assert 'ORCH_HOSTNAME="${TOFU_FUNCTION_APP_ORCH_DEFAULT_HOSTNAME}"' in deploy_yml, (
            "deploy.yml readiness verification must check orchestrator app hostname"
        )
        assert 'verify_host_readiness "compute" "$COMPUTE_HOSTNAME"' in deploy_yml, (
            "deploy.yml readiness verification must probe compute app health/readiness"
        )
        assert 'verify_host_readiness "orchestrator" "$ORCH_HOSTNAME"' in deploy_yml, (
            "deploy.yml readiness verification must probe orchestrator app health/readiness"
        )

    def test_rollback_restores_both_function_apps(self, deploy_yml):
        assert "steps.configure-orch-app.outcome == 'success'" in deploy_yml, (
            "rollback guard must consider orchestrator configure step outcome"
        )
        assert "Capture current orchestrator container image" not in deploy_yml, (
            "deploy.yml should capture previous images once in the canonical rollback capture step"
        )
        assert "Rollback orchestrator to previous image" not in deploy_yml, (
            "deploy.yml should keep a single canonical rollback step instead of a duplicate orchestrator-only rollback"
        )
        assert "steps.current-image.outputs.image_compute" in deploy_yml, (
            "rollback guard must use captured compute image output"
        )
        assert "steps.current-image.outputs.image_orch" in deploy_yml, (
            "rollback guard must use captured orchestrator image output"
        )
        assert 'ORCH_NAME="${{ steps.current-image.outputs.orch_name }}"' in deploy_yml, (
            "rollback step must restore orchestrator app image"
        )
        assert 'COMPUTE_HOSTNAME="${TOFU_FUNCTION_APP_DEFAULT_HOSTNAME}"' in deploy_yml, (
            "rollback step must validate compute app health using the captured tofu compute hostname"
        )

    def test_workflow_dispatch_supports_manual_teardown_rebuild(self, deploy_yml):
        assert "rebuild_after_manual_teardown" in deploy_yml, (
            "deploy.yml manual dispatch must allow rebuilding dev after a manual teardown"
        )

    def test_workflow_dispatch_supports_async_smoke_tuning(self, deploy_yml):
        assert "smoke_poll_interval_seconds" in deploy_yml, (
            "deploy.yml workflow_dispatch must expose smoke poll interval control"
        )
        assert "smoke_max_attempts" in deploy_yml, "deploy.yml workflow_dispatch must expose smoke max-attempts control"

    def test_workflow_dispatch_supports_domain_transfer_gate(self, deploy_yml):
        assert "allow_domain_transfer" in deploy_yml, (
            "deploy.yml workflow_dispatch must require an explicit allow_domain_transfer toggle "
            "for controlled custom-domain ownership transfer"
        )

    def test_deploy_preflight_validates_domain_ownership(self, deploy_yml):
        assert "Validate custom-domain ownership" in deploy_yml, (
            "deploy.yml preflight must validate dev/prd custom-domain ownership before deploy"
        )
        assert "scripts/validate_domain_ownership.py" in deploy_yml, (
            "deploy.yml preflight must call scripts/validate_domain_ownership.py"
        )

    def test_deploy_preflight_checks_out_repo_before_domain_validation(self, deploy_yml):
        checkout_index = deploy_yml.find("Checkout repository for preflight checks")
        validate_index = deploy_yml.find("Validate custom-domain ownership")
        assert checkout_index >= 0, (
            "deploy.yml preflight must checkout the repository before running file-backed validation scripts"
        )
        assert validate_index >= 0, "deploy.yml preflight must include the custom-domain validation step"
        assert checkout_index < validate_index, "deploy.yml preflight must run checkout before custom-domain validation"

    def test_deploy_does_not_run_reset_helper(self, deploy_yml):
        assert "reset_dev_resource_group.py" not in deploy_yml, (
            "deploy.yml should no longer call the clean-reset helper once manual teardown owns resource deletion"
        )

    def test_deploy_manual_teardown_path_only_prunes_state(self, deploy_yml):
        assert "rebuild_after_manual_teardown" in deploy_yml, (
            "deploy.yml must gate stale-state pruning behind the manual teardown input"
        )
        assert '"Microsoft.KeyVault/vaults"' not in deploy_yml, (
            "deploy.yml should not embed bootstrap preservation rules once teardown is manual"
        )

    def test_deploy_drops_stale_azapi_state_after_manual_teardown(self, deploy_yml):
        assert "Drop stale azapi state after manual teardown" in deploy_yml, (
            "deploy.yml must clear stale azapi state after manual teardown so tofu plan can recreate deleted resources"
        )
        assert "tofu state rm" in deploy_yml, (
            "deploy.yml manual teardown path must prune stale azapi resources from state before tofu plan"
        )

    def test_deploy_reconciles_event_grid_subscription(self, deploy_yml):
        assert "reconcile_eventgrid_subscription.py" in deploy_yml, (
            "deploy.yml must reconcile the Event Grid webhook after readiness so ingestion wiring is restored"
        )

    def test_deploy_sets_keda_queue_trigger_for_activities_app(self, deploy_yml):
        assert "azure-queue" in deploy_yml, (
            "deploy.yml must configure an azure-queue KEDA trigger on the backing "
            "Microsoft.App/containerApps resource so the activities app wakes from "
            "zero replicas when Durable Task work items arrive. "
            "functionAppConfig.scaleAndConcurrency.triggers is Flex-Consumption-only "
            "and silently ignored for azurecontainerapps kind."
        )

    def test_deploy_keda_uses_container_apps_api(self, deploy_yml):
        assert "Microsoft.App/containerApps" in deploy_yml, (
            "KEDA scale rules must be set via the Microsoft.App/containerApps API — "
            "functionAppConfig triggers are Flex-Consumption-only and silently "
            "ignored for azurecontainerapps kind"
        )

    def test_deploy_keda_trigger_uses_keyless_connection(self, deploy_yml):
        assert "accountName" in deploy_yml, (
            "KEDA azure-queue trigger must use accountName metadata (managed-identity / "
            "keyless auth, identity=system) — do not use a storage connection string"
        )

    def test_deploy_keda_queue_name_derived_from_host_json(self, deploy_yml):
        assert "host.json" in deploy_yml, (
            "deploy.yml must derive the Durable Task work-items queue name from "
            "host.json so the KEDA trigger stays in sync when the hub name changes"
        )

    def test_deploy_surfaces_stuck_arm_operation_diagnostics(self, deploy_yml):
        assert "another operation is in progress" in deploy_yml, (
            "deploy.yml must detect stuck ARM write locks so retries do not hide the blocking operation"
        )
        assert 'az monitor activity-log list --resource-id "$FUNC_ID"' in deploy_yml, (
            "deploy.yml must emit recent write activity for compute app lock diagnosis"
        )
        assert 'az monitor activity-log list --resource-id "$ORCH_ID"' in deploy_yml, (
            "deploy.yml must emit recent write activity for orchestrator lock diagnosis"
        )

    def test_deploy_stuck_arm_lock_detection_fails_fast(self, deploy_yml):
        lock_blocks = re.findall(
            (
                r'if echo "\$PATCH_ERROR" \| grep -qi "another operation is in progress"; '
                r"then(.*?)fi"
            ),
            deploy_yml,
            re.DOTALL,
        )
        assert len(lock_blocks) >= 2, (
            "deploy.yml must have stuck ARM lock detection blocks for both compute and orchestrator Function Apps"
        )
        for block in lock_blocks:
            assert "exit 1" in block, (
                "deploy.yml stuck ARM lock handling must fail fast so deploy "
                "does not continue with a blocked write path"
            )

    def test_event_grid_reconcile_step_uses_orchestrator_outputs(self, deploy_yml):
        match = re.search(
            r"- name: Reconcile Event Grid subscription(?P<body>.*?)(?:\n\s*- name:|\Z)",
            deploy_yml,
            re.DOTALL,
        )
        assert match, "deploy.yml must include the Event Grid reconcile step"
        body = match.group("body")
        assert 'FUNC_NAME="${TOFU_FUNCTION_APP_ORCH_NAME}"' in body, (
            "Event Grid reconcile step must read the orchestrator function app name"
        )
        assert 'HOSTNAME="${TOFU_FUNCTION_APP_ORCH_DEFAULT_HOSTNAME}"' in body, (
            "Event Grid reconcile step must read the orchestrator hostname"
        )
        assert "tofu output" not in body, (
            "Event Grid reconcile step must use captured tofu env vars instead of extra tofu output calls"
        )

    def test_deploy_validates_infra_gate(self, deploy_yml):
        assert "validate_dev_infra_gate.py" in deploy_yml, (
            "deploy.yml must validate the infra gate after reconciliation so clean-slate redeploy failures stop the job"
        )

    def test_deploy_runs_async_functional_smoke_gate(self, deploy_yml):
        assert "Run async functional smoke gate" in deploy_yml, (
            "deploy.yml must run an async functional smoke gate after readiness checks"
        )
        assert "/api/internal-smoke" in deploy_yml, (
            "deploy.yml async smoke gate must target the internal deploy smoke endpoint"
        )
        expected_curl_probe = 'curl -sS --connect-timeout 5 --max-time 15 -o /tmp/internal-smoke.json -w "%{http_code}"'
        assert expected_curl_probe in deploy_yml, (
            "deploy.yml async smoke gate must probe the internal smoke endpoint via curl"
        )
        assert '|| echo "000"' in deploy_yml, (
            "deploy.yml async smoke gate must tolerate transient curl failures and continue bounded retries"
        )

    def test_async_smoke_gate_is_bounded(self, deploy_yml):
        assert "SMOKE_POLL_INTERVAL" in deploy_yml, "deploy.yml async smoke gate must define bounded poll interval"
        assert "SMOKE_MAX_ATTEMPTS" in deploy_yml, "deploy.yml async smoke gate must define bounded max attempts"
        assert 'for attempt in $(seq 1 "$SMOKE_MAX_ATTEMPTS")' in deploy_yml, (
            "deploy.yml async smoke gate must use bounded retry attempts"
        )
        assert 'sleep "$SMOKE_POLL_INTERVAL"' in deploy_yml, (
            "deploy.yml async smoke gate must wait using bounded poll interval"
        )

    def test_infra_gate_step_uses_orchestrator_outputs(self, deploy_yml):
        match = re.search(
            r"- name: Validate infra gate(?P<body>.*?)(?:\n\s*- name:|\Z)",
            deploy_yml,
            re.DOTALL,
        )
        assert match, "deploy.yml must include the infra gate validation step"
        body = match.group("body")
        assert 'FUNC_NAME="${TOFU_FUNCTION_APP_ORCH_NAME}"' in body, (
            "infra gate validation step must read the orchestrator function app name"
        )
        assert 'HOSTNAME="${TOFU_FUNCTION_APP_ORCH_DEFAULT_HOSTNAME}"' in body, (
            "infra gate validation step must read the orchestrator hostname"
        )
        assert "tofu output" not in body, (
            "infra gate validation step must use captured tofu env vars instead of extra tofu output calls"
        )

    def test_deploy_runs_pipeline_smoke_test(self, deploy_yml):
        assert "Run pipeline smoke test" in deploy_yml, (
            "deploy.yml must run a pipeline smoke test after the liveness gate "
            "to verify parse → acquire → fulfil without going through the auth gate"
        )
        assert "pipeline_smoke.py" in deploy_yml, "deploy.yml pipeline smoke step must invoke scripts/pipeline_smoke.py"
        assert "DEPLOY_ENV != 'prd'" in deploy_yml, (
            "deploy.yml pipeline smoke test must be skipped in production to avoid triggering live imagery acquisition"
        )

    def test_deploy_emits_success_marker(self, deploy_yml):
        assert "Emit deploy-success marker" in deploy_yml, (
            "deploy.yml must emit a deploy-success/failure marker so "
            "time-since-last-successful-deploy is queryable (#1012)"
        )
        assert "./.github/actions/emit-deploy-marker" in deploy_yml, (
            "deploy.yml must use the shared emit-deploy-marker composite action"
        )
        assert "needs.deploy-infra.outputs.appinsights_connection_string" in deploy_yml, (
            "deploy-success marker must source the App Insights connection string from deploy-infra's job output"
        )

    def test_deploy_emits_infra_failure_marker(self, deploy_yml):
        match = re.search(r"deploy-marker-infra-failure:(?P<body>.*)", deploy_yml, re.DOTALL)
        assert match, "deploy.yml must define a deploy-marker-infra-failure job"
        body = match.group("body")
        assert "if: failure() && needs.deploy-infra.result == 'failure'" in body, (
            "deploy-marker-infra-failure job must only run when deploy-infra itself failed"
        )
        assert "outcome: failure" in body, "deploy-marker-infra-failure job must record outcome: failure"


def test_ci_runs_javascript_tests() -> None:
    workflow = yaml.safe_load(CI_YML.read_text())
    steps = workflow["jobs"]["test"]["steps"]
    python_tests = next(index for index, step in enumerate(steps) if step.get("run") == "make test")
    javascript_tests = next(index for index, step in enumerate(steps) if step.get("run") == "make test-js")

    assert python_tests < javascript_tests


@pytest.mark.parametrize(
    ("available", "failure"),
    [(True, ""), (False, ""), (False, "update"), (False, "install")],
)
def test_ci_provisions_jq_before_workflow_tests(tmp_path: Path, available: bool, failure: str) -> None:
    workflow = yaml.safe_load(CI_YML.read_text())
    steps = workflow["jobs"]["test"]["steps"]
    prerequisite_index = next(
        index for index, step in enumerate(steps) if step.get("name") == "Ensure workflow test prerequisites"
    )
    test_index = next(index for index, step in enumerate(steps) if step.get("run") == "make test")
    assert prerequisite_index < test_index
    assert "if" not in steps[prerequisite_index]
    bash = shutil.which("bash")
    assert bash is not None
    calls = tmp_path / "apt-calls"
    versions = tmp_path / "jq-calls"
    mock = r"""
provide_jq() {
  jq() { printf '%s\n' "$*" >> "$MOCK_JQ_LOG"; }
}
apt-get() {
  printf '%s\n' "$*" >> "$MOCK_APT_LOG"
  if [[ "$1" == "$MOCK_FAILURE" ]]; then return 7; fi
  if [[ "$1" == install ]]; then provide_jq; fi
}
if [[ "$MOCK_AVAILABLE" == 1 ]]; then provide_jq; fi
"""
    result = subprocess.run(
        [bash, "--noprofile", "--norc", "-euo", "pipefail", "-c", mock + steps[prerequisite_index]["run"]],
        env={
            "PATH": str(tmp_path),
            "MOCK_AVAILABLE": str(int(available)),
            "MOCK_FAILURE": failure,
            "MOCK_APT_LOG": str(calls),
            "MOCK_JQ_LOG": str(versions),
        },
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == (7 if failure else 0), result.stdout + result.stderr
    if available:
        assert not calls.exists()
    else:
        expected = ["update"]
        if failure != "update":
            expected.append("install -y --no-install-recommends jq")
        assert calls.read_text().splitlines() == expected
    if failure:
        assert not versions.exists()
    else:
        assert versions.read_text().splitlines() == ["--version"]


def test_compute_missing_jq_cannot_pass_gate(tmp_path: Path) -> None:
    binary_dir = tmp_path / "bin"
    binary_dir.mkdir()
    bash = shutil.which("bash")
    assert bash is not None, "bash is required to exercise the compute resolver tests"
    (binary_dir / "bash").symlink_to(bash)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            f"{__file__}::TestComputeResourceResolution::test_compute_resolves_subscription_without_arm_environment",
            "-o",
            "addopts=",
            "-q",
            "--tb=short",
        ],
        cwd=ROOT,
        env={**os.environ, "PATH": str(binary_dir)},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 1, output
    assert "jq is required" in output, output
    assert "Dockerfile.dev" in output, output
    assert "1 failed" in output, output
    assert "skipped" not in output, output


class TestComputeResourceResolution:
    """Execute the compute configure step without Azure access or inherited subscription state."""

    subscription = "11111111-2222-3333-4444-555555555555"
    resource_group_id = f"/subscriptions/{subscription}/resourceGroups/rg-compute"
    site_id = f"{resource_group_id}/providers/Microsoft.Web/sites/compute"
    container_id = f"{resource_group_id}/providers/Microsoft.App/containerApps/compute"
    environment_id = f"{resource_group_id}/providers/Microsoft.App/managedEnvironments/compute-env"

    def _run_configure(
        self,
        tmp_path: Path,
        *,
        missing: bool = False,
        wrong_environment: bool = False,
        site_overrides: dict[str, object] | None = None,
        container_overrides: dict[str, object] | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
        if shutil.which("jq") is None:
            pytest.fail(
                "jq is required for compute resource resolution tests; "
                "rebuild/publish the Dockerfile.dev dev image and rerun the gate "
                "(outside the image, install jq with apt-get install jq)."
            )
        workflow = yaml.safe_load(DEPLOY_YML.read_text())
        step = next(step for step in workflow["jobs"]["deploy-infra"]["steps"] if step.get("id") == "configure-app")
        script = step["run"].replace("${{ needs.build-image.outputs.image_uri }}", "example.invalid/compute:test")
        site = {
            "id": self.site_id,
            "kind": "functionapp,linux,container,azurecontainerapps",
            "properties": {
                "managedEnvironmentId": self.environment_id,
                "siteConfig": {"cors": {"allowedOrigins": ["https://example.invalid"], "supportCredentials": False}},
                "functionAppConfig": {"scaleAndConcurrency": {"maximumInstanceCount": 3, "alwaysReady": []}},
            },
        }
        container = {
            "id": self.container_id,
            "type": "Microsoft.App/containerApps",
            "location": "uksouth",
            "identity": {"type": "SystemAssigned"},
            "properties": {
                "managedEnvironmentId": self.environment_id + ("-other" if wrong_environment else ""),
                "configuration": {"activeRevisionsMode": "Single"},
                "template": {"containers": [{"name": "compute", "image": "example.invalid/compute:test"}]},
            },
        }
        site.update(site_overrides or {})
        container.update(container_overrides or {})
        log = tmp_path / "az-calls"
        environment = {
            "PATH": os.environ["PATH"],
            "GITHUB_WORKSPACE": str(ROOT),
            "TOFU_RESOURCE_GROUP_NAME": "rg-compute",
            "TOFU_FUNCTION_APP_NAME": "compute",
            "TOFU_FUNCTION_APP_CLI_APP_SETTINGS_JSON": "{}",
            "TOFU_BROWSER_ALLOWED_ORIGINS_JSON": '["https://example.invalid"]',
            "TOFU_FUNCTION_APP_CLI_MAXIMUM_INSTANCE_COUNT": "3",
            "TOFU_FUNCTION_APP_CLI_MINIMUM_INSTANCE_COUNT": "0",
            "TOFU_STORAGE_ACCOUNT_NAME": "computestorage",
            "MOCK_SITE_ID": str(site["id"]),
            "MOCK_SITE": json.dumps(site),
            "MOCK_CONTAINER": json.dumps(container),
            "MOCK_MISSING": str(int(missing)),
            "MOCK_LOG": str(log),
        }
        mock = r"""
az() {
    jq -cn --args '$ARGS.positional' -- "$@" >> "$MOCK_LOG"
  case "$*" in
    'functionapp show '*) printf '%s\n' "$MOCK_SITE_ID" ;;
    'rest --method GET --url '*'/providers/Microsoft.Web/sites/'*) printf '%s\n' "$MOCK_SITE" ;;
    'containerapp show '*)
      if [[ "$MOCK_MISSING" == 1 ]]; then
        echo 'ResourceNotFound' >&2
        return 3
      fi
      printf '%s\n' "$MOCK_CONTAINER"
      ;;
    'functionapp config container set '*|'webapp config appsettings set '*) ;;
    'webapp config appsettings list '*) echo '[]' ;;
    'rest --method GET --url '*'/providers/Microsoft.App/containerApps/'*) printf '%s\n' "$MOCK_CONTAINER" ;;
    'rest --method PATCH --url '*'/providers/Microsoft.App/containerApps/'*) ;;
    *) echo "Unexpected az command: $*" >&2; return 99 ;;
  esac
}
sleep() { echo 'Unexpected retry' >&2; exit 98; }
"""
        result = subprocess.run(
            ["bash", "--noprofile", "--norc", "-euo", "pipefail", "-c", mock + script],
            env=environment,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return result, [json.loads(line) for line in log.read_text().splitlines()]

    def test_compute_resolves_subscription_without_arm_environment(self, tmp_path: Path) -> None:
        result, calls = self._run_configure(tmp_path)
        assert result.returncode == 0, result.stdout + result.stderr
        lookup = next(call for call in calls if call[:2] == ["containerapp", "show"])
        assert lookup[lookup.index("--subscription") + 1] == self.subscription
        assert lookup[lookup.index("--resource-group") + 1] == "rg-compute"
        assert lookup[lookup.index("--name") + 1] == "compute"
        arguments = next(call for call in calls if call[:3] == ["rest", "--method", "PATCH"])
        assert arguments[arguments.index("--url") + 1] == f"{self.container_id}?api-version=2024-03-01"
        body = json.loads(arguments[arguments.index("--body") + 1])
        assert body["properties"]["template"]["containers"][0]["name"] == "compute"
        assert body["properties"]["template"]["scale"]["rules"][0]["custom"]["identity"] == "system"

    def test_compute_missing_backing_resource_fails_before_writes(self, tmp_path: Path) -> None:
        result, calls = self._run_configure(tmp_path, missing=True)
        assert result.returncode != 0
        assert "::error title=Compute backing Container App unavailable::" in result.stdout
        assert self.site_id in result.stdout
        assert self.subscription in result.stdout
        assert "OPERATIONS_RUNBOOK.md" in result.stdout
        assert all("set" not in call and "PATCH" not in call for call in calls)

    def test_compute_rejects_backing_resource_in_another_environment(self, tmp_path: Path) -> None:
        result, calls = self._run_configure(tmp_path, wrong_environment=True)
        assert result.returncode != 0
        assert "::error title=Compute backing Container App mismatch::" in result.stdout
        assert all("set" not in call and "PATCH" not in call for call in calls)

    @pytest.mark.parametrize(
        ("overrides", "diagnostic"),
        [
            ({"id": ""}, "Compute Function App ID invalid"),
            ({"id": site_id.replace(subscription, "")}, "Compute Function App ID invalid"),
            ({"id": site_id.replace("rg-compute", "rg-other")}, "Compute Function App ID mismatch"),
            ({"kind": "functionapp,linux"}, "Unsupported compute topology"),
            ({"properties": {}}, "Unsupported compute topology"),
        ],
    )
    def test_compute_rejects_invalid_site_before_backing_lookup(
        self, tmp_path: Path, overrides: dict[str, object], diagnostic: str
    ) -> None:
        result, calls = self._run_configure(tmp_path, site_overrides=overrides)
        assert result.returncode != 0
        assert f"::error title={diagnostic}::" in result.stdout
        assert all("set" not in call and "PATCH" not in call and "containerapp" not in call for call in calls)

    @pytest.mark.parametrize(
        "overrides",
        [
            {"id": container_id.replace(subscription, "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")},
            {"id": container_id.replace("rg-compute", "rg-other")},
            {"id": container_id + "-other"},
            {"id": None},
            {"type": "Microsoft.Web/sites"},
        ],
    )
    def test_compute_rejects_unrelated_backing_resource(self, tmp_path: Path, overrides: dict[str, object]) -> None:
        result, calls = self._run_configure(tmp_path, container_overrides=overrides)
        assert result.returncode != 0
        assert "::error title=Compute backing Container App mismatch::" in result.stdout
        assert all("set" not in call and "PATCH" not in call for call in calls)


class TestEmitDeployMarkerAction:
    """Ensure the shared deploy-marker composite action stays best-effort (#1012)."""

    @pytest.fixture()
    def action_yml(self):
        return (ROOT / ".github" / "actions" / "emit-deploy-marker" / "action.yml").read_text()

    def test_action_is_best_effort(self, action_yml):
        assert "exit 0" in action_yml, (
            "emit-deploy-marker must exit 0 when the connection string is missing/unparseable "
            "so telemetry failures never mask or fail the real deploy outcome"
        )
        assert "::warning::" in action_yml, (
            "emit-deploy-marker must surface a warning annotation on skip, not fail silently"
        )

    def test_action_posts_to_track_api(self, action_yml):
        assert "/v2/track" in action_yml, "emit-deploy-marker must POST to the App Insights v2/track ingestion endpoint"
        assert "DeploymentMarker" in action_yml, "emit-deploy-marker must name the custom event DeploymentMarker"


class TestDeployNoOpDiffGuardLogic:
    """Prove the deploy.yml no-op diff guards actually compute the right answer.

    The string-presence checks above only prove the skip *messages* exist in
    the workflow text — they can't catch a bug in the jq diff logic itself
    (e.g. key ordering causing false "changed" positives, or a filter that
    silently always reports "unchanged"). This extracts the *actual* jq
    programs embedded in deploy.yml and runs them through real jq against
    synthetic fixtures, so a regression in the comparison logic fails a test
    rather than shipping silently to a production deploy.

    Requires the jq binary on PATH — not part of the CI test container
    image, so these skip there rather than fail; they still run for any
    contributor with jq installed locally (matches the shutil.which()
    skip pattern already used in test_preflight_estimator.py for node).
    """

    pytestmark = pytest.mark.skipif(shutil.which("jq") is None, reason="jq binary required")

    @pytest.fixture()
    def configure_app_run(self) -> str:
        workflow = yaml.safe_load(DEPLOY_YML.read_text())
        for step in workflow["jobs"]["deploy-infra"]["steps"]:
            if step.get("id") == "configure-app":
                return step["run"]
        raise AssertionError("configure-app step not found in deploy.yml deploy-infra job")

    @staticmethod
    def _extract_single_quoted(text: str, marker: str) -> str:
        """Return the contents of the first `'...'` jq program following *marker*.

        *marker* is expected to end with the opening quote itself.
        """
        start = text.index(marker) + len(marker)
        end = text.index("'", start)
        return text[start:end]

    @staticmethod
    def _run_jq(program: str, stdin_text: str, *extra_args: str) -> str:
        result = subprocess.run(
            ["jq", *extra_args, program],
            input=stdin_text,
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout.strip()

    def _desired_settings_json(self, configure_app_run: str, settings_lines: str) -> str:
        program = self._extract_single_quoted(configure_app_run, "jq -Rnc '")
        return self._run_jq(program, settings_lines, "-Rnc")

    def _current_settings_json(self, configure_app_run: str, azure_settings_json: str, desired_json: str) -> str:
        program = self._extract_single_quoted(configure_app_run, 'jq -c --argjson desired "$DESIRED_SETTINGS_JSON" \'')
        return self._run_jq(program, azure_settings_json, "-c", "--argjson", "desired", desired_json)

    def test_settings_diff_is_order_independent(self, configure_app_run):
        """Same settings in a different key order must compare as unchanged."""
        desired = self._desired_settings_json(configure_app_run, "FOO=1\nBAR=2\n")
        azure_current = json.dumps([{"name": "BAR", "value": "2", "slotSetting": False}, {"name": "FOO", "value": "1"}])
        current = self._current_settings_json(configure_app_run, azure_current, desired)
        assert current == desired, "reordered-but-identical settings must compare equal"

    def test_settings_diff_ignores_unmanaged_azure_keys(self, configure_app_run):
        """Extra settings on Azure that tofu doesn't manage must not force a rewrite."""
        desired = self._desired_settings_json(configure_app_run, "FOO=1\n")
        azure_current = json.dumps(
            [
                {"name": "FOO", "value": "1"},
                {"name": "WEBSITE_RUN_FROM_PACKAGE", "value": "1"},
            ]
        )
        current = self._current_settings_json(configure_app_run, azure_current, desired)
        assert current == desired, "an Azure-managed setting outside tofu's list must not trigger a rewrite"

    def test_settings_diff_detects_changed_value(self, configure_app_run):
        """A genuinely different value must be detected as changed."""
        desired = self._desired_settings_json(configure_app_run, "FOO=1\n")
        azure_current = json.dumps([{"name": "FOO", "value": "OLD_VALUE"}])
        current = self._current_settings_json(configure_app_run, azure_current, desired)
        assert current != desired, "a changed setting value must not compare equal"

    def test_settings_diff_detects_missing_setting(self, configure_app_run):
        """A tofu-desired setting absent from Azure must be detected as changed."""
        desired = self._desired_settings_json(configure_app_run, "FOO=1\nBAR=2\n")
        azure_current = json.dumps([{"name": "FOO", "value": "1"}])
        current = self._current_settings_json(configure_app_run, azure_current, desired)
        assert current != desired, "a missing desired setting must not compare equal"

    def test_settings_diff_handles_values_containing_equals(self, configure_app_run):
        """A setting value containing '=' (e.g. a connection string) must parse correctly."""
        desired = self._desired_settings_json(configure_app_run, "CONN_STR=AccountName=foo;AccountKey=bar==\n")
        parsed = json.loads(desired)
        assert parsed == [{"name": "CONN_STR", "value": "AccountName=foo;AccountKey=bar=="}]


class TestStripeKeyVaultBootstrap:
    """Ensure Stripe secret bootstrap tolerates fresh Key Vault RBAC propagation."""

    def test_outputs_expose_cli_managed_function_settings(self):
        outputs_tf = (INFRA / "outputs.tf").read_text()
        assert 'output "function_app_cli_app_settings"' in outputs_tf, (
            "outputs.tf must expose the CLI-managed Function App app settings"
        )
        assert 'output "function_app_cli_maximum_instance_count"' in outputs_tf, (
            "outputs.tf must expose the CLI-managed Function App scale cap"
        )

    def test_deployer_still_has_key_vault_secret_access(self):
        main_tf = MAIN_TF.read_text()
        assert 'role_definition_name = "Key Vault Secrets Officer"' in main_tf, (
            "main.tf must still grant the deployer Key Vault Secrets Officer for Stripe bootstrap scripts"
        )

    def test_stripe_app_settings_use_stable_key_vault_uris(self):
        main_tf = MAIN_TF.read_text()
        assert "stripe_secret_uris = {" in main_tf, (
            "main.tf must derive Stripe Key Vault references from stable secret names"
        )
        assert "@Microsoft.KeyVault(SecretUri=${local.stripe_secret_uris.api_key})" in main_tf, (
            "Function app settings must reference the stable Stripe API key URI"
        )
        assert 'resource "azurerm_key_vault_secret" "stripe_api_key"' not in main_tf, (
            "Terraform should not recreate Stripe secrets that are already managed in Key Vault"
        )

    def test_tofu_does_not_accept_stripe_secret_values(self):
        variables_tf = VARIABLES_TF.read_text()
        for variable_name in [
            "stripe_api_key",
            "stripe_webhook_secret",
            "stripe_price_id_pro_gbp",
            "stripe_price_id_pro_usd",
            "stripe_price_id_pro_eur",
        ]:
            assert f'variable "{variable_name}"' not in variables_tf, (
                "variables.tf must not accept Stripe secret values once Key Vault bootstrap owns those secrets"
            )

    def test_appinsights_connection_string_output_exists(self):
        tf = (INFRA / "outputs.tf").read_text()
        assert "appinsights_connection_string" in tf, (
            "outputs.tf must export appinsights_connection_string for the "
            "deploy workflow to inject into the static site"
        )

    def test_appinsights_connection_string_output_is_sensitive(self):
        tf = (INFRA / "outputs.tf").read_text()
        match = re.search(
            r'output\s+"appinsights_connection_string"\s*\{[^}]*\}',
            tf,
            re.DOTALL,
        )
        assert match, "outputs.tf must define appinsights_connection_string output"
        assert "sensitive   = true" in match.group(0) or "sensitive = true" in match.group(0), (
            "appinsights_connection_string output must be marked sensitive=true to avoid OpenTofu plan failures"
        )


# ---------------------------------------------------------------------------
# 10. Event Grid webhook wiring must match runtime function index
# ---------------------------------------------------------------------------


class TestEventGridWebhookWiring:
    """Ensure Event Grid subscription targets the indexed function name with auth key."""

    def test_event_grid_webhook_uses_blob_trigger_name(self):
        tf = MAIN_TF.read_text()
        assert "functionName=blob_trigger" in tf, (
            "Event Grid subscription endpointUrl must target functionName=blob_trigger "
            "to match the indexed Event Grid trigger function"
        )

    def test_event_grid_webhook_includes_code_query_param(self):
        tf = MAIN_TF.read_text()
        match = re.search(
            r'resource\s+"azapi_resource"\s+"event_grid_subscription"\s*\{(?P<body>.*?)\n\}',
            tf,
            re.DOTALL,
        )
        assert match, "main.tf must define azapi_resource.event_grid_subscription"
        body = match.group("body")
        endpoint_match = re.search(r'endpointUrl\s*=\s*"(?P<url>[^"]+)"', body)
        assert endpoint_match, "event_grid_subscription must define destination endpointUrl"
        endpoint_url = endpoint_match.group("url")
        assert "functionName=blob_trigger" in endpoint_url, (
            "Event Grid webhook endpointUrl must target the blob_trigger function"
        )
        assert "code=${urlencode(local.eventgrid_key)}" in endpoint_url, (
            "Event Grid webhook endpointUrl must include URL-encoded local.eventgrid_key"
        )

    def test_event_grid_webhook_targets_orchestrator_host(self):
        tf = MAIN_TF.read_text()
        assert "azapi_resource.function_app_orch.output.properties.defaultHostName" in tf, (
            "Event Grid webhook endpointUrl must target the orchestrator app hostname"
        )
        assert "azapi_resource.function_app.output.properties.defaultHostName" not in tf, (
            "Event Grid webhook endpointUrl must not target the compute app hostname"
        )

    def test_event_grid_host_key_lookup_targets_orchestrator_app(self):
        tf = MAIN_TF.read_text()
        match = re.search(
            r'resource\s+"azapi_resource_action"\s+"function_host_keys"\s*\{(?P<body>.*?)\n\}',
            tf,
            re.DOTALL,
        )
        assert match, "main.tf must define azapi_resource_action.function_host_keys"
        body = match.group("body")
        assert "resource_id = azapi_resource.function_app_orch.id" in body, (
            "Event Grid host key lookup must target the orchestrator app"
        )
        assert "resource_id = azapi_resource.function_app.id" not in body, (
            "Event Grid host key lookup must not target the compute app"
        )

    def test_event_grid_filter_uses_analysis_prefix_not_extension_suffix(self):
        tf = MAIN_TF.read_text()
        match = re.search(
            r'resource\s+"azapi_resource"\s+"event_grid_subscription"\s*\{(?P<body>.*?)\n\}',
            tf,
            re.DOTALL,
        )
        assert match, "main.tf must define azapi_resource.event_grid_subscription"
        body = match.group("body")
        assert "subjectBeginsWith" in body, (
            "Event Grid subscription must use subjectBeginsWith for analysis blob routing"
        )
        assert "/blobServices/default/containers/kml-input/blobs/analysis/" in body, (
            "Event Grid subject prefix must target analysis blobs in the kml-input container"
        )
        assert "subjectEndsWith" not in body, "Event Grid subscription should not use extension-only suffix filters"


# ---------------------------------------------------------------------------
# 12. Public API ingress docs contract
# ---------------------------------------------------------------------------


class TestPublicApiIngressDocsContract:
    """Public API docs must present orchestrator as the only ingress."""

    @staticmethod
    def _is_in_scope_api_host(host: str) -> bool:
        if host in {"{productionHost}", "{developmentHost}"}:
            return True
        return host.endswith(".azurecontainerapps.io") or host.endswith(".azurewebsites.net")

    @staticmethod
    def _documented_api_hosts(text: str) -> list[str]:
        urls = re.findall(r"https://[A-Za-z0-9{}.-]+", text)
        hosts = [url.replace("https://", "", 1) for url in urls]
        return [host for host in hosts if TestPublicApiIngressDocsContract._is_in_scope_api_host(host)]

    @classmethod
    def _assert_uses_orchestrator_ingress_only(cls, text: str, *, source: str) -> None:
        hosts = cls._documented_api_hosts(text)
        assert hosts, f"{source} must document at least one API host"
        assert not any(host == "azurestaticapps.net" or host.endswith(".azurestaticapps.net") for host in hosts), (
            f"{source} must not use Static Web App hostnames as API ingress"
        )
        assert not any(re.fullmatch(r"func-kmlsat-dev\.[A-Za-z0-9.-]+", host) for host in hosts), (
            f"{source} must not document the compute ingress hostname"
        )
        assert any(host == "{productionHost}" or "-orch" in host for host in hosts), (
            f"{source} must use orchestrator ingress (or production host variable)"
        )

    def test_api_interface_reference_uses_orchestrator_base_url(self):
        text = API_INTERFACE_REFERENCE.read_text()
        self._assert_uses_orchestrator_ingress_only(text, source="API interface reference")

    def test_openapi_production_server_uses_orchestrator_ingress(self):
        text = OPENAPI_YAML.read_text()
        self._assert_uses_orchestrator_ingress_only(text, source="OpenAPI servers")
        assert "azurestaticapps.net/api" not in text, (
            "OpenAPI production server must not point to the static web app hostname"
        )

    def test_event_grid_webhook_targets_orchestrator_hostname(self):
        tf = MAIN_TF.read_text()
        assert "function_app_orch.output.properties.defaultHostName" in tf, (
            "Event Grid subscription must target function_app_orch (orchestrator) hostname, "
            "not function_app (compute) hostname. "
            "Orchestrator is the canonical ingestion pipeline entry point."
        )
        # Defensive check: ensure we're NOT pointing to the compute app
        assert "azapi_resource.function_app.output.properties.defaultHostName}/runtime/webhooks/eventgrid" not in tf, (
            "Event Grid webhook must NOT target the compute function_app. "
            "blob_trigger is orchestrator-only and Event Grid must deliver to "
            "the orchestrator hostname."
        )


# ---------------------------------------------------------------------------
# 11. Trivy signal quality and exception discipline
# ---------------------------------------------------------------------------


class TestSemgrepConsistency:
    """Semgrep must be reproducible: pinned, make-driven, no registry drift."""

    def test_semgrep_runs_via_make_sast(self):
        yml = SECURITY_YML.read_text()
        assert "make sast" in yml, (
            "security.yml Semgrep job must delegate to 'make sast' so the exact "
            "config runs identically locally and in CI"
        )
        assert "semgrep scan" not in yml, "security.yml must not invoke 'semgrep scan' inline — use 'make sast'"

    def test_semgrep_does_not_use_config_auto(self):
        makefile = MAKEFILE.read_text()
        yml = SECURITY_YML.read_text()
        assert "--config auto" not in makefile and "--config auto" not in yml, (
            "Semgrep must not use '--config auto' — it selects rules server-side "
            "and drifts, breaking unrelated PRs. Use pinned rule packs."
        )

    def test_sast_target_is_pinned(self):
        makefile = MAKEFILE.read_text()
        assert "sast:" in makefile, "Makefile must define a canonical 'sast' target"
        assert "SEMGREP_VERSION ?=" in makefile, "Makefile must pin the Semgrep version so local and CI match"
        for pack in ("p/python", "p/owasp-top-ten", "p/security-audit"):
            assert pack in makefile, f"sast target must include pinned pack {pack}"

    def test_dependabot_has_cooldown(self):
        cfg = DEPENDABOT_YML.read_text()
        # One cooldown block per ecosystem (pip, github-actions, docker, terraform)
        assert cfg.count("cooldown:") == cfg.count("- package-ecosystem:"), (
            "every dependabot ecosystem must declare a cooldown to avoid adopting "
            "brand-new (possibly compromised) releases immediately"
        )


# ---------------------------------------------------------------------------


class TestTrivySignalQuality:
    """Ensure Trivy scans stay actionable and exceptions remain explicit."""

    @pytest.mark.parametrize(
        ("expiry", "expected_exit"),
        [("2026-11-28", 1), ("2026-11-29", 1), ("2026-11-30", 0)],
    )
    def test_expiry_hygiene_blocks_on_the_expiry_date(self, tmp_path: Path, expiry: str, expected_exit: int):
        workflow = yaml.safe_load(SECURITY_YML.read_text())
        step = next(
            step
            for step in workflow["jobs"]["trivyignore-hygiene"]["steps"]
            if step.get("name") == "Validate .trivyignore expiries"
        )
        script = step["run"].split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
        clock = "today = datetime.now(UTC).date()"
        assert script.count(clock) == 1
        script = script.replace(clock, "today = date(2026, 11, 29)", 1)
        (tmp_path / ".trivyignore").write_text(f"AZU-0012 # exp:{expiry}\n")
        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert result.returncode == expected_exit, result.stdout + result.stderr

    def test_legacy_blob_diagnostics_cover_reads_writes_and_deletes(self):
        source = MAIN_TF.read_text()
        block = re.search(
            r'resource "azurerm_monitor_diagnostic_setting" "storage_blob" \{(.*?)\n\}',
            source,
            re.DOTALL,
        )
        assert block is not None
        categories = set(re.findall(r'enabled_log\s*\{\s*category\s*=\s*"([^"]+)"', block.group(1)))
        assert categories == {"StorageRead", "StorageWrite", "StorageDelete"}

    def test_failed_iac_reports_are_retained_as_downloadable_evidence(self):
        workflow = yaml.safe_load(SECURITY_YML.read_text())
        uploads = [
            step
            for step in workflow["jobs"]["trivy-iac"]["steps"]
            if step.get("uses", "").startswith("actions/upload-artifact@")
        ]
        assert len(uploads) == 1
        upload = uploads[0]
        assert upload["if"] == "always()"
        paths = upload["with"]["path"].splitlines()
        assert "trivy-*.sarif*" in paths
        assert ".validation/foundation/exception-proofs/*.json" in paths
        assert ".validation/foundation/exception-proofs/*.log" in paths
        assert upload["with"]["include-hidden-files"] is True
        assert upload["with"]["retention-days"] == 14
        assert upload["with"]["if-no-files-found"] == "error"

    def test_security_trivy_fs_ignores_unfixed(self):
        makefile = MAKEFILE.read_text()
        assert (
            "scan-fs:" in makefile
            and '"$$T" fs . $(_TRIVY_IGN) --scanners vuln --severity CRITICAL,HIGH --ignore-unfixed' in makefile
        ), "Makefile scan-fs target should ignore unfixed CVEs to reduce non-actionable alert noise"

    def test_deploy_trivy_image_ignores_unfixed(self):
        makefile = MAKEFILE.read_text()
        scan_image_cmd = (
            '"$$T" image $(IMAGE) $(_TRIVY_IGN) $(_TRIVY_SCAN) $(_TRIVY_SKIP) --severity CRITICAL,HIGH --ignore-unfixed'
        )
        assert "scan-image:" in makefile and scan_image_cmd in makefile, (
            "Makefile scan-image target should ignore unfixed CVEs to focus on actionable vulnerabilities"
        )

    def test_trivy_fs_make_uses_trivyignore(self):
        makefile = MAKEFILE.read_text()
        assert "TRIVY_IGNOREFILE ?= .trivyignore" in makefile, "Makefile must default TRIVY_IGNOREFILE to .trivyignore"
        assert '"$$T" fs . $(_TRIVY_IGN)' in makefile, "scan-fs must apply the configured Trivy ignorefile"

    def test_trivy_scans_delegated_to_make(self):
        action = TRIVY_SCAN_ACTION.read_text()
        assert 'make "scan-${SCAN}"' in action, (
            "the trivy-scan composite action must delegate to the canonical make scan-* targets (single run path)"
        )
        # Inputs must reach the run: script via env (not ${{ }} interpolation)
        # to avoid shell injection — Semgrep run-shell-injection.
        assert "SCAN: ${{ inputs.scan }}" in action, "composite action must pass inputs to the run step via env vars"
        assert 'scan-${{ inputs.scan }}"' not in action, (
            "composite action run: script must not interpolate ${{ inputs }} directly — pass via env and reference $VAR"
        )
        yml = SECURITY_YML.read_text()
        assert "./.github/actions/trivy-scan" in yml, "security.yml must run Trivy through the shared composite action"
        assert "trivy-action" not in yml, (
            "security.yml should avoid bespoke trivy-action blocks in favor of the shared composite action"
        )

    def test_base_image_trivy_scan_uses_make(self):
        yml = BASE_IMAGE_YML.read_text()
        assert "./.github/actions/trivy-scan" in yml, (
            "base-image.yml must run Trivy image scanning through the shared "
            "composite action (which delegates to make scan-image)"
        )

    def test_trivy_uses_single_setup_and_run_path(self):
        """The whole point: one setup action, one run path — no duplication.

        setup-trivy and the ``make scan-*`` invocation must live only in the
        composite action, never re-declared inline in a workflow. Each workflow
        that scans references the action by path.
        """
        action = TRIVY_SCAN_ACTION.read_text()
        assert "aquasecurity/setup-trivy@" in action, "the composite action must be the single place Trivy is installed"

        workflow_files = [SECURITY_YML, BASE_IMAGE_YML, DEPLOY_YML]
        for wf in workflow_files:
            text = wf.read_text()
            assert "aquasecurity/setup-trivy@" not in text, (
                f"{wf.name} must not install Trivy inline — use the composite action"
            )
            assert "make scan-" not in text, f"{wf.name} must not call make scan-* inline — use the composite action"
            assert "./.github/actions/trivy-scan" in text, (
                f"{wf.name} must invoke the shared trivy-scan composite action"
            )

    def test_trivy_version_pinned_and_consistent(self):
        """Trivy binary version is pinned (reproducible + supply-chain safe) and
        the Makefile pin matches the composite action default, so local == CI."""
        makefile = MAKEFILE.read_text()
        action = TRIVY_SCAN_ACTION.read_text()
        mk = re.search(r"TRIVY_VERSION \?= ([0-9]+\.[0-9]+\.[0-9]+)", makefile)
        assert mk, "Makefile must pin TRIVY_VERSION to an explicit version"
        act = re.search(r'default:\s*"v([0-9]+\.[0-9]+\.[0-9]+)"', action)
        assert act, "composite action must pin trivy-version to an explicit version"
        assert mk.group(1) == act.group(1), (
            "Makefile TRIVY_VERSION must match the composite action trivy-version "
            f"default ({mk.group(1)} != {act.group(1)}) so local and CI use one version"
        )

    def test_trivy_fs_scans_vulnerabilities_only(self):
        """scan-fs scans vulns only; secret detection is owned by the dedicated
        detect-secrets job (avoids duplicate/false-positive secret findings)."""
        makefile = MAKEFILE.read_text()
        scan_fs = re.search(r"^scan-fs:.*?(?=^\S)", makefile, re.MULTILINE | re.DOTALL)
        assert scan_fs and "--scanners vuln" in scan_fs.group(0), (
            "Makefile scan-fs must pass --scanners vuln (detect-secrets owns secrets)"
        )

    def test_trivy_ignore_file_exists(self):
        assert TRIVY_IGNORE.exists(), ".trivyignore must exist for temporary, documented risk exceptions"

    @pytest.mark.parametrize(
        "finding", ["AVD-AZU-0016", "AVD-AZU-0061", "AZU-0045", "CVE-2026-48109", "CVE-2026-48506"]
    )
    def test_obsolete_security_exceptions_are_removed(self, finding: str) -> None:
        entries = {
            line.split()[0]
            for line in TRIVY_IGNORE.read_text().splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        }
        assert finding not in entries, "Reintroducing an obsolete exception requires fresh evidence and owner review"

    def test_trivy_network_acl_and_logging_exceptions_are_removed(self):
        entries = {
            line.split()[0]
            for line in TRIVY_IGNORE.read_text().splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        }
        assert not {"AZU-0012", "AZU-0013", "AZU-0057"} & entries, (
            "network ACL and Storage logging findings must be resolved, not suppressed"
        )

    def test_trivy_container_cve_suppressions_are_bounded_upstream_exceptions(self):
        ignore = TRIVY_IGNORE.read_text()
        cve_entries = [line.strip() for line in ignore.splitlines() if line.strip().startswith("CVE-")]
        allowed = {
            "CVE-2026-48109": "#1030",
            "CVE-2026-48506": "#1031",
        }
        today = datetime.now(UTC).date()

        for entry in cve_entries:
            vuln_id = entry.split()[0]
            assert vuln_id in allowed, "only explicitly reviewed, upstream-vendored container CVEs may be suppressed"
            assert allowed[vuln_id] in entry, "container CVE exceptions must link a tracking issue"
            assert "upstream Azure Functions bundle" in entry, (
                "container CVE exceptions must identify the non-upgradeable upstream owner"
            )
            expiry_match = re.search(r"\bexp:(\d{4}-\d{2}-\d{2})\b", entry)
            assert expiry_match, "container CVE exceptions must include exp:YYYY-MM-DD"
            expiry = datetime.fromisoformat(expiry_match.group(1)).date()
            assert today <= expiry <= today + timedelta(days=30), (
                "container CVE exceptions must be active and expire within 30 days"
            )

    def test_security_workflow_checks_trivyignore_expiry(self):
        yml = SECURITY_YML.read_text()
        assert "Trivyignore Expiry Check" in yml, "security.yml must run a dedicated .trivyignore expiry check job"
        assert "Validate .trivyignore expiries" in yml, (
            "security.yml must validate exp:YYYY-MM-DD metadata for .trivyignore entries"
        )

    def test_trivyignore_expiry_policy_is_enforced(self):
        yml = SECURITY_YML.read_text()
        assert "missing exp:YYYY-MM-DD metadata" in yml, (
            "security.yml expiry check must fail when .trivyignore entries lack exp metadata"
        )
        assert "expires soon" in yml and "timedelta(days=14)" in yml, (
            "security.yml expiry check must warn for entries expiring within 14 days"
        )

    def test_action_has_disable_ignore_input(self):
        """The composite action must expose disable-ignore to avoid the empty-string
        default-override bug in GitHub Actions composite actions.

        Regression guard: passing ignorefile: "" does not reliably override the
        default (.trivyignore) so the 'no suppressions' scan still consumed the
        ignore file (issue #1169). The explicit disable-ignore boolean is the
        unambiguous sentinel that the composite action's shell step can check.
        """
        action = TRIVY_SCAN_ACTION.read_text()
        assert "disable-ignore:" in action, (
            "composite action must have a disable-ignore input "
            "(empty ignorefile: '' is unreliable in composite actions)"
        )
        assert "TRIVY_DISABLE_IGNORE" in action, (
            "composite action must pass disable-ignore via TRIVY_DISABLE_IGNORE env var"
        )
        assert 'TRIVY_IGNOREFILE=""' in action, (
            "composite action must explicitly clear TRIVY_IGNOREFILE when disable-ignore is true"
        )

    def test_base_image_no_suppression_scan_uses_disable_ignore(self):
        """The no-suppression scan in base-image.yml must use disable-ignore: 'true'
        rather than ignorefile: '' to guarantee the scan is truly unsuppressed.

        Regression guard for issue #1169: ignorefile: '' was silently falling back
        to .trivyignore in the composite action, causing the reconciler to believe
        all CVEs were resolved when they were actually still present.
        """
        yml = BASE_IMAGE_YML.read_text()
        assert 'disable-ignore: "true"' in yml or "disable-ignore: 'true'" in yml, (
            "base-image.yml no-suppression scan must use disable-ignore: 'true' "
            "not ignorefile: '' (empty string is not reliable in composite actions)"
        )
        assert 'ignorefile: ""' not in yml and "ignorefile: ''" not in yml, (
            "base-image.yml must not pass ignorefile: '' — use disable-ignore: 'true'"
        )

    def test_makefile_no_ignorefile_flag_when_trivy_ignorefile_empty(self):
        """When TRIVY_IGNOREFILE is empty, _TRIVY_IGN must expand to nothing.

        Regression guard: the Makefile's conditional expansion must produce an
        empty string (no --ignorefile flag) when TRIVY_IGNOREFILE is explicitly
        set to the empty string on the command line.
        """
        makefile = MAKEFILE.read_text()
        assert "_TRIVY_IGN = $(if $(TRIVY_IGNOREFILE),--ignorefile $(TRIVY_IGNOREFILE),)" in makefile, (
            "Makefile _TRIVY_IGN must use $(if ...) to conditionally include "
            "--ignorefile only when TRIVY_IGNOREFILE is non-empty"
        )


# ---------------------------------------------------------------------------
# 13. Container runtime prerequisites
# ---------------------------------------------------------------------------


class TestContainerRuntimePrereqs:
    """Validate that Dockerfile.base includes all .NET host requirements."""

    BASE_DOCKERFILE = ROOT / "Dockerfile.base"

    def test_libicu_in_dockerfile_base(self):
        """libicu must be installed — .NET host crashes without ICU."""
        content = self.BASE_DOCKERFILE.read_text()
        assert re.search(r"libicu\d*", content), (
            "Dockerfile.base must install libicu (e.g. libicu72) — "
            ".NET Functions host crashes at startup without ICU globalization support"
        )

    def test_dotnet_runtime_matches_functions_host(self):
        """The installed ASP.NET runtime must match the host framework channel."""
        content = self.BASE_DOCKERFILE.read_text()
        assert re.search(r"--channel\s+10\.0", content), (
            "Dockerfile.base must install ASP.NET Core 10 because the current "
            "Microsoft Functions host targets Microsoft.NETCore.App 10.0"
        )

    def test_smoke_test_checks_icu(self):
        """Container smoke test must verify ICU is present."""
        smoke = (ROOT / "scripts" / "container_smoke_test.py").read_text()
        assert "libicu" in smoke.lower(), "container_smoke_test.py must check for libicu presence"

    def test_smoke_test_checks_current_dotnet_runtime(self):
        """Smoke test must verify the runtime required by the Functions host."""
        smoke = (ROOT / "scripts" / "container_smoke_test.py").read_text()
        assert "ASP.NET Core 10.0 runtime present" in smoke
        assert '"Microsoft.AspNetCore.App 10.0" in runtimes' in smoke

    def test_no_host_dll_deletion_in_dockerfile(self):
        """Host DLLs must NOT be deleted — host lazily loads them at startup.

        Deleting CodeAnalysis, NuGet.Packaging, NuGet.Versioning etc. has
        caused three consecutive deploy outages.  Only PDB/XML are safe to strip.
        """
        content = self.BASE_DOCKERFILE.read_text()
        # Extract the host optimisation RUN block (between "cd /azure-functions-host"
        # and the next blank line / Stage marker).  Bundle-level rm is fine.
        host_match = re.search(
            r"(cd /azure-functions-host.*?)(?:\n\n|# ── Bundle|# ── Stage)",
            content,
            flags=re.DOTALL,
        )
        if host_match:
            host_section = host_match.group(1)
            assert not re.search(r"\brm\b[^\n]*\.dll", host_section, flags=re.IGNORECASE), (
                "Dockerfile.base host section must not rm any .dll files"
            )
            assert not re.search(r"find\b[^\n]*\.dll[^\n]*-delete", host_section, flags=re.IGNORECASE), (
                "Dockerfile.base host section must not find -delete any .dll files"
            )

    def test_smoke_test_checks_host_dlls(self):
        """Container smoke test must verify critical host DLLs are present."""
        smoke = (ROOT / "scripts" / "container_smoke_test.py").read_text()
        for dll in ["NuGet.Versioning.dll", "NuGet.Packaging.dll", "Microsoft.CodeAnalysis.dll"]:
            assert dll in smoke, f"container_smoke_test.py must check for {dll} presence"


# ---------------------------------------------------------------------------
# 14. Submission endpoint CORS parity
# ---------------------------------------------------------------------------


class TestSubmissionCORSParity:
    """Both demo and authenticated submission must include CORS headers.

    Bug: _submit_analysis_request returned responses without CORS headers,
    causing browsers to block the response on cross-origin requests.  The
    frontend then showed a generic 'Could not queue analysis request' error
    instead of the real error message.
    """

    SUBMISSION_PY = ROOT / "blueprints" / "pipeline" / "submission.py"

    def test_analysis_submit_returns_cors_headers(self):
        """The authenticated 202 response must include headers=cors_headers(req)."""
        content = self.SUBMISSION_PY.read_text()
        # Find the _submit_analysis_request function
        fn_match = re.search(
            r"async def _submit_analysis_request\b.*?(?=\nasync def |\nclass |\Z)",
            content,
            flags=re.DOTALL,
        )
        assert fn_match, "_submit_analysis_request not found in submission.py"
        fn_body = fn_match.group(0)

        # Every HttpResponse in this function should have cors_headers
        responses = re.findall(r"func\.HttpResponse\(.*?\n\s*\)", fn_body, flags=re.DOTALL)
        for resp_call in responses:
            assert "cors_headers" in resp_call or "_error_response" in resp_call, (
                f"HttpResponse in _submit_analysis_request missing cors_headers: {resp_call[:80]}"
            )

    def test_error_response_includes_cors_headers(self):
        """error_response should accept a request and include CORS headers."""
        helpers = (ROOT / "blueprints" / "_helpers.py").read_text()
        fn_match = re.search(
            r"def error_response\b.*?(?=\ndef |\nclass |\Z)",
            helpers,
            flags=re.DOTALL,
        )
        assert fn_match, "error_response not found in _helpers.py"
        fn_body = fn_match.group(0)
        assert "Access-Control-Allow-Origin" in fn_body or "cors" in fn_body.lower(), (
            "error_response must include CORS headers so error responses are not blocked by CORS policy"
        )


# ---------------------------------------------------------------------------
# 15. Frontend progress animation reset on submission error
# ---------------------------------------------------------------------------


class TestFrontendProgressReset:
    """The pipeline progress animation must be hidden when submission fails.

    Bug: queueAnalysis() showed the progress spinner before the API call
    but did not reset it in the error branch (only in the catch block),
    leaving a spinning animation on a failed submission.
    """

    APP_RUN_LIFECYCLE = WEBSITE / "js" / "app-run-lifecycle.js"

    def test_queue_error_branch_resets_progress(self):
        """Error branches in queueAnalysis must call resetAnalysisProgress()."""
        content = self.APP_RUN_LIFECYCLE.read_text()
        # Find the queueAnalysis function
        fn_start = content.find("async function queueAnalysis()")
        assert fn_start != -1, "queueAnalysis function not found in app-run-lifecycle.js"

        # Extract until next top-level function (heuristic: next 'async function' or '  function')
        fn_end = content.find("\n  async function ", fn_start + 1)
        if fn_end == -1:
            fn_end = len(content)
        fn_body = content[fn_start:fn_end]

        assert "resetAnalysisProgress" in fn_body, (
            "queueAnalysis must call resetAnalysisProgress() in error paths "
            "to hide the pipeline spinner when submission fails"
        )


class TestFrontendQueueFallback:
    """Queue flow should fall back to direct API submit when SAS upload fails."""

    APP_RUN_LIFECYCLE = WEBSITE / "js" / "app-run-lifecycle.js"

    def test_queue_flow_has_direct_submit_fallback(self):
        content = self.APP_RUN_LIFECYCLE.read_text()
        assert "function queueAnalysisViaSubmitApi" in content, (
            "app-run-lifecycle.js must define a direct submit fallback helper"
        )
        assert "'/api/analysis/submit'" in content, (
            "queue fallback must call /api/analysis/submit when direct blob upload fails"
        )

    def test_queue_fallback_preserves_401_auth_ux(self):
        content = self.APP_RUN_LIFECYCLE.read_text()
        assert "submitFetchErr.status === 401" in content, (
            "direct-submit fallback must preserve session-expired auth handling for 401 errors"
        )


class TestSignedOutStatusBadge:
    """Navbar service status badge should be hidden when no account is signed in."""

    APP_MSAL = WEBSITE / "js" / "app-msal.js"

    def test_signed_out_hides_status_badge(self):
        content = self.APP_MSAL.read_text()
        fn_start = content.find("function renderSignedOutUI(elements)")
        assert fn_start != -1, "renderSignedOutUI not found in app-msal.js"
        fn_end = content.find("\n  function ", fn_start + 1)
        if fn_end == -1:
            fn_end = len(content)
        fn_body = content[fn_start:fn_end]
        assert "elements.statusBadge" in fn_body and "style.display = 'none'" in fn_body, (
            "renderSignedOutUI must hide the navbar status badge"
        )


class TestFastTestLoop:
    def test_makefile_defines_fast_targeted_test_contract(self):
        makefile = MAKEFILE.read_text()

        assert "test-fast:" in makefile
        assert "test-fast" in makefile.split(".PHONY:", 1)[1].split("\n\n", 1)[0]
        assert "test-fast: override export TESTS := $(value TESTS)" in makefile
        assert "\nexport TESTS\n" not in makefile

        fast_target = re.search(r"^test-fast: ##.*?(?=^\S)", makefile, re.MULTILINE | re.DOTALL)
        assert fast_target is not None
        assert "uv run python scripts/run_targeted_tests.py" in fast_target.group(0)
        assert "$(TESTS)" not in fast_target.group(0)

    def test_fast_target_does_not_weaken_canonical_gates(self):
        makefile = MAKEFILE.read_text()

        assert "test: ## Run unit tests (canonical — CI runs this exact command)" in makefile
        assert 'uv run pytest tests/ -v -m "not integration" --tb=short --cov=. --cov-report=xml' in makefile
        assert "check: lint test test-js coverage-check ## Full local gate, including CI's coverage gate" in makefile


class TestAgentDeliveryContracts:
    @staticmethod
    def issue(number: int, labels: set[str], body: str = "", assignees: set[str] | None = None) -> IssueCandidate:
        return IssueCandidate(
            number=number,
            title=f"Issue {number}",
            labels=labels,
            assignees=assignees or set(),
            url=f"https://example.invalid/issues/{number}",
            body=body,
        )

    def test_selector_enforces_eligibility_and_dependency_order(self) -> None:
        issues = [
            self.issue(10, {"moscow:must"}, body="Depends on #11."),
            self.issue(11, {"moscow:should"}),
            self.issue(12, {"moscow:must", "no-autopilot"}),
            self.issue(13, {"moscow:must"}, assignees={"maintainer"}),
            self.issue(14, {"moscow:could"}),
        ]

        selected = select_issues(issues, max_new_assignments=5, issues_with_open_prs={14})

        assert [issue.number for issue in selected] == [11]

    def test_selector_respects_open_pr_and_capacity_limit(self) -> None:
        issues = [self.issue(number, {"moscow:must"}) for number in range(1, 5)]

        selected = select_issues(issues, max_new_assignments=2, issues_with_open_prs={1})

        assert [issue.number for issue in selected] == [2, 3]

    def test_autopilot_budget_gate_prevents_issue_loading(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("GITHUB_TOKEN", "test-token")
        monkeypatch.setattr(
            "sys.argv",
            [
                "backlog_autopilot",
                "--owner",
                "o",
                "--repo",
                "r",
                "--monthly-budget-usd",
                "100",
                "--month-spend-used-usd",
                "100",
                "--today",
                "2026-09-17",
            ],
        )
        monkeypatch.setattr(
            "scripts.backlog_autopilot.load_open_issues",
            lambda **_kwargs: pytest.fail("budget gate must run before issue loading"),
        )

        assert backlog_autopilot_main() == 0

    def test_autopilot_default_wip_gate_prevents_issue_loading(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("GITHUB_TOKEN", "test-token")
        monkeypatch.setattr(
            "sys.argv",
            [
                "backlog_autopilot",
                "--owner",
                "o",
                "--repo",
                "r",
                "--monthly-budget-usd",
                "1000",
                "--month-spend-used-usd",
                "0",
                "--today",
                "2026-09-17",
            ],
        )
        monkeypatch.setattr(
            "scripts.backlog_autopilot.load_open_agent_pr_capacity",
            lambda **_kwargs: AgentPrCapacity(work=5, ba_docs=0),
        )
        monkeypatch.setattr(
            "scripts.backlog_autopilot.load_open_issues",
            lambda **_kwargs: pytest.fail("WIP gate must run before issue loading"),
        )

        assert backlog_autopilot_main() == 0

    def test_autopilot_clamps_dispatch_to_remaining_work_slots(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setenv("GITHUB_TOKEN", "test-token")
        monkeypatch.setattr(
            "sys.argv",
            [
                "backlog_autopilot",
                "--owner",
                "o",
                "--repo",
                "r",
                "--monthly-budget-usd",
                "1000",
                "--month-spend-used-usd",
                "0",
                "--max-new-assignments",
                "2",
                "--dry-run",
            ],
        )
        monkeypatch.setattr(
            "scripts.backlog_autopilot.load_open_agent_pr_capacity",
            lambda **_kwargs: AgentPrCapacity(work=4, ba_docs=0),
        )
        monkeypatch.setattr(
            "scripts.backlog_autopilot.load_open_issues",
            lambda **_kwargs: [self.issue(1, {"moscow:must"}), self.issue(2, {"moscow:must"})],
        )
        monkeypatch.setattr("scripts.backlog_autopilot.load_open_pr_linked_issues", lambda **_kwargs: set())

        assert backlog_autopilot_main() == 0
        output = capsys.readouterr().out
        assert "- #1 Issue 1" in output
        assert "- #2 Issue 2" not in output

    def test_autopilot_dry_run_selects_without_assignment(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setenv("GITHUB_TOKEN", "test-token")
        monkeypatch.setattr(
            "sys.argv",
            [
                "backlog_autopilot",
                "--owner",
                "o",
                "--repo",
                "r",
                "--monthly-budget-usd",
                "1000",
                "--month-spend-used-usd",
                "0",
                "--today",
                "2026-09-17",
                "--dry-run",
            ],
        )
        monkeypatch.setattr(
            "scripts.backlog_autopilot.load_open_agent_pr_capacity",
            lambda **_kwargs: AgentPrCapacity(work=0, ba_docs=0),
        )
        monkeypatch.setattr(
            "scripts.backlog_autopilot.load_open_issues",
            lambda **_kwargs: [self.issue(1, {"moscow:must"})],
        )
        monkeypatch.setattr("scripts.backlog_autopilot.load_open_pr_linked_issues", lambda **_kwargs: set())
        monkeypatch.setattr(
            "scripts.backlog_autopilot._github_api",
            lambda **_kwargs: pytest.fail("dry run must not write priority labels or comments"),
        )
        monkeypatch.setattr(
            "scripts.backlog_autopilot.assign_issue_to_copilot",
            lambda **_kwargs: pytest.fail("dry run must not assign issues"),
        )

        assert backlog_autopilot_main() == 0
        assert "- #1 Issue 1" in capsys.readouterr().out

    @staticmethod
    def ready_summary(**overrides: object) -> PRSummary:
        values: dict[str, object] = {
            "number": 1,
            "url": "https://example.invalid/pr/1",
            "title": "Example",
            "failing_checks": (),
            "pending_checks": (),
            "unresolved_threads": (),
            "is_draft": True,
        }
        values.update(overrides)
        return PRSummary(**values)

    def test_watchdog_clean_draft_is_promotable(self) -> None:
        summary = self.ready_summary()

        assert summary.is_ready_to_promote is True
        assert should_auto_promote(summary, "Copilot") is True
        assert "READY_TO_PROMOTE" in render_comment(summary)

    def test_watchdog_reads_checks_for_current_head_sha(self, monkeypatch: pytest.MonkeyPatch) -> None:
        head_shas: list[str] = []

        def fake_collect(**kwargs: object) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
            head_shas.append(str(kwargs["head_sha"]))
            return (), (), ()

        monkeypatch.setattr("scripts.pr_watchdog.collect_changed_paths", lambda **_kwargs: ())
        monkeypatch.setattr("scripts.pr_watchdog.collect_check_status", fake_collect)
        monkeypatch.setattr("scripts.pr_watchdog.collect_review_state", lambda **_kwargs: ((), ""))
        monkeypatch.setattr("scripts.pr_watchdog.pr_age_days", lambda _pr: 0.0)
        monkeypatch.setattr("scripts.pr_watchdog.should_auto_promote", lambda *_args: False)

        _process_pr(
            {
                "number": 1,
                "html_url": "https://example.invalid/pr/1",
                "title": "Example",
                "body": "Closes #1",
                "draft": True,
                "head": {"sha": "head-123"},
                "user": {"login": "Copilot"},
            },
            token="token",
            promote_token="promote-token",
            owner="owner",
            repo="repo",
            dry_run=True,
            enable_stale_close=False,
            stale_close_days=5.0,
            enable_ralph=False,
            ralph_max_attempts=3,
        )

        assert head_shas == ["head-123"]

    @pytest.mark.parametrize(
        ("overrides", "status"),
        [
            ({"missing_required_checks": ("Test",)}, "BLOCKED"),
            ({"failing_checks": ("Test",)}, "BLOCKED"),
            ({"pending_checks": ("Test",)}, "WAITING_ON_CI"),
            ({"missing_linked_issue": True}, "BLOCKED"),
            ({"review_decision": "CHANGES_REQUESTED"}, "BLOCKED"),
            (
                {
                    "unresolved_threads": (
                        ReviewThread(
                            author="copilot-pull-request-reviewer",
                            path="tests/test_launch_readiness.py",
                            url="https://example.invalid/thread/1",
                            body="Needs a behavior test",
                        ),
                    ),
                },
                "BLOCKED",
            ),
        ],
    )
    def test_watchdog_blockers_prevent_promotion(self, overrides: dict[str, object], status: str) -> None:
        summary = self.ready_summary(**overrides)

        assert summary.is_ready_to_promote is False
        assert should_auto_promote(summary, "Copilot") is False
        assert f"Status: {status}" in render_comment(summary)


# ---------------------------------------------------------------------------
# 13. Infracost cost-gate workflow and usage file
# ---------------------------------------------------------------------------


class TestCIFeedbackHygiene:
    """PR CI should give fast feedback: cache deps + cancel superseded runs."""

    def test_pr_workflows_cancel_superseded_runs(self):
        for wf in (CI_YML, SECURITY_YML, CODEQL_YML, PREVIEW_SITE_YML):
            text = wf.read_text()
            assert "concurrency:" in text and "cancel-in-progress:" in text, (
                f"{wf.name} must define a concurrency group so superseded PR runs "
                "are cancelled (fast feedback, less wasted compute)"
            )

    def test_deploy_never_cancels_in_progress(self):
        # Deploys must run to completion — never cancel a deploy mid-flight.
        assert "cancel-in-progress: false" in DEPLOY_YML.read_text(), "deploy.yml must keep cancel-in-progress: false"

    def test_uv_setup_enables_cache(self):
        # Any workflow that still provisions uv per-job must enable caching to
        # avoid re-resolving the environment on every run. The CI gate jobs no
        # longer use setup-uv at all — they run inside the prebuilt dev image
        # (see test_ci_gate_jobs_run_in_dev_image) — so this only bites the
        # workflows that genuinely still call setup-uv.
        for wf in (CI_YML, SECURITY_YML):
            text = wf.read_text()
            if "astral-sh/setup-uv" not in text:
                continue
            assert "enable-cache: true" in text, (
                f"{wf.name} setup-uv steps must enable caching to avoid re-resolving the environment on every job"
            )

    def test_ci_gate_jobs_run_in_dev_image(self):
        """The lint/test/integration gates run *inside* the published dev image
        by digest (deps baked in) rather than provisioning uv per job, so
        `local == CI` is the same image. Only image build/publish stays on the
        bare runner. See #1086 / ADR 0005."""
        workflow = yaml.safe_load(CI_YML.read_text())
        jobs = workflow["jobs"]
        assert "resolve-image" in jobs, "ci.yml must define a resolve-image job that pins the dev image digest"
        # lint/test run directly as container jobs (job container == dev image).
        for job_id in ("lint", "test"):
            job = jobs[job_id]
            needs = job.get("needs")
            needs = [needs] if isinstance(needs, str) else (needs or [])
            assert "resolve-image" in needs, f"{job_id} must depend on resolve-image for the pinned digest"
            container = job.get("container") or {}
            assert "needs.resolve-image.outputs.image" in str(container.get("image", "")), (
                f"{job_id} must run inside the resolved dev image (by digest)"
            )
            steps_text = yaml.dump(job.get("steps"))
            assert "astral-sh/setup-uv" not in steps_text, (
                f"{job_id} must not provision uv — deps are baked into the dev image"
            )
        # integration drives docker compose on the bare runner because Azurite
        # needs --skipApiVersionCheck (impossible via a GitHub `services:`
        # container), but it still executes the suite INSIDE the resolved dev
        # image via the ci-gate compose service. See #1086.
        integ = jobs["integration"]
        needs = integ.get("needs")
        needs = [needs] if isinstance(needs, str) else (needs or [])
        assert "resolve-image" in needs, "integration must depend on resolve-image for the pinned digest"
        integ_text = yaml.dump(integ)
        assert "needs.resolve-image.outputs.image" in integ_text, (
            "integration must run the gate inside the resolved dev image "
            "(passed to the ci-gate service via CI_GATE_IMAGE)"
        )
        assert "docker compose" in integ_text and "ci-gate" in integ_text, (
            "integration must drive the azurite + ci-gate compose services "
            "(Azurite needs --skipApiVersionCheck, unavailable to a services: container)"
        )
        assert "astral-sh/setup-uv" not in integ_text, (
            "integration must not provision uv — deps are baked into the dev image"
        )

    def test_compose_azurite_skips_api_version_check(self):
        """The azurite service must keep --skipApiVersionCheck (and --loose):
        the installed azure-storage SDK negotiates an API version newer than
        Azurite ships, so without the skip every request is rejected and the
        integration suite (local and CI) fails to reach storage. See #1086."""
        compose = yaml.safe_load(COMPOSE_YML.read_text())
        azurite = compose["services"]["azurite"]
        command = azurite.get("command", "")
        assert "--skipApiVersionCheck" in command, (
            "docker-compose azurite must pass --skipApiVersionCheck so the SDK's "
            "API version is accepted (else all storage calls 400/403)"
        )

    def test_dev_image_size_budgets_stay_in_sync(self):
        workflow = DEV_IMAGE_YML.read_text()
        dev_limit = re.search(r"Dev image is \$\{SIZE_MB\} MB .* exceeds (\d+) MB limit", workflow)
        e2e_limit = re.search(r"pipeline-e2e image is \$\{SIZE_MB\} MB .* exceeds (\d+) MB limit", workflow)

        assert dev_limit is not None
        assert e2e_limit is not None
        assert int(dev_limit.group(1)) == 3200
        assert int(e2e_limit.group(1)) == 4600

    def test_trivy_sarif_uploads_require_existing_scan_outputs(self):
        workflow = yaml.safe_load(DEV_IMAGE_YML.read_text())
        uploads = {
            step.get("with", {}).get("sarif_file"): step
            for step in workflow["jobs"]["build-test-push"]["steps"]
            if str(step.get("name", "")).startswith("Upload Trivy SARIF")
        }
        for sarif_file in ("trivy-dev.sarif", "trivy-dev-e2e.sarif"):
            upload = uploads.get(sarif_file)
            assert upload is not None
            assert f"hashFiles('{sarif_file}')" in upload.get("if", "")

    def test_compose_event_grid_relay_configured(self):
        """Azurite has no real Event Grid -- without this relay, a real
        browser upload's blob never reaches blob_trigger.py's webhook and
        the orchestrator never starts (#1273)."""
        compose = yaml.safe_load(COMPOSE_YML.read_text())
        services = compose["services"]
        assert "event-grid-relay" in services, "docker-compose.yml must define an event-grid-relay service"
        relay = services["event-grid-relay"]
        depends_on = relay.get("depends_on", {})
        assert depends_on.get("orch", {}).get("condition") == "service_healthy", (
            "event-grid-relay must wait for admission to be healthy before starting"
        )
        assert relay.get("environment", {}).get("PYTHONUNBUFFERED") == "1", (
            "without this, container stdout is fully block-buffered (no TTY) and `docker compose logs` appears silent"
        )

    def test_compose_repo_bind_mounts_use_dev_workspace(self):
        """Every service that bind-mounts a file/dir from this repo must use
        ${DEV_WORKSPACE:-.}, not a bare '.' or './' — under Docker-outside-
        of-Docker (this devcontainer), '.' resolves against the sandbox's
        own filesystem view, not the real host path Docker actually mounts
        from, silently mounting an empty file/dir. init-storage crashed
        with "can't find '__main__' module" from exactly this for 14+ hours
        before being caught (discovered investigating #1269)."""
        compose = yaml.safe_load(COMPOSE_YML.read_text())
        violations = [
            f"{name}: {volume}"
            for name, service in compose["services"].items()
            for volume in service.get("volumes", [])
            if isinstance(volume, str) and (volume.split(":", 1)[0] == "." or volume.split(":", 1)[0].startswith("./"))
        ]
        assert not violations, (
            "these services bind-mount a bare '.'/'./' path instead of "
            f"${{DEV_WORKSPACE:-.}}, which breaks under DooD: {violations}"
        )

    def test_compose_cosmos_emulator_configured(self):
        """Local dev needs a working org/user/billing persistence layer — the
        Cosmos DB Emulator, wired into func with a healthcheck gate (#1269)."""
        compose = yaml.safe_load(COMPOSE_YML.read_text())
        services = compose["services"]
        assert "cosmos" in services, "docker-compose.yml must define a cosmos service"
        cosmos = services["cosmos"]
        assert "azure-cosmos-emulator" in cosmos.get("image", ""), (
            "cosmos service must use the Azure Cosmos DB Emulator image"
        )
        assert "healthcheck" in cosmos, "cosmos service must define a healthcheck"

        func = services["func"]
        depends_on = func.get("depends_on", {})
        assert "cosmos" in depends_on, "func must depend_on the cosmos service"
        assert depends_on["cosmos"].get("condition") == "service_healthy", (
            "func must wait for cosmos to be healthy before starting"
        )

        env = func.get("environment", {})
        assert env.get("COSMOS_ENDPOINT") == "http://cosmos:8081", (
            "func's COSMOS_ENDPOINT must point at the cosmos service"
        )
        assert env.get("COSMOS_KEY"), "func must set COSMOS_KEY for the emulator (it has no managed-identity backend)"

    def test_compose_orch_service_mirrors_func_for_local_parity_testing(self):
        """docker-compose must run the orchestrator image locally too (#1407/#1408) —
        without it, a blueprint-registration regression on the orchestrator role can
        only be caught after a real Azure deploy. Local parity testing must come first."""
        compose = yaml.safe_load(COMPOSE_YML.read_text())
        services = compose["services"]
        assert "orch" in services, "docker-compose.yml must define an orch service (orchestrator image, local parity)"

        orch = services["orch"]
        assert orch.get("build", {}).get("dockerfile") == "Dockerfile.orchestrator", (
            "orch service must build from Dockerfile.orchestrator, not the compute Dockerfile"
        )
        assert orch.get("ports") == ["7072:80"], "orch service must publish a distinct port from func (7071)"

        depends_on = orch.get("depends_on", {})
        assert depends_on.get("azurite", {}).get("condition") == "service_healthy"
        assert depends_on.get("cosmos", {}).get("condition") == "service_healthy"

        env = orch.get("environment", {})
        func_env = services["func"].get("environment", {})
        # Same storage/Cosmos/CIAM/test-mode wiring as func — a routing gap
        # should be the only difference a curl comparison between the two
        # hosts can reveal.
        for key in ("AzureWebJobsStorage", "COSMOS_ENDPOINT", "COSMOS_KEY", "CIAM_TENANT_ID", "CANOPEX_TEST_MODE"):
            assert env.get(key) == func_env.get(key), f"orch and func must share identical {key!r} wiring"

        assert "healthcheck" in orch, "orch service must define a healthcheck like func"

    def test_compose_auth_settings_are_overridable_for_api_only_verification(self):
        compose = yaml.safe_load(COMPOSE_YML.read_text())
        for service_name in ("func", "orch"):
            environment = compose["services"][service_name]["environment"]
            assert environment["CIAM_AUTHORITY"] == "${CIAM_AUTHORITY:-https://ciam.example.com}"
            assert environment["CIAM_TENANT_ID"] == "${CIAM_TENANT_ID:-local-dev-tenant}"
            assert environment["CIAM_API_AUDIENCE"] == "${CIAM_API_AUDIENCE:-api://local-dev-audience}"
            assert environment["REQUIRE_AUTH"] == "${REQUIRE_AUTH:-false}"

    def test_cosmos_key_never_referenced_in_production_infra(self):
        """COSMOS_KEY must stay a local-dev-only concept — a real deployment
        that ever set it would silently bypass managed identity."""
        for tf_file in INFRA.rglob("*.tf"):
            assert "COSMOS_KEY" not in tf_file.read_text(), (
                f"{tf_file.name} must never reference COSMOS_KEY — production always "
                "uses DefaultAzureCredential (managed identity)"
            )

    def test_compose_func_passes_through_canopex_test_mode(self):
        """func's environment must pass CANOPEX_TEST_MODE through from the
        invoking shell (default unset — real Planetary Computer imagery),
        not hardcode it either way — so `make dev-all-stub` can flip the
        whole containerised pipeline to the synthetic stub provider for a
        fast regression run, while plain `make dev-all` keeps exercising
        the real provider (the property that caught #1414)."""
        compose = yaml.safe_load(COMPOSE_YML.read_text())
        env = compose["services"]["func"].get("environment", {})
        assert env.get("CANOPEX_TEST_MODE") == "${CANOPEX_TEST_MODE:-}", (
            "func must pass CANOPEX_TEST_MODE through from the shell via "
            "${CANOPEX_TEST_MODE:-}, not hardcode a fixed value"
        )

    def test_makefile_dev_all_stub_sets_canopex_test_mode(self):
        """`make dev-all-stub` must set CANOPEX_TEST_MODE=1 for the
        docker-compose invocation, and `make dev-all` must remain the
        real-imagery default."""
        source = (ROOT / "Makefile").read_text()
        stub_recipe = re.search(r"^dev-all-stub:.*?(?=^\S)", source, re.MULTILINE | re.DOTALL)
        assert stub_recipe, "Makefile must define a dev-all-stub target"
        assert re.search(r"CANOPEX_TEST_MODE\s*=\s*1", stub_recipe.group()), "dev-all-stub must set CANOPEX_TEST_MODE=1"
        dev_all_recipe = re.search(r"^dev-all:.*?(?=^\S)", source, re.MULTILINE | re.DOTALL)
        assert dev_all_recipe, "Makefile must define a dev-all target"
        assert not re.search(r"CANOPEX_TEST_MODE\s*=", dev_all_recipe.group()), (
            "dev-all itself must not set CANOPEX_TEST_MODE — it stays real-imagery by default"
        )

    def test_pr_workflows_run_on_ready_for_review(self):
        """Promoting a draft must trigger CI — so pull_request needs the
        ready_for_review type (otherwise a promoted draft runs nothing). #1003."""
        for wf in (CI_YML, SECURITY_YML, CODEQL_YML):
            workflow = yaml.safe_load(wf.read_text())
            # PyYAML parses the bare `on:` key as the boolean True.
            pr = (workflow.get(True) or {}).get("pull_request") or {}
            assert "ready_for_review" in (pr.get("types") or []), (
                f"{wf.name} pull_request trigger must include 'ready_for_review' so "
                "promoting a draft (manual or auto) actually runs CI"
            )

    def test_actionlint_gates_workflows_in_ci(self):
        """Workflow YAML is linted through a single route — `make lint-actions` —
        used by both CI and the local pre-commit hook, so the actionlint version
        and shellcheck rule suppressions (both in the Makefile) cannot drift.
        #995, #1080."""
        assert ACTIONLINT_YML.exists(), "actionlint.yml CI workflow must exist"
        wf = ACTIONLINT_YML.read_text()
        # CI must invoke the canonical make target, not an inline binary run.
        assert "make lint-actions" in wf, "actionlint.yml must run `make lint-actions` (single route shared with local)"
        assert "SHELLCHECK_OPTS" not in wf, "shellcheck rules must live in .shellcheckrc, not inline in the workflow"

        # The pinned version, target, and shellcheck rule suppressions all live
        # in the Makefile as the single source of truth (matching the
        # SEMGREP_VERSION / TRIVY_VERSION pattern). actionlint feeds scripts to
        # shellcheck via stdin, so a repo-root .shellcheckrc is not honoured —
        # the suppressions must ride on SHELLCHECK_OPTS from the make target.
        makefile = MAKEFILE.read_text()
        assert "lint-actions:" in makefile, "Makefile must define the canonical 'lint-actions' target"
        assert re.search(r"ACTIONLINT_VERSION \?= [0-9.]+", makefile), (
            "Makefile must pin ACTIONLINT_VERSION as the single source of truth"
        )
        assert "SC2129" in makefile and "SC2016" in makefile, (
            "Makefile lint-actions must carry the shellcheck suppressions "
            "(single source shared by CI and local pre-commit)"
        )
        assert "command -v shellcheck" in makefile, (
            "Makefile lint-actions must require the same ShellCheck path locally and in CI"
        )

        # Local pre-commit must route through the same make target, not pin its
        # own separate actionlint version.
        pc = (ROOT / ".pre-commit-config.yaml").read_text()
        assert "make lint-actions" in pc, "pre-commit actionlint hook must run `make lint-actions` so local == CI"
        assert "rhysd/actionlint" not in pc, (
            "pre-commit must not pin a separate actionlint version; use make lint-actions"
        )


class TestDiffCoverRequiredGate:
    """Changed-lines coverage is a required, blocking gate (closes #1042)."""

    @staticmethod
    def _coverage_sources() -> list[str]:
        command = re.search(r"^test: ##.*?\n\t([^\n]+)", MAKEFILE.read_text(), re.MULTILINE)
        assert command is not None
        return [
            argument.partition("=")[2] for argument in shlex.split(command.group(1)) if argument.startswith("--cov=")
        ]

    @staticmethod
    def _probe_command(
        repo: Path, arguments: list[str], environment: dict[str, str]
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            arguments, cwd=repo, env=environment, capture_output=True, text=True, timeout=30, check=False
        )

    @pytest.mark.parametrize(
        "runtime_path",
        [
            "treesight/probe.py",
            "blueprints/probe.py",
            "scripts/probe.py",
            "function_app.py",
            "function_app_orch.py",
            "function_registration.py",
        ],
    )
    def test_runtime_change_fails_uncovered_and_passes_covered(self, tmp_path: Path, runtime_path: str) -> None:
        environment = {
            key: value for key, value in os.environ.items() if not key.startswith(("COV_CORE_", "COVERAGE_"))
        }
        environment["COVERAGE_FILE"] = str(tmp_path / ".coverage")
        environment["PYTHONPATH"] = str(tmp_path)
        environment["GIT_CONFIG_GLOBAL"] = str(tmp_path / "isolated-git-config")
        environment["GIT_CONFIG_NOSYSTEM"] = "1"
        omitted = [
            "tests/unexecuted.py",
            "typings/stub.py",
            "rust/artifact.py",
            "docs/example.py",
            ".venv/generated.py",
            ".tools/generated.py",
            "build/lib/blueprints/generated.py",
            "dist/unpacked/generated.py",
            ".eggs/generated.py",
            "sample.egg-info/generated.py",
            ".python_packages/lib/site-packages/vendor.py",
            ".func/vendor/generated.py",
        ]
        driver = (
            "import runpy\nimport sys\nfrom treesight.seed import value\n"
            f"for path in {omitted!r}:\n    runpy.run_path(path)\n"
            "if len(sys.argv) > 1:\n    runpy.run_path(sys.argv[1])['probe']()\n"
        )
        fixtures = {
            "treesight/__init__.py": "",
            "treesight/seed.py": "value = 1\n",
            "tests/driver.py": driver,
            **dict.fromkeys(omitted, "unused = 1\n"),
        }
        for relative_path, content in fixtures.items():
            destination = tmp_path / relative_path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(content, encoding="utf-8")
        for arguments in (
            ["git", "init", "--initial-branch=main"],
            ["git", "config", "user.name", "Coverage Probe"],
            ["git", "config", "user.email", "coverage@example.invalid"],
            ["git", "add", "."],
            ["git", "commit", "-m", "baseline"],
            ["git", "tag", "baseline"],
        ):
            result = self._probe_command(tmp_path, arguments, environment)
            assert result.returncode == 0, result.stdout + result.stderr
        target = tmp_path / runtime_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("def probe():\n    return 42\n", encoding="utf-8")
        for arguments in (["git", "add", runtime_path], ["git", "commit", "-m", "runtime change"]):
            result = self._probe_command(tmp_path, arguments, environment)
            assert result.returncode == 0, result.stdout + result.stderr

        configuration = f"--rcfile={ROOT / 'pyproject.toml'}"
        for covered in (False, True):
            run = self._probe_command(
                tmp_path,
                [
                    sys.executable,
                    "-m",
                    "coverage",
                    "run",
                    configuration,
                    f"--source={','.join(self._coverage_sources())}",
                    "tests/driver.py",
                    *([runtime_path] if covered else []),
                ],
                environment,
            )
            assert run.returncode == 0, run.stdout + run.stderr
            report = self._probe_command(
                tmp_path, [sys.executable, "-m", "coverage", "xml", configuration, "-o", "coverage.xml"], environment
            )
            assert report.returncode == 0, report.stdout + report.stderr
            tree = ElementTree.parse(tmp_path / "coverage.xml")
            sources = [Path(source.text or "") for source in tree.findall("./sources/source")]
            classes = {}
            for entry in tree.findall(".//class"):
                for source in sources:
                    filename = source / entry.attrib["filename"]
                    if filename.is_file():
                        classes[filename.relative_to(tmp_path).as_posix()] = entry
            assert runtime_path in classes, f"Runtime source missing from coverage XML: {runtime_path}"
            hits = {
                int(line.attrib["number"]): int(line.attrib["hits"])
                for line in classes[runtime_path].findall("./lines/line")
            }
            assert hits[2] > 0 if covered else hits[2] == 0
            assert not {"tests/driver.py", *omitted}.intersection(classes)
            data = CoverageData(basename=str(tmp_path / ".coverage"))
            data.read()
            measured = {Path(filename).relative_to(tmp_path).as_posix() for filename in data.measured_files()}
            assert not {"tests/driver.py", *omitted}.intersection(measured)
            if covered:
                assert runtime_path in measured
            gate = self._probe_command(
                tmp_path,
                [
                    sys.executable,
                    "-m",
                    "diff_cover.diff_cover_tool",
                    "coverage.xml",
                    "--compare-branch",
                    "baseline",
                    "--fail-under",
                    "80",
                ],
                environment,
            )
            assert "No lines with coverage information" not in gate.stdout
            total = re.search(r"^Total:\s+(\d+) lines", gate.stdout, re.MULTILINE)
            assert total is not None and int(total.group(1)) > 0, gate.stdout + gate.stderr
            assert gate.returncode == (0 if covered else 1), gate.stdout + gate.stderr

    def test_diff_cover_step_does_not_suppress_failures(self):
        """The step must not swallow a below-threshold diff-cover exit code —
        `|| true` (or similar) would silently defeat the required gate."""
        makefile = MAKEFILE.read_text()
        coverage_target = re.search(r"^coverage-check: ##.*?(?=^\S)", makefile, re.MULTILINE | re.DOTALL)
        assert coverage_target is not None
        assert "--fail-under 80" in coverage_target.group(0), "diff-cover must enforce --fail-under 80"
        assert "|| true" not in coverage_target.group(0), "the required coverage gate must not swallow failures"

    def test_ci_runs_canonical_measurement_before_pr_gate(self) -> None:
        workflow = yaml.safe_load(CI_YML.read_text())
        steps = next(job["steps"] for job in workflow["jobs"].values() if job.get("name") == "Test")
        measurement = next(index for index, step in enumerate(steps) if step.get("run", "").strip() == "make test")
        gate = next(index for index, step in enumerate(steps) if "make coverage-check" in step.get("run", ""))
        assert measurement < gate
        assert steps[gate]["if"] == "github.event_name == 'pull_request'"
        assert steps[gate]["env"]["BASE_REF"] == "${{ github.base_ref }}"

    def test_diff_cover_step_sets_safe_directory(self):
        """The Test job runs in a container (different UID than the checkout),
        so git refuses to touch the repo ('dubious ownership') unless marked
        safe — diff-cover shells out to git and crashes without this."""
        makefile = MAKEFILE.read_text()
        assert "safe.directory" in makefile, (
            "the changed-lines coverage step must configure "
            "`git config --global --add safe.directory` before invoking "
            "diff-cover, or every PR fails with a dubious-ownership crash"
        )

    def test_diff_cover_base_fetch_is_not_shallow(self):
        """The base-ref fetch must not use --depth — the checkout step already
        fetches full history for HEAD (fetch-depth: 0), so a shallow base-ref
        fetch can leave no common ancestor in reach once main has advanced
        past the PR's branch point, and diff-cover fails with a
        'no merge base' CommandError on every such PR (found via #1282-1284)."""
        makefile = MAKEFILE.read_text()
        fetch_line = next(line for line in makefile.splitlines() if "git fetch" in line and "BASE_REF" in line)
        assert "--depth" not in fetch_line, (
            "the diff-cover base-ref fetch must not be shallow (--depth=N) — "
            "this breaks merge-base resolution once main has moved on from "
            "the PR's branch point"
        )


def test_coverage_includes_runtime_surfaces() -> None:
    assert TestDiffCoverRequiredGate._coverage_sources() == ["."]
    with (ROOT / "pyproject.toml").open("rb") as configuration:
        coverage = tomllib.load(configuration)["tool"]["coverage"]
    assert coverage["report"]["include_namespace_packages"] is True
    assert {
        "tests/*",
        "typings/*",
        "rust/*",
        "docs/*",
        ".venv/*",
        ".tools/*",
        "build/*",
        "dist/*",
        ".eggs/*",
        "**/*.egg-info/*",
        ".python_packages/*",
        ".func/*",
    }.issubset(coverage["run"]["omit"])


class TestInfracostCostGate:
    """Verify Infracost CI gate is properly configured."""

    def test_infracost_workflow_exists(self):
        assert INFRACOST_YML.exists(), "Infracost workflow missing at .github/workflows/infracost.yml"

    def test_infracost_usage_file_exists(self):
        assert INFRACOST_USAGE.exists(), "Infracost usage file missing at infra/tofu/infracost-usage.yml"

    def test_infracost_workflow_triggers_on_infra_changes(self):
        content = INFRACOST_YML.read_text()
        assert "infra/tofu/**" in content, "Infracost workflow must trigger on infra/tofu/** changes"

    def test_infracost_workflow_triggers_on_its_own_changes(self):
        workflow = yaml.safe_load(INFRACOST_YML.read_text())
        triggers = workflow.get("on", workflow.get(True))
        assert ".github/workflows/infracost.yml" in triggers["pull_request"]["paths"]

    def test_infracost_workflow_has_budget_check(self):
        content = INFRACOST_YML.read_text()
        assert "budget" in content.lower(), "Infracost workflow must include a budget threshold check"

    def test_infracost_usage_file_has_version(self):
        content = INFRACOST_USAGE.read_text()
        assert "version:" in content, "Infracost usage file must declare a version"

    def test_infracost_usage_file_covers_key_resources(self):
        content = INFRACOST_USAGE.read_text()
        expected = [
            "azurerm_log_analytics_workspace.main",
            "azurerm_storage_account.main",
            "azurerm_key_vault.main",
        ]
        for resource in expected:
            assert resource in content, f"Infracost usage file must have usage parameters for {resource}"

    def test_collection_script_exists(self):
        script = ROOT / "scripts" / "collect_infracost_usage.py"
        assert script.exists(), "Usage metrics collection script missing at scripts/collect_infracost_usage.py"

    def test_infracost_estimate_needs_no_azure_credentials_or_remote_state(self):
        workflow = yaml.safe_load(INFRACOST_YML.read_text())
        job = workflow["jobs"]["infracost"]
        assert "id-token" not in workflow["permissions"]
        assert "environment" not in job
        assert "github.event.pull_request.head.repo.full_name == github.repository" in job["if"]
        content = INFRACOST_YML.read_text()
        assert "azure/login" not in content
        assert "tofu init" not in content
        assert "tofu plan" not in content

    def test_infracost_uses_dev_configuration_and_explicit_baseline(self):
        workflow = yaml.safe_load(INFRACOST_YML.read_text())
        steps = {step.get("name"): step for step in workflow["jobs"]["infracost"]["steps"]}
        breakdown = steps["Generate Infracost breakdown"]
        assert breakdown["working-directory"] == "infra/tofu"
        assert "--path=." in breakdown["run"]
        assert "--terraform-var-file=environments/dev.tfvars" in breakdown["run"]
        assert "--usage-file=infracost-usage.yml" in breakdown["run"]
        assert '--project-name="Dev configuration (committed usage baseline; advisory)"' in breakdown["run"]

    def test_infracost_is_advisory_without_hiding_failed_steps(self):
        workflow = yaml.safe_load(INFRACOST_YML.read_text())
        job = workflow["jobs"]["infracost"]
        assert job["continue-on-error"] is True
        steps = job["steps"]
        assert all(not step.get("continue-on-error") for step in steps)
        for name in ("Setup Infracost", "Generate Infracost breakdown", "Post PR comment"):
            step = next(step for step in steps if step.get("name") == name)
            assert "if" not in step
        failure_notice = next(step for step in steps if step.get("name") == "Report unavailable estimate")
        assert failure_notice["if"] == "failure()"
        assert "GITHUB_STEP_SUMMARY" in failure_notice["run"]
        assert "::warning::" in failure_notice["run"]

    def test_infracost_report_includes_unchanged_projects_and_audit_artifact(self):
        workflow = yaml.safe_load(INFRACOST_YML.read_text())
        steps = workflow["jobs"]["infracost"]["steps"]
        comment = next(step for step in steps if step.get("name") == "Post PR comment")
        assert "--show-all-projects" in comment["run"]
        artifact = next(step for step in steps if step.get("name") == "Retain cost-model evidence")
        assert artifact["uses"].startswith("actions/upload-artifact@")
        assert artifact["with"]["if-no-files-found"] == "error"
        assert artifact["with"]["path"] == "${{ runner.temp }}/infracost.json"

    @pytest.mark.parametrize("api_key,expected_returncode", [("", 1), ("test-placeholder", 0)])
    def test_infracost_key_preflight_is_actionable_without_exposing_key(self, api_key, expected_returncode):
        workflow = yaml.safe_load(INFRACOST_YML.read_text())
        step = next(
            step for step in workflow["jobs"]["infracost"]["steps"] if step.get("name") == "Check Infracost API key"
        )
        result = subprocess.run(
            ["bash", "-e", "-c", step["run"]],
            env={**os.environ, "INFRACOST_API_KEY": api_key},
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == expected_returncode
        if api_key:
            assert api_key not in result.stdout + result.stderr
        else:
            assert "INFRACOST_API_KEY" in result.stdout

    @pytest.mark.parametrize(
        "output,has_estimate,over_budget",
        [
            ('{"totalMonthlyCost":"12.50"}', True, True),
            ('{"totalMonthlyCost":"5"}', True, False),
            ('{"totalMonthlyCost":"0"}', True, False),
            ('{"totalMonthlyCost":null}', False, False),
            ('{"totalMonthlyCost":"NaN"}', False, False),
            ('{"totalMonthlyCost":"Infinity"}', False, False),
            ("{}", False, False),
            ("invalid-json", False, False),
        ],
    )
    def test_infracost_budget_is_advisory_but_missing_cost_is_not_zero(
        self, tmp_path, output, has_estimate, over_budget
    ):
        workflow = yaml.safe_load(INFRACOST_YML.read_text())
        step = next(
            step for step in workflow["jobs"]["infracost"]["steps"] if step.get("name") == "Check budget threshold"
        )
        executable = tmp_path / "infracost"
        executable.write_text('#!/bin/bash\nprintf "%s\\n" "$INFRACOST_TEST_OUTPUT"\n')
        executable.chmod(0o755)
        (tmp_path / "python3").symlink_to(sys.executable)
        result = subprocess.run(
            ["/bin/bash", "-e", "-o", "pipefail", "-c", step["run"]],
            env={
                **os.environ,
                "PATH": str(tmp_path),
                "RUNNER_TEMP": str(tmp_path),
                "BUDGET_GBP": "10",
                "INFRACOST_TEST_OUTPUT": output,
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert (result.returncode == 0) is has_estimate
        assert ("::warning::" in result.stdout) is over_budget
        assert ("Estimated monthly cost" in result.stdout) is has_estimate

    def test_infracost_optional_deps_defined(self):
        pyproject = ROOT / "pyproject.toml"
        content = pyproject.read_text()
        assert "[project.optional-dependencies]" in content
        assert "infracost" in content, "pyproject.toml must define an 'infracost' optional dep group"


# ---------------------------------------------------------------------------
# 14. PR linked-issue enforcement gate (#945)
# ---------------------------------------------------------------------------


class TestLinkedIssuePullRequestGate:
    """Ensure PRs are blocked unless they declare a closing issue reference."""

    def test_linked_issue_workflow_exists(self):
        assert REQUIRE_LINKED_ISSUE_YML.exists(), (
            "Linked-issue workflow missing at .github/workflows/require-linked-issue.yml"
        )

    def test_linked_issue_check_context_name_is_stable(self):
        content = REQUIRE_LINKED_ISSUE_YML.read_text()
        assert "name: check-issue-link" in content, (
            "Linked-issue workflow job must be named 'check-issue-link' so it can be required by branch protection"
        )

    def test_linked_issue_workflow_validates_closing_keywords(self):
        content = REQUIRE_LINKED_ISSUE_YML.read_text()
        assert "closes/fixes/resolves" in content.lower()
        pattern_match = re.search(r"pattern=(['\"])(.+?)\1", content)
        assert pattern_match, "Linked-issue workflow must define a regex pattern for PR body checks"
        pattern = re.compile(pattern_match.group(2), re.IGNORECASE)
        assert pattern.search("closes #945")
        assert pattern.search("Fixes Hardcoreprawn/azure-workflow-for-kml-satellite#945")
        assert pattern.search("resolves #945")
        assert not pattern.search("related to #945"), (
            "Linked-issue workflow must enforce closes/fixes/resolves #NNN in PR body"
        )

    def test_pull_request_template_prompts_issue_link(self):
        content = PULL_REQUEST_TEMPLATE.read_text().lower()
        assert "closes #" in content or "fixes #" in content or "resolves #" in content, (
            "PR template must prompt authors to include closes/fixes/resolves #NNN"
        )

    def test_dependabot_exempt_by_authenticated_identity_only(self):
        """Dependabot is waived from the linked-issue gate, but ONLY via the
        unspoofable authenticated author identity — never branch/title/commit."""
        content = REQUIRE_LINKED_ISSUE_YML.read_text()
        # Exemption keys off the GitHub-authenticated PR author login.
        assert "PR_AUTHOR: ${{ github.event.pull_request.user.login }}" in content, (
            "exemption must read the authenticated pull_request.user.login"
        )
        assert '"$PR_AUTHOR" = "dependabot[bot]"' in content, (
            "exemption must match the dependabot[bot] identity exactly"
        )
        # Must NOT key off spoofable signals.
        assert "head_ref" not in content and "head.ref" not in content, (
            "exemption must not trust the (forgeable) branch name"
        )
        assert "pull_request.title" not in content, "exemption must not trust the (forgeable) PR title"
        # Broad bot allowlisting would let any installed App bypass the gate.
        assert "user.type" not in content, "do not exempt all bots (user.type == 'Bot'); allowlist dependabot only"


# ---------------------------------------------------------------------------
# 15. KML polygon-with-hole parsing (#580)
# ---------------------------------------------------------------------------


class TestParseKmlGeometryHoleHandling:
    """Regression: parseKmlGeometry must not count innerBoundaryIs as extra polygons.

    A Placemark with a polygon hole (outerBoundaryIs + innerBoundaryIs) was
    producing 2 polygon entries instead of 1, causing "56 features across 57
    AOIs" in the preflight panel. Each Placemark now owns polygon parts with
    explicit outer/inner rings. Executable multipart/cost regressions live in
    tests/js/review-evidence-contracts.test.js.
    """

    APP_SHELL = WEBSITE / "js" / "canopex-geo.js"

    def test_uses_outer_boundary_extraction(self):
        """Polygon parts must retain outer and inner rings in their own roles."""
        content = self.APP_SHELL.read_text()
        fn_start = content.find("function parsePolygonPart(")
        assert fn_start != -1, "parsePolygonPart not found in canopex-geo.js"

        fn_end = content.find("\n  function ", fn_start + 1)
        if fn_end == -1:
            fn_end = len(content)
        fn_body = content[fn_start:fn_end]

        assert "parseBoundary(polygon.getElementsByTagName('outerBoundaryIs')[0])" in fn_body
        assert "getElementsByTagName('innerBoundaryIs')).map(parseBoundary)" in fn_body
        assert "return { outer: outer, inners: inners }" in fn_body

    def test_does_not_blindly_iterate_all_coordinates(self):
        """The primary Placemark loop must not use getElementsByTagName('coordinates') directly."""
        content = self.APP_SHELL.read_text()
        fn_start = content.find("function parseKmlGeometry(")
        fn_end = content.find("\n  function ", fn_start + 1)
        if fn_end == -1:
            fn_end = len(content)
        fn_body = content[fn_start:fn_end]

        assert "for (const placemark of placemarks)" in fn_body
        assert "getElementsByTagName('Polygon')).map(parsePolygonPart)" in fn_body
        assert "getElementsByTagName('coordinates')" not in fn_body, (
            "Placemark extraction must not count inner rings or multipart components as separate AOIs (#580)"
        )


# ---------------------------------------------------------------------------
# 16. EUDR mode toggle wiring (#600)
# ---------------------------------------------------------------------------


class TestEudrModeToggle:
    """EUDR mode checkbox must exist in HTML, be wired in JS, and be tier-gated."""

    APP_SHELL = WEBSITE / "js" / "app-shell.js"
    APP_BILLING = WEBSITE / "js" / "app-billing.js"
    APP_EVIDENCE_DISPLAY = WEBSITE / "js" / "app-evidence-display.js"
    APP_EVIDENCE_DISPLAY_AI = WEBSITE / "js" / "app-evidence-display-ai.js"
    APP_RUN_LIFECYCLE = WEBSITE / "js" / "app-run-lifecycle.js"
    APP_HTML = WEBSITE / "app" / "index.html"

    def test_eudr_checkbox_exists_in_html(self):
        content = self.APP_HTML.read_text()
        assert 'id="app-eudr-mode"' in content, (
            "EUDR mode checkbox with id='app-eudr-mode' must exist in app/index.html"
        )

    def test_eudr_toggle_hidden_by_default(self):
        content = self.APP_HTML.read_text()
        assert 'id="app-eudr-toggle" hidden' in content, (
            "EUDR toggle container must be hidden by default (shown only for paid tiers)"
        )

    def test_js_reads_eudr_checkbox_in_queue(self):
        content = self.APP_RUN_LIFECYCLE.read_text()
        fn_start = content.find("async function queueAnalysis()")
        assert fn_start != -1
        fn_end = content.find("\n  async function ", fn_start + 1)
        if fn_end == -1:
            fn_end = len(content)
        fn_body = content[fn_start:fn_end]
        assert "app-eudr-mode" in fn_body, "queueAnalysis must read the EUDR checkbox value (#600)"
        assert "eudr_mode" in fn_body, "queueAnalysis must set eudr_mode on the token body (#600)"

    def test_js_gates_toggle_visibility_by_tier(self):
        content = self.APP_BILLING.read_text()
        assert "app-eudr-toggle" in content, "applyBillingStatus must manage EUDR toggle visibility"
        # Must check for paid tiers
        assert "paidTiers" in content or "starter" in content, "EUDR toggle visibility must be gated on paid tier list"

    def test_eudr_request_uses_selected_aoi_context(self):
        content = self.APP_EVIDENCE_DISPLAY_AI.read_text()
        fn_start = content.find("async function requestEudrAssessment(")
        assert fn_start != -1, "requestEudrAssessment function not found in app-evidence-display-ai.js"
        fn_end = content.find("\n  window.CanopexEvidenceDisplayAi", fn_start)
        if fn_end == -1:
            fn_end = len(content)
        fn_body = content[fn_start:fn_end]
        assert "activeEvidenceContext" in content, (
            "app-evidence-display-ai.js must define a helper that resolves the active parcel context"
        )
        assert "activeEvidenceContext(state)" in fn_body or (
            "selectedAoi" in fn_body and "per_aoi_enrichment" in fn_body
        ), "requestEudrAssessment must pivot to the selected parcel when a per-AOI chip is active"

    def test_eudr_request_uses_real_ndvi_dates(self):
        content = self.APP_EVIDENCE_DISPLAY_AI.read_text()
        fn_start = content.find("async function requestEudrAssessment(")
        assert fn_start != -1, "requestEudrAssessment function not found in app-evidence-display-ai.js"
        fn_end = content.find("\n  window.CanopexEvidenceDisplayAi", fn_start)
        if fn_end == -1:
            fn_end = len(content)
        fn_body = content[fn_start:fn_end]
        assert "buildEvidenceNdviTimeseries" in content, (
            "app-evidence-display-ai.js must define a helper that builds dated NDVI timeseries for evidence requests"
        )
        assert "buildEvidenceNdviTimeseries(source" in fn_body or "f.datetime" in fn_body or "fp.start" in fn_body, (
            "requestEudrAssessment must send a real NDVI observation date, not only a display label"
        )


class TestEvidenceMapQualityGate:
    """Ensure the evidence map respects frame-plan display quality metadata."""

    APP_EVIDENCE_DISPLAY = WEBSITE / "js" / "app-evidence-display.js"
    APP_EVIDENCE_DISPLAY_MAP = WEBSITE / "js" / "app-evidence-display-map.js"

    def test_evidence_map_reads_frame_quality_metadata(self):
        content = self.APP_EVIDENCE_DISPLAY_MAP.read_text()
        assert "rgb_display_suitable" in content, (
            "app-evidence-display-map.js must read frame_plan.rgb_display_suitable so coarse RGB frames can be demoted"
        )
        assert "preferred_layer" in content, (
            "app-evidence-display-map.js must read frame_plan.preferred_layer to choose RGB vs NDVI intelligently"
        )

    def test_evidence_map_chooses_default_layer_from_frame_plan(self):
        content = self.APP_EVIDENCE_DISPLAY_MAP.read_text()
        assert "pickEvidenceDefaultLayer" in content, (
            "app-evidence-display-map.js must define a helper that chooses the "
            "default evidence layer "
            "from frame metadata"
        )

    def test_evidence_map_chooses_initial_frame_from_best_display_candidate(self):
        content = self.APP_EVIDENCE_DISPLAY_MAP.read_text()
        assert "pickInitialEvidenceFrameIndex" in content, (
            "app-evidence-display-map.js must define a helper that picks the "
            "initial evidence frame "
            "from the best available display candidate, not always frame 0"
        )
        assert "showEvidenceFrame(state.frameIndex" in content, (
            "buildEvidenceFrames must open the chosen initial evidence frame rather "
            "than hard-coding showEvidenceFrame(0)"
        )

    def test_layer_button_labels_update_per_frame(self):
        """#646 — layer picker shows per-frame collection + resolution as button labels."""
        content = self.APP_EVIDENCE_DISPLAY_MAP.read_text()
        assert "updateLayerButtonLabels" in content, (
            "app-evidence-display-map.js must define "
            "updateLayerButtonLabels(frame) so each frame's "
            "collection and resolution are surfaced in the layer picker buttons"
        )

    def test_layer_mode_falls_back_to_rgb_when_ndvi_unavailable(self):
        """#646 — navigating to a frame without NDVI must not leave the viewer broken."""
        content = self.APP_EVIDENCE_DISPLAY_MAP.read_text()
        assert "state.layerMode === 'ndvi' && !activeFrame.ndvi" in content, (
            "showEvidenceFrame must fall back from ndvi to rgb when the active frame "
            "has no ndvi layer, so the viewer never shows a blank tile"
        )

    def test_layer_picker_stores_collection_label_per_frame(self):
        """#646 — buildEvidenceFrames must record collectionLabel per entry."""
        content = self.APP_EVIDENCE_DISPLAY_MAP.read_text()
        assert "collectionLabel" in content, (
            "buildEvidenceFrames must store a collectionLabel per map-layer entry "
            "so updateLayerButtonLabels has per-frame context without re-reading the DOM"
        )

    def test_layer_mode_buttons_synced_on_init(self):
        """#690 review — buildEvidenceFrames must sync button active state after setting mode."""
        content = self.APP_EVIDENCE_DISPLAY_MAP.read_text()
        assert "syncLayerModeButtons" in content, (
            "app-evidence-display-map.js must define syncLayerModeButtons() and call it whenever "
            "evidenceLayerMode is changed programmatically so buttons match the map"
        )


class TestCanonicalGeometryFrontend:
    """Evidence consumers render the canonical outer/inner/multipart geometry."""

    GEO = WEBSITE / "js" / "canopex-geo.js"
    DISPLAY_MAP = WEBSITE / "js" / "app-evidence-display-map.js"
    DISPLAY_SELECTION = WEBSITE / "js" / "app-evidence-display-selection.js"

    def test_shared_geo_helper_preserves_holes_and_multipart_ring_nesting(self):
        content = self.GEO.read_text()
        assert "function geometryLatLngs(geometry)" in content
        assert "var rings = [part.outer].concat(part.inners);" in content
        assert "polygons.length === 1 ? polygons[0] : polygons" in content
        assert "extendBoundsWithGeometry: extendBoundsWithGeometry" in content

    def test_evidence_maps_use_geometry_instead_of_flat_coords(self):
        display_map = self.DISPLAY_MAP.read_text()
        selection = self.DISPLAY_SELECTION.read_text()
        assert "geometryLatLngs(aoi.geometry)" in display_map
        assert "let geometry = singleAoi ? singleAoi.geometry : manifest.geometry;" in display_map
        assert "geometryLatLngs(geometry)" in display_map
        assert "extendBoundsWithGeometry(allBounds, aoi.geometry)" in selection
        assert "manifest.coords" not in display_map
        assert "aoi.coords" not in display_map
        assert "manifest.coords" not in selection
        assert "aoi.coords" not in selection


# ---------------------------------------------------------------------------
# Endpoint auth audit (#572) — ensure every non-anonymous endpoint is protected
# ---------------------------------------------------------------------------


class TestEndpointAuthAudit:
    """Ensure no endpoint that handles user data or triggers actions is unprotected.

    Intentionally anonymous endpoints are documented in ``_EXEMPT_ROUTES``
    with rationale. Everything else must use @require_auth or call check_auth().

    See: https://github.com/Hardcoreprawn/azure-workflow-for-kml-satellite/issues/572
    """

    # Auth mechanisms that count as "protected"
    _AUTH_PATTERNS: typing.ClassVar[list[str]] = [
        "require_auth",  # @require_auth decorator
        "check_auth",  # check_auth(req) call inside handler body
        "_check_ops_key",  # ops-key header verification
    ]

    # Route patterns that are allowed without user auth
    _EXEMPT_ROUTES: typing.ClassVar[set[str]] = {
        # Intentionally anonymous (documented above)
        "health",
        "readiness",
        "contract",
        # Deep health check — pre-demo smoke probe, no user data, no side effects (#760)
        "health/deep",
        # Internal deploy-only smoke probe (dev orchestrator host restricted)
        "internal-smoke",
        # Client-side warm-up probe for cold-start masking — no auth, no side effects
        "internal-health",
        "billing/webhook",
        "contact-form",
        # UUID-gated bearer pattern
        "orchestrator/{instance_id}",
        "timelapse-data/{instance_id}",
        "export/{instance_id}/{format}",
        # Ops-key protected (verified separately)
        "ops/dashboard",
        "ops/users",
        "ops/users/lookup",
        "ops/users/{user_id}/role",
    }

    def test_every_endpoint_is_auth_protected_or_explicitly_exempt(self):
        """Scan all blueprint @bp.route decorators and verify auth coverage.

        Every endpoint must either:
        1. Use @require_auth decorator, OR
        2. Call check_auth() / _check_ops_key() in its body or in a helper
           function within the same file that the handler delegates to, OR
        3. Be listed in _EXEMPT_ROUTES with documented rationale.
        """
        bp_dir = ROOT / "blueprints"
        unprotected = []

        for py_file in sorted(bp_dir.rglob("*.py")):
            if py_file.name.startswith("_"):
                continue
            src = py_file.read_text()

            # Check if any auth pattern appears anywhere in the file.
            # When a route handler delegates to a helper (e.g. _run_analysis)
            # that calls check_auth, the whole file is transitively protected.
            file_has_auth = any(pattern in src for pattern in self._AUTH_PATTERNS)

            # Find all @bp.route(...) declarations and their surrounding context.
            # We parse line-by-line to avoid exponential-backtracking regex (CodeQL).
            lines = src.split("\n")
            i = 0
            while i < len(lines):
                route_m = re.match(r'\s*@bp\.route\(route="([^"]+)"', lines[i])
                if not route_m:
                    i += 1
                    continue

                route = route_m.group(1)
                # Collect decorator block + function body until next route/def/class/EOF
                block_start = i
                i += 1
                # Skip additional decorators
                while i < len(lines) and re.match(r"\s*@\w+", lines[i]):
                    i += 1
                # Skip function signature
                if i < len(lines) and re.match(r"\s*(?:async )?def ", lines[i]):
                    i += 1
                # Collect body until next top-level construct
                while i < len(lines) and not re.match(r"(?:@bp\.|(?:async )?def |class )\S", lines[i]):
                    i += 1
                block = "\n".join(lines[block_start:i])

                if route in self._EXEMPT_ROUTES:
                    continue

                has_auth = any(pattern in block for pattern in self._AUTH_PATTERNS)
                if not has_auth and not file_has_auth:
                    rel = py_file.relative_to(ROOT)
                    unprotected.append(f"{rel}: route='{route}'")

        assert not unprotected, (
            "Endpoints without auth protection and not in _EXEMPT_ROUTES:\n"
            + "\n".join(f"  - {ep}" for ep in unprotected)
            + "\nAdd auth or list in _EXEMPT_ROUTES with rationale."
        )

    def test_retired_demo_routes_are_absent(self):
        """The demo valet/artifact/proxy surface was retired (#922).

        Guards against a regression that re-introduces the anonymous CORS
        proxy or demo valet endpoints. No blueprint may register these routes.
        """
        bp_dir = ROOT / "blueprints"
        retired = {"proxy", "demo-artifacts", "demo-valet-tokens"}
        offenders = []

        for py_file in sorted(bp_dir.rglob("*.py")):
            src = py_file.read_text()
            for route in retired:
                if re.search(rf"""route\s*=\s*["']{re.escape(route)}["']""", src):
                    offenders.append(f"{py_file.relative_to(ROOT)}: route='{route}'")

        assert not offenders, "Retired demo/proxy routes must not be registered (#922):\n" + "\n".join(
            f"  - {o}" for o in offenders
        )
        assert not (bp_dir / "demo.py").exists(), "blueprints/demo.py was retired in #922 and must not be reintroduced"


# ---------------------------------------------------------------------------
# 16. CIAM app registration under OpenTofu (issue #781/#806/#804)
# ---------------------------------------------------------------------------


class TestCiamTofuOwnership:
    """Ensure the CIAM app registration is progressively brought under Tofu state."""

    @pytest.fixture()
    def main_tf(self):
        return MAIN_TF.read_text()

    @pytest.fixture()
    def variables_tf(self):
        return VARIABLES_TF.read_text()

    @pytest.fixture()
    def locals_tf(self):
        return (INFRA / "locals.tf").read_text()

    def test_ciam_app_registration_resource_declared(self, main_tf):
        """azuread_application_registration.ciam must be declared in main.tf."""
        assert 'resource "azuread_application_registration" "ciam"' in main_tf, (
            "main.tf must declare azuread_application_registration.ciam to bring "
            "the SPA app registration under Tofu state (issue #806)"
        )

    def test_ciam_app_registration_has_import_block(self, main_tf):
        """Import block must be present to adopt the existing registration."""
        assert "azuread_application_registration.ciam" in main_tf, (
            "main.tf must include an import block for azuread_application_registration.ciam "
            "so Tofu adopts the existing app without recreating it (issue #806)"
        )
        # The import block uses for_each so it can be gated conditionally
        assert re.search(
            r"to\s*=\s*azuread_application_registration\.ciam\[each\.key\]",
            main_tf,
        ), (
            "import block for azuread_application_registration.ciam must use for_each "
            "so it is only active when ciam_app_object_id is set"
        )

    def test_ciam_service_principal_resource_declared(self, main_tf):
        """azuread_service_principal.ciam must be declared with use_existing."""
        assert 'resource "azuread_service_principal" "ciam"' in main_tf, (
            "main.tf must declare azuread_service_principal.ciam so the SP is "
            "tracked in state alongside the app registration (issue #806)"
        )
        assert "use_existing = true" in main_tf, (
            "azuread_service_principal.ciam must set use_existing = true to "
            "adopt the existing SP without attempting to recreate it"
        )

    def test_ciam_app_object_id_variable_declared(self, variables_tf):
        """ciam_app_object_id variable must exist with empty default."""
        assert 'variable "ciam_app_object_id"' in variables_tf, (
            "variables.tf must declare ciam_app_object_id so operators can "
            "trigger Phase 2 import by setting it in environments/<env>.tfvars"
        )

    def test_ciam_deploy_app_object_id_variable_declared(self, variables_tf):
        """ciam_deploy_app_object_id variable must exist for federated creds."""
        assert 'variable "ciam_deploy_app_object_id"' in variables_tf, (
            "variables.tf must declare ciam_deploy_app_object_id to enable "
            "Tofu-managed federated identity credentials (issue #804)"
        )

    def test_ciam_deploy_sp_object_id_variable_declared(self, variables_tf):
        """ciam_deploy_sp_object_id variable must exist for owner assertion."""
        assert 'variable "ciam_deploy_sp_object_id"' in variables_tf, (
            "variables.tf must declare ciam_deploy_sp_object_id to enable Tofu-managed app owner assertion (issue #804)"
        )

    def test_ciam_federated_identity_credential_resource_declared(self, main_tf):
        """azuread_application_federated_identity_credential.ciam_deploy_sp must be declared."""
        assert 'resource "azuread_application_federated_identity_credential" "ciam_deploy_sp"' in main_tf, (
            "main.tf must declare azuread_application_federated_identity_credential.ciam_deploy_sp "
            "to bring deploy SP OIDC trust under Tofu state (issue #804)"
        )

    def test_ciam_federated_creds_use_correct_issuer(self, main_tf):
        """Federated credentials must use the GitHub Actions OIDC issuer."""
        oidc_issuer = "token.actions.githubusercontent.com"
        assert re.search(
            r'issuer\s*=\s*"https://' + re.escape(oidc_issuer) + r'"',
            main_tf,
        ), (
            "azuread_application_federated_identity_credential must set issuer to "
            f"https://{oidc_issuer} for GitHub Actions OIDC"
        )

    def test_ciam_app_owner_resource_declared(self, main_tf):
        """azuread_application_owner.ciam_deploy_sp must be declared."""
        assert 'resource "azuread_application_owner" "ciam_deploy_sp"' in main_tf, (
            "main.tf must declare azuread_application_owner.ciam_deploy_sp to "
            "assert the deploy SP as owner of the SPA app (issue #804)"
        )

    def test_ciam_app_registration_gated_on_object_id(self, main_tf):
        """Registration resource must be gated when ciam_app_object_id is set."""
        match = re.search(
            r'resource\s+"azuread_application_registration"\s+"ciam"\s*\{(?P<body>.*?)\n\}',
            main_tf,
            re.DOTALL,
        )
        assert match, "main.tf must define azuread_application_registration.ciam"
        body = match.group("body")
        assert "ciam_app_import_enabled" in body or "ciam_app_object_id" in body, (
            "azuread_application_registration.ciam must be gated on ciam_app_object_id "
            "or ciam_app_import_enabled to prevent accidental creation"
        )

    def test_ciam_data_source_kept_as_fallback(self, main_tf):
        """The data source must remain active when ciam_app_object_id is empty."""
        assert 'data "azuread_application" "ciam"' in main_tf, (
            "main.tf must keep data.azuread_application.ciam as a fallback for "
            "Phase 1 (when ciam_app_object_id is not yet set)"
        )

    def test_ciam_app_import_enabled_local_declared(self, locals_tf):
        """ciam_app_import_enabled and ciam_app_id locals must be declared in locals.tf."""
        assert "ciam_app_import_enabled" in locals_tf, (
            "locals.tf must declare ciam_app_import_enabled to gate Phase 2 "
            "resources on ciam_app_object_id being non-empty"
        )
        assert "ciam_app_id" in locals_tf, (
            "locals.tf must declare ciam_app_id to consolidate the Phase 1/2 "
            "application ID reference used by redirect URIs and import block"
        )

    def test_ciam_readme_documents_tofu_ownership(self):
        """README must document the phased Tofu ownership of CIAM resources."""
        readme = (INFRA / "README.md").read_text()
        assert "CIAM Tofu ownership" in readme, (
            "infra/tofu/README.md must document the CIAM Tofu ownership phases (issue #781)"
        )
        assert "ciam_app_object_id" in readme, (
            "infra/tofu/README.md must document the ciam_app_object_id variable and how to find the object ID"
        )
        assert "Deprecation of manual portal workflow" in readme, (
            "infra/tofu/README.md must explicitly deprecate the manual portal workflow once Phase 2 is active"
        )


# ---------------------------------------------------------------------------
# 14. Canonical CI context ownership
# ---------------------------------------------------------------------------


class TestCanonicalCIContexts:
    """Required Lint/Test contexts must have one authoritative workflow."""

    def test_pipeline_e2e_uses_core_tools_supported_runner(self):
        workflow = yaml.safe_load(CI_YML.read_text())
        assert workflow["jobs"]["pipeline-e2e"]["runs-on"] == "ubuntu-24.04"

    def test_required_pipeline_gate_is_not_path_gated(self):
        workflow = yaml.safe_load(CI_YML.read_text())
        pipeline = workflow["jobs"]["pipeline-e2e"]
        assert "if" not in pipeline
        assert pipeline["needs"] == ["lint", "test"]
        assert pipeline["name"] == "Pipeline e2e (local gate)"

    def test_required_security_jobs_are_not_path_gated(self):
        required_jobs = {
            "codeql.yml": ["analyze"],
            "security.yml": ["semgrep", "pip-audit", "trivy-iac", "trivy-fs"],
        }
        for filename, job_ids in required_jobs.items():
            workflow = yaml.safe_load((ROOT / ".github" / "workflows" / filename).read_text())
            triggers = workflow.get(True) or {}
            for event in ("pull_request", "push", "merge_group"):
                assert event in triggers
                assert "paths" not in (triggers[event] or {})
                assert "paths-ignore" not in (triggers[event] or {})
            for job_id in job_ids:
                job = workflow["jobs"][job_id]
                assert "if" not in job, f"{filename}:{job_id} must run its actual required scan"
                assert "needs" not in job, f"{filename}:{job_id} must not depend on path detection"
                assert job["steps"], f"{filename}:{job_id} must not be an empty success placeholder"

    def test_required_scanner_context_names_remain_stable(self):
        codeql = yaml.safe_load((ROOT / ".github" / "workflows" / "codeql.yml").read_text())
        analyze = codeql["jobs"]["analyze"]
        assert analyze["name"] == "Analyze Python"
        assert analyze["strategy"]["matrix"] == {"language": ["python"]}
        security = yaml.safe_load((ROOT / ".github" / "workflows" / "security.yml").read_text())
        for job_id, context in {
            "semgrep": "Semgrep SAST",
            "pip-audit": "Dependency Audit",
            "trivy-iac": "Trivy IaC Scan",
            "trivy-fs": "Trivy Filesystem Scan",
        }.items():
            assert security["jobs"][job_id]["name"] == context

    def test_canonical_ci_runs_for_all_pr_and_push_changes(self):
        workflow = yaml.safe_load(CI_YML.read_text())
        on = workflow.get(True) or {}
        assert "paths-ignore" not in (on.get("pull_request") or {})
        assert "paths-ignore" not in (on.get("push") or {})

    def test_docs_stub_does_not_duplicate_required_contexts(self):
        stub = ROOT / ".github" / "workflows" / "ci-docs-stub.yml"
        assert not stub.exists()

        producers: dict[str, list[str]] = {"Lint": [], "Test": []}
        workflow_paths = sorted((ROOT / ".github" / "workflows").glob("*.y*ml"))
        for path in workflow_paths:
            workflow = yaml.safe_load(path.read_text()) or {}
            for job in (workflow.get("jobs") or {}).values():
                job_name = str(job.get("name") or "")
                if job_name in producers:
                    producers[job_name].append(path.name)

        assert producers == {"Lint": ["ci.yml"], "Test": ["ci.yml"]}
