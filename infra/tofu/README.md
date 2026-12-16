# OpenTofu Infrastructure

This directory is the new Azure infrastructure source of truth for `dev` and `prd`.

## Ownership Rule

The independent [persistent Blob foundation](foundation/README.md) (#1627)
consumes governance-owned application RG/vault references and owns only the
ten-resource Blob/key/UAMI/audit slice. `make test-foundation` validates raw
contracts and all offline mock phases; `make scan-foundation` blocks on
evaluated-plan findings outside its dedicated owner-approved expiring policy.
It is not activated or a migration of this
legacy root, and does not own RG/vault lifecycle or application grants.

- `infra/tofu` owns all Azure resources for migrated environments.
- Do not run Bicep deployments against the same environment after cutover.

## Defender pricing: credential-free validation

The retained root's subscription-wide policy (#850, #1721) is unchanged for both
`dev` and `prd`: AppServices, StorageAccounts and KeyVaults remain Standard
(the latter two retain PerTransaction); the eleven unused/low-value plans remain
Free. Discovery and FoundationalCspm retain their **exact names and Standard
tiers** through the existing locked AzAPI 2.9.0 provider, because AzureRM 4.68.0
rejects those names in its `resource_type` enum. No provider upgrade, additional
paid plan, extension or coverage substitution is involved.

Semantic evidence (checked 2026-12-16):

- [Azure's landing-zone source](https://github.com/Azure/ALZ-Bicep/blob/a488767644eab724c8367853bee74233bf2b46f1/accelerator/scripts/destroy-landing-zone.ps1#L144-L165)
  explicitly classifies `Discovery` and `FoundationalCspm` as Standard-only plans
  and preserves that tier even when resetting other plans to Free. This is
  source evidence, not an instruction to run that destructive script.
- [ARM pricing update, API 2024-01-01](https://learn.microsoft.com/en-us/rest/api/defenderforcloud/pricings/update?view=rest-defenderforcloud-2024-01-01)
  addresses `/subscriptions/{id}/providers/Microsoft.Security/pricings/{pricingName}`
  and writes `properties.pricingTier`; the two AzAPI updates use those exact IDs
  and only that property.
- [AzureRM 4.68.0 source](https://github.com/hashicorp/terraform-provider-azurerm/blob/v4.68.0/internal/services/securitycenter/security_center_subscription_pricing_resource.go)
  excludes both names. `CloudPosture` is **not** an alias:
  [Microsoft's CSPM guidance](https://learn.microsoft.com/en-us/azure/defender-for-cloud/concept-cloud-security-posture-management)
  distinguishes free Foundational CSPM from paid Defender CSPM, and
  [Azure's built-in policy](https://github.com/Azure/azure-policy/blob/f00a11fea9d0ed9db48f9eed7d1fa04ff7a9810e/built-in-policies/policyDefinitions/Security%20Center/ASC_Azure_Defender_CSPM_DINE.json)
  enables the latter using `CloudPosture`/Standard.

`azapi_update_resource` manages only these existing subscription pricing
properties. Its [locked-provider lifecycle](https://github.com/Azure/terraform-provider-azapi/blob/v2.9.0/docs/resources/update_resource.md)
performs no Azure operation on removal, avoiding a foundation downgrade/delete.
This is direct pre-live schema evolution, not a compatibility layer or state
migration: there is no current Azure deployment. If a separately managed state
contains either old AzureRM address, stop for owner-reviewed adoption; do not
apply a destructive replacement or infer migration authority from this fix.

Validate without Azure credentials or a remote backend:

```bash
tofu -chdir=infra/tofu init -backend=false -input=false -lockfile=readonly
tofu -chdir=infra/tofu validate -no-color
make test-fast TESTS="tests/test_retained_infrastructure_security.py"
```

The CI Lint job runs the same locked-provider root init/validate commands
separately from `make test-retained-infra`, which exercises the closed activation
guard. Policy checks ignore HCL line/block comments while preserving quoted
values. Regressions reject added paid AzAPI plans, commented-out foundations
and stale commented assignments as well as foundation name/tier substitutions.

Native validation proves provider/configuration acceptance, not live API
convergence, billing or coverage. The #1719 activation guard and deployment
freeze remain closed; do not bypass them for a plan or validation. No cloud
changes or spend are authorized. Governance/owner review and separately approved
live evidence remain prerequisites to activation. Reverting this offline change
restores the validation failure, not a cloud rollback; any eventual pricing
rollback requires an explicit owner-approved tier update before removing AzAPI.

## Bootstrap (manual, one-time)

There is **no checked-in bootstrap script**. Backend state storage and GitHub
OIDC trust are owner-managed prerequisites, outside this OpenTofu root. The
application is currently local-only; this checklist does not claim that these
resources exist or authorize their creation.

The independent [bootstrap root](bootstrap/README.md) implements the first
state/identity boundary under #1625. It is validated offline, defaults to no
GitHub federation, and is **not** connected to the workflow described below.
It neither bootstraps itself automatically nor migrates the existing root.

Before an owner-approved bootstrap, record:

1. **Target and ownership:** the tenant, subscription, environment and owner of
   the state resources and deployment identity. Keep state storage distinct from
   application data and assign one owner to shared resources.
2. **State contract:** resource group, storage account, private blob container
   and state key for each environment, plus approved access, locking, recovery
   and retention arrangements. Separate keys alone do not restrict identity
   access to other environments' state.
3. **Authentication and permissions:** the backend authentication method and
   explicit scopes/actions for state access, infrastructure apply and role
   administration. Validate these independently; successful Azure login is not
   proof of backend or resource permissions. Do not grant blanket ownership
   merely to make an apply pass. The current workflow does not explicitly set
   the backend's `use_azuread_auth` option; do not assume that a Blob data role
   alone satisfies its selected authentication path.
4. **GitHub trust:** the intended environment-bound federated credential
   (`repo:<owner>/<repo>:environment:<environment>`), matching GitHub environment,
   approved deployment refs and approval policy. An environment name or OIDC
   login alone is not a branch restriction or approval gate.
5. **Handoff:** record non-secret resource identifiers and permission decisions,
   and configure the environment inputs below. Do not commit tokens, account
   keys or state snapshots. Activation of the new bootstrap boundary and the
   remaining ownership split require separate review under #1620.

Use the official [Azure OIDC setup guidance](https://learn.microsoft.com/en-us/azure/developer/github/connect-from-azure-openid-connect)
and [OpenTofu Azure backend reference](https://opentofu.org/docs/language/settings/backends/azurerm/)
to implement the approved choices; they are not evidence that this repository's
bootstrap has been performed.

For each environment, the current deploy workflow passes its `AZURE_CLIENT_ID`
as `TF_VAR_deploy_principal_client_id`. CMK administration checks that the
authenticated OpenTofu principal matches that value. This describes the current
contract, not approval to share a broadly privileged identity between layers.
Keep the [deployment freeze](../../docs/OPERATIONS_RUNBOOK.md#reset-mode-pipeline-reset-in-progress)
intact until the owner separately authorizes cloud re-entry.

## Required GitHub Environment Secrets

Configure for each environment (`dev`, `prd`):

- `AZURE_CLIENT_ID`
- `AZURE_TENANT_ID`
- `AZURE_SUBSCRIPTION_ID`
- `TF_STATE_RESOURCE_GROUP`
- `TF_STATE_STORAGE_ACCOUNT`
- For `dev`: `TF_STATE_CONTAINER_DEV`, `TF_STATE_KEY_DEV`
- For `prd`: `TF_STATE_CONTAINER_PRD`, `TF_STATE_KEY_PRD`

The workflow resolves those suffixed secrets into the `TF_STATE_CONTAINER` and
`TF_STATE_KEY` environment variables used by `tofu init`. The unsuffixed names
are not the secrets read by the current deployment workflow.

## Required GitHub Environment Secrets (CIAM/Bearer Token Auth)

Bearer-token authentication is mandatory. All public CIAM values
(`ciam_tenant_subdomain`, `ciam_tenant_id`, `ciam_client_id`,
`ciam_api_audience`) live in `environments/<env>.tfvars` — they ship in the
deployed page HTML and in JWTs the SPA hands to the API, so they are not
secrets. Tofu surfaces them as plain Function App app settings and as a
`ciam_page_config` output that the SWA deploy step injects into the page HTML
at deploy time. Key Vault is no longer used for these values.

The only CIAM-related GitHub Environment secret you must set is:

- `TF_VAR_CIAM_DEPLOY_CLIENT_ID` — *Optional.* Client ID of a service
  principal **in the CIAM tenant** that has `Application.ReadWrite.OwnedBy`
  permission and is an Owner of the SPA app, with a federated GitHub OIDC
  credential trusting `repo:<owner>/<repo>:environment:<env>`. When set, Tofu
  manages the SPA app's redirect URIs (`azuread_application_redirect_uris`)
  and, once `ciam_app_object_id` is also set, the full app registration
  (`azuread_application_registration.ciam`). When unset, redirect URI
  registration is skipped silently — see "CIAM deploy SP bootstrap" below.

The Function App validates the CIAM settings at startup and fails fast if any
are missing.

## CIAM Tofu ownership (issue #781/#806/#804)

The CIAM SPA app registration is progressively brought under Tofu state:

| Phase | Condition | Tofu manages |
|-------|-----------|-------------|
| 1 — read-only | `ciam_app_object_id = ""` | Redirect URIs only (via data source) |
| 2 — full ownership | `ciam_app_object_id = "<objectId>"` | Full app registration + SP + redirect URIs |
| 3 — deploy SP creds | `ciam_deploy_app_object_id = "<objectId>"` | Federated identity credentials on deploy SP |
| 4 — owner assertion | `ciam_deploy_sp_object_id = "<objectId>"` | App owner relationship |

**Portal changes are no longer safe** once Phase 2 is active. All configuration
must go through `environments/<env>.tfvars` + `tofu apply`. `tofu plan` will
surface drift as a planned change.

### Completing Phase 2 (import the app registration)

1. Get the SPA app object ID:

   ```bash
   az ad app show --id 1b51e2e8-15af-448b-8886-1345aeda73ba \
     --query id -o tsv \
     --tenant 98a402ed-45fb-4cf8-bbfe-2b4c19bc36c7 \
     --allow-no-subscriptions
   ```

2. Set `ciam_app_object_id = "<result>"` in `environments/<env>.tfvars`.
3. Run `tofu plan` — confirm Tofu plans to **import** the registration (not create).
4. Run `tofu apply` — registration is now in state.

### Completing Phase 3 (federated identity credentials)

1. Get the deploy SP app registration object ID:

   ```bash
   az ad app show --id <TF_VAR_CIAM_DEPLOY_CLIENT_ID> \
     --query id -o tsv \
     --tenant 98a402ed-45fb-4cf8-bbfe-2b4c19bc36c7 \
     --allow-no-subscriptions
   ```

2. Set `ciam_deploy_app_object_id = "<result>"` in `environments/<env>.tfvars`.
3. Import existing federated credentials (prevents Tofu creating duplicates):

   ```bash
   # List existing credential IDs
   az rest --method GET \
     --uri "https://graph.microsoft.com/v1.0/applications/<deploy-app-object-id>/federatedIdentityCredentials" \
     --tenant 98a402ed-45fb-4cf8-bbfe-2b4c19bc36c7 | jq '.value[] | {id, name: .name}'

   # Import each credential
   tofu import \
     'azuread_application_federated_identity_credential.ciam_deploy_sp["dev"]' \
     '<deploy-app-object-id>/<credential-object-id-for-dev>'
   tofu import \
     'azuread_application_federated_identity_credential.ciam_deploy_sp["prd"]' \
     '<deploy-app-object-id>/<credential-object-id-for-prd>'
   ```

4. Run `tofu plan` — confirm no-op for existing credentials.

### Completing Phase 4 (owner assertion)

1. Get the deploy SP service principal object ID:

   ```bash
   az ad sp show --id <TF_VAR_CIAM_DEPLOY_CLIENT_ID> \
     --query id -o tsv \
     --tenant 98a402ed-45fb-4cf8-bbfe-2b4c19bc36c7 \
     --allow-no-subscriptions
   ```

2. Set `ciam_deploy_sp_object_id = "<result>"` in `environments/<env>.tfvars`.
3. Run `tofu plan` — Tofu will assert the owner relationship.
4. Run `tofu apply`.

**Deprecation of manual portal workflow:** Once Phase 2 is active, do NOT
modify the app registration via the Azure portal or `az ad app` commands.
Changes must go through `infra/tofu/` to be tracked in state.

## CIAM deploy SP bootstrap (one-time, done)

**Status (May 2026, rebuilt):** Bootstrap complete in new tenant `canopex`
(tenant ID `98a402ed-45fb-4cf8-bbfe-2b4c19bc36c7`). Deploy SP `Canopex Tofu
Deploy` (appId `b49dea4a-81af-445c-acfe-29db8301c7f4`, SP id
`f29b7f11-…`) was created with `Application.ReadWrite.OwnedBy` (admin-consented
on Microsoft Graph), Owner of SPA app `1b51e2e8-…`, and federated GitHub OIDC
credentials for `repo:Hardcoreprawn/azure-workflow-for-kml-satellite:environment:{dev,prd}`.
Both GitHub Environments have `TF_VAR_CIAM_DEPLOY_CLIENT_ID` set. Tofu manages
`azuread_application_redirect_uris.ciam_spa["spa"]` from
`local.ciam_spa_redirect_uris` in `locals.tf`. Full app registration ownership
(Phases 2–4) requires object IDs in `environments/<env>.tfvars` — see "CIAM
Tofu ownership" above.

If the deploy SP needs to be re-created (e.g. for a new tenant or rotated):

1. `az login --tenant <CIAM_TENANT_ID> --allow-no-subscriptions` as a CIAM
   tenant admin (typically the tenant owner identity).
2. Create the deploy SP in the CIAM tenant: `az ad app create --display-name
   "Canopex Tofu Deploy"`. Note its `appId` (this is `TF_VAR_CIAM_DEPLOY_CLIENT_ID`).
3. Grant it `Application.ReadWrite.OwnedBy` on Microsoft Graph and admin-consent.
4. Add it as an Owner of the SPA app (`1b51e2e8-…`) via Microsoft Graph
   (`POST /applications/<spa-objectId>/owners/$ref`).
5. Add a federated credential on the deploy SP for each GitHub Environment:
   - Issuer: `https://token.actions.githubusercontent.com`
   - Subject: `repo:<owner>/<repo>:environment:<env>`
   - Audience: `api://AzureADTokenExchange`
6. Set `TF_VAR_CIAM_DEPLOY_CLIENT_ID` in the matching GitHub Environment.
7. Complete Phases 2–4 from "CIAM Tofu ownership" above to bring the new SP
   under Tofu state management.

## Local Usage

```bash
tofu init \
  -backend-config="resource_group_name=<TF_STATE_RESOURCE_GROUP>" \
  -backend-config="storage_account_name=<TF_STATE_STORAGE_ACCOUNT>" \
  -backend-config="container_name=<TF_STATE_CONTAINER>" \
  -backend-config="key=kml-satellite-dev.tfstate"

# Bearer-only auth: all CIAM values (tenant_id, authority, client_id,
# api_audience) come from <env>.tfvars. Only deploy_client_id is a secret.
tofu plan \
  -var "subscription_id=<SUBSCRIPTION_ID>" \
  -var "deploy_principal_client_id=<AZURE_CLIENT_ID>" \
  -var-file="environments/dev.tfvars"

tofu apply -var "subscription_id=<SUBSCRIPTION_ID>" -var "deploy_principal_client_id=<AZURE_CLIENT_ID>" -var-file="environments/dev.tfvars"
```

## Clean-Slate Migration Sequence (dev)

1. Open a PR with the infra/deploy changes you want to validate.
2. Manually delete the app-managed resources in `rg-kmlsat-dev` while preserving shared/bootstrap resources such as Key Vault.
3. Run the `Deploy` workflow on that PR branch using `workflow_dispatch` with `rebuild_after_manual_teardown=true`.
4. The workflow prunes stale `azapi` state for the manually deleted resources, reapplies `environments/dev.tfvars`, deploys the new image, reconciles the Event Grid webhook subscription, and validates the infra gate.
5. Confirm the website deployment completes and validate any product-path smoke checks you care about beyond the infra gate.

Supporting helpers:

- `scripts/reconcile_eventgrid_subscription.py` restores the blob-trigger webhook subscription using the current function host key.
- `scripts/validate_dev_infra_gate.py` checks health/readiness, Event Grid endpoint wiring, and the Log Analytics daily cap.

## Notes

- Function App on Container Apps and the Event Grid system topic are created via `azapi` resources for parity with current ARM/Bicep behavior.
- While the azapi identity-update bug remains, mutable Function App settings are applied via CLI from Terraform outputs so `infra/tofu` stays the single source of truth instead of the workflow reparsing tfvars.
- The deploy workflow verifies the live Function App contract after CLI mutation (app settings + container image) against OpenTofu outputs and fails fast on mismatch to surface drift in CI/review.
- The deploy workflow owns Event Grid webhook subscription reconciliation because it can verify host readiness, trigger indexing, and current webhook keys before making the subscription live.
- `enable_event_grid_subscription` defaults to `false` to avoid OpenTofu racing runtime indexing or publishing a stale webhook key.
- OpenTofu references Stripe secrets by stable Key Vault secret names only. The actual Stripe values are bootstrap/operator-managed by the setup scripts and must not be passed through tfvars or Terraform variables.

### Custom Domain Ownership (dev vs prd)

- Production owns the apex custom domain (`infra/tofu/environments/prd.tfvars`).
- Dev defaults to the SWA-provided hostname (`custom_domain = ""` in `infra/tofu/environments/dev.tfvars`).
- The deploy preflight validates that dev/prd do not claim the same non-empty custom domain.
- A one-off prod cutover can be performed only via `workflow_dispatch` with `allow_domain_transfer=true`, after DNS validation and rollback steps are prepared.
