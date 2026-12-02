#!/usr/bin/env bash
# PreToolUse(Bash) guard — enforces CLAUDE.md "Git workflow": main stays releasable.
# Blocks `git commit` while on a protected branch, and `git push` to a protected branch.
# Reads the Claude Code hook JSON from stdin. Exit code 2 blocks the tool call and shows
# the message to Claude; exit 0 allows it. Defense-in-depth, not airtight (chained/quoted
# commands can evade prefix matching) — pair it with code review.
set -uo pipefail

PROTECTED_BRANCHES="main master"
PROJECT_DIR="${CLAUDE_PROJECT_DIR:-$(pwd)}"

payload="$(cat)"
cmd="$(printf '%s' "$payload" | python3 -c 'import json, sys
try:
    data = json.load(sys.stdin)
except Exception:
    print(""); sys.exit(0)
print(data.get("tool_input", {}).get("command", ""))' 2>/dev/null || true)"

# Not a command we can inspect — allow.
[ -z "$cmd" ] && exit 0

branch="$(git -C "$PROJECT_DIR" rev-parse --abbrev-ref HEAD 2>/dev/null || echo "")"

is_protected() {
  case " $PROTECTED_BRANCHES " in
    *" $1 "*) return 0 ;;
    *) return 1 ;;
  esac
}

has_git_commit() {
  printf '%s' "$cmd" | grep -Eq '(^|[;&|[:space:]])git([[:space:]]+-[^[:space:]]+)*[[:space:]]+commit([[:space:]]|$)'
}
has_git_push() {
  printf '%s' "$cmd" | grep -Eq '(^|[;&|[:space:]])git([[:space:]]+-[^[:space:]]+)*[[:space:]]+push([[:space:]]|$)'
}
push_targets_protected() {
  printf '%s' "$cmd" | grep -Eq '\bpush\b[^;&|]*\b(main|master)\b'
}

block() {
  echo "BLOCKED by guard-git-branch: $1" >&2
  exit 2
}

if has_git_commit && is_protected "$branch"; then
  block "direct commits to '$branch' are not allowed. Cut a feature branch first, e.g. 'git switch -c feature/<id>-<slug>' (see CLAUDE.md § Git workflow)."
fi

if has_git_push; then
  if is_protected "$branch" || push_targets_protected; then
    block "pushing to a protected branch (main/master) is not allowed. Push your feature/* branch and open a PR instead."
  fi
fi

exit 0
