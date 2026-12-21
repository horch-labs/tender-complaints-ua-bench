# tender-complaints-bench

A benchmark for evaluating AI agents on Ukrainian public procurement (Prozorro) complaint resolution.

## Overview

In Ukrainian public procurement via Prozorro, bidders and prospective participants can file formal complaints challenging tender terms, disqualification or award decisions, or tender cancellations. Each complaint is reviewed and adjudicated under Ukrainian procurement law by the **Antimonopoly Committee of Ukraine (AMCU)**, which publishes both the final outcome and a detailed legal rationale.

This benchmark tests whether frontier models and agents can predict AMCU's decisions and legal reasoning given the real-world, multi-document context of a tender (dozens to hundreds of files across buyers, bidders, and complainants), while respecting strict temporal cutoffs to prevent data leakage.

## Usage

Requires Python 3.12+ and `uv` (no external Python dependencies).

### 1. Fetch a tender

Downloads the tender JSON, linked contracts and plans, and all attached document versions into `bench/<tenderID>/`:

```bash
uv run src/fetch_tender.py UA-2026-10-29-013442-a
```

### 2. Build complaint tasks

Generates per-complaint task bundles under `bench/<tenderID>/tasks/<complaintID>/` for every finalized AMCU complaint:

```bash
uv run src/make_task.py bench/UA-2026-10-29-013442-a --cutoff review
```

Cutoff modes:
- `review` (default): state of the tender at `complaint.reviewDate` (AMCU hearing), including buyer explanations.
- `submitted`: state of the tender at `complaint.dateSubmitted` (when the complaint was filed).

## How Tasks Are Formed

Each task corresponds to a single finalized AMCU complaint (`type == "complaint"` with status `satisfied`, `declined`, `invalid`, `mistaken`, or `stopped`) found on a tender, award, qualification, or cancellation:

1. **Temporal Cutoff:** Every event and file is filtered strictly against a cutoff timestamp (`reviewDate` for the AMCU hearing, or `dateSubmitted` for filing time) to prevent future-information leakage.
2. **State Reconstruction:** Tender details, criteria, Q&A, bids, awards, prior complaints, and review posts are rendered into `case.md` as they existed at the cutoff. If an award's status changed after the cutoff (e.g., cancelled following a satisfied complaint), its pre-cutoff status is reconstructed from its qualification flags.
3. **Document Filtering:** Only non-signature files (`.p7s` excluded) published before the cutoff are included in `documents.jsonl` and exposed to the agent.
4. **Ground Truth Isolation:** The final verdict, decision metadata, and AMCU decision PDFs (`author == "aboveThresholdReviewers"`) are separated into `label.json` and withheld from the agent.

## Output Layout

```text
bench/<tenderID>/
├── tender.json           # Full tender record from Prozorro Public API 2.5
├── contracts/            # Linked contract JSONs
├── plans/                # Linked procurement plan JSONs
├── docs/<doc_id>/        # All attached document versions
├── manifest.jsonl        # Document index (uploader, stage, timestamps, hashes)
└── tasks/<complaintID>/
    ├── case.md           # Agent-facing case summary rendered as of the cutoff
    ├── documents.jsonl   # Filtered manifest of documents published before cutoff
    └── label.json        # Ground truth (verdict, metadata, AMCU decision PDFs)
```
