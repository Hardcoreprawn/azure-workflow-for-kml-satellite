# ADR 0010: EUDR Free Pilot and Billing Boundary

## Status

Accepted

## Context

Canopex has no production billing customers; only test transactions have been
made. The EUDR path previously coupled org quota finalization to Stripe's
legacy Usage Records API and kept subscription-item/customer IDs on org
records. The installed SDK no longer exposes the called method. The app already
has a local, idempotent org parcel pool that enforces monthly quota and a local
graduated-price calculator.

The EUDR product needs to validate assessment completion, org usage, quota
behavior, and the proposed tariff before payment and invoicing become a runtime
concern. A payment integration now would add ongoing operational work without
evidence that the pricing or corporate billing journey is right.

## Decision

1. Run EUDR as a no-charge pilot. Remove EUDR Checkout, EUDR subscription
   webhooks, Usage Records reporting, external usage retries, and the old
   lifetime-trial gate. Do not send EUDR usage to Stripe or Metronome.
2. Keep `reserve_run` and `finalize_run` on the org usage document as the sole
   quota and completed-usage owners. Keep member-derived monthly org quota
   unchanged. A failed run refunds its reservation locally.
3. Show graduated parcel overage estimates using the proposed 10-parcel tariff
  inclusion and rates (£3, £2.50 from 100, £1.80 from 500). The estimate
  excludes the proposed £49 monthly base. Keep tariff inclusion separate from
  the current org quota. Every estimate is explicitly non-chargeable; it is
  not an invoice, payment instruction, or promise to collect.
4. Do not build a generic provider plugin layer during the pilot. Domain usage
   and quota remain vendor-independent. Add a narrow billing adapter only when
   a paid path is authorized and its provider is selected. Provider IDs and
   SDK payloads belong behind that adapter, not in quota/accounting policy.
5. Keep the existing fixed-price Stripe subscription flow for the separate Pro
   product out of this EUDR change. It is not the EUDR billing path.

## Future Paid Path

Re-evaluate after the free loop proves usage and price behavior and customer
interviews confirm the need for self-serve cards and corporate terms. Stripe's
current docs recommend Metronome for new usage-based billing. Metronome can
rate contracts and usage; its documented Stripe integration creates Stripe
invoices, while Stripe handles collection, tax, and payment recovery. This is
two maintained integrations, not “Metronome only.” Stripe Checkout needs a
custom setup with Metronome invoices. See [Metronome with Stripe](https://docs.stripe.com/billing/how-metronome-works-with-stripe)
and [invoice/payment lifecycle](https://docs.stripe.com/billing/metronome-invoice-payment-reference).

If adopted, use one rating/invoice authority; do not keep a Stripe metered
subscription and also issue a Metronome usage invoice. The provider adapter
must accept immutable Canopex usage facts with stable IDs and return normalized
delivery/invoice states. Canopex remains the quota and entitlement authority.
Net terms, overdue-access policy, invoice eligibility, tax ownership, and
payment recovery require explicit owner decisions and sandbox evidence before
any paid rollout.

## Pilot Acceptance

- EUDR assessment runs complete or fail without invoking a payment provider.
- Org reservation, completion, failure/refund, and replay counts remain
  idempotent and match the run history.
- The dashboard distinguishes quota from tariff inclusion and labels shadow
  amounts as not charged.
- Boundary tests prove graduated estimates at 10, 100, and 500 parcels.
- No production billing activation or deployment is included. `DEPLOY_PAUSED`
  remains in effect.

## Consequences

- Pilot users cannot subscribe to EUDR or receive invoices during this phase.
- Local accounting and shadow estimates can validate product workflow and
  pricing arithmetic, but cannot prove payment collection, VAT treatment,
  invoice delivery, net terms, dunning, or provider reconciliation.
- Reintroducing paid billing later is a deliberate new slice with a sandbox
  proof and owner-approved commercial policies, not a compatibility migration.
