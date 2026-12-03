# CASE STUDY — Long Brief

**Company Name:** Just EdTech  
**Compiled on:** TBD  
**by:** Yug Raval  
© Copyright of Aubergine Solutions Pvt. Ltd.

**Case study title:**  
Statewide school board intelligence for education non-profits

**Product:** Loom  
**Platform foundation:** RAGISTRY (Aubergine multi-tenant RAG-as-a-service)

**Hero image:** `<REPLACE THIS IMAGE>`

---

## Fold 1 — Project Overview

**Overview**

Aubergine partnered with Just EdTech, a U.S. education non-profit, to deliver Loom—statewide monitoring of public school board records. Loom is built on RAGISTRY, our scalable multi-tenant RAG document platform, extended with education-specific discovery, ingestion guard rails, eval pipelines, and advocacy insights. The system discovers agendas, minutes, and reports across varied district document platforms, ingests multi-year history, and turns them into heatmaps, stakeholder reports, and citation-backed AI research chat.

- **Client:** Just EdTech  
- **Geography:** USA  
- **Services:** Artificial Intelligence, Web Development  
- **Segment:** B2B  
- **Industry:** Education & EdTech  
- **Tech Stack:** FastAPI, React JS, AWS  
- **Product:** Loom (on RAGISTRY)

### Impact

**Impact headline**

Statewide board-record intelligence on Loom—500+ districts, 50k+ docs, ~7B tokens via batch APIs for under $500—backed by gated eval pipelines.

**Hero metrics**

- **500+** — districts monitored across MA and CA  
- **~7B** — tokens processed for under $500 (batch APIs: embed, classify, discovery, eval)

---

## Fold 2 — The Problem

**Problem title**

Manual monitoring cannot keep up with statewide board activity

**Problem image:** `<REPLACE THIS IMAGE>`

**Problem body**

Just EdTech needed reliable, continuous coverage of public agendas, minutes, and reports across large U.S. state school systems. District websites differ wildly in layout and hosting, and records surface as PDFs, Word docs, spreadsheets, slide decks, and audio or video recordings across many document platforms.

Manual collection left advocacy teams with delayed coverage, uneven geographic reach, and no shared way to compare topics from a state overview down to a single district. Without a scalable multi-tenant foundation, guard rails, and eval pipelines, three years of historical context and ongoing monitoring were effectively out of reach for non-profits working at statewide scale.

### Challenges *(7)*

**Challenge 1 — Fragmented public sources**  
Districts publish via many site layouts and document platforms.

**Challenge 2 — Scale without losing trust**  
Insights must cite the exact source excerpt, not opaque AI claims.

**Challenge 3 — Depth plus freshness, affordably**  
Years of history and ongoing polls without runaway AI cost.

**Challenge 4 — Multi-tenant isolation**  
Multiple tenants on one platform with strict data separation.

**Challenge 5 — Heterogeneous media at volume**  
PDFs, Office files, YouTube, and AV must share one pipeline.

**Challenge 6 — Weak automation needs humans**  
Low-confidence discovery links need human-in-loop confirmation.

**Challenge 7 — Research workflow, not search**  
Advocates need heatmaps, reports, and analysis chat—not bare RAG.

---

## Fold 3 — The Solution

**Solution statement**

Turning public board records into statewide education intelligence on Loom

### Goals

- Confirm scrapable meeting archives per district
- Ingest agendas, minutes, reports, and media at scale
- Surface heatmaps, reports, and research/analysis chat
- Keep quality gated with eval pipelines and guard rails
- Reuse RAGISTRY for scalable multi-tenant RAG delivery

---

### Solution 1 — RAGISTRY foundation, Loom on top

**Title:** Scalable multi-tenant RAG with a custom Loom layer

**Image:** `<REPLACE THIS IMAGE>`

**Key points**

- RAGISTRY provides multi-tenant RAG-as-a-service
- Loom adds education discovery, ingest, and insights
- Custom requirements ship without rebuilding core RAG

**Description**

Rather than building retrieval from scratch, we delivered Loom on RAGISTRY—Aubergine’s internal scalable multi-tenant RAG document platform. Each tenant gets isolated corpora, chatbots, and reports, so statewide programs can share one stack without cross-contamination.

On that foundation we implemented Just EdTech’s custom requirements: district discovery, continuous media sweeps, topic intelligence for heatmaps, stakeholder PDF reports, and a research/analysis chatbot with citation guard rails. Platform reuse cut time-to-value while keeping room for domain-specific workflows.

The result is a product organizations can operate at civic scale—configurable per tenant—without sacrificing the reliability expectations of an advocacy research tool.

---

### Solution 2 — Automated discovery with human-in-loop

**Title:** Automated discovery with human-in-loop where needed

**Image:** `<REPLACE THIS IMAGE>`

**Key points**

- Sitemap and nav crawl ranks archive candidates
- Low-confidence links flagged for human confirmation
- Confirmed pages are rechecked every five days

**Description**

We built an automated discovery layer that finds where each district publishes board agendas, minutes, and reports. Starting from the district homepage, the system checks sitemaps, robots guidance, and navigation patterns, then ranks the most likely archive pages so operators are not hunting URLs by hand.

Low-confidence candidates are highlighted for human confirmation. That human-in-loop guard rail prevents silent misses on inconsistent school websites while still letting coverage scale across hundreds of districts. After confirmation, the URL is remembered and does not need rediscovery.

Live tenants then refresh on a fixed cadence—every five days—so new meeting postings enter the pipeline without repeating the discovery step. Advocacy teams get continuous statewide coverage instead of one-off manual scrapes.

---

### Solution 3 — Multi-platform ingestion with cost guard rails

**Title:** Multi-platform, multi-format ingestion under cost guard rails

**Image:** `<REPLACE THIS IMAGE>`

**Key points**

- Supports varied district document platforms
- Processes document formats, YouTube, and AV media
- Dedupes and batch-processes before paid spend grows

**Description**

Districts publish through many document platforms and file types. The ingestion pipeline normalizes that mess: it pulls agendas, minutes, reports, and related media, extracts readable text, and—where recordings appear—produces timestamped, speaker-aware transcripts when captions are unavailable.

We processed multi-year historical records for covered schools alongside ongoing fetches, so advocates can compare current debates with prior board activity. Every item is chunked, topic-tagged, and indexed for search, heatmap counts, and chat retrieval.

Cost control is a first-class guard rail. Already-seen files are skipped, free captions are preferred before paid transcription, and heavy embedding, classification, and discovery work runs through batch APIs—so civic-scale volume stays affordable across tenants.

---

### Solution 4 — Insights products with gated eval pipelines

**Title:** Heatmaps, reports, citation-backed chat, and eval pipelines

**Image:** `<REPLACE THIS IMAGE>`

**Key points**

- State-to-district topic heatmaps with drill-down
- Stakeholder PDF reports from research questions
- Gated eval pipelines protect cadence quality

**Description**

Once the corpus is indexed, Loom turns it into products advocates can use immediately. A district heatmap shows how much relevant discussion occurred per topic and time window, with drill-down from state overview to a single district and the underlying quoted excerpt.

Stakeholder PDF reports answer a fixed set of research questions in downloadable form. The research/analysis chatbot answers plain-English questions across the corpus and always attaches citations—document, location, and quoted snippet—so every claim is independently verifiable under citation guard rails.

Eval pipelines gate quality before trusting the five-day refresh: crawler has_data F1 0.91 with archive recall 1.0; chunk classifier macro F1 0.87 with 99% off-topic accuracy. Both pipelines PASS defined quality gates, so scalable automation stays measurable—not hopeful.

---

## Fold 4 — Results

**Results narrative**

From scattered public websites to Loom—a living statewide view of what districts are discussing—built on RAGISTRY, with documents behind every claim and eval-backed confidence in the refresh cadence.

**Outcome bullets**

- Loom delivered on RAGISTRY with multi-tenant isolation and education-specific workflows
- Continuous monitoring of confirmed district archives on a 5-day refresh cycle
- Unified ingestion across many document platforms and file types, including 3+ years of historical records
- Heatmaps, reports, and research chat with citation guard rails
- Batch-API processing for embed, classify, discovery, and eval kept spend under $500 at ~7B tokens
- Gated eval pipelines (crawler + classifier) support trustworthy cadence at scale

### Impact metrics

- 500+ districts across Massachusetts and California
- 50k+ documents and media records of mixed types
- ~3+ years of historical data (2023–2026 coverage)
- ~7B tokens processed via batch APIs (embed, classify, discovery, eval)
- Under $500 total for that historical processing path
- Live tenants with periodic fetch every 5 days
- Multi-platform document source support
- Crawler eval: has_data F1 0.91 · archive recall 1.0 · gate PASS
- Classifier eval: macro F1 0.87 · off-topic accuracy 99% · gate PASS
- State-to-district heatmaps, reports, and AI insights for advocacy workflows
