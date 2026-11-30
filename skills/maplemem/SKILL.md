---
name: maplemem
description: >-
  Cross-agent zero-dependency local shadow memory (MapleMem / smem) shared
  across Claude Code, Codex CLI, ZCode, and Antigravity/Gemini. Provides 0/1-hop
  progressive disclosure via AGENTS.md and .agents/topics/*.md, default-enabled
  idle learning from finished conversations (pending human review), and
  default-enabled nightly consolidation & compression with strict protection for
  user-written and pinned memories. Activate when querying historical project
  decisions/pitfalls, recording durable conclusions, reviewing learned
  candidates, or tuning memory consolidation settings.
---

# MapleMem (`smem` / Shadow Memory)

Local-only (`127.0.0.1:17820`), Python stdlib-only shared memory layer across **Claude Code**, **Codex CLI**, **ZCode**, and **Antigravity / Gemini**.

---

## 1. 0/1-Hop Progressive Recall Protocol (查历史 · 禁盲搜)

1. **0-Hop Inline Quick-Ref (`AGENTS.md`)**:
   - Check the controlled `<!-- shadow-memory-index:start -->` block in the workspace `AGENTS.md` first.
   - If the module one-liner, constraint, or global project map entry already answers the question, reply directly and cite its provenance (`#short_id` or topic card path) with **0 extra tool calls**.
2. **1-Hop Targeted Module Read (`.agents/topics/<slug>.md`)**:
   - When deep parameters, root causes, commands, or session excerpts are needed, call native `Read` directly on `.agents/topics/<slug>.md` (check `.agents/MAP.md` only if the project has `>12` modules).
   - **Ban blind shell searches**: Do **not** spawn `Bash ls / cat / find / grep` on `.agents/` when the target slug or verified relative `key_files` path is already listed.

---

## 2. Default-Enabled Idle Automation (默认开启双引擎)

Out of the box (`DEFAULT_SETTINGS`), MapleMem enables both background governance switches while keeping full human control and token safety:

| Feature | Setting Key & Default | Runtime Behavior & Safety Boundary |
| :--- | :--- | :--- |
| **从对话中学习**<br>*(Learn from Finished Sessions)* | `learn_from_sessions = true`<br>`learn_approval_mode = "review"`<br>`learn_idle_minutes = 20`<br>`learn_lookback_days = 7` | Scans completed main sessions inside the recent lookback window once idle `≥ 20m`. **Zero double-billing**: sessions already covered by ZCode/Codex native memories or existing cards are skipped for `0` tokens. Candidates enter `status='pending'` and **remain invisible to all Agents until approved** (`review` mode; switchable to `auto`). |
| **每晚整理与记忆压缩**<br>*(Nightly Consolidation)* | `nightly_consolidate = true`<br>`consolidate_hour = 2`<br>`consolidate_handoff_ttl_days = 14`<br>`consolidate_daily_token_budget = 30000` | Runs when the host is idle `≥ 15m` during the `02:00–05:00` window (or `≥ 24h` catch-up after overnight shutdown). Executes: ① `0-Token` near-duplicate merge (`Bigram ≥ 0.78`), ② `>14d` stale `handoff`/`todo` archiving & dead `key_files` pruning, ③ `>10` module clustering, ④ `>2,200`-token fat-card dehydration. |

### Hard Protection Lock（「你写的和置顶的保持不变」）
- Any memory written manually (`smem write`, Web UI `+ 手动记一条`, or edited during approval) or pinned (`smem pin <id>`) carries `user_authored=1` / `pinned=1`.
- Protected memories and module cards are **never** modified, merged away, dehydrated, or auto-archived, and always rank first in `AGENTS.md`.
- Every consolidation batch records full before/after item snapshots and supports one-command rollback via `smem consolidate --undo`.

---

## 3. Essential CLI Commands (`smem`)

```bash
# Write / supersede / pin / forget durable conclusions
smem write -k decision "结论正文"                 # types: decision | constraint | preference | handoff | fact
smem write -k decision --replace #63bd40 "新结论" # supersede old conclusion with version chain
smem pin 63bd40                                   # lock against nightly merge/archive (--unpin to release)
smem forget 63bd40 --reason "已废弃"              # soft-delete (recoverable via: smem restore 63bd40)

# Review learned candidates (Switch ②)
smem review                                       # list pending candidates from finished conversations
smem review --learn-now                           # trigger an immediate finished-session scan
smem review --approve <id>                        # promote one candidate to active & recompile
smem review --approve-all                         # promote all pending candidates
smem review --reject <id>                         # dismiss candidate (session will not be re-scanned)

# Idle consolidation & compression (Switch ③)
smem consolidate --all --dry-run                  # zero-mutation preview across all projects
smem consolidate --all                            # run consolidation & snapshot batch
smem consolidate --undo                           # atomically revert the last mutating consolidation run

# Configure switches & thresholds
smem settings                                     # inspect current automation settings
smem settings --learn on --approval-mode review --consolidate on --hour 2
```

---

## 4. Redlines

- **Never** write API keys, tokens, passwords, phone numbers, emails, or national IDs into `smem` (`redact.py` strips common patterns automatically, but callers must never pass raw credentials).
- Keep `smem write` concise (`≤ 200` chars per conclusion); store long reference documents in your knowledge base or repo docs rather than L0 memory.
