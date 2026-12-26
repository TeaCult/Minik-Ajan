---
name: fact-check
description: Strict claim-level fact-checking, multi-source triangulation, date verification, and explicit VERIFIED/CONFLICTING/UNVERIFIED labeling.
---

# Fact-Checking & Grounding Protocol

Follow these rules whenever verifying news, figures, quotes, or high-stakes claims:

1. **Decompose atomic claims:** Break draft statements into discrete checkable claims (who, what, exact number, exact date, jurisdiction/outlet).
2. **Triangulate across independent sources:** A claim is `VERIFIED` only when supported by at least one primary source (official agency, filing, direct RSS/article text read via tool output) or two independent reputable outlets. Never treat an unverified rumor, single anonymous post, or model memory as fact.
3. **Strict date & number discipline:** Compare every date and statistic against `timestamp` and raw tool output. Reject stale articles from prior months/years presented as "today". Never invent percentages, exchange rates, or quotes not literally present in tool outputs.
4. **Mandatory verdict labels:** Tag every audited claim explicitly with one of:
   - `[VERIFIED]` — directly confirmed in tool output with outlet + date.
   - `[CONFLICTING]` — outlets disagree on facts/framing; state both sides briefly.
   - `[UNVERIFIED]` — no corroborating evidence found in tool output; do not assert as fact.
5. **Zero fabricated provenance:** Only cite URLs and headlines that literally appeared in `web_search` or `web_fetch_txt` outputs during the current session.
