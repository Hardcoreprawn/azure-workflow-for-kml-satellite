# EUDR User Journeys — Gap Analysis & Jobs Framework

**Purpose:** Map every job an EUDR compliance officer needs to do, assess
what Canopex delivers today, and identify feature gaps, QoL gaps, and
missing journey steps.

**Primary persona:** ESG / Supply-Chain Compliance officer at a commodity
importer (50–5,000 sourcing plots). Secondary: EUDR audit consultancy
doing assessments on behalf of importers.

Last updated: 2026-08-14 (J6/gap-matrix reprioritized; TraceX competitive comparison cross-referenced — see PERSONA_DEEP_DIVE.md §8.8)

## Current Implementation Inventory

This reconciliation describes checked-in code, not a deployed browser acceptance
pass. [The roadmap](ROADMAP.md#direction) governs EUDR-first direction and the live
board governs ordering; the dated priorities below do not change either.
Regulatory dates and interpretations in the original research are historical
context; revalidate current published law and guidance before relying on them.

| Capability | Implemented surface | Remaining evidence or gap |
| --- | --- | --- |
| CSV conversion | [`parse_csv`](../treesight/parsers/coordinate_parser.py) converts header-based decimal-coordinate CSV into buffered Features. `/eudr/` also has a Paste Coordinates panel: [`parseCSVCoordinates`](../website/js/canopex-geo.js) → [`convertCSVToKml`](../website/js/app-analysis-preflight.js) → authenticated JSON `/api/convert-coordinates` → KML preflight. | Browser integration is present, not proven here against a signed-in running stack. Pasted `name, lat, lon` rows are not general Excel/CSV file ingestion, arbitrary column mapping, DMS/UTM support or automatic submission. Review skipped-row warnings and buffered point geometry before queueing. |
| Draft DDS | [`eudr-dds`](../blueprints/export/__init__.py) dispatches to the [Annex-II-structured JSON builder](../treesight/exports/eudr.py). It includes commodity-derived HS-code candidates, source-geolocation handling and failed-plot markers. | This is an API export, not a verified browser DDS completion flow. Operator identity/EORI, product details, quantity, country, legality evidence and signature need review/completion; empty fields and suggested codes are not validated legal declarations. This is not TRACES submission. |
| Human evidence review | Notes, reviewer assessments, reasoned overrides/reversions and append-only review revisions are implemented; see the [API reference](API_INTERFACE_REFERENCE.md#public-http-endpoints). The browser preserves drafts on save failures and associates responses with the original parcel. | Review quality, imagery comparison, completeness and audit suitability still need acceptance evidence. An on-demand screening result is explicitly unsaved and does not replace saved evidence or human review. |
| Organisation summary | `/eudr/` presents organisation-level run/parcel counts and an Export all runs (CSV) control calling [`/api/eudr/summary-export`](../blueprints/eudr.py). | This is a bounded recent-run export (up to 20 run records, with unavailable outputs/manifests skipped), not a complete supplier-risk portfolio or aggregate outcome report. Browser acceptance and completeness need verification. |

Satellite screening is not legal certification. Draft export availability,
usable browser integration and production proof are different claims. The
[#1013/#708 release gates](OPERATIONS_RUNBOOK.md#workflow-evidence) remain separate;
this inventory does not certify a live service, TRACES acceptance or retention.

---

## The Regulation in Brief

EUDR (Regulation 2023/1115) requires operators placing cattle, cocoa,
coffee, oil palm, rubber, soy, or wood on the EU market to:

1. **Collect geolocation data** for all plots where the commodity was
   produced (point for <4 ha, polygon for ≥4 ha).
2. **Demonstrate no deforestation** occurred on those plots after
   31 December 2020.
3. **File a due diligence statement** in the EU Information System before
   the commodity enters the EU market.
4. **Retain records** for 5 years for potential audit/inspection.

Enforcement: large operators from 30 December 2025; SMEs from 30 June
2026. Fines up to 4% of EU-wide annual turnover.

---

## Interpreting Screening Evidence

Missing determinations are shown as insufficient evidence. Missing or zero
comparisons mean change detection is unavailable, not stable or improving.
Declining summaries are not positive results; screening flags remain visible.

The audit PDF distinguishes requested frame windows from acquisition dates of
usable NDVI observations. Undated observations are counted but do not extend
the observed date range. That range does not imply continuous coverage or
evidence through the present.

WDPA context is a centre-point query, not a parcel overlap assessment. A
negative point result cannot rule out overlap elsewhere in the parcel;
unchecked results are unknown. WorldCover percentages describe a bounding-box
sample, not parcel-clipped land-cover areas.

The screening loss rule requires both thresholds in the same comparison:
at least 5% loss **AND** at least 1 ha loss. A declining trajectory is also a
screening signal. These are screening rules, not scientific certification or
an operator's legal compliance conclusion (#1588; scientific acceptance
remains tracked by #1379/#1223).

## Jobs-to-be-Done Framework

Every job below is something a compliance officer **must** do around EUDR
reporting. For each, we assess: does Canopex help today? Could it? Should
it?

### J1 — Understand What's Required

| Aspect | Detail |
| ------ | ------ |
| **Job** | "I need to understand what EUDR requires of my company, which commodities and suppliers are in scope, and what evidence I need." |
| **Current state** | Officer reads the regulation, attends webinars, hires consultants. |
| **Canopex today** | ✅ Content cluster: `/docs/eudr-faq.html`, `/docs/eudr-methodology.html`, `/docs/eudr-supplier-guide.html`, `/docs/eudr-glossary.html`, `/docs/eudr-data-sources.html`. These explain the regulation, the evidence standard, and what satellite analysis can prove. |
| **Gap** | None critical. Could add a self-assessment checklist ("Is my company in scope? → Which commodities? → How many suppliers?") but this is marketing content, not product. |
| **Priority** | Low — content exists and is good. |

### J2 — Collect Geolocation Data from Suppliers

| Aspect | Detail |
| ------ | ------ |
| **Job** | "I need to get coordinates or polygon boundaries from every supplier in my chain — often smallholders in Brazil, Indonesia, Côte d'Ivoire who don't use GIS tools." |
| **Current state** | Compliance teams send Excel templates to suppliers asking for coordinates. Suppliers provide GPS points, hand-drawn maps, or nothing. Data arrives in inconsistent formats: decimal degrees, DMS, UTM, CSV, KML, shapefiles. |
| **Canopex today** | ✅ KML/KMZ upload, decimal-coordinate CSV parsing and browser coordinate paste/conversion described in the current inventory above. ✅ Preflight parcel count, area and warnings. |
| **Gap 1** | 🔴 **General supplier-file ingestion remains incomplete.** Existing paste conversion is not arbitrary CSV/Excel file upload, column mapping or a verified end-to-end browser acceptance pass. Do not rebuild the existing converter. |
| **Gap 2** | 🟡 **Coordinate format limits.** The implemented parsers expect decimal degrees; DMS and UTM input need conversion/validation outside this flow. |
| **Gap 3** | 🟡 **No template for suppliers.** We could provide a downloadable Excel/CSV template ("give this to your supplier, they fill in their plots, you upload it here") that standardizes the data collection step. |
| **Gap 4** | 🟡 **No shapefile support.** Larger suppliers or intermediaries may provide shapefiles or GeoJSON instead of KML. We only accept KML/KMZ. |
| **Priority** | Gap 1 is HIGH — it's the most common real-world data format for EUDR. Gap 2-4 are MEDIUM. |

### J3 — Screen / Triage Suppliers by Risk

| Aspect | Detail |
| ------ | -------- |
| **Job** | "I have 500 suppliers. I need to prioritize: which ones are in high-risk regions? Which commodities are highest risk? Where should I spend my assessment budget first?" |
| **Current state** | Manual — officer checks supplier locations against EU country-risk benchmarking list. High-risk countries (Brazil, Indonesia, DRC) get assessed first. |
| **Canopex today** | ✅ Organisation run/parcel counts and a bounded cross-run per-parcel CSV export exist. They do not constitute detailed supplier-level risk triage. |
| **Gap 1** | 🔴 **Detailed supplier portfolio remains incomplete.** The summary is not a full supplier inventory with parcel-level status, risk sorting and assessment completeness across the supply chain. |
| **Gap 2** | 🟡 **No country-risk integration.** The EU publishes a country-risk benchmarking list (standard/high risk). Parcels in high-risk countries require enhanced due diligence. We could auto-flag parcels in high-risk countries. |
| **Gap 3** | 🟡 **No commodity tracking.** The EUDR requires linking parcels to specific commodities. Our system doesn't track which commodity a parcel produces. |
| **Priority** | Gap 1 is HIGH — it's the single biggest missing workflow. Gaps 2-3 are MEDIUM. |

### J4 — Run Satellite Assessment

| Aspect | Detail |
| ------ | ------ |
| **Job** | "For each supplier plot, I need satellite evidence showing whether deforestation occurred after Dec 2020." |
| **Current state** | Hire a consultancy ($10K–$50K, 4–8 weeks), use GFW Pro (enterprise-only, account request), or do it manually in QGIS/GEE (requires GIS expertise). |
| **Canopex today** | ✅ Upload KML → pipeline runs automatically → multi-source evidence: Sentinel-2 NDVI time series, Landsat historical baseline (2013+), ESA WorldCover, IO Annual LULC, ALOS Forest/Non-Forest, FIRMS fire, WDPA protected areas, Open-Meteo weather. ✅ Post-2020 date filtering for EUDR mode. ✅ Per-parcel deforestation-free determination (algorithmic). ✅ Progressive delivery — see results as they arrive. ✅ Pipeline progress tracker in UI. |
| **Gap 1** | 🟡 **No bulk/batch upload.** For 100+ parcels, the user must upload one KML at a time or put all parcels in a single KML. No way to upload a folder of KMLs, or a CSV with 500 coordinates, and have them all assessed in one operation. (Batch ops moved to Stage 4.1 #588.) |
| **Gap 2** | 🟢 **No scheduled re-assessment.** User must manually re-upload to check for changes. Monitoring/alerts (Stage 3.1 #310 — already implemented) could auto-re-run assessments monthly. |
| **Gap 3** | 🟢 **Assessment results are per-run, not per-parcel over time.** If I assess the same parcel in January and April, there's no way to see the history of that specific parcel's assessments side by side. |
| **Priority** | Gap 1 is MEDIUM (existing multi-polygon KML support covers many cases). Gaps 2-3 are LOW (future retention features). |

### J5 — Review Evidence & Make Determination

| Aspect | Detail |
| ------ | ------ |
| **Job** | "I need to review the satellite evidence and decide: is this plot deforestation-free? If yes, I can include it in my due diligence statement. If no, I must exclude the supplier or investigate further." |
| **Current state** | Manual review of satellite imagery, NDVI charts, land-cover maps. Often done by a consultant who writes a report. |
| **Canopex today** | ✅ Per-parcel algorithmic determination (deforestation_free: true/false, confidence: high/medium/low). ✅ Evidence summary with flags explaining why a parcel failed. ✅ NDVI time series visualization. ✅ AI narrative analysis. ✅ Weather correlation (distinguishing drought from deforestation). ✅ Multi-source corroboration (WorldCover, IO LULC, ALOS radar, Landsat, FIRMS fire). |
| **Gap 1** | 🔴 **Investigation quality still needs acceptance.** Notes, assessments, reasoned overrides and review history exist. Verify the complete flagged-parcel review journey, imagery context and export completeness rather than treating those features as absent. |
| **Gap 2** | 🟡 **No before/after comparison view.** The evidence surface shows NDVI over time and imagery tiles, but there's no side-by-side or slider view of "here's the parcel in 2019, here's the parcel in 2024" for visual inspection. |
| **Gap 3** | 🟡 **Notes are implemented, not an audit guarantee.** Confirm saved/reloaded notes and their inclusion in the selected export; preserve draft text and retry visibility when saves fail. |
| **Gap 4** | 🟡 **Overrides are implemented, not legal certification.** Confirm reasoned creation, reversion and review-history retrieval; a reviewer assessment does not erase the underlying algorithmic evidence. |
| **Priority** | Gap 1 is HIGH — this is the critical decision point. Gaps 2-4 are MEDIUM and support Gap 1. |

### J6 — Export Audit-Grade Evidence

| Aspect | Detail |
| ------ | ------ |
| **Job** | "I need to export the evidence in a format I can attach to our due diligence statement, show to auditors, or file with the EU Information System." |
| **Current state** | Screenshots from GFW, manual GIS exports, consultant PDF reports. |
| **Canopex today** | ✅ EUDR-specific exports: `eudr-pdf` (audit-grade PDF with per-parcel determination), `eudr-geojson` (machine-readable), `eudr-csv` (tabular). ✅ General exports: `pdf`, `geojson`, `csv`, `csv-bulk`. ✅ Per-parcel assessment sections in the PDF. ✅ Scene provenance (scene IDs for reproducibility). |
| **Gap 1** | 🟡 **No imagery in the PDF.** The audit PDF contains text, NDVI stats, and determination results but not the actual satellite imagery tiles. An auditor seeing "NDVI declined 35% in Q2 2023" wants to see the before/after image. (Issue #647 exists for this.) |
| **Gap 2** | 🟡 **Aggregate outcome report remains incomplete.** Cross-run per-parcel CSV exists, but it does not calculate a complete portfolio outcome report such as "180 unflagged, 15 flagged, 5 failed." Validate the export's recent-run bounds and skipped outputs before relying on its completeness. |
| **Gap 3** | 🟡 **Draft DDS completeness and review.** `eudr-dds` already exports Annex-II-structured JSON with a draft disclaimer. Verify actual operator/product fields, code applicability, quantity, country, plot geometry, failed plots, legality evidence and signature before any manual filing. The browser completion/review flow and TRACES acceptance are not proven by this endpoint; direct submission remains deliberately separate (#1385). |
| **Priority** | Gap 1 is MEDIUM (already tracked as #647). Gap 2 is MEDIUM. Gap 3 is now MEDIUM (was LOW) given the confirmed Dec 2026 deadline — revisit before Q4 2026. |

### J7 — Manage Ongoing Compliance

| Aspect | Detail |
| ------ | ------ |
| **Job** | "Compliance isn't one-time. I need to re-verify parcels periodically, track new suppliers entering my chain, and maintain an up-to-date compliance posture." |
| **Current state** | Spreadsheets tracking which suppliers were assessed when, manual calendar reminders to re-assess, scrambling before audit dates. |
| **Canopex today** | ✅ History panel showing all previous runs. ✅ Can resume/reopen any previous run. |
| **Gap 1** | 🔴 **No compliance dashboard.** No single view showing: total parcels assessed, % compliant, last assessment date per parcel, parcels due for re-assessment, parcels with alerts since last check. |
| **Gap 2** | 🟡 **No scheduled re-monitoring for EUDR.** Monitoring/alerts exist (#310) but aren't wired into the EUDR workflow. The officer should be able to say "re-assess all my parcels quarterly" and get notified if anything changes. |
| **Gap 3** | 🟡 **No supplier lifecycle tracking.** When a supplier is added or removed from the chain, there's no way to mark that transition. The system treats parcels as anonymous geometries, not as linked to specific supplier relationships. |
| **Priority** | Gap 1 is HIGH. Gap 2-3 are MEDIUM. |

### J8 — Defend Against Audit / Inspection

| Aspect | Detail |
| ------ | ------ |
| **Job** | "An EU authority or auditor requests evidence of our due diligence. I need to produce timestamped, reproducible, defensible records showing what we checked, when, with what methodology, and what we concluded." |
| **Current state** | Consultant reports, internal memos, GFW screenshots saved in a folder. Often disorganized and hard to reproduce. |
| **Canopex today** | ✅ Timestamped pipeline runs with instance IDs. ✅ Scene provenance (satellite scene IDs for reproducibility). ✅ Methodology page documenting the assessment approach. ✅ Algorithmic determination with confidence scoring and evidence breakdown. ✅ 5+ data sources for corroboration. |
| **Gap 1** | 🟡 **No immutable audit log.** There's no tamper-evident record of "user X ran assessment Y on date Z, which produced determination W." The enrichment manifest is stored in blob storage, but there's no separate audit log that an auditor could independently verify wasn't modified after the fact. |
| **Gap 2** | 🟡 **No data provenance chain.** The PDF shows scene IDs but doesn't link to the raw data. An auditor wanting to verify the analysis can't trace from "determination: compliant" back through "NDVI computed from scene X" to "scene X downloaded from Planetary Computer at timestamp T." |
| **Gap 3** | 🟢 **No methodology versioning.** If we update the determination algorithm, old assessments were run under a different version. There's no record of which algorithm version produced which determination. |
| **Priority** | Gaps 1-2 are MEDIUM (important for credibility but not blocking sales). Gap 3 is LOW. |

### J9 — Collaborate with Team & Stakeholders

| Aspect | Detail |
| ------ | ------ |
| **Job** | "Multiple people are involved: I manage the process, my analyst reviews evidence, my legal team validates the statement, my supplier manager communicates with flagged suppliers. We need to work together." |
| **Current state** | Email chains, shared drives, meetings. No shared workspace. |
| **Canopex today** | ✅ Org model with owner + members. ✅ Email invites for team members. ✅ Shared pipeline runs within an org. |
| **Gap 1** | 🟡 **No role-based access.** All org members have the same permissions. The analyst who reviews evidence and the finance person who manages billing see the same UI. (Not critical for small teams, but matters as orgs scale.) |
| **Gap 2** | 🟡 **No shareable analysis links.** If I want to share a specific assessment with my legal team or an external auditor, I can't send them a link. They'd need to be org members and find the run in history. |
| **Gap 3** | 🟢 **No comments/discussion on runs.** Team members can't leave notes on a run like "Legal approved this batch" or "Supplier X is being investigated." |
| **Priority** | Gap 2 is MEDIUM (common ask). Gaps 1 and 3 are LOW. |

### J10 — Manage Billing & Cost

| Aspect | Detail |
| ------ | ------ |
| **Job** | "I need to know what this costs, manage my subscription, understand per-parcel billing, and get invoices for my finance team." |
| **Current state** | N/A — this is SaaS-specific. |
| **Canopex today** | ✅ Free EUDR pilot with org-pool monthly quotas. ✅ Local shadow overage estimate for the proposed 10-parcel tariff inclusion and graduated rates; it excludes the proposed £49 monthly base. ✅ No payment method, subscription, invoice, or collection during the pilot. |
| **Gap 1** | 🟡 **No cost estimator in the UI.** Before running an assessment with 50 parcels, the officer should see "This will use 50 parcel credits, estimated cost: £X." The preflight panel shows parcel count but not cost. |
| **Gap 2** | 🟡 **No usage dashboard.** "How many parcels have I assessed this month? What's my bill so far? Am I approaching a volume tier break?" |
| **Gap 3** | 🟢 **No annual billing option.** Enterprise customers prefer annual contracts with upfront payment for budget certainty. |
| **Priority** | Gap 1 is MEDIUM (reduces billing surprises). Gaps 2-3 are LOW. |

---

## User Journey Maps

### Journey A — First-Time Compliance Officer (Evaluation)

```text
Trigger: "EUDR deadline is approaching. My boss says we need a tool."

1. DISCOVER
   Google: "EUDR satellite deforestation tool"
   → Finds canopex.io landing page
   → Reads: "Satellite evidence for EUDR due diligence"
   → Clicks "Start Free" → /eudr/

2. ORIENT
   → Signs in (Entra External ID / CIAM bearer authentication)
   → Sees first-run experience with checklist
   → Reads methodology page (linked from first-run)
   → Has free pilot access within the organisation's monthly parcel quota; shadow price estimates are not charged

3. TEST WITH KNOWN DATA
   → Has a KML from Google Earth with 3 test plots
     (or pastes decimal name, lat, lon rows and converts to KML)
   → Uploads KML → watches pipeline progress
   → Pipeline: parse → acquire → fulfil → enrich → determination
   → ~5 min for 3 parcels

4. EVALUATE EVIDENCE
   → Reviews per-parcel screening, flags and unavailable evidence
   → Reviews NDVI time series, change detection, land cover layers
   → Clicks "AI Analysis" → reads plain-English interpretation
   → Downloads EUDR PDF → shows to legal team / boss

5. DECIDE
   → Validates evidence quality and parcel workflow with the team
   → Reviews the shadow estimate; no payment or invoice is created during the pilot
   → Shares feedback on quota, tariff assumptions, and corporate invoicing needs

   EXIT CRITERIA: Repeatable assessment workflow and validated pricing assumptions

   ⚠ RISK POINTS:
   - Step 3: general supplier files still need mapping/validation
   - Step 4: verify saved notes/reviews and investigation quality
   - Step 5: no paid subscription or invoice workflow is available in the pilot
```

### Journey B — Ongoing Compliance Manager (200+ parcels)

```text
Trigger: "We have 200 supplier plots to assess quarterly."

1. PREPARE DATA
   → Collects coordinates from suppliers (CSV, Excel)
   → Paste supported decimal-coordinate rows, convert, review KML preflight
   → GAP: arbitrary file/column mapping and larger-batch acceptance
   → Uploads KML with all 200 parcels

2. RUN ASSESSMENT
   → Queues due diligence → pipeline processes all parcels
   → Progressive delivery: see results as each parcel completes
   → ~30-60 min for 200 parcels

3. TRIAGE RESULTS
   → Existing organisation counts and cross-run per-parcel CSV
   → GAP: detailed supplier-risk sorting and complete portfolio outcomes
   → Must scroll through the evidence panel for each parcel
   → 180 compliant, 15 flagged, 5 failed (hypothetical)

4. INVESTIGATE FLAGGED PARCELS
   → Review screening flags, evidence and saved reviewer assessments
   → GAP: No before/after comparison view
   → Add parcel notes and a reasoned reviewer override where justified
   → Verify save/reload, reversion history and export inclusion
   → Must manually review each flagged parcel in the evidence panel

5. EXPORT & FILE
   → Downloads EUDR PDF for compliant parcels
   → Cross-run CSV is available, bounded to recent run records
   → GAP: complete aggregate outcome report across all 200 parcels
   → GAP: No "compliance summary" for board/legal
   → Must manually compile results

6. QUARTERLY RE-ASSESSMENT
   → GAP: No scheduled re-monitoring
   → GAP: No "last assessed" tracking per parcel
   → Must remember to re-upload and re-run quarterly

   ⚠ FRICTION POINTS:
   - Steps 1 & 3 are the biggest pain for scale users
   - The product works parcel-by-parcel; the job is portfolio-level
```

### Journey C — Audit Consultancy (Assessing on Behalf of Clients)

```text
Trigger: "Client X needs EUDR compliance evidence for 50 plots by Friday."

1. RECEIVE CLIENT DATA
   → Client sends Excel with supplier coordinates
   → Paste supported coordinate rows and convert to KML; validate geometry
   → May need to create separate orgs per client for data isolation
   → GAP: No multi-org management for consultancy use case

2. RUN ASSESSMENT
   → Same as Journey B — upload, queue, wait

3. REVIEW & ANNOTATE
   → Must add professional interpretation beyond the AI narrative
   → Add parcel notes/reviewer assessment; verify persistence and export
   → GAP: No consultancy-branded report template
   → Must manually edit the PDF or write a cover report

4. DELIVER TO CLIENT
   → GAP: No shareable analysis links
   → Must download PDF and email it
   → Client can't independently verify the assessment

5. BILL CLIENT
   → Consultancy bills client for assessment (£X per parcel)
   → Internal cost: Canopex subscription + metered parcels
   → GAP: No per-client cost tracking for consultancy billing

   ⚠ FRICTION POINTS:
   - Multi-client data isolation
   - Need professional/white-label output
   - Client needs independent verification
```

---

## Gap Priority Matrix

The grouping and stage columns below are retained research context, not a current
queue or delivery-status declaration. Use the current implementation inventory
above before opening work; the live board alone orders the backlog.

### 🔴 High Priority — Blocks Core EUDR Workflow

| Gap | Journey | Description | Effort | Stage |
| --- | ------- | ----------- | ------ | ----- |
| **CSV/coordinate paste in UI** | J2, A, B, C | Paste/conversion exists; remaining work is general file ingestion, mapping and end-to-end acceptance, not rebuilding the UI or auto-submitting without preflight. | Medium | 3.x |
| **Supplier portfolio dashboard** | J3, J7, B | Organisation counts exist; detailed supplier-risk inventory, sorting and completeness remain gaps. | High | 3.x |
| **Flagged-parcel investigation workflow** | J5, A, B | When determination = flagged: zoom to area of concern, before/after imagery, add notes, override with reason. | High | 3.x |

### 🟡 Medium Priority — Improves Quality of Life

| Gap | Journey | Description | Effort | Stage |
| --- | ------- | ----------- | ------ | ----- |
| **Due diligence statement (DDS) export** (#1384) | J6 | Draft JSON export exists; review-quality, field-completeness and browser-flow acceptance remain separate from export generation and TRACES submission. | Medium | 3.x |
| **HS/CN commodity code tracking** (#1384) | J6 | Commodity normalization supplies code candidates in the draft; applicability/completeness and per-plot requirements still need operator review. | Low | 3.x |
| Before/after comparison view | J5 | Side-by-side or slider view of pre/post-2020 imagery | Medium | 3.x |
| Annotation/notes per parcel | J5, J8, J9 | Implemented; verify persistence, failure recovery and selected export completeness. | Medium | 3.x |
| Human override of determination | J5 | Implemented reasoned review/reversion; verify history without treating an override as legal certification. | Low | 3.x |
| PDF with imagery (#647) | J6 | Embed satellite imagery tiles in the audit PDF | Medium | 3.x |
| Aggregated compliance report | J6, J7 | Bounded cross-run per-parcel CSV exists; complete aggregate outcome reporting remains a gap. | Medium | 3.x |
| Cost estimator in preflight | J10 | Show estimated cost before queueing | Low | 2D |
| Usage dashboard | J10 | Monthly usage, spend, approaching tier breaks | Medium | 3.x |
| Scheduled EUDR re-monitoring | J7 | Auto re-assess parcels on a cadence (monthly/quarterly) | Medium | 3.x |
| Shareable analysis links | J9 | Public or auth-gated link to a specific run | Medium | 3.x |
| DMS/UTM coordinate support | J2 | Accept coordinates in DMS, UTM, not just decimal degrees | Low | 3.x |
| Supplier data template | J2 | Downloadable Excel/CSV template for suppliers to fill in | Low | 3.x |
| Country-risk auto-flagging | J3 | Auto-flag parcels in EU high-risk countries | Low | 3.x |
| Commodity tracking per parcel | J3 | Tag parcels with commodity type for EUDR filtering | Low | 3.x |
| Immutable audit log | J8 | Tamper-evident log of assessments for auditors | Medium | 4.x |

### 🟢 Low Priority — Future / Nice-to-Have

| Gap | Journey | Description | Effort | Stage |
| --- | ------- | ----------- | ------ | ----- |
| Direct TRACES NT API submission (#1385, watch) | J6 | One-click DDS submission (not just export) — requires EU economic-operator registration, EU Login, and legal review of submitting a legally-binding declaration on a customer's behalf. Confirmed live/not blocked (§8.8) but deliberately deferred: high liability, no customer request yet. | High | 5.x |
| ERP integration (SAP/Dynamics/Odoo) (#1386, watch) | — | Native connectors for enterprise/large-trader customers, per TraceX competitive comparison (§8.8). No customer signal yet. | High | 5.x |
| SSO/SAML for Enterprise tier | J9 | Already implied by the published Enterprise pricing tier; not built. | Medium | 4.x |
| Methodology versioning | J8 | Record which algorithm version produced each determination | Low | 4.x |
| Role-based access within org | J9 | Viewer/analyst/admin roles | Medium | 4.x |
| Multi-org for consultancies | C | Manage multiple client orgs from one account | High | 4.x |
| White-label/branded reports | C | Consultancy branding on PDF exports | Medium | 4.x |
| Annual billing | J10 | Upfront annual payment for enterprise budget certainty | Low | 3.x |
| Shapefile/GeoJSON upload | J2 | Accept .shp or .geojson in addition to KML/KMZ | Medium | 3.x |
| Per-parcel assessment history | J4 | Time-series of determinations for the same parcel | Medium | 4.x |
| Data provenance chain | J8 | Full traceability from determination → NDVI → scene → download | High | 5.x |

---

## Recommended Next Steps

These dated recommendations are not assignments or an instruction to rebuild
implemented features. Reconcile each with the inventory and linked issue before
planning; no stage, priority or ordering change is made here.

### Immediate (pre-revenue, Stage 2D/3.x)

1. **CSV/coordinate paste UI** — Already wired through the Paste Coordinates
   tab and `/api/convert-coordinates`. Verify the signed-in conversion →
   preflight → submission journey; distinguish this from general file ingestion.

2. **Cost estimator in preflight** — The preflight panel already shows
   parcel count. Add a line: "Estimated cost: X parcels × £3 = £Y
   (included in your plan: Z remaining)". Low effort, reduces billing
   surprises.

3. **Flagged-parcel quick-review** — When a parcel is flagged, show the
   specific flag reasons prominently and link to the relevant evidence
   layer. Not a full investigation workflow, but enough to understand
   *why* it was flagged without digging through raw data.

   ### Near-Term (Stage 3.x — first paying customers)

4. **Supplier portfolio dashboard** — A new `/eudr/portfolio/` page (or
   section within `/eudr/`) showing all assessed parcels across all
   runs. Columns: parcel name, commodity, last assessed, determination,
   confidence, flags. Sortable/filterable. Aggregated stats at top
   (total assessed, % compliant, parcels due for re-assessment).

5. **Before/after comparison** — Side-by-side imagery viewer for any
   parcel, showing nearest-to-2020 image vs latest image. Essential for
   flagged parcels where the officer needs to visually verify.

6. **Annotation & override** — Existing notes and reasoned reviewer revisions
   need end-to-end persistence/export acceptance, not duplicate implementation.

7. **Aggregated compliance report** — Build on the existing bounded per-parcel
   summary CSV; complete outcome totals and portfolio completeness are separate
   from exporting available recent-run rows.

   ### Medium-Term (Stage 4.x — scaling)

8. **Batch operations** (#588) — Upload folder of KMLs or large CSV,
   assess all in parallel.

9. **Scheduled re-monitoring** — Auto-re-assess parcels on a cadence
   with change alerts.

10. **Shareable analysis links** — Public or auth-gated permalink to a
    specific assessment for external auditors or clients.

---

## Mapping to Existing Issues

| Gap | Existing Issue | Notes |
| --- | ------------- | ----- |
| CSV upload in frontend | — | Paste/conversion exists; scope any remaining file-ingestion gap before creating an issue. |
| Portfolio dashboard | — | Counts exist; scope detailed supplier-risk gaps before opening work. |
| Flagged-parcel investigation | — | New issue needed |
| Before/after comparison | — | New issue needed |
| Annotation/notes | — | Implemented; remaining acceptance is described above. |
| Human override | — | Implemented; remaining acceptance is described above. |
| PDF with imagery | #647 | Already tracked |
| Aggregated compliance report | — | Bounded per-parcel CSV exists; scope complete outcome reporting separately. |
| Cost estimator | — | New issue needed |
| Batch operations | #588 | Stage 4.1 |
| Scheduled re-monitoring | #310 | Stage 3.1 (implemented, needs EUDR wiring) |
| Shareable links | 3.8 in roadmap | No issue yet |
| Country-risk flagging | — | New issue needed |
| Commodity tracking / DDS export | #1384 | Draft export/code candidates implemented; completeness, review and submission remain distinct. |
| Direct TRACES NT submission | #1385 | New — watch item, deferred pending legal review |
| ERP integration | #1386 | New — watch item, no customer signal yet |
| Supplier coordination (task-tracking vs ingestion) | #1383 | New — watch item, see PERSONA_DEEP_DIVE.md §8.8 |
| Supplier data template | — | New issue needed |
