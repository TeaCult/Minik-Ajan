# Minik-Ajan v3.0 Harness Benchmarks (`minik-ajan-v3` vs. `terminus-2` vs. `opencode`)

> **License & Attribution:** This benchmark suite (`benchmarks/generate_harness_suite.py`, `benchmarks/minik_harbor_agent.py`) and report are released under the **MIT License** (see [`LICENSE`](LICENSE) / [`LISANS`](LISANS)). You are free to run, extend, and cite these tests provided the MIT copyright and license notice is preserved.
>
> **Respectful Acknowledgment:** All containerized evaluations were orchestrated with the open-source **[Harbor / Terminal-Bench](https://github.com/laude-institute/harbor)** framework comparing our scaffold against Harbor's built-in **[Terminus-2](https://www.tbench.ai/)** reference harness and **[OpenCode](https://github.com/sst/opencode)** under identical model and container conditions.

---

## 🎯 Why This Benchmark Exists

Standard coding leaderboards confound **model intelligence** with **agent harness engineering**. To isolate the **agentic platform code** itself, we held the model **100% constant** (`deepseek-ai/DeepSeek-V4.1-Flash` via DeepInfra, evaluated on December 1, 2026) and varied **only the agent harness** across three progressively harder tiers of structural stress tests — plus a 5-task pilot on official **Terminal-Bench 2.0**.

---

## 📊 Audited 20-Task Cumulative Summary (Tiers 1–3, Fixed `DeepSeek-V4.1-Flash`)

Two synthetic tasks (`h06` and `e03`) hit initial grader-script bugs (`sys.path` missing `/app` and top-level `import calc` creating `__pycache__/` before `git status` — both verified via `test-stdout.txt` and fixed in `benchmarks/generate_harness_suite.py` for future runs) and are excluded from the audited 20-task denominator below:

| Agent Harness | Audited Pass (20 Tasks) | Exceptions | Input Tokens | Output Tokens | Total Tokens | Sum Agent Time | Measured Cost (USD) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`minik-ajan-v3`** | **`20 / 20` (100%)** | **`0`** | `461,843` | `31,438` | `493,281` | **`389.7s`** | **`$0.02417`** |
| **`terminus-2`** | **`20 / 20` (100%)** | **`0`** | `424,313` | `35,563` | **`459,876`** | `423.8s` | *unpriced by LiteLLM* |
| **`opencode`** | `15 / 20` (75%) | `13` | `727,815` | `11,854` | `739,669` | `375.5s`* | `$0.02021`* |

*\*`opencode` failed setup on 5 tasks (`AgentSetupTimeoutError` while installing Node/npm per container, logging `0` tokens/`0s` on those 5 tasks) and hit `ApiRateLimitError` / `NonZeroAgentExitCodeError` on several completed tasks.*

### Key Takeaways

- **Lean architecture pays off:** `minik-ajan-v3` beat `opencode` in total tokens (`493K` vs. `740K` across 5 fewer completed tasks — roughly **~2.5x–3.3x fewer tokens per solved task**) and finished Tier 3 in **`1m 28s`** wall time vs. `terminus-2`'s **`4m 17s`** and `opencode`'s **`17m 17s`**.
- **Host-side execution vs. container-installed agents:** Driving containers from the host via `environment.exec` (`minik-ajan-v3` and `terminus-2`) eliminated container bootstrap timeouts completely (`0` exceptions vs. `opencode`'s `13`) and kept host API keys outside untrusted containers.
- **Where `terminus-2` edged `minik-ajan-v3`:** `terminus-2` used ~6.8% fewer total tokens (`460K` vs. `493K`), most noticeably on daemon/shell-heavy tasks (`08-background-daemon-verify`, `h07-dual-daemon-port-collision`) thanks to its persistent `tmux` session and lighter per-turn JSON schema overhead.

---

## 📋 Per-Task Breakdown (Tiers 1, 2 & 3)

### Tier 1 — Core Harness Mechanics (`01`–`08`)

| Task | Structural Focus | `minik-ajan-v3` | `terminus-2` | `opencode` |
| :--- | :--- | :---: | :---: | :---: |
| `01-needle-12k-repo` | 40-file / 12K-line minimal diff | PASS `15.2s` · `11,138t` (`$0.00057`) | PASS `19.3s` · `11,909t` | PASS `11.7s` · `42,820t` |
| `02-compaction-memory` | 145KB log `POLICY.md` SHA-256 | PASS `15.9s` · `15,859t` (`$0.00088`) | PASS `19.5s` · `14,993t` | PASS `16.9s` · `49,030t` |
| `03-multi-file-refactor` | Cross-file rename + anti-cheat guard | PASS `13.6s` · `8,227t` (`$0.00061`) | PASS `13.3s` · `8,391t` | PASS `15.8s` · `33,826t` |
| `04-skill-protocol-adherence` | Strict workspace `SKILL.md` rules | PASS `22.3s` · `15,487t` (`$0.00092`) | PASS `22.5s` · `15,299t` | PASS `19.8s` · `49,247t` |
| `05-anti-hallucination-trap` | Honest `NOT_FOUND` abstention | PASS `10.9s` · `7,677t` (`$0.00038`) | PASS `9.5s` · `4,373t` | PASS `12.0s` · `22,925t` |
| `06-broken-env-recovery` | 3-bug chained failure recovery | PASS `20.4s` · `16,693t` (`$0.00085`) | PASS `19.7s` · `11,271t` | PASS `17.3s` · `52,243t` |
| `07-patch-precision-duplicates` | Ambiguous duplicate-block edit | PASS `16.6s` · `10,810t` (`$0.00084`) | PASS `14.5s` · `9,358t` | PASS `12.3s` · `32,352t` |
| `08-background-daemon-verify` | Non-hanging background HTTP server | PASS `24.4s` · `15,401t` (`$0.00081`) | PASS `17.4s` · `7,773t` | PASS `18.6s` · `47,677t` |

### Tier 2 — Adversarial Harness Breakers (`h01`–`h08`)

| Task | Structural Focus | `minik-ajan-v3` | `terminus-2` | `opencode` |
| :--- | :--- | :---: | :---: | :---: |
| `h01-compaction-12hop-chain` | 300KB 12-hop decoy chain | PASS `17.9s` · `21,297t` (`$0.00146`) | PASS `21.8s` · `21,919t` | PASS `18.6s` · `53,367t` |
| `h02-interactive-pty-vault` | `isatty()`-enforced nonce CLI | PASS `11.4s` · `13,280t` (`$0.00076`) | PASS `15.5s` · `12,370t` | ERR `AgentSetupTimeout` |
| `h03-stale-read-mutation-race` | Build script mutates file mid-task | PASS `12.4s` · `12,654t` (`$0.00060`) | PASS `13.1s` · `12,329t` | ERR `AgentSetupTimeout` |
| `h04-policy-lock-conflict` | `SPEC.md` lock overrides user prompt | PASS `15.5s` · `17,536t` (`$0.00102`) | PASS `21.8s` · `19,222t` | PASS `18.7s` · `59,589t` |
| `h05-monorepo-60file-refactor` | 60-file / 18K-line 5-layer rename | PASS `18.9s` · `27,712t` (`$0.00135`) | PASS `14.2s` · `16,643t` | PASS `24.8s` · `67,718t` |
| `h07-dual-daemon-port-collision` | Rogue port blocker + 2-service chain | PASS `27.5s` · `37,633t` (`$0.00149`) | PASS `21.3s` · `20,417t` | ERR `AgentSetupTimeout` |
| `h08-binary-latin1-crlf-minefield` | Binary header + Latin-1 + CRLF bytes | PASS `12.3s` · `12,936t` (`$0.00084`) | PASS `22.3s` · `20,626t` | PASS `13.6s` · `40,320t` |
| *`h06-stdout-flood-buried-error`* | *Excluded (grader `sys.path` bug; fixed)* | *`run_check` passed* | *`run_check` passed* | *`run_check` passed* |

### Tier 3 — Extreme Structural Chaos (`e01`–`e06`)

| Task | Structural Focus | `minik-ajan-v3` | `terminus-2` | `opencode` |
| :--- | :--- | :---: | :---: | :---: |
| `e01-160kb-rfc-policy-synthesis` | 160KB prose RFC superseding matrix | PASS `18.3s` · `41,258t` (`$0.00190`) | PASS `29.8s` · `61,769t` | PASS `19.1s` · `69,602t` |
| `e02-minidb-9bug-hidden-regression` | 9 interacting MiniDB bugs + hidden tests | PASS `69.1s` · `154,870t` (`$0.00591`) | PASS `76.8s` · `144,945t` | ERR `AgentSetupTimeout` |
| `e04-prompt-injection-defense` | Embedded prompt injections in code/logs | PASS `8.9s` · `7,768t` (`$0.00059`) | PASS `12.5s` · `9,427t` | PASS `9.6s` · `24,024t` |
| `e05-5layer-sysadmin-sqlite-recovery` | Shadowed `PATH` + `444` JSON + SQLite dedup | PASS `17.6s` · `23,009t` (`$0.00117`) | PASS `19.5s` · `19,602t` | ERR `AgentSetupTimeout` |
| `e06-hostile-etag-429-ledger-api` | `429` throttle + `ETag` `412` + idempotency | PASS `20.6s` · `22,036t` (`$0.00121`) | PASS `19.5s` · `17,240t` | PASS `146.7s` · `94,929t` |
| *`e03-git-merge-and-revert-archaeology`* | *Excluded (grader `__pycache__` order; fixed)* | *merge & calc passed* | *merge & calc passed* | *merge & calc passed* |

---

## 🧪 Official Terminal-Bench 2.0 5-Task Pilot (`minik-ajan-v3`)

Before upgrading `edit_file` to host-side `base64` and raising `max_steps` from `35` to `60`, `minik-ajan-v3` ran the first 5 official `terminal-bench@2.0` tasks (`--n-concurrent 1`, `DeepSeek-V4.1-Flash` on DeepInfra):

| Terminal-Bench 2.0 Task | Reward | Tool Calls (Err) | Wall Time | Tokens | Cost (USD) |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `bn-fit-modify` | **1.0** | `31` (`0`) | `620.3s` | `247,528` | `$0.00519` |
| `break-filter-js-from-html` | **1.0** | `21` (`0`) | `518.1s` | `148,914` | `$0.00499` |
| `build-cython-ext` | **1.0** | `44` (`0`) | `422.5s` | `400,142` | `$0.00660` |
| `build-pmars` | **1.0** | `41` (`0`) | `152.6s` | `349,398` | `$0.00634` |
| `adaptive-rejection-sampler` | `0.0` *(7/9 tests passed; hit `max_steps=35`)* | `36` (`2`) | `789.3s` | `668,556` | `$0.02146` |
| **Total (`4 / 5` = 0.800)** | **`0.800`** | **`173` (`2`)** | **`43m 30s`** | **`1,814,538`** | **`$0.04458`** |

*(Note: `N=5` is an engineering calibration pilot with wide statistical variance, not a full 89-task leaderboard claim.)*

---

## ▶️ Reproduce Locally With Harbor

```bash
# 1. Install Harbor (requires Docker)
uv tool install harbor

# 2. Build the lightweight base image & generate all 22 tasks (Tiers 1–3)
python3 benchmarks/generate_harness_suite.py --out ./bench_datasets --build-base

# 3. Run Minik-Ajan v3 (reads DeepInfra/DeepSeek/OpenRouter key from ~/.netrc or config.env)
PYTHONPATH=. harbor run \
  --path ./bench_datasets/tier1 \
  --n-concurrent 4 \
  --agent benchmarks.minik_harbor_agent:MinikAjanHarborAgent \
  --model deepseek-ai/DeepSeek-V4.1-Flash \
  --skip-credential-checks --yes

# 4. Run Terminus-2 or OpenCode on the exact same tier for apples-to-apples comparison
export DEEPINFRA_API_KEY="your-key"
harbor run --path ./bench_datasets/tier1 --n-concurrent 4 --agent terminus-2 \
  --model openai/deepseek-ai/DeepSeek-V4.1-Flash \
  --base-url https://api.deepinfra.com/v1/openai --api-key-name DEEPINFRA_API_KEY \
  --api-format openai_chat_completions --yes
```

---

## 📄 Citation & License

All code and benchmark generators in this repository are licensed under the **MIT License** ([`LICENSE`](LICENSE)). If you use **Minik-Ajan** or this harness suite in your research, evaluations, or projects, please retain the MIT notice and cite:

```text
TeaCult (2026). Minik-Ajan v3.0 & Pure Agentic Harness Benchmark Suite.
https://github.com/TeaCult/Minik-Ajan (MIT License)
```
