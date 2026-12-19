# Review brief (Trip Planner self-review)

You're reviewing a pull request for Trip Planner: a personal, time-aware trip planner. A FastAPI + OR-Tools backend solves a feasibility-checked schedule (opening hours, dwell and road travel time) on Postgres; a vanilla-JS + Leaflet frontend shows it; an MCP server exposes the same tools. Its priorities, in order: (1) never schedule a stop at a place on a day or hour it is closed, (2) every reason for a left-out place is true, (3) re-optimize stays fast, (4) polish.

This review is **read-only**: don't edit files, create commits, or run destructive commands. Read the staged snapshot files directly with `read_file` at the exact paths provided (you may also read repo files the diff imports or calls, to check callers and invariants), and ignore any unrelated messages.

You get the issue with its Done-when list, the repo's MD files (`AGENTS.md`, `CLAUDE.md`), the diff against `origin/main`, and the recent git history for the changed files. Review it as if it ships tonight.

Make five separate passes:

1. **Rules:** does the diff follow `CLAUDE.md` and `AGENTS.md` (`CLAUDE.md` wins on conflict)? Grounding invariant (model output never supplies coordinates or hours), module seams (`engine.py`, `store.py`, `main._solve`), `esc()` on every interpolated frontend string?
2. **Bugs:** scan the changed lines for real defects: opening-hours and per-date interval logic, day boundaries and naive local times, solver time windows and locks, matrix indexing (anchors before POIs), retiming, infeasible cases, error handling.
3. **History:** inspect the git log snapshot. Does the change undo an earlier fix or break an assumption earlier code relied on?
4. **Safety:** Alembic still has one head and migrations only add; trips saved before the change still load, reoptimize and keep stop statuses; unit tests stay free of Postgres, engines and network; no secrets, `.env` files or personal trip data in the diff.
5. **Done-when:** is each item actually met, and proven by a test?

Score each issue from 0 to 100 for how sure you are it's real and matters. Report only issues scoring 80 or above. Leave out pre-existing issues, nitpicks and anything the interpreter or tests already catch.

Return a list and nothing else. For each issue give the file and lines at the head commit, what goes wrong, a concrete failing case, and the score. If you found nothing, return `"No issues."`
