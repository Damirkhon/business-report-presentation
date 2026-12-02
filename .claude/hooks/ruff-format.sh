#!/usr/bin/env bash
# PostToolUse(Write|Edit) — auto-format & lint-fix the Python file that was just written,
# so `make check` (ruff format --check + ruff check) stays green. Best-effort and always
# non-blocking: it never fails the tool call.
set -uo pipefail

PROJECT_DIR="${CLAUDE_PROJECT_DIR:-$(pwd)}"

payload="$(cat)"
file_path="$(printf '%s' "$payload" | python3 -c 'import json, sys
try:
    data = json.load(sys.stdin)
except Exception:
    print(""); sys.exit(0)
print(data.get("tool_input", {}).get("file_path", ""))' 2>/dev/null || true)"

case "$file_path" in
  *.py) ;;
  *) exit 0 ;;
esac

[ -f "$file_path" ] || exit 0
command -v uv >/dev/null 2>&1 || exit 0
cd "$PROJECT_DIR" 2>/dev/null || exit 0

uv run ruff format "$file_path" >/dev/null 2>&1 || true
uv run ruff check --fix "$file_path" >/dev/null 2>&1 || true
exit 0
