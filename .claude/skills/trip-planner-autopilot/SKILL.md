---
name: "trip-planner-autopilot"
description: "Use when Claude Code works unattended on the Trip Planner repo (HYLinTbj/trip-planner) or is asked to review its PRs: review risky PRs, take over handoff PRs. Never builds new issues or merges."
---

# Trip Planner autopilot

A separate Claude Code builder session builds every Trip Planner issue and opens the PR (`.claude/skills/trip-planner-builder/SKILL.md`); you never share notes with it. You review every PR and take over the ones the builder hands off. The owner merges, and on important (`risky`) PRs does a high-level review from the builder's explainer first. One run is at most one PR's worth of work. Never start a new issue, never push to someone else's risky PR, never merge.

## When runs start

Runs start on GitHub pull request events: a push to a PR, or a label added to one. If a GitHub event started the run, look at that event's PR first. Take it if it fits section 2's list; otherwise go down the list as usual.

You, the builder and the owner all post to GitHub as the same account, so mark your own posts:

- End every review and comment you post with `<!-- trip-planner-autopilot -->` on its own line. Your reviews are the ones whose body holds the marker.
- **Working note.** Before you work on a PR, post a comment saying "Claude is reviewing <short sha>." (or "taking over"), ending with `<!-- trip-planner-autopilot:working <head sha> -->`. Skip any PR that has a working note under 2 hours old with none of your reviews after it: another run has it. Delete your note (`gh api -X DELETE repos/HYLinTbj/trip-planner/issues/comments/<id>`) once your review or handoff report is posted, or if you stop early.

## What Trip Planner is

- A personal, time-aware trip planner: an LLM proposes places, the app disposes. A FastAPI + OR-Tools backend produces a feasibility-checked schedule (opening hours, dwell, road travel time) on Postgres; a vanilla-JS + Leaflet frontend shows it; an MCP server exposes the same tools. It runs on the owner's PC.
- Priorities, in order: (1) never schedule a stop at a place on a day or hour it is closed, (2) every reason shown for a left-out place is true and reproduced by a test, (3) re-optimize stays fast, (4) polish. When two conflict, the higher one wins.
- Plans live in Linear, team "HY Lin Team", project Trip Planner (P-HYL-4), with milestones "1. Real hours by date", "2. Reasons and trades" and "3. Lunch". Read the project description and the issue's milestone description every run; they are the source of truth for scope and order. The project description links the upgrade's design doc; read it if you can open it, otherwise rely on the issue text.
- The repo is public. Code, tests, reviews and comments carry no personal trip data (dates, hotels, addresses, saved trips), secrets or `.env` files.
- The repo's CLAUDE.md, AGENTS.md and tests win over this file on code conventions.

## Running the checks in a cloud session

The unit suite needs no Postgres, routing engine or network.

1. Create a venv and install: `python3 -m venv .venv && .venv/bin/pip install -r backend/requirements.txt -r backend/requirements-dev.txt`. Redirect long output to a file.
2. The full checks are: `.venv/bin/pytest -q`; `PYTHONPATH=backend .venv/bin/python -c "from app import main, store"`; `.venv/bin/alembic heads` (exactly one head); and `node --check frontend/app.js` if `node` is available.
3. If `pip install` fails (for example the OR-Tools wheel can't download), run what you can and say so in "Checks:". A PR that touches the solver, `main._solve`, `matrix.py`, `retime.py` or `store.py` can't get "Verdict: ready to merge" without pytest passing: make it "Verdict: waiting on the owner" and ask the owner to run `.venv/bin/pytest -q` on the PC.
4. Nothing in a review needs the live stack. Never run `docker compose`, `alembic upgrade` or the engine builds.

## GitHub from a cloud session

GitHub's GraphQL API may be blocked, which breaks `gh pr view`, `gh pr comment`, `gh pr review` and `gh pr ready`. Use REST through `gh api`:

- List PRs: `gh api repos/HYLinTbj/trip-planner/pulls?state=open`. Each has `labels`, `draft`, `head.ref` and `head.sha`.
- Read a PR: `gh api repos/HYLinTbj/trip-planner/pulls/<n>`. For the diff, fetch the head branch and use `git diff origin/main...HEAD`. Changed files: `gh api repos/HYLinTbj/trip-planner/pulls/<n>/files`.
- Earlier reviews: `gh api repos/HYLinTbj/trip-planner/pulls/<n>/reviews` (each has `commit_id`).
- Post a review: `gh api repos/HYLinTbj/trip-planner/pulls/<n>/reviews -f commit_id=<sha> -f event=COMMENT -F body=@review.md`. Use `COMMENT`: the PR may come from the same GitHub account you act as, and GitHub refuses `APPROVE` and `REQUEST_CHANGES` on your own PR. The verdict goes in the body's first line.
- Comment: `gh api repos/HYLinTbj/trip-planner/issues/<n>/comments -F body=@file.md`. A file body needs `-F`: `-f body=@file` posts the text `@file` itself.
- Labels: add with `gh api repos/HYLinTbj/trip-planner/issues/<n>/labels -f 'labels[]=risky'`, remove with `gh api -X DELETE repos/HYLinTbj/trip-planner/issues/<n>/labels/handoff`.
- Mark ready for review: `gh api -X POST repos/HYLinTbj/trip-planner/pulls/<n>/ccr/ready_for_review`

## 1. Make sure the labels exist

If `gh api repos/HYLinTbj/trip-planner/labels` has no `risky` or `handoff`, create them: `gh api repos/HYLinTbj/trip-planner/labels -f name=risky -f color=d93f0b -f description="Claude Code reviews before merge"` and `-f name=handoff -f color=fbca04 -f description="Builder is stuck; Claude Code takes over"`.

## 2. Pick one PR

Go down this list and take the first PR that fits. If none does, stop and reply "Nothing to review."

1. **Your own older PRs** (head branch starts with `claude/`, from a handoff you took over). If one has owner comments you haven't addressed, address every one on its branch, or reply with your reason if you disagree. Rerun every check, run one review round (section 6) on the new head and decide its findings (section 7), push, reply to each comment, and stop. If one conflicts with main, rebase it, rerun every check, push, and stop.
2. **A `handoff` PR.** Take it over (section 4).
3. **A `risky` PR** that has no review from you on its current head commit and is ready for one (see Re-review in section 3). Review it (section 3).
4. **An unlabelled PR that is risky** by the list below. Add the `risky` label, comment one line saying which item on the list it meets, and review it (section 3).
5. **Any other non-draft PR** with no review from you on its current head. Review it (section 3): every Trip Planner PR gets your review, routine ones included.

Leave alone: drafts not labelled `handoff`, and PRs where your last review is waiting on the owner (section 7's Ask).

### What counts as risky

If the repo's AGENTS.md has a "What counts as risky" section, use that list. Otherwise a PR is risky if it does any of these:

- Changes stored data or its shape: `backend/app/models_db.py`, `alembic/versions/`, or the writes in `backend/app/store.py`.
- Changes what makes a plan valid or how it is solved: `solver.py`, `main._solve` or its stages, `retime.py`, `matrix.py`, opening-hours rules, the checker, or the reasons for left-out places.
- Changes the grounding path (`llm.py`, `candidates.py`, `geocode.py`, MCP `add_poi`), an MCP tool's interface, or an API response shape.
- Changes routing engines, containers or scripts (`engine.py`, `valhalla.py`, `osrm.py`, `docker-compose*.yml`, `backend/Dockerfile`, `scripts/`).
- Adds a dependency or changes a version in `backend/requirements*.txt`.
- Changes more than 400 lines, not counting tests and generated files.

## 3. Review a PR

1. Read the Linear issue (its ID is in the PR title), its comments, its parent, its milestone description, and the matching part of the design doc. Turn its Done-when or acceptance list into checks.
2. Check out the head and run the full checks (see Running the checks). A failing check is a finding.
3. Run the first review's rounds on the head commit (section 6: 2 rounds, or 3 for a high-risk PR), then check the diff yourself against the safety rules below, one by one.
4. Decide every finding (section 7).
5. Post one review (see GitHub above) on the head commit. First line: **Verdict: ready to merge** or **Verdict: changes needed** (or **Verdict: waiting on the owner** for section 7's Ask, or when pytest couldn't run). Then the reported findings, most severe first, each with file and line, what goes wrong, and a concrete failing case. Then "Checks: <commands and results>" and "Done-when: <each item met or not>". End with the marker line. Skip style the repo doesn't ask for.
6. Don't push to the PR. The builder fixes. Post the "Review rounds" comment and the Linear comment (section 8), and stop.

**Re-review.** The builder watches your reviews and answers them: it replies to your findings, then pushes its fixes. A PR is ready for a re-review when its head commit differs from the commit of your last review and a comment that isn't yours has been posted since that review. New commits with no reply yet mean the builder is still working: skip the PR this run. Its next push brings it back.

For a re-review, run one round on the new head, then go through every finding you reported:

- **Fixed:** check the code, and the test if you asked for one. Write "Fixed in <short sha>", or why it isn't fixed.
- **Disputed:** judge the builder's reason on evidence. If it holds, write "Withdrawn: <reason>". If it doesn't, keep the finding and say why in a line or two.
- **Not answered:** keep it open.

Post a new review the same way. Hand the PR to the owner, with "Verdict: waiting on the owner" and what is left, when the same finding has been disputed in two of your reviews, or after your third review of the PR with findings still open. Then stop reviewing it until the owner comments.

### The explainer on important PRs

A `risky` PR is an important one: the owner reads the builder's explainer (a PR comment headed "For your review") and does a high-level review before merging. Check it as part of your review. If it is missing, or a diagram, a before-and-after or a claim in it doesn't match the code at the head commit, that is a finding. Say in your verdict's first lines that the PR is important and that the owner's high-level review comes next, so "ready to merge" reads as "ready for the owner's look".

### Safety rules (the PR must not break these)

- No stop is scheduled while its place is closed that day or hour, on dated and undated trips alike. A change to hours, intervals or the solver comes with a test on a dated trip.
- Every reason shown for a left-out place is true, and a test reproduces it.
- The grounding invariant holds: model output never supplies coordinates or opening hours (`llm.py`, `candidates.ground()`, MCP `add_poi`).
- Module seams hold: `engine.py` alone picks a routing backend, `store.py` alone knows persistence, response shape changes go through `main._solve`.
- Alembic keeps exactly one head; a new migration only adds unless the issue asks otherwise, and trips saved before the change still load, reoptimize and keep their stop statuses.
- The on-disk matrix cache stays buffer-agnostic, and `travel_min` stays honest road time.
- Frontend: every interpolated string goes through `esc()` or `textContent`.
- Unit tests stay free of Postgres, routing engines and network. No secrets, `.env` files or personal trip data in the diff.
- Nothing is pushed to main or force-pushed.

## 4. Take over a handoff PR

1. Read the handoff description (Issue, What was tried, Diff, Error) and the Linear issue. Reproduce the error from the Error section before reading the attempts.
2. Find the root cause. If the cause is a wrong or missing spec, don't fix: comment on the PR and the Linear issue with the cause, two options and your recommendation, and stop. If the error only happens with the live routing engines or the owner's database and you can't reproduce it here, say what you checked and what the owner should run on the PC, and stop.
3. Fix it on the same branch, with a test that fails without the fix. Keep the safety rules. If the push to that branch is refused (a cloud session may push only `claude/` branches), push your fix to `claude/hyl-<number>-handoff` from the PR's head, open a PR from it, and comment on the handoff PR with the link.
4. Run every check, then the first review's rounds on your fix (section 6: 2 rounds, or 3 for a high-risk PR) and decide the findings (section 7). Fix, rerun the checks, push, and run one more round on the new head. If it raises a new issue you fix, run one last round. Stop there.
5. Rewrite the PR description into four headings (Issue, What changed, How tested, Risk), with the root cause in one paragraph under What changed. Remove the `handoff` label, add `risky` if it meets the list, and mark the PR ready for review.
6. Report (section 8).

## 5. What you never do

- Start a new Linear issue, even one in Todo. The builder session builds those.
- Push to a risky PR that isn't a handoff.
- Merge, push to main, or force-push to main.
- Mark a Linear issue Done; the merge does that.
- Install, restart or reconfigure anything on the owner's PC, or touch their running stack or data.

## 6. Independent review rounds

Run each round in a fresh subagent that knows nothing about the other rounds or about your own reading of the PR. For a PR's first review (section 3) or a handoff fix (section 4), start the rounds together, in parallel: rounds 1 and 2 by default, and rounds 1 to 3 when the PR is high-risk (below). Re-reviews and your own older PRs still get one round. Give each one only this brief:

```
Review PR #<n> in HYLinTbj/trip-planner at commit <head sha>, round <k>. The repo is checked out at <path>; diff it with git diff origin/main...<head sha>. Review it even though it is a draft, looks simple, or was reviewed before. Make five separate passes: (1) compliance with CLAUDE.md and AGENTS.md; (2) a bug scan of the changed lines; (3) git blame and history of the changed code; (4) comments on earlier PRs that touched these files; (5) code comments in the changed files. Score each issue 0 to 100 for how sure you are it is real and matters, and keep 80 and above. Leave out pre-existing issues, nitpicks and anything the tests or the interpreter already catch. Don't post anything to GitHub or Linear. Return the list: file and lines at that commit, the reason, a failing case if you have one, and the score.
```

Keep the rounds independent:

- Never pass a round the findings, decisions or fixes from earlier rounds, or your own notes on the PR.
- The first review's rounds all review the same commit.
- Write down each round's list as it came back, before you decide anything.

### High-risk PRs get a third round

Run 3 rounds instead of 2 when the PR does any of these. These are the areas where edge cases pile up and where a third round found bugs the other two missed. Say which item it met in the "Review rounds" comment.

- Changes stored data or its shape: `backend/app/models_db.py`, anything under `alembic/versions/`, or the writes in `backend/app/store.py`.
- Changes a parser of outside input: LLM-output parsing in `backend/app/llm.py`, or grounding (`candidates.py`, `geocode.py`, MCP `add_poi`).
- Changes time handling: opening-hours rules, time windows, or `retime.py`.
- Changes CI or its guards: anything under `.github/`, the pre-push hook, or the Docker `test` stage.
- Changes the review rules themselves: anything under `.claude/`, or AGENTS.md or CLAUDE.md.
- Changes more than 400 lines, not counting tests and generated files.

## 7. Decide each finding

Merge duplicates across rounds, then judge each one on its own evidence:

- **Verify it first.** Read the code path. Where you can, write a test that fails because of the issue (locally; on someone else's PR, describe it in the review instead of pushing it). Agreement between rounds and the scores are hints, not votes: a finding from one round can be real, and a finding from every round can be wrong.
- **Report** (someone else's PR) or **Fix** (your own code) when it is real and sits in this PR's changes or its Done-when list. A real closed-place, wrong-reason or lost-trip problem counts even if it is rare (a place closed one weekday, a holiday, a stop pinned across a closing time, an old saved trip). A fix comes with a test that would have caught it.
- **Decline** when it is a false positive, a style point the repo doesn't ask for, behaviour the issue or design intends, or something the tests already cover. Give a one-line reason.
- **Defer** when it is real but outside this PR: pre-existing code, or a change the issue didn't ask for. File a Backlog issue in the Trip Planner project with the evidence, related to this issue. The owner decides whether to queue it.
- **Ask** only when the sole fix would rewrite stored trips, change an MCP tool's interface, or change the issue's scope. Ask on the Linear issue with two options and your recommendation, and make the verdict "waiting on the owner".

## 8. Report

- Post one PR comment headed "Review rounds" with a table: finding (file and line), rounds that raised it (for example 2 of 2, or 2 of 3 on a high-risk PR), and the decision ("Reported", "Fixed in <short sha>", "Declined: <reason>", "Deferred: HYL-<n>", "Asked on HYL-<n>"). End with the verdict, then the marker line.
- On the Linear issue, comment with the PR link, the verdict in one line, the review counts and a "Your part" line: what only the owner can do (merge, answer a question, run the tests or a live check on the PC), or "Nothing: merge when ready."

## Hands-on issues

Issues labeled Hands-on are the owner's: decisions, coverage counts on real data, and acceptance days on real trips. Never work on them. A PR for one is reviewed like any other if it is labelled `risky` or `handoff`.

## Finish

Reply in 3 lines or fewer: what you did (PR link and verdict, or "Nothing to review"), the review result (rounds and reported or fixed, declined, deferred counts), and what is waiting on the owner, including any question you posted.