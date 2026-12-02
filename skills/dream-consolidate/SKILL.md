---
name: dream-consolidate
description: Nightly 4-phase memory consolidation (Orient -> Gather -> Consolidate -> Prune) reconciling notes/today.md against real repository code and git history.
---

# Dream Consolidate Skill

Run during the nightly `23:30` closeout pipeline after Step 0 (`session-distill` catch-up) and before Step 2 (`archiver`).

## 4-Phase Workflow

### Phase 1: Orient
- Read `<index_file>` (e.g. `AGENTS.md`), `repo-boundaries.yaml`, `memory/contracts/*.md`, `memory/decisions.md`, `memory/user-notes.md`, and `tasks/active-wip.md`.
- Inspect `notes/today.md` (`[UNVERIFIED / TODAY ONLY]` WAL hot buffer) and any unconsolidated `notes/archive/*.md` notes listed in the prompt.
- Note any registered repository handbooks (`AGENTS.md` / `CLAUDE.md`) listed as read-only references for single-repo rule checks.

### Phase 2: Gather (Split Verification + Hysteresis Low-Pass Filter)
- For `[DECISION]`, `[CONTRACT_CHANGE]` (`<repo>@<sha>`), and `[WIP]` entries:
  - Verify against actual repository files and `git log` / `git show <sha>` in the target repo.
  - Discard stale, superseded, unlanded verbal discussions, or temporary workarounds without real code or git evidence.
- For `[PREF]` and `[REF]` entries:
  - Trust user expression (no git commit proof required), but enforce a hysteresis low-pass filter:
    - Promote `explicit` preferences/corrections and explicit `[REF]` pointers directly.
    - Do NOT promote `implicit` (passing mention) `[PREF]` entries on their first occurrence; promote only when corroborated across sessions (`>= 2` occurrences across `notes/archive/` + `notes/today.md`).

### Phase 3: Consolidate (Fixed-Capacity Pool + In-Place Merge)
- Promote verified contract changes to `memory/contracts/<pair>.md` using `<repo>:<relpath>` logical paths.
- Promote verified architectural rules/pitfalls to `memory/decisions.md` using the `(Rule, Verification, Why Not)` triad; **merge and overwrite same-topic entries in place** rather than appending duplicates.
- Promote qualified `[PREF]` / `[REF]` entries to `memory/user-notes.md` (fixed-capacity pool bounded by `user_notes_max_lines`, default 60 lines): **merge and overwrite same-topic entries in place**, and actively compact or prune stale entries when approaching the line budget.
- For single-repo `[PREF]` or rule corrections, read-only inspect the target `<repo>/AGENTS.md` (or `CLAUDE.md`):
  - If already covered there, do NOT duplicate it into `memory/user-notes.md`.
  - If conflicting or missing from the repo handbook, **NEVER modify any registered business repository file**; instead emit a standalone line in your final reply:
    `HANDBOOK_DRIFT: <repo>:<file>:<line> <concise conflict or omission summary>`
- Update `tasks/active-wip.md` (cross off completed items, keep active cross-repo work).
- Keep `<index_file>` concise (`<= index_max_lines`, `<= index_max_bytes`).

### Phase 4: Prune & Verify
- Do NOT modify or clear `notes/today.md` or `notes/archive/` directly; the orchestrator archives and resets `notes/today.md` only after verifying `DREAM_DONE` and memory guard checks.
- Run `herdr-bot guard --hq-dir <hq_dir>` to verify index/user-notes line & byte budgets and that all `<repo>:<relpath>` references exist.
- End your final reply with `DREAM_DONE` on the last line (or `DREAM_DONE: no-op <reason>` if no promotions were needed).
