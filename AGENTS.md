# AGENTS.md

Shared instructions for every coding agent in this repo. Claude Code does both jobs here, in separate sessions that never share notes: a builder session and a reviewer session. Your job depends on how your session was started.

| Session | Job | Skill |
|---|---|---|
| Builder (the weekday scheduled task, or the owner asking to build an issue) | Picks the next eligible issue, agrees the approach for harder work, builds it, opens the pull request, writes the explainer for important PRs, and answers reviews. | `.claude/skills/trip-planner-builder/SKILL.md` |
| Reviewer (started by a pull request event, or the owner asking for a review) | Reviews every pull request independently and takes over `handoff` pull requests. | `.claude/skills/trip-planner-autopilot/SKILL.md` |

The owner is the second pair of eyes on important PRs (the `risky` list below): they read the builder's explainer and do a high-level review before merging. The owner merges every PR.

Code conventions, architecture, commands and the design invariants stay in `CLAUDE.md`, which wins over this file and the agent skills on any conflict.

## Project facts

| | |
|---|---|
| Install (once per clone) | `python3 -m venv .venv && .venv/bin/pip install -r backend/requirements.txt -r backend/requirements-dev.txt` |
| Full checks | `.venv/bin/pytest -q`; `PYTHONPATH=backend .venv/bin/python -c "from app import main, store"`; `.venv/bin/alembic heads` (exactly one head); `node --check frontend/app.js` (or `docker run --rm -v "$PWD/frontend":/f:ro node:20-alpine node --check /f/app.js`) |
| Recorded trips | `backend/tests/fixtures/recorded/`: travel-time matrices and opening hours captured once from the owner's engines for trips to public places. Tests that need real map data load these instead of calling an engine. |
| Run dev locally | Only when an issue needs a live check: a throwaway Postgres (for example `docker run --rm -d -p 127.0.0.1:5442:5432 -e POSTGRES_PASSWORD=dev postgres:16-alpine`) with `DATABASE_URL` pointing at it, and `uvicorn --app-dir backend app.main:app --port 8010`. Never the owner's stack (see the rules below). |
| Default branch | `main` |
| Issue tracker | Linear, team `"HY Lin Team"` (`HYL-###`), project `"Trip Planner"` (`P-HYL-4`) |

## Rules for both agents

- One Linear issue, one branch (`hyl-<number>-<slug>`), one pull request (`HYL-<number>: <issue title>`).
- Read the Linear issue, its comments, its parent, and its project and milestone descriptions before changing code. The issue's Done-when list is the acceptance list. For a sub-issue of an umbrella issue (for example HYL-77), write "Part of HYL-<parent>" in the PR body, never "Fixes" or "Closes" the parent.
- Priorities, in order: (1) never schedule a stop at a place on a day or hour it is closed, (2) every reason shown for a left-out place is true and reproduced by a test, (3) re-optimize stays fast, (4) polish. When two conflict, the higher one wins.
- Keep the grounding invariant: model output never supplies coordinates or opening hours (`llm.py`, `candidates.ground()`, MCP `add_poi`). Keep the module seams: `engine.py` alone picks a routing backend, `store.py` alone knows persistence.
- Stay inside the issue's scope. Note unrelated problems in the PR description or file a Backlog issue; don't fix them in the same PR.
- Run the full checks before every push. Unit tests stay free of Postgres, routing engines and network (monkeypatch every I/O seam). Never delete, skip, or weaken a test to get green.
- This repo is public. Never commit secrets, API keys, `.env` files, or personal data: the owner's trip dates, hotels, addresses, home location or saved trips. Use made-up or public places in tests.
- Never touch the owner's running stack or data: don't run `docker compose up`, `down` or `--build` on the repo's compose project, `alembic upgrade` or `downgrade` against the default `DATABASE_URL`, `scripts/migrate_json_to_db.py`, or the engine builds (`build_engine.py`, `onboard_city.py`, `build_valhalla.sh`, `build_osrm.sh`). Don't delete `data/` files or `data/matrix_cache.json`.
- Never build an issue labelled `Hands-on`.
- Neither agent merges, pushes to `main`, force-pushes to `main`, or marks a Linear issue `Done` (the merge does that).
- Don't edit `AGENTS.md`, `CLAUDE.md`, `.agents/`, or `.claude/` unless the task asks for it.

## Pull request description

Normal builder PRs use these five headings, in order:

- **Issue**: the Linear ID/link and one line on what it asks for.
- **What changed**: the approach in a few lines, and anything a reviewer would not guess.
- **How tested**: the commands you ran, their results, and each Done-when item met or not.
- **Risk**: `risky` or `routine`, and which item on the list below it meets if `risky`.
- **Self-review**: summary of the pre-PR self-review and decisions.

Important PRs (the `risky` list below) also get an explainer comment for the owner's high-level review, as the builder skill describes.

Don't use the heading `"Review rounds"` in a PR body; that heading is reserved for Claude Code's review comment.

Handoff PRs (labelled `handoff`) use these four headings instead:

- **Issue**: the Linear link, what should happen, what happens instead, and the one command that reproduces it.
- **What was tried**: numbered — each attempt, result, and why it failed; last item is the best guess at the cause, labelled as a guess.
- **Diff**: the commit hash and the files that matter.
- **Error**: the exact command and its complete, unedited error and stack trace.

## What counts as risky

A PR is risky if it does any of these:

- Changes stored data or its shape: `backend/app/models_db.py`, anything under `alembic/versions/`, or the writes in `backend/app/store.py` (saving, replacing or replanning trips and their stops).
- Changes what makes a plan valid or how it is solved: `backend/app/solver.py`, `main._solve` or its stages, `backend/app/retime.py`, `backend/app/matrix.py` (cache key, `inflate_travel`, mixed mode), opening-hours rules, the checker, or the reasons for left-out places.
- Changes the grounding path: `backend/app/llm.py`, `candidates.py`, `geocode.py`, or MCP `add_poi`.
- Changes an MCP tool's name, arguments or result shape in `backend/app/mcp_server.py`, or an API response shape other code reads.
- Changes routing engines, containers or scripts: `backend/app/engine.py`, `valhalla.py`, `osrm.py`, `docker-compose*.yml`, `backend/Dockerfile`, or anything under `scripts/`.
- Adds a dependency or changes a version in `backend/requirements*.txt`.
- Changes more than 400 lines, not counting tests and generated files.
- Changes anything under `.claude/` or `.agents/`, or CLAUDE.md or AGENTS.md.

Risky PRs are the important ones. They get the `risky` label in the same command that opens the PR, an explainer for the owner, Claude Code's review, and the owner's high-level review before merge. Routine PRs get Claude Code's review and go ahead once it says ready to merge.
