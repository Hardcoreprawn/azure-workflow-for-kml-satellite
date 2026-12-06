---
name: release-gate-audit
description: "Audit rollout and promotion safety in one pass with Hamilton."
disable-model-invocation: true
argument-hint: "Workflow, PR, issue, or deploy change"
---
Before auditing, read `.github/agents/hamilton.agent.md` and follow its complete scope, constraints, approach, and output format.

Use read/search operations only. Do not edit files, run commands, or invoke other agents. Report recommendations instead of applying changes.

Audit the supplied deployment or promotion change for release safety.

- Read `.github/instructions/release-safety.instructions.md` and `docs/OPERATIONS_RUNBOOK.md`.
- Identify which environments and promotion paths it touches.
- Check for artifact-promotion, smoke-test, rollback, and observability gaps.
- Call out accidental PR-branch exposure to shared environments.
- List the gates that should be required before merge or deploy.
- End with a go/no-go recommendation and the reason.
