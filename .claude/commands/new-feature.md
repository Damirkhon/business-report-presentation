---
description: Cut a new feature branch off the latest main, following the CLAUDE.md git workflow.
argument-hint: <feature-id> <short-slug>   (e.g. p1 pipeline-seams)
allowed-tools: Bash(git status:*), Bash(git switch:*), Bash(git checkout:*), Bash(git fetch:*), Bash(git pull:*), Bash(git branch:*)
---

Create a feature branch named `feature/$1-$2` off the latest `main`, per CLAUDE.md.

1. Check the working tree is clean: `git status --short`. If it is dirty, stop and ask whether
   to `git stash` or commit on the current branch first.
2. Update main: `git switch main`, then `git pull --ff-only` (skip the pull if there is no
   remote/upstream configured).
3. Create and switch: `git switch -c feature/$1-$2`.
4. Confirm with `git branch --show-current`.

If `$1` / `$2` are missing, ask for a feature id and short slug (e.g. `p1`,
`pipeline-seams`; ids are plan phases `p<N>` from `docs/agent-plan.md`, or `f<N>`
for features outside the plan).