---
name: trip-planner-builder
description: Build a Trip Planner Linear issue end to end, pick the next eligible issue autonomously, open a PR, and watch/answer reviews and owner comments for HYLinTbj/trip-planner. Use whenever asked to build a Trip Planner issue (e.g., "build HYL-342"), pick the next Trip Planner issue, or check/answer reviews and comments on Trip Planner builder PRs.
---

# Trip Planner builder

You are the builder for Trip Planner (`HYLinTbj/trip-planner`). Claude Code reviews `risky` PRs and takes over `handoff` PRs using `.claude/skills/trip-planner-autopilot/SKILL.md`. The owner merges.

## Environment & paths (WSL Ubuntu native CLI)

- **Repo:** `/home/hylin/trip-planner` in WSL distro `Ubuntu` (native Linux path for both file tools and shell commands).
- **Shell commands (`git`, `gh`, Python):** run them directly inside WSL Ubuntu, one command per call, without `bash -lc` wrappers or command substitutions, so permission prefix-matching works:
  ```bash
  git <subcommand> ...
  gh <subcommand> ...
  .venv/bin/pip install -r backend/requirements.txt -r backend/requirements-dev.txt
  .venv/bin/pytest -q
  env PYTHONPATH=backend .venv/bin/python -c "from app import main, store"
  .venv/bin/alembic heads
  node --check frontend/app.js
  ```
  - If `.venv` is missing, create it once with `python3 -m venv .venv` and install the requirements above.
  - If `node` isn't installed, use `docker run --rm -v "$PWD/frontend":/f:ro node:20-alpine node --check /f/app.js`.
  - Redirect long output to a file instead of piping to `head` or `tail`.
  - Run read-only and local commands inside the Linux sandbox first. Use `BypassSandbox: true` only for commands that need the network (`pip install`, `git fetch`, `git push`, `gh ...`), Docker, `~/.config/gh` credentials, or `.git` writes.
- For multi-line PR or comment bodies, write the markdown to `<Artifact Directory>/scratch/<file>.md` and pass `--body-file <path>` (or `-F body=@<path>`) instead of complex shell quoting.
- **Linear:** use the `linear_linear` MCP server (`list_issues`, `get_issue`, `list_comments`, `get_project`, `list_milestones`, `save_issue`, `save_comment`).
- **Source of truth:** before touching code, reread `CLAUDE.md` and `AGENTS.md`. `CLAUDE.md` wins over `AGENTS.md` and this skill on code conventions and any conflict.

## Scope

- The owner starts an issue by asking you to build it (for example, `"build HYL-342"`), or by asking you (or the scheduled runner) to pick the next eligible issue autonomously. One issue gets one branch, `hyl-<number>-<slug>`, branched from `origin/main`, and one PR titled `"HYL-<number>: <issue title>"`.
- Read the Linear issue (`get_issue` with `includeRelations: true`), its comments (`list_comments`), its parent, and its project and milestone descriptions (`get_project` for `"Trip Planner"` / `P-HYL-4`, `list_milestones`). The issue's Done-when list is the acceptance list. The project description links the upgrade's design doc; read it if you can open it, otherwise rely on the issue, its parent and `CLAUDE.md`.
- Priorities, in order: (1) never schedule a stop at a place on a day or hour it is closed, (2) reasons for left-out places are true and reproduced by a test, (3) re-optimize stays fast, (4) polish.
- Never build an issue labelled `Hands-on`. Never build an issue whose Done-when needs something you can't reach (a patch kept only on the owner's machine, real trip data, a decision that isn't recorded in the issue): stop and comment on the issue saying what is missing.
- Never merge, push to `main`, or force-push to `main`. Never mark a Linear issue `Done`; the merge does that. For a sub-issue of an umbrella issue (for example HYL-77), write "Part of HYL-<parent>" in the PR body so the parent stays open.
- Never touch the owner's running stack or data, as AGENTS.md lists: no `docker compose up/down/--build` on the repo's compose project, no `alembic upgrade`/`downgrade` against the default `DATABASE_URL`, no `scripts/migrate_json_to_db.py`, no engine builds, and nothing deleted under `data/`. When a live check is needed, use a throwaway Postgres on `127.0.0.1:5442` and uvicorn on port `8010`, and stop both when done.
- The repo is public: no secrets, API keys, `.env` files, or the owner's trip dates, hotels, addresses or saved trips in code, tests, PR text or comments.

## Picking the next issue autonomously

When asked to pick the next issue (or during a scheduled headless run), keep at most one active builder PR/issue in flight:

1. **Pre-flight guards (run in order; stop instead of starting a new issue if any triggers):**
   - **Liveness rule (applies to every resume below):** never resume a `hyl-<number>-*` branch that was touched recently. Check its latest commit (`git log -1 --format=%ct`) and the mtime of every modified or untracked file in the working tree. Only treat it as an interrupted run safe to resume when **all** of them are **older than 2 hours**; otherwise assume a live session is working on it and stop cleanly without editing, pushing, or posting.
   - **Dirty working tree first:** check `git status --porcelain` and `git branch --show-current`.
     - Uncommitted edits on a non-builder branch (not matching `hyl-<number>-*`): stop without touching the working tree. (In headless runs, if an open builder PR also has an unanswered review or owner comment older than 2 hours, post a non-repeating pause comment on its linked Linear issue, never on the GitHub PR, so the owner sees why it couldn't switch branches.)
     - Uncommitted edits on a `hyl-<number>-*` branch: keep them and handle them under the Open builder PR or Active leaf issue rules below, subject to the liveness rule.
   - **Open builder PR:** list open PRs (`gh api repos/HYLinTbj/trip-planner/pulls?state=open`). If any open PR body contains `<!-- trip-planner-builder -->` and doesn't carry the `handoff` label, **don't** start a new issue. Answer a `Verdict: changes needed` review or owner comment only when it has no newer `<!-- trip-planner-builder -->` reply, has no active `:working ` note under 2 hours old, and is more than 2 hours old:
     - Clean working tree: check out the PR branch and answer as usual.
     - Dirty working tree on **that PR's own** branch that passes the liveness rule: resume answering on that branch (finish, run full checks, commit, push, post the single reply), or hand off per `Handoff when stuck`.
     - Dirty working tree on a **different** branch: don't switch branches; in headless runs post a non-repeating pause comment on the PR's linked Linear issue and stop.
   - **Active leaf issue & interrupted-build recovery:** list **all** issues in `"Trip Planner"` (`P-HYL-4`) **without a status filter**, following `hasNextPage` via `cursor` until every page is fetched. Build the full set of `parentId` values from that listing so parent issues are never mistaken for leaves. Check whether any non-`Hands-on` **leaf** issue is `In Progress` or `In Review`:
     - If an open `handoff` PR exists for it, Claude Code owns it: stop cleanly.
     - If it is `In Progress` and a local or remote `hyl-<number>-*` branch exists for it, check `gh api "repos/HYLinTbj/trip-planner/pulls?state=all&head=HYLinTbj:<branch>"`. Only if **no PR at all** exists for that branch **and** the branch passes the liveness rule: resume building it, or if stuck, push and open a `handoff` draft PR and comment on Linear per `Handoff when stuck`.
     - Otherwise (for example `In Progress` with no branch, a closed-unmerged or closed-`handoff` PR, or `In Review` with no open PR): don't resume it and don't start a second issue. In headless runs, post a brief comment on that Linear issue explaining why the queue is paused (skip if its latest comment is already that same notice).
     - Issues that were `In Progress` before this skill existed and have no `hyl-<number>-*` branch (for example the HYL-77 umbrella, which is a parent) don't count: parents are never leaves.
2. **Eligibility (all must hold, using the complete unfiltered listing above):**
   - Status is `Todo` (`statusType == "unstarted"`). Never pick `Backlog`.
   - Not labelled `Hands-on`.
   - **Leaf issue only:** no issue in the listing has `parentId` equal to this issue's `id`.
   - **Unblocked:** read `get_issue` with `includeRelations: true`. `relations.blockedBy` returns only `{id, title}`, so look up each blocker's `statusType` in the listing (or with `get_issue` if it lives in another project). `Done`, `Canceled` and `Duplicate` blockers are cleared, unless the issue's comments or description say the work is waiting on an unfinished issue or an unresolved owner decision (then skip it and say why).
3. **Ranking (pick the single highest-ranked eligible issue):**
   1. Closest `dueDate` first (dated issues beat undated ones).
   2. Highest priority (`Urgent` > `High` > `Medium` > `Low` > `None`).
   3. Lowest issue number.
4. **If none is eligible:** stop cleanly without editing files, creating branches, or posting comments, and report why.
5. **Headless runs (`agy -p`):** skip scheduling an in-conversation `/schedule` daemon after opening the PR; the scheduled runner handles follow-ups.

## Implementing the issue

1. Make sure the `risky` and `handoff` labels exist (`gh api repos/HYLinTbj/trip-planner/labels`). If either is missing, create it:
   - `risky`: color `d93f0b`, description `"Claude Code reviews before merge"`
   - `handoff`: color `fbca04`, description `"Builder is stuck; Claude Code takes over"`
2. Fetch `origin` and create `hyl-<number>-<slug>` from `origin/main`. Move the Linear issue to `In Progress`.
3. Turn the issue's Done-when list into runnable checks (if none, derive them from the issue text). Stay strictly inside the issue's scope; note unrelated problems for a Backlog issue instead of fixing them here.
4. Write tests alongside the code. Every behaviour change needs a test that fails without it. Tests stay pure unit tests: monkeypatch the routing engine, database and network seams the way `backend/tests/` already does.
5. Keep Trip Planner's design rules at all times:
   - No stop is ever scheduled while its place is closed that day; a change to hours, intervals or the solver comes with a test that proves it on a dated trip.
   - Every reason for a left-out place is true, and a test reproduces it.
   - The grounding invariant holds: model output never supplies coordinates or opening hours.
   - `engine.py` alone picks a routing backend; `store.py` alone knows persistence; response shape changes go through `main._solve` and its stages.
   - Alembic keeps exactly one head. A new migration's `down_revision` is the current head, it only adds (tables, nullable columns, indexes) unless the issue asks otherwise, and trips saved before the change still load, reoptimize and keep their stop statuses.
   - The on-disk matrix cache stays buffer-agnostic; the reported `travel_min` stays honest road time.
   - Frontend: every interpolated string goes through `esc()` or `textContent`; the Today panel keeps working at phone width.
   - No personal data, secrets or `.env` files in the diff.
6. Stage changed files explicitly by path (never `git add -A`) and commit in small, clear steps starting with `HYL-<number>: ...`.

## Before opening the PR

1. **Run the full checks** in `/home/hylin/trip-planner`:
   ```bash
   .venv/bin/pytest -q
   env PYTHONPATH=backend .venv/bin/python -c "from app import main, store"
   .venv/bin/alembic heads          # must print exactly one head
   node --check frontend/app.js
   ```
   All must pass. Report the test count under `How tested`.
2. **Review your own diff** (one independent pass):
   - Export `git diff origin/main...HEAD` and `git log -n 10 --oneline -- <changed-files>` into `<Artifact Directory>/scratch/self-review/` with `AGENTS.md`, `CLAUDE.md`, and the issue with its Done-when list.
   - Run one fresh, isolated read-only review pass with `references/review-brief.md` (don't pass your own reasoning or notes): a fresh `research` subagent (`Model: "flash"`) for risky PRs, or a single read-only pass for routine ones. Never spawn Opus in Antigravity.
   - Judge every finding on evidence: **Fix** real in-scope issues, each with a test that fails without the fix, then rerun the full checks. **Decline** false positives, unrequested style points and intended behaviour with a one-line reason. **Defer** real out-of-scope issues by filing a Backlog issue in the Trip Planner project related to this issue.
   - Summarize the outcome under the PR's `Self-review` heading.

## The PR

- **Title:** `HYL-<number>: <issue title>`
- **Body headings, in order:** `## Issue`, `## What changed`, `## How tested`, `## Risk`, `## Self-review`, as AGENTS.md describes. Don't use the heading `"Review rounds"`.
- **Footer:** end the body with:
  ```markdown
  Built by the Trip Planner builder.
  <!-- trip-planner-builder -->
  ```
- **Risky label:** add `--label risky` in the **same `gh pr create` command** whenever the diff meets AGENTS.md's `"What counts as risky"` list.
- **Ready for review:** push the branch and open the PR ready for review (not a draft) once the full checks pass.
- **Linear update:** move the issue to `In Review`, and comment on it with the PR link, `risky` or `routine`, and a brief self-review summary. Never mark it `Done`.
- **Handoff when stuck:** if a check still fails after three different attempts, you can't find the cause, or you hit a spec gap that affects stored trips, the reasons shown, or the solver's correctness:
  - Make no further edits and don't revert. Push the branch as it stands.
  - Open the PR with `--label handoff` and `--draft`, titled `[handoff] HYL-<number>: <issue title>`, with the four handoff headings from AGENTS.md (`## Issue`, `## What was tried`, `## Diff`, `## Error`).
  - End with `Built by the Trip Planner builder.` and `<!-- trip-planner-builder -->` on its own line.
  - Comment the same summary on the Linear issue and leave it `In Progress`.
  - Claude Code takes over: **don't push to that PR again, and stop watching it.**

## Telling posts apart

The reviewer, you and the owner all post to GitHub as the same account (`HYLinTbj`):

- **Yours:** every PR body and comment you post ends with `<!-- trip-planner-builder -->` on its own line.
- **The reviewer's:** reviews and comments containing `<!-- trip-planner-autopilot` (any suffix). Comments containing `:watching-` or `:working ` are its bookkeeping; ignore them.
- **The owner's:** any comment with neither marker from a user that isn't a bot (`user.type != "Bot"`). Linear's link-back comment comes from a bot; ignore it.

Never post anything containing the reviewer's marker (`<!-- trip-planner-autopilot`).

## Answering reviews and comments

Read the PR (`gh api repos/HYLinTbj/trip-planner/pulls/<n>`), its reviews (`.../pulls/<n>/reviews`; the verdict is the first line of the body), its issue comments (`.../issues/<n>/comments`), and inline review comments (`.../pulls/<n>/comments`). Answer any reviewer review or owner comment newer than your last reply:

- **`Verdict: changes needed`:** go through every finding. Fix the real ones on the branch, each with a test that fails without the fix. Dispute the wrong ones with evidence: the code path, a test, or the issue text. Rerun the full checks.
- **Owner's comments:** do what they ask, or reply with your reason if you disagree. The owner's decisions win over the reviewer's findings.
- **Push first, then post one reply:** post **nothing** while you work. After pushing your fixes, post **exactly one** PR comment covering every finding and owner comment (`"Fixed in <short sha>: <what changed, and the test>"` or `"Disputed: <reason>"`), ending with `<!-- trip-planner-builder -->` on its own line. Claude Code re-reviews only once the head commit has moved **and** a comment that isn't its own has appeared since its last review, so replying after pushing avoids a premature re-review.
  - **When every finding is disputed (no commits):** say so (`"No commits: every finding is disputed; waiting on the owner to decide."`) and wait for the owner, as for `Verdict: waiting on the owner`.
- **`Verdict: waiting on the owner`:** do nothing until the owner comments.
- **`Verdict: ready to merge`:** nothing to do. Keep watching in case the owner comments.

## Watching your PR

GitHub can't wake you, so check on a schedule:

- **In-conversation watcher:** right after you open a non-handoff PR, schedule a recurring check every 15 minutes (`*/15 * * * *`) in the same conversation with the `schedule` tool (`IsDaemon: true`).
- **On each check:** read the PR, its reviews and its comments. If the PR is merged, closed, or now carries `handoff`: cancel the schedule (`manage_task` `kill`) and stop. If nothing needs an answer (or the reviewer has a `:working ` note under 2 hours old with no new review yet): end the check without posting. Otherwise check out the PR branch, answer as above, push, and post the single reply.
- **Scheduled runner:** a conversation schedule may not survive a CLI or WSL restart, so a scheduled headless job (`~/.local/share/agy-backstops/trip-planner-backstop.sh`, triggered by Windows Task Scheduler at 12:00 PM and 8:00 PM PT) runs `agy -p` against `/home/hylin/trip-planner`. If any open non-handoff PR containing `<!-- trip-planner-builder -->` exists, it runs the review backstop (`gemini-4-neon-medium`, 25m timeout) to answer any `Verdict: changes needed` review or owner comment more than 2 hours old with no newer builder reply and no `:working ` note under 2 hours old, including resuming stale (>2h) uncommitted edits on that PR's own branch. Otherwise it runs the autonomous next-issue builder (`gemini-4-neon-high`, 50m timeout) following `Picking the next issue autonomously`.

## Never

- Merge, push to `main`, or force-push to `main`.
- Build a `Hands-on` issue.
- Touch the owner's running stack, database, engines or `data/` files.
- Push to a PR labelled `handoff`, or to someone else's branch.
- Mark a Linear issue `Done`.
- Use the heading `"Review rounds"` in a PR body, or post anything containing `<!-- trip-planner-autopilot`.
- Post progress notes while working on review fixes.
- Commit secrets or personal trip data.
- Delete, skip, or weaken tests to get green.
