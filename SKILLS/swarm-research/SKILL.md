---
name: swarm-research
description: Multi-worker parallel fan-out research protocol with date anchoring, strict URL provenance, bounded briefs, and adversarial cross-synthesis.
---

# Swarm Research & Parallel Fan-Out Protocol

Use this workflow whenever researching multi-domain or time-sensitive topics using `invoke_subagent`:

1. **Anchor time first:** Call `timestamp` once at step 1 so every worker uses the exact current date.
2. **Parallel specialist fan-out:** Emit all independent `invoke_subagent` calls in the **same assistant turn** (with `access="read_only"` and `max_steps=5`) so the runtime executes them concurrently within GPU VRAM limits. Assign disjoint, non-overlapping domains (e.g., Economy, Politics/Diplomacy, Society, Tech/Industry).
3. **Strict URL & search provenance (every worker):**
   - Use short 3–5 word `web_search` queries or fetch direct public RSS/XML feeds via `web_fetch_txt` (e.g., BBC Türkçe, TRT Haber, Reuters/AP feeds).
   - **NEVER guess or construct URLs** from memory or headlines.
   - **NEVER fetch `news.google.com` redirect URLs** with `web_fetch_txt`; cite their headline, outlet, and date directly from `web_search`.
   - **NEVER retry** a 404 URL or an identical empty search; broaden query terms once or move on.
4. **Compact structured worker briefs:** Each worker returns at most 4 verified items using: `Headline | Outlet | Date | 1-sentence verified fact | URL`.
5. **Adversarial cross-synthesis:** After workers return, run one `Cross_Thinker` sub-agent (or synthesize directly if time budget is tight) strictly over the returned briefs—do not restart broad web crawling—to connect second-order effects across domains, expose framing contradictions, and flag unverified claims.
6. **Respect time & critic signals:** When a `[TIME BUDGET]` or `[META-CRITIC STEERING]` message arrives, stop spawning new workers immediately and deliver the clearest verified synthesis from evidence already gathered.
