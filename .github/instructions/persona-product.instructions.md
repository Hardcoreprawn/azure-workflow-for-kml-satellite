---
description: "Use when designing user-facing flows, onboarding, dashboard behavior, exports, monitoring features, EUDR/compliance features, pricing-adjacent UX, or any feature intended to improve conservation, ESG, or agricultural-advisor outcomes."
name: "Persona Product Lens"
applyTo:
  - "website/**"
  - "blueprints/export.py"
  - "blueprints/eudr.py"
  - "blueprints/monitoring.py"
  - "blueprints/catalogue.py"
---
# Persona Product Guidelines

## Current Launch Direction

Follow [the roadmap](../../docs/ROADMAP.md#direction): **EUDR is the launch app**.
The satellite pipeline is reusable infrastructure, not a competing launch product.
Conservation is mothballed until EUDR reaches revenue; agriculture and other
verticals are deferred. Retain their code without promoting or expanding them.

- **Landing page** → EUDR value proposition → `/eudr/`.
- **EUDR app** → CIAM sign-in; organisation-owned billing and accounting.
  The launch offer is 2 trial parcels, then £49/month base plus £3/parcel
  metered overage with graduated volume tiers. Do not infer enforcement from copy;
  verify the billing implementation and tests before changing pricing guidance.
- **`/account/`** → shared account, billing and organisation settings.
- **`/app/`** → retained conservation surface, not the acquisition destination.
- Demo mode (`?mode=demo`) is deprecated (#532); showcase work remains deferred.

- Start by naming the primary persona, normally the EUDR compliance operator.
- State the job-to-be-done in operational terms: evidence review, audit preparation, or batch parcel handling.
- Prefer simpler non-GIS workflows over technically clever expert workflows. Users should not need to think like remote-sensing specialists to succeed.
- Make the value legible. A user-facing change should clearly improve speed, confidence, repeatability, or exportability.
- Satellite screening and draft DDS exports support due diligence; they are not
  legal certification or TRACES submission. Code presence, usable browser
  integration and deployed proof are separate acceptance signals.

## Persona-Specific Biases

- Conservation: optimize for evidence that can trigger action, not just imagery display.
- ESG/EUDR: optimize for auditability, reproducibility, and defensible outputs over visual novelty.
- Agriculture: optimize for batch handling, clear parcel-level outputs, and operational decision support.

## Anti-Patterns

- Do not add jargon-heavy UX when a plain-language explanation would work.
- Do not ship a feature that looks powerful but still leaves the persona doing manual stitching in spreadsheets or GIS tools.
- Do not treat trial upload success as complete evidence or release readiness;
  verify review/export outcomes and the runbook's applicable release gates.
