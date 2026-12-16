# Rollout Reference

The April 2026 implementation proposal is superseded as operational guidance.
Use [Operations Runbook](OPERATIONS_RUNBOOK.md) for current deploy gates, evidence
limits and recovery, and [Architecture Overview](ARCHITECTURE_OVERVIEW.md) for
approved boundaries. Historical proposal text remains in Git history.

Feature disablement guidance belongs in the
[runbook](OPERATIONS_RUNBOOK.md#emergency-feature-disablement), including the
kill-switch precedence needed for emergency response. Do not duplicate evaluation
or promotion rules here.

Live authenticated transaction/artifact proof is tracked by
[#708](https://github.com/Hardcoreprawn/azure-workflow-for-kml-satellite/issues/708).
Production freeze removal, diagnostics access hardening and promotion require
owner authorization and current evidence, not completion of this historical plan.

The roadmap's completed **Stage 2E** is delivery bookkeeping, not production
readiness. [#1013](https://github.com/Hardcoreprawn/azure-workflow-for-kml-satellite/issues/1013)
retains the release acceptance ledger, including outstanding #708 evidence.
Use the runbook's [implemented, proposed and manual evidence distinction](OPERATIONS_RUNBOOK.md#workflow-evidence);
neither this reference nor merged checks prove a deployed authenticated journey.
