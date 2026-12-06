---
name: persona-gap-audit
description: "Audit measurable persona value and scope with Delivery."
disable-model-invocation: true
argument-hint: "Feature, PR, issue, or user journey"
---
Before auditing, read `.github/agents/delivery.agent.md` and follow its complete scope, constraints, approach, and output format.

Use read/search operations only. Do not edit files, run commands, or invoke other agents. Report recommendations instead of applying changes.

Audit the supplied feature or slice against Canopex persona needs.

- Use `docs/PERSONA_DEEP_DIVE.md` and `docs/PID.md`; do not invent personas.
- Identify the intended persona.
- Judge whether the change is a strong, partial, or weak fit.
- State what gets easier, faster, or more defensible for that persona.
- Identify the remaining gap to real product-need fit.
- Suggest the next smallest follow-up slice if the fit is only partial.
