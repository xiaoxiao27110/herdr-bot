---
name: session-distill
description: Incrementally distill transcript slices [last_summarized_line .. EOF] into high-signal WAL tags without re-reading prior turns.
---

# Session Distill Skill

Triggered on a zero-idle-burn leading-edge + cooldown-batching model across `active`, `pinned`, and `sealed` sessions:
- **3 State-Transition Triggers** (0-LLM local checks):
  1. `AfterAgent` Stop hook water meter (`distill_min_new_turns` plus substantive signal: tool steps or >= 400 chars).
  2. New `git commit` on any registered repo's tracked branch.
  3. Session close / handoff (`seal_session`, `rotate_general_session`, or manual terminal pane exit/unbind).
- **Leading-Edge + Cooldown Batching**: Fires immediately on the first trigger when idle, merges all unsummarized session slices into a single `session_distill` run, then enters a fixed `distill_cooldown_minutes` (default 30 min) cooldown where subsequent triggers coalesce into at most one trailing batched run when cooldown expires. Legacy periodic idle polling (`distill_idle_minutes`) is off by default (`distill_idle_enabled: false`).
- **Nightly Closeout**: At `dream_cron` (`23:30`) Step 0, all remaining unsummarized lines across sessions are batched into at most one distill run (0-LLM if none).

## Output Rules
- Summarize ONLY the provided `turns` slice (`[from_line .. to_line]`) — or each entry in `sessions[].turns` when batched.
- Emit at most 5 high-signal tag types:
  - `[DECISION]` — architectural or implementation decision with rationale
  - `[CONTRACT_CHANGE]` — cross-repo interface/field contract change referencing `<repo>@<sha>` or `<repo>:<relpath>`
  - `[WIP]` — unfinished cross-repo task or blocker
  - `[PREF]` — user preference, collaboration style, or correction; MUST annotate scope and signal strength: `[PREF] (global|explicit)`, `[PREF] (global|implicit)`, or `[PREF] (<repo>|explicit)` / `[PREF] (<repo>|implicit)` (use `explicit` only for explicit durable requests such as "remember / always / never again" or direct corrections; use `implicit` for passing mentions)
  - `[REF]` — external pointer that cannot be inferred from code (environments, dashboards, test hosts, doc links)
- Overwrite same-topic entries in `notes/today.md` rather than appending duplicates.
- If the slice contains only routine chatter/status with no new `[DECISION]`/`[CONTRACT_CHANGE]`/`[WIP]`/`[PREF]`/`[REF]`, output a single line `NOOP` with no extra explanation.
