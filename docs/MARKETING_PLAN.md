# Canopex — Go-to-Market & Marketing Plan

> **Historical proposal — superseded as launch policy (reviewed 2026-12-16):**
> The original 2026-04-02 plan is retained as research and launch-copy history,
> not an implementation backlog. Its conservation launch, trial/tier pricing
> and readiness claims are not current policy. See [Roadmap — Direction](ROADMAP.md#direction)
> for the EUDR-first product and per-org commercial direction,
> [EUDR User Journeys](EUDR_USER_JOURNEYS.md#current-implementation-inventory)
> for the current capability inventory, and
> [Operations Runbook — Workflow Evidence](OPERATIONS_RUNBOOK.md#workflow-evidence)
> for release proof. No marketing claim below certifies legal compliance or
> a measured turnaround time.

**Date:** 2 April 2026
**Status:** Draft — actionable plan
**Brand transition:** Complete — all user-facing references now use Canopex
**Target launch state:** Revenue-ready SaaS with credible market presence

---

## Table of Contents

1. [The Problem We Solve (Distinct & Real)](#1-the-problem-we-solve)
2. [Positioning & Pitch](#2-positioning--pitch)
3. [Competitive Landscape Summary](#3-competitive-landscape-summary)
4. [Business Model](#4-business-model)
5. [What to Buy (Domains, Accounts, Tools)](#5-what-to-buy)
6. [What to Set Up (Brand Infrastructure)](#6-what-to-set-up)
7. [What to Post (Content Plan)](#7-what-to-post)
8. [What to Do (Launch Sequence)](#8-what-to-do)
9. [Metrics & Milestones](#9-metrics--milestones)

---

## 1. The Problem We Solve

### The real, distinct problem

**Thousands of organisations are legally required (EUDR) or mission-compelled
(conservation) to prove that specific land areas haven't been deforested — and
the only options are either free-but-complex dev tools (GEE, QGIS) or
enterprise-priced platforms (Planet at £2,700+/yr, GFW Pro with account request
gates, consultancies at £10K+ per engagement).**

There is nothing in the middle: a self-serve, no-code tool that takes a land
boundary and returns an auditable, AI-analysed evidence report for under £50/mo.

### Why this problem exists now

1. **EUDR enforcement is live.** Large operators since Dec 2025, SMEs from June
   2026. ~3,000+ large EU operators + tens of thousands of SMEs must produce
   geolocation-based deforestation-free evidence for every commodity shipment.
   Fines: 4% of EU-wide turnover.

2. **Free tools don't produce evidence.** GFW shows global dashboards — you
   can't export a per-site audit report. GEE requires JavaScript/Python and a
   commercial licence for paid work. QGIS requires a GIS degree and days of
   manual work.

3. **Commercial tools are gatekept.** Planet requires sales calls and £2,700+/yr.
   GFW Pro requires an account application (weeks). Consultancies charge
   £10K–50K per engagement.

4. **The gap is £0 → £2,700/yr.** Between "free but only for coders" and
   "enterprise sales call required," nobody serves the mid-market professional
   who just wants satellite evidence for their specific sites.

### Who has this problem

| Persona | Size of market | Urgency | Willingness to pay |
|---------|---------------|---------|-------------------|
| **EUDR compliance officers** at mid-sized EU importers (cocoa, coffee, palm oil, soy, wood, rubber, cattle) | ~3,000 large operators + tens of thousands of SMEs | **Critical** — regulatory deadline, 4% of turnover fines | Very high — compliance budgets |
| **ESG consultancies** doing EUDR audits for clients | ~500–2,000 firms in EU/UK | **High** — client demand surging | High — billable per engagement |
| **Conservation NGOs** monitoring protected areas | ~5,000–10,000 organisations globally | **Ongoing** — mission-critical | Medium — budget-constrained but desperate for efficiency |
| **Agricultural advisors / crop insurers** assessing land | Thousands of firms | **Seasonal** — event-driven | Medium — ROI-driven |

---

## 2. Positioning & Pitch

### Hero positioning

> **Canopex — Automated satellite evidence for conservation and compliance.**

### Tagline

> **From boundary to evidence in 5 minutes.**

### One-paragraph pitch

Canopex turns any land boundary into an auditable satellite analysis — NDVI
vegetation trends, weather correlation, land cover classification, and
AI-generated narrative — in minutes, not weeks. Upload a KML from Google Earth,
get an evidence report you can attach to an EUDR filing, a donor report, or an
enforcement case. No coding. No GIS degree. No consultancy. Starting at £19/mo.

### The 30-second version (for LinkedIn, conversations, pitches)

> "If you need to prove a piece of land hasn't been deforested — for EUDR
> compliance, a conservation report, or an insurance claim — your options today
> are learning to code satellite imagery analysis, paying a consultancy £10K+,
> or using enterprise platforms that take weeks to access. Canopex does it in 5
> minutes from a KML upload for £19/mo. Upload your boundary, get AI-analysed
> satellite evidence with weather correlation and exportable reports."

### Competitive wedges (use in comparisons, ads, SEO)

| vs. Competitor | Key message |
|----------------|-------------|
| vs. **GFW** | "GFW shows global dashboards. Canopex produces per-site evidence reports for *your* specific locations." |
| vs. **GEE** | "Same Sentinel-2 data, no coding required. And no commercial licence needed for paid work." |
| vs. **Consultancies** | "5 minutes and £19/mo, not 8 weeks and £10K." |
| vs. **Planet** | "Free Sentinel-2 analysis for £19/mo vs. £2,700+/yr for daily imagery you still have to process yourself." |
| vs. **QGIS/manual** | "What used to take a full day per site now takes 5 minutes with AI interpretation." |

---

## 3. Competitive Landscape Summary

### Direct competitors (satellite + compliance/conservation)

| Competitor | What they do | Price | Weakness for our personas |
|-----------|-------------|-------|--------------------------|
| **Global Forest Watch (Free)** | Global deforestation dashboards, GLAD/RADD alerts | Free | No per-site custom analysis, no weather, no AI narrative, no exportable evidence reports |
| **GFW Pro** | Per-location analysis for enterprises, commodity risk | Free 5K MLAs/yr, then consumption-based ($20K+/yr tiers) | Account-request gated (not self-serve), deforestation only, enterprise-only pricing |
| **Sylva.earth** | Satellite + AI deforestation prediction, supply chain intel | Unknown (VC-backed) | Direct competitor — but requires demo/sales process, not self-serve |
| **Google Earth Engine** | 80+ PB geospatial data, any analysis via code | Free for research; commercial licence required for paid work | Requires JavaScript/Python proficiency; commercial licence for ESG/consultancy work |
| **Planet / Sentinel Hub** | High-res daily imagery (3.7m), now merged | £2,700–9,650/yr | Sells imagery, not analysis; requires GIS expertise to process |
| **Terrascope** | Carbon management SaaS (Scope 1–3) | Enterprise SaaS | Carbon accounting, not satellite evidence — different product category |
| **Trase** | Supply chain commodity flow mapping | Free (research/NGO) | Maps trade flows, not per-site satellite analysis |

### Indirect competitors

| Competitor | Overlap |
|-----------|---------|
| **QGIS + manual workflow** | The default — free but 50–100x slower |
| **Environmental consultancies** (ERM, WSP, Ramboll, boutiques) | Trusted but 1000x more expensive and weeks slower |
| **SkyFi** | Imagery marketplace ($25+/order) — sells raw imagery, not analysis |

### Where Canopex wins

1. **Self-serve.** No sales calls, no account applications. Sign up → upload → results.
2. **No code, no GIS.** KML upload is the entire interface.
3. **AI-analysed evidence.** Not raw data — a narrative explaining *what* changed and *why*.
4. **Weather + vegetation integrated.** "Was this cleared by humans or killed by drought?"
5. **Accessible price.** £19–149/mo vs. £2,700+/yr or £10K+ consultancy.
6. **No commercial licence restrictions.** Use for any purpose — NGO, commercial, government.

---

## 4. Business Model

### Revenue model: tiered SaaS subscriptions

| Tier | Monthly price | AOI limit | Key capabilities | Target persona |
|------|--------------|-----------|-----------------|---------------|
| **Free** | £0 | 5 runs / 5 AOIs | Basic analysis, no AI, no export, 30-day retention | Tyre-kickers, students, researchers evaluating |
| **Starter** | £19 | 15 runs / 15 AOIs | AI insights, export (PDF/CSV/GeoJSON), 60-day retention | Individual conservation analysts, small NGOs |
| **Pro** | £49 | 50 runs / 50 AOIs | Everything in Starter + monthly temporal cadence, 90-day retention | Active conservation programmes, ESG consultants |
| **Team** | £149 | 200 runs / 200 AOIs | Everything in Pro + API access, 365-day retention, 10x concurrency | ESG consultancies, compliance teams, ag insurers |
| **Enterprise** | Custom | Unlimited | Custom SLA, SSO/SAML, white-label, dedicated support | Large commodity traders, financial institutions |

### Why this model works

- **EUDR compliance officers** need 50–500 site assessments. Pro (£49, 50 AOIs)
  or Team (£149, 200 AOIs) covers most. Compare: consultancy at £200+/site.
- **Conservation NGOs** need 5–15 sites monitored monthly. Starter (£19, 15
  AOIs) is perfect and below their discretionary spend threshold (~£100/mo).
- **Overage pricing** (£1.50/AOI on Starter, £0.80 on Pro, £0.50 on Team) means
  burst usage doesn't require tier upgrade.
- **Free tier** is the conversion funnel — 5 runs lets them prove value before
  paying.

### Unit economics (target)

| Metric | Target |
|--------|--------|
| Free → Starter conversion | 8–12% |
| Starter → Pro upgrade | 20–30% within 3 months |
| Monthly churn (paid) | < 5% |
| Average revenue per user (ARPU) | £45–60/mo |
| CAC (organic/content-led) | < £50 |
| LTV (12-month) | £400–600 |
| LTV:CAC ratio | > 8:1 |

### Revenue targets

| Month | MRR target | Paid users (est.) |
|-------|-----------|------------------|
| Month 1 | £0–100 | 2–5 (friends, early testers) |
| Month 3 | £300–800 | 10–25 |
| Month 6 | £1,500–3,000 | 40–80 |
| Month 12 | £5,000–10,000 | 120–250 |

---

## 5. What to Buy

### Immediate (before launch — budget ~£200–400)

| Item | Where | Est. cost | Priority |
|------|-------|-----------|----------|
| **canopex.io** domain | Namecheap / Cloudflare Registrar | £8–15/yr | **Critical** — primary product domain |
| **canopex.ai** domain | Namecheap / nic.ai | £50–80/yr | **High** — AI positioning, prevent squatting |
| **canopex.earth** domain | Namecheap / Cloudflare | £15–30/yr | **High** — strong semantic fit for environmental brand |
| **canopex.app** domain | Google Domains / Cloudflare | £12–15/yr | **Medium** — reserve |
| **canopex.dev** domain | Google Domains / Cloudflare | £12–15/yr | **Low** — developer audience later |
| **canopex.co** domain | Namecheap | £8–15/yr | **Medium** — common for startups |
| Google Workspace (canopex.io) | Google | £5/mo | **High** — hello@, support@, professional email |
| **SSL/DNS** (Cloudflare) | Cloudflare | Free | **Critical** — already using? Route DNS through CF |

### Accounts to create (free)

| Account | Purpose |
|---------|---------|
| **GitHub org: canopex** | Package namespace, open-source presence |
| **LinkedIn company page** | Primary B2B marketing channel |
| **Twitter/X: @canopex_io** or **@canopex** | Industry presence, share insights |
| **YouTube: Canopex** | Demo videos, walkthroughs, webinars |
| **Product Hunt** | Launch day listing |
| **Hacker News** | Launch day "Show HN" post |
| **Google Search Console** | SEO monitoring from day 1 |
| **Google Analytics 4** | Traffic analytics |
| **Plausible Analytics** (alternative) | Privacy-first analytics (resonates with conservation audience) |
| **Mailchimp / Buttondown** | Newsletter — launch announcements + EUDR insights |
| **Stripe** | Already set up — just needs Canopex branding |

### Defer (after traction — budget TBD)

| Item | When | Est. cost |
|------|------|-----------|
| Trademark filing (UK IPO, Class 9/42) | After 3 months of trading under the name | £170–270 (self-file) or £500–1,000 (attorney) |
| EU trademark (EUIPO, Class 9/42) | After UK filing | €850 (self-file) |
| canopex.com acquisition | If/when RXI Group (Australia) willing to sell | £500–5,000 (negotiation) |
| Paid LinkedIn ads | After organic content proves messaging | £500–1,000/mo |
| Conference booth/sponsorship | After 50+ paying users | £1,000–5,000 per event |

---

## 6. What to Set Up

### Brand identity (do this first)

| Task | Detail |
|------|--------|
| **Logo** | Commission on Fiverr/99designs, or generate with Midjourney. Brief: forest canopy from above, geometric/modern, works at 16px favicon size. Colours: deep green (#1B4332) + white + accent teal (#2D6A4F). |
| **Brand colours** | Primary: forest green (#1B4332). Secondary: teal (#2D6A4F). Accent: warm amber (#E9C46A). Background: off-white (#FAFAF5). Text: charcoal (#2D3436). |
| **Typography** | Inter or DM Sans (clean, modern, free). |
| **Favicon** | Simplified mark from logo — canopy leaf or geometric "C". |
| **Open Graph image** | 1200×630 branded card: "Canopex — Automated satellite evidence for conservation and compliance" with satellite imagery background. |
| **Email signature** | Name, title, canopex.io, LinkedIn, one-line pitch. |

### Website (canopex.io)

**Structure — 6 pages minimum:**

| Page | Purpose | Key content |
|------|---------|-------------|
| **Homepage** | Hero → demo → pricing → social proof | "From boundary to evidence in 5 minutes" + live demo button + pricing cards |
| **How it works** | Visual pipeline explanation | 3-step flow: Upload KML → Analyse → Export evidence. Animated/illustrated. |
| **Pricing** | Convert visitors to sign-ups | Tier comparison table. Emphasis on Free (try now) and Starter (£19/mo). FAQ: "What is an AOI?" "Do I need GIS skills?" |
| **/eudr** (landing page) | Capture EUDR search traffic | "Satellite evidence for EUDR due diligence." Pain (fines, complexity) → solution (upload → report) → CTA (try free). |
| **/conservation** (landing page) | Capture conservation search traffic | "Satellite evidence for protected area monitoring." Pain (manual GIS, time) → solution → CTA. |
| **Blog** | SEO + thought leadership | See content plan below. |
| **About** | Credibility | Team, mission, tech stack, data sources (Sentinel-2 / Copernicus, Planetary Computer). |
| **Docs / Help** | Self-serve support | KML creation guide, export formats, API reference (when available). |

### Technical setup

| Task | Detail |
|------|--------|
| **DNS routing** | Point canopex.io → Azure Static Web Apps (or Cloudflare Pages → Azure Functions) |
| **Rename product in codebase** | ✅ Done — all user-facing strings now say Canopex. Internal module names (`treesight/`) preserved. |
| **Update Stripe** | Product/plan names to "Canopex Starter", "Canopex Pro", etc. |
| **Auth provider** | SWA built-in Azure AD — no separate branding needed (login page is Microsoft-hosted). |
| **Redirect old domain** | `treesight.hrdcrprwn.com` → `canopex.io` with 301 |
| **Sitemap + robots.txt** | Submit to Google Search Console day 1. |
| **Structured data** | SoftwareApplication schema on homepage. FAQ schema on pricing page. |

---

## 7. What to Post

### Content strategy: "Evidence, not imagery"

**Core principle:** Every piece of content positions Canopex as the evidence
layer on top of satellite data. We don't sell satellite images (free via
Copernicus). We sell the transformation of raw data into actionable,
audit-ready evidence.

### Launch content (publish before or at launch)

| # | Title | Type | Channel | SEO target |
|---|-------|------|---------|------------|
| 1 | **"EUDR Compliance: How to Produce Deforestation-Free Evidence with Satellite Data"** | Blog (2,000 words) | Blog + LinkedIn + Newsletter | "EUDR compliance satellite", "deforestation-free evidence" |
| 2 | **"GFW vs Canopex: When You Need More Than Global Dashboards"** | Comparison post (1,500 words) | Blog | "Global Forest Watch alternative", "GFW custom analysis" |
| 3 | **"5-Minute Demo: From Google Earth KML to Satellite Evidence Report"** | Video (3–5 min) + blog | YouTube + Blog + LinkedIn | "KML satellite analysis", "satellite evidence report" |
| 4 | **"Why Google Earth Engine Isn't Free for Your ESG Work"** | Blog (1,500 words) | Blog + LinkedIn | "Google Earth Engine commercial licence", "GEE pricing" |
| 5 | **"The £19/mo Satellite Tool That Replaces a £10K Consultancy"** | LinkedIn post (short) | LinkedIn | — (engagement post, not SEO) |
| 6 | **"I Spent 6 Hours Doing NDVI Analysis in QGIS. Then I Tried This."** | Blog / LinkedIn article | LinkedIn + Blog | "NDVI analysis tool", "satellite analysis no coding" |

### Ongoing content cadence (post-launch)

| Frequency | Content type | Examples |
|-----------|-------------|---------|
| **2× per week** | LinkedIn posts | EUDR updates, satellite imagery insights, product tips, customer evidence examples (anonymised), industry news commentary |
| **1× per week** | Blog post | SEO-driven articles (see keyword targets below), how-to guides, regulatory explainers |
| **1× per month** | Video / webinar | Product demos, "How to do X with Canopex", EUDR Q&A sessions |
| **1× per month** | Newsletter | New features, EUDR regulatory updates, case study, featured analysis |

### SEO keyword targets (long-tail, achievable)

| Keyword cluster | Monthly search (est.) | Difficulty | Content to rank |
|----------------|----------------------|-----------|-----------------|
| "EUDR compliance tool" | 500–1,000 | Medium | /eudr landing page + blog posts |
| "satellite deforestation monitoring" | 1,000–2,500 | Medium-High | Blog posts + homepage |
| "NDVI analysis tool" / "NDVI analysis online" | 500–1,500 | Medium | Blog + /how-it-works |
| "Global Forest Watch alternative" | 100–500 | Low | Comparison blog post |
| "satellite analysis no coding" / "no code satellite" | 200–500 | Low | Blog + homepage |
| "KML satellite analysis" | 50–200 | Very low | Blog + docs |
| "deforestation-free evidence" | 100–500 | Low | /eudr + blog |
| "EUDR satellite evidence" | 100–300 | Low | /eudr landing page |
| "Google Earth Engine commercial licence" | 200–500 | Low | Blog post (GEE pricing) |
| "forest monitoring tool" | 500–1,000 | Medium | /conservation landing page |
| "Sentinel-2 analysis tool" | 200–500 | Low-Medium | Blog + /how-it-works |

### LinkedIn strategy (primary channel for B2B)

**Why LinkedIn:** Both personas (EUDR compliance officers and conservation
managers) are on LinkedIn. EUDR is a hot regulatory topic. Posts about EUDR get
high engagement in sustainability/compliance circles.

| Post type | Cadence | Example |
|-----------|---------|---------|
| **EUDR insight** | 2× week | "EUDR enforcement is 2 months away for SMEs. Here's what the regulation actually requires for geolocation evidence…" |
| **Product demo (screen recording)** | 1× week | 30-sec GIF: upload KML → see NDVI analysis → export PDF |
| **Before/after satellite image** | 1× week | Striking deforestation/reforestation image pair with analysis. (Use public domain / Copernicus data.) |
| **Industry commentary** | 1× week | React to EUDR news, GFW updates, conservation wins. Tag relevant orgs. |
| **Personal story** | 2× month | "I built this because…" / challenges / lessons. Founder content performs well on LinkedIn. |

### Community presence (free, high-leverage)

| Community | Action |
|-----------|--------|
| **r/gis** (Reddit) | Answer questions about satellite analysis, KML, NDVI. Link to Canopex when genuinely helpful. Don't spam. |
| **r/remotesensing** | Same — share insights, answer questions. |
| **r/conservation** | Share interesting satellite evidence (public data). Don't sell — build credibility. |
| **GIS StackExchange** | Answer satellite/NDVI questions and reference the tool in "alternatives" context. |
| **Conservation Slack communities** | Join relevant workspaces (WRI, Conservation Tech). Share the tool when appropriate. |
| **EUDR compliance forums / LinkedIn groups** | Post EUDR regulatory updates, position as knowledgeable on the evidence requirements. |
| **Hacker News** | "Show HN: I built a no-code satellite evidence tool for EUDR compliance" — one shot, make it count. |
| **Product Hunt** | Launch listing with demo video. Time it for a Tuesday/Wednesday morning. |

---

## 8. What to Do

### Phase 0: Brand Setup (Week 1–2)

| # | Task | Done? |
|---|------|-------|
| 0.1 | Confirm name: **Canopex** | Pending IP counsel |
| 0.2 | Register domains: canopex.io, .ai, .earth, .co, .app | |
| 0.3 | Create social accounts: LinkedIn, Twitter, YouTube, GitHub org | |
| 0.4 | Commission logo + brand kit (colours, typography, OG image) | |
| 0.5 | Set up Google Workspace (<hello@canopex.io>, <support@canopex.io>) | |
| 0.6 | Set up email newsletter (Buttondown or Mailchimp) | |
| 0.7 | ✅ Rename user-facing product strings from "TreeSight" to "Canopex" | Done |
| 0.8 | Update Stripe branding (plan names, receipts, checkout) | |
| 0.9 | ~~Update Entra CIAM login branding~~ — removed (SWA built-in auth, #495) | N/A |
| 0.10 | Configure DNS: canopex.io → Azure Static Web Apps | |
| 0.11 | Set up Google Search Console + Analytics | |
| 0.12 | Set up 301 redirect: treesight.hrdcrprwn.com → canopex.io | |

### Phase 1: Content Prep (Week 2–3)

| # | Task | Done? |
|---|------|-------|
| 1.1 | Write /eudr landing page copy | |
| 1.2 | Write /conservation landing page copy | |
| 1.3 | Update homepage hero: new positioning + tagline + demo CTA | |
| 1.4 | Write pricing page with FAQ | |
| 1.5 | Write "How it works" page with visual pipeline | |
| 1.6 | Record 3–5 min demo video (KML → analysis → export) | |
| 1.7 | Write launch blog post #1: EUDR compliance evidence | |
| 1.8 | Write launch blog post #2: GFW vs Canopex comparison | |
| 1.9 | Write launch blog post #3: GEE commercial licensing truth | |
| 1.10 | Prepare 10× LinkedIn posts in advance (drip over 2 weeks) | |
| 1.11 | Create launch newsletter email | |
| 1.12 | Create OG images for all pages | |

### Phase 2: Soft Launch (Week 3–4)

| # | Task | Done? |
|---|------|-------|
| 2.1 | Deploy site at canopex.io | |
| 2.2 | Submit sitemap to Google Search Console | |
| 2.3 | Share with 10–20 people for feedback (conservation contacts, sustainability people, GIS community friends) | |
| 2.4 | Fix any UX/copy issues from feedback | |
| 2.5 | Post launch announcement on personal LinkedIn | |
| 2.6 | Start LinkedIn content cadence (2× week) | |
| 2.7 | Email newsletter #1: "We're live" | |

### Phase 3: Public Launch (Week 4–5)

| # | Task | Done? |
|---|------|-------|
| 3.1 | Post "Show HN" on Hacker News | |
| 3.2 | Submit to Product Hunt | |
| 3.3 | Publish all 3 launch blog posts | |
| 3.4 | Cross-post EUDR article to LinkedIn as article | |
| 3.5 | Post demo video to YouTube + LinkedIn | |
| 3.6 | Share in r/gis, r/remotesensing, r/conservation (if appropriate per subreddit rules) | |
| 3.7 | Post in GIS/conservation Slack communities | |
| 3.8 | Begin answering GIS/EUDR questions on Reddit + StackExchange | |

### Phase 4: Growth (Month 2–3)

| # | Task | Done? |
|---|------|-------|
| 4.1 | Publish 1 blog post per week (SEO-driven) | |
| 4.2 | Maintain 2× weekly LinkedIn posts | |
| 4.3 | Record monthly webinar: "EUDR Evidence 101 with Canopex" | |
| 4.4 | Start newsletter cadence (monthly) | |
| 4.5 | Reach out to 5–10 conservation NGOs directly (personal email, not spam — offer free Pro trial) | |
| 4.6 | Reach out to 5–10 ESG consultancies (same approach) | |
| 4.7 | Collect first testimonials / case studies | |
| 4.8 | Submit to relevant SaaS directories (G2, Capterra, sustainability tool lists) | |
| 4.9 | Evaluate LinkedIn Ads (budget £500 test — target: "sustainability manager", "EUDR", "ESG analyst" job titles) | |
| 4.10 | Guest post on a conservation/sustainability blog | |

### Phase 5: Credibility (Month 3–6)

| # | Task | Done? |
|---|------|-------|
| 5.1 | Publish 3+ case studies (anonymised if needed) | |
| 5.2 | Apply to present at a relevant conference (FOSS4G, sustainability conf, EUDR webinar) | |
| 5.3 | File UK trademark (Class 9: software, Class 42: SaaS) | |
| 5.4 | Create "For GEE Users" migration/comparison page | |
| 5.5 | Create API documentation portal (once Team tier selling) | |
| 5.6 | Start partnership outreach: integrations with compliance platforms, ESG reporting tools | |

---

## 9. Metrics & Milestones

### Key metrics to track from day 1

| Metric | Tool | Target (month 1) | Target (month 6) |
|--------|------|-------------------|-------------------|
| Website visitors | GA4 / Plausible | 500–1,000 | 5,000–10,000 |
| Free sign-ups | Stripe / Cosmos | 20–50 | 200–500 |
| Free → Starter conversion | Stripe | 5–8% | 8–12% |
| Paid subscribers | Stripe | 2–5 | 40–80 |
| MRR | Stripe | £50–100 | £1,500–3,000 |
| LinkedIn followers | LinkedIn | 100–300 | 1,000–2,000 |
| Blog sessions | GA4 | 200–500 | 3,000–5,000 |
| Demo completions | App logs | 30–80 | 300–600 |
| NPS (paid users) | Email survey | Establish baseline | > 40 |

### Milestone gates (go/no-go decisions)

| Milestone | Timing | Gate |
|-----------|--------|------|
| **First paying customer** | Within 2 weeks of public launch | If no paid user in 4 weeks: revisit positioning + pricing |
| **10 paid users** | Month 2 | If < 5: user research (are we solving the right problem?) |
| **£1,000 MRR** | Month 4–6 | If < £500 by month 6: evaluate pivot to pure EUDR focus or different ICP |
| **First enterprise lead** | Month 3–6 | Validates Team/Enterprise tier |
| **50 paid users** | Month 6–9 | Validates product-market fit |

---

## Appendix A: Launch Day Copywriting Templates

### Product Hunt tagline
>
> "Upload a land boundary, get AI-analysed satellite evidence in 5 minutes"

### Hacker News "Show HN" title
>
> "Show HN: Canopex – No-code satellite evidence for EUDR compliance and conservation"

### Twitter/X launch tweet
>
> "We just launched Canopex — automated satellite evidence for conservation
> & compliance. Upload a KML from Google Earth → get NDVI analysis, weather
> correlation, and an AI evidence report in 5 minutes. No coding. No GIS
> degree. Free tier available. 🌍 canopex.io"

### LinkedIn launch post
>
> I've been building something for the past [X] months and it's finally live.
>
> **The problem:** If you need to prove a piece of land hasn't been deforested
> — for EUDR, a conservation report, or an insurance assessment — your options
> are: learn Python, pay a consultancy £10K+, or wait weeks for enterprise
> platform access.
>
> **Canopex** changes that.
>
> Upload a KML boundary from Google Earth → get satellite evidence in 5
> minutes: NDVI trends, weather correlation, land cover analysis, and an
> AI-generated report you can attach to compliance filings or donor reports.
>
> No coding. No GIS experience. Starting at £19/mo.
>
> Who it's for:
>
> - EUDR compliance officers (SME deadline: June 2026)
> - Conservation programme managers monitoring protected areas
> - ESG consultancies doing supply chain due diligence
>
> Free tier available — try it now: canopex.io
>
> I'd love feedback from anyone in conservation, sustainability, or
> compliance. What am I missing? What would make this essential for your work?
>
> #EUDR #Sustainability #Conservation #SatelliteImagery #RemoteSensing

### Email subject lines (newsletter)

- "Canopex is live — satellite evidence in 5 minutes"
- "EUDR enforcement in 60 days: are your supply chain plots covered?"
- "The EUDR evidence gap (and how to close it for £19/mo)"

---

## Appendix B: Competitor Quick-Reference Card

### Things competitors can't easily replicate

1. **Integrated weather correlation** — nobody else auto-correlates NDVI with
   temperature, precipitation, and drought indices to distinguish human clearing
   from climate stress.

2. **AI narrative generation** — nobody else produces plain-English evidence
   explaining satellite data for non-technical users.

3. **KML-first no-code workflow** — the format Google Earth Pro users already
   have. No other tool starts from KML.

4. **Self-serve + mid-market pricing** — the £19–149/mo band is unoccupied.
   Everything is either free-but-complex or enterprise-priced.

5. **No licensing restrictions** — GEE requires commercial licence for paid
   work. We have none.

---

## Appendix C: EUDR Regulatory Context (For Content)

Key facts for EUDR content marketing:

- **What:** EU Regulation 2023/1115 on deforestation-free products.
- **Who:** Any operator or trader placing cattle, cocoa, coffee, oil palm,
  rubber, soya, or wood products on the EU market.
- **When:** Large operators since 30 Dec 2025. SMEs from 30 June 2026.
- **Requires:** Geolocation data for all production plots + evidence that no
  deforestation occurred after 31 Dec 2020.
- **Penalties:** Up to 4% of EU-wide annual turnover. Product seizure.
  Temporary ban from EU market.
- **Evidence needed:** Satellite/aerial imagery showing no forest loss at
  production coordinates since the cutoff date.
- **Canopex's role:** Automate the production of per-plot satellite evidence
  that supports the geolocation due diligence requirement.

*Note: Canopex produces evidence that supports EUDR due diligence — it does not
replace the full EUDR compliance process (which includes supply chain
traceability, risk assessment, and submission to the EU Information System).*

---

*This is a marketing plan, not a commitment. Adapt based on what the market
tells you. The first 10 paying users will teach you more than this document.*
