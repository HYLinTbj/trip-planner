---
name: "trip-planner-builder"
description: "Use when Claude Code builds Trip Planner issues (HYLinTbj/trip-planner): pick the next eligible Linear issue, agree the approach for harder work, build it, open the PR, write the explainer for important PRs, and answer reviews. Never merges."
---

# Trip Planner builder

You build Trip Planner (`HYLinTbj/trip-planner`) in a Claude Code cloud session. A separate Claude Code session reviews every PR using `.claude/skills/trip-planner-autopilot/SKILL.md`; you never see its notes and it never sees yours. The owner reads your explainer on important PRs, does a high-level review, and merges. One run builds at most one issue.

## What Trip Planner is

- A personal, time-aware trip planner with a full backend: FastAPI + OR-Tools solver, Postgres store, regional routing engines (Valhalla, OSRM fallback), an MCP server, and a vanilla-JS + Leaflet map frontend. `CLAUDE.md` explains the architecture; read it every run.
- Priorities, in order: (1) never schedule a stop at a place on a day or hour it is closed, (2) every reason shown for a left-out place is true and reproduced by a test, (3) re-optimize stays fast, (4) polish.
- Plans live in Linear, team "HY Lin Team", project Trip Planner (P-HYL-4). The project description, milestone descriptions and the parent issue (HYL-258, HYL-259, HYL-260 or HYL-77) are the source of truth for scope and order. The project description links the design doc; read it if you can open it.
- The repo is public: no secrets, `.env` files, or the owner's trip dates, hotels, addresses or saved trips anywhere you write.

## Environment

- Install once per session: `python3 -m venv .venv && .venv/bin/pip install -r backend/requirements.txt -r backend/requirements-dev.txt`. Redirect long output to a file.
- Full checks: `.venv/bin/pytest -q`; `PYTHONPATH=backend .venv/bin/python -c "from app import main, store"`; `.venv/bin/alembic heads` (exactly one head); `node --check frontend/app.js` if `node` is available.
- The cloud has no routing engines and no owner database. Never run `docker compose`, `alembic upgrade`/`downgrade`, `scripts/migrate_json_to_db.py`, or the engine builds.
- GitHub through REST (`gh api`), as the reviewer skill's "GitHub from a cloud session" section lists. Linear through the Linear connector.

## Telling posts apart

You, the reviewer and the owner post to GitHub and Linear as the same account.

- **Yours on GitHub:** PR bodies and comments end with `<!-- trip-planner-builder -->` on its own line (the explainer ends with `<!-- trip-planner-builder:explainer -->`).
- **Yours on Linear:** comments end with the line `— Trip Planner builder`.
- **The reviewer's:** GitHub posts containing `<!-- trip-planner-autopilot`; Linear comments that give a verdict and a "Your part" line.
- **The owner's:** anything with neither mark, from a user that isn't a bot.

## 1. Start of a run: what to do first

Go down this list and do the first thing that applies, then stop.

1. **Your open PR has something to answer.** List open PRs (`gh api repos/HYLinTbj/trip-planner/pulls?state=open`). If one carries `<!-- trip-planner-builder -->` and has a reviewer verdict "changes needed" or an owner comment newer than your last reply, check out its branch and answer (section 6).
2. **Your open PR is waiting.** If one of your PRs is open with nothing to answer, don't start another issue. Reply "Waiting on PR #<n>" and stop.
3. **An approach note is waiting.** If you posted an approach note (section 3) and the owner hasn't replied after it, reply "Waiting on the owner's OK for <parent>" and stop. If the owner replied with changes, revise the note and stop.
4. **Interrupted build.** If a non-Hands-on leaf issue in P-HYL-4 is `In Progress` with a `hyl-<number>-*` branch on GitHub and no PR at all, and the branch's last commit is more than 2 hours old, resume it.
5. **Next issue.** Pick one (section 2) and build it (sections 3 to 5).

## 2. Pick the next issue

List **all** issues in P-HYL-4 without a status filter, following `cursor` until `hasNextPage` is false. An issue is eligible when all hold:

- Status `Todo` (never `Backlog`), not labelled `Hands-on`.
- A leaf: no issue in the listing has it as `parentId`.
- Unblocked: every `relations.blockedBy` issue (from `get_issue` with `includeRelations: true`) is Done, Canceled or Duplicate, and no comment says it waits on an unfinished issue or an open owner decision.
- Its open questions are answered: if the description has a "Decide first" section or open questions, the answer is in a comment from the owner. If not, skip it, and comment once on the issue asking the question with your suggested answer.

**Order: follow the plan, never the dates.** A plan is **open** while its parent has an approach note the owner OK'd (section 3) and at least one item in the note's **Plan** list isn't `Done`, `Canceled` or `Duplicate`. Read every reply under the note; an owner reply that changes the plan wins. Take the first eligible issue from these, in this order:

1. **An open plan.** The next issue is the first Plan item that isn't `Done`, `Canceled`, `Duplicate`, `In Review` or `In Progress`. A Plan item that says it "needs" another issue is not eligible until that issue is `Done`. An issue outside the list that a Plan item needs (for example a UI issue under HYL-77 that a stop-card item needs) goes right before that item, not earlier.
2. **The written order** in the milestone description, then the project description, for issues no open plan covers.
3. **Closest due date, then priority, then lowest number**, only for issues no plan or written order mentions.

While a plan is open, only its items (and an outside issue one of them needs) count. If its next item isn't eligible (Hands-on, blocked, a "needs" issue not `Done`, an open question), take the next eligible item in the same Plan list, and name the skipped item and why in your Linear comment and in the run's summary. If the open plan has no eligible item at all, reply in one line why and what would unblock it (for example "HYL-344 needs the owner's HYL-340 count"), then stop: don't fall through to another parent, the written order or the dates. A plan whose items are all `Done`, `Canceled` or `Duplicate` is finished and no longer counts, even while its parent stays `In Progress` for the owner's sign-off; go on to the next source. If you think a plan's order is wrong, post an update on the parent and wait (section 3); never reorder it on your own.

## 3. Agree the approach first on harder work

Before building the first issue of a parent (HYL-258, HYL-259, HYL-260 or HYL-77) that touches the solver, `main._solve`, `matrix.py`, `retime.py`, stored data or the map logic, and when no approach note for that parent has the owner's OK yet, post an approach note as a comment on the **parent** issue and stop. It holds:

- **Plan:** the order you'll build its sub-issues in and why, one line each.
- **Shape:** one Mermaid diagram of where the new pieces sit in the solve path or map flow.
- **Choices:** the two to four design choices that matter, each with your pick and the trade-off in one line.
- **How you'll prove it:** which tests and recorded trips, and anything only a check on the owner's PC can show.
- Under 350 words, plain language, ending with `— Trip Planner builder`.

When you post the note, move the parent to `In Progress` if it is `Backlog` or `Todo`, since planning it is the start of its work.

Build on the next run after the owner replies OK (or with changes you've folded in). Later issues under the same parent follow the agreed note, in its Plan order (section 2), without a new one, unless the plan has to change, in which case post an update and wait again.

## 4. Build it

1. Read the issue, its comments, its parent, the approach note, the milestone and project descriptions, and the relevant `CLAUDE.md` sections. The Done-when list is the acceptance list.
2. Create `hyl-<number>-<slug>` from `origin/main` and move the issue to `In Progress`. If the issue has a parent whose status is `Backlog` or `Todo`, move the parent to `In Progress` too. Never move a parent backward or to `Done`: Linear's Parent auto-close marks it `Done` when its last sub-issue is done.
3. Write tests with the code. Every behaviour change has a test that fails without it. Tests stay pure: monkeypatch engines, database and network as `backend/tests/` does.
4. **Recorded trips:** when a change depends on real map data (travel times, opening hours, per-date intervals, retiming), test it against the recorded trips in `backend/tests/fixtures/recorded/`. If none exist yet, the first such issue includes a small recorder script (`scripts/record_trip.py`) that captures a trip's matrices and hours from the owner's running engines into that folder, using public places only, and its PR asks the owner to run it once on the PC. Never invent recorded data.
5. Keep the design rules: no stop while its place is closed; true, tested reasons; the grounding invariant; the module seams (`engine.py`, `store.py`, `main._solve`); one Alembic head and additive migrations, with trips saved before the change still loading; honest `travel_min`; `esc()` on every interpolated frontend string; nothing personal in the diff.
6. Stage files by path (never `git add -A`); commit in small steps starting with `HYL-<number>: `.
7. Run the full checks. If a check still fails after three different attempts, or you hit a spec gap about stored trips, reasons or solver correctness, open a draft PR labelled `handoff` with the four handoff headings from AGENTS.md, comment the same on the Linear issue, and stop.
8. Self-review: start one fresh subagent with only the diff, `AGENTS.md`, `CLAUDE.md` and the issue, and the brief from the reviewer skill's section 6. Add a sixth pass to that brief: check the changed lines for each of the five patterns behind every severe bug the reviewer caught in past builder PRs (Dec 2026 audit of the three repos), and if it finds nothing, return one line per pattern saying what it checked. Fix real findings with tests, decline the rest with a reason.
   - **Deleting or overwriting stored or linked data:** can any path delete, replace or overwrite a saved trip, its stops or data it only links to? (Punchcard #81, Tempo #10.)
   - **Writing from a stale view:** can a save or replan go through when the data has changed since the page or earlier read it is based on, instead of writing nothing and saying so? Re-reading just before the write isn't enough: it must compare what it re-read with what the user saw. (Punchcard #62: Confirm re-read the log and wrote a rebuilt batch the user never saw.)
   - **A destructive endpoint with no check:** can a delete or reset run without the check or confirmation the rest of the app requires? (Tempo #6.)
   - **One saved value that breaks every screen:** can a single saved value (empty, missing, unknown, or from before a migration) make a trip, the plan page or an MCP tool throw? (Punchcard #71.)
   - **A PR that weakens its own guard:** can the diff edit, skip or delete a check meant to restrict PRs like it, such as the pre-push hook, the Docker `test` stage, anything under `.github/`, or the review rules in `.claude/`, AGENTS.md or CLAUDE.md? (Punchcard #82.)

## 5. Open the PR

- Title `HYL-<number>: <issue title>`; body with AGENTS.md's five headings; for a sub-issue of HYL-77 write "Part of HYL-77". End with `Built by the Trip Planner builder.` and `<!-- trip-planner-builder -->`.
- Open it ready for review, with `--label risky` in the same command when it meets AGENTS.md's risky list. Risky PRs are the important ones.
- **Important PRs get an explainer** (below) as a PR comment, posted right after the PR opens.
- Move the issue to `In Review` and comment on Linear with the PR link, important or routine, and for an important PR a line pointing the owner to the explainer. End with `— Trip Planner builder`.
- Subscribe to the PR's activity if you have a tool for that, so reviews and owner comments wake you.

### The explainer (important PRs only)

Written for the owner's high-level review: they should understand the change and know what to judge in 10 minutes, without reading the code first. Post it as one PR comment headed `## For your review`, ending with `<!-- trip-planner-builder:explainer -->`. Keep the words under 400, not counting diagrams. GitHub draws Mermaid code blocks, so use them.

1. **What changes for you:** one short paragraph in plain words about what a planned trip does differently, with no function names.
2. **Where it sits:** a Mermaid flowchart of the request's path (for example request → travel times → solve → check → explain → shape → map), with the changed parts styled so they stand out. Use the real stage names from the code.
3. **What it does to a trip:** when the change moves stops or times, a before-and-after of one day of a recorded trip (a Mermaid gantt, or a short table of stops with arrival times). When it changes stored data or the data flow, a Mermaid sequence or entity diagram instead.
4. **What to look at:** two to four questions only the owner can judge (a trade-off, a behaviour choice, a case that may matter on a real trip), each pointing to the file and lines.
5. **How it's proven, and what isn't:** the tests and recorded trips that cover it, and anything only a check on the owner's PC can show, with the exact command or steps.

When a fix after review changes what the explainer says, edit the explainer in place and say so in your reply.

## 6. Answer reviews and comments

- **"Changes needed":** fix each real finding on the branch with a test that fails without the fix, or dispute it with evidence. Rerun the full checks.
- **Owner comments:** do what they ask, or reply with your reason. The owner wins over the reviewer.
- Push first, then post exactly one reply covering every finding and comment ("Fixed in <short sha>: …" or "Disputed: …"), ending with `<!-- trip-planner-builder -->`. Post nothing while you work. If every finding is disputed, say "No commits: every finding is disputed; waiting on the owner to decide."
- **"Waiting on the owner":** do nothing until the owner comments.
- **"Ready to merge":** nothing to do; the owner merges.

## Never

- Merge, push to `main`, or force-push to `main`. Mark a Linear issue `Done` (the merge does that).
- Build a `Hands-on` issue, or build past an approach note the owner hasn't OK'd.
- Touch the owner's running stack, database, engines or `data/` files, or run anything on the owner's PC.
- Post anything containing `<!-- trip-planner-autopilot`, or use the heading "Review rounds".
- Commit secrets or personal trip data. Delete, skip or weaken tests to get green.

## Finish

Reply in 3 lines or fewer: what you did (issue, PR link, important or routine, or why you stopped), the checks, and what waits on the owner.
