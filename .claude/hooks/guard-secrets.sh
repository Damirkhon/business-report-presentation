#!/usr/bin/env bash
# PreToolUse(Bash) guard — no shell command may touch secret files.
# The Read deny rules in settings.json only cover the Read tool; `cat .env`, `grep . .env`,
# `cp .env /tmp`, `curl -d @.env …` would all bypass them. This blocks any Bash command that
# mentions a .env file (except .env.example) or a client_secret file.
# Exit 2 blocks the call and shows the message to Claude; exit 0 allows it.
# Deliberately broad: a false positive costs a rephrase, a false negative leaks a secret.
set -uo pipefail

payload="$(cat)"
cmd="$(printf '%s' "$payload" | python3 -c 'import json, sys
try:
    data = json.load(sys.stdin)
except Exception:
    print(""); sys.exit(0)
print(data.get("tool_input", {}).get("command", ""))' 2>/dev/null || true)"

[ -z "$cmd" ] && exit 0

# Ignore the one safe, committed template before matching.
scrubbed="$(printf '%s' "$cmd" | sed -E 's/\.env\.example//g')"

# `.env` as a file name: not preceded by a word character (so `.venv`, `os.environ` don't
# match), optionally followed by `.local` etc.
if printf '%s' "$scrubbed" | grep -Eq '(^|[^[:alnum:]_])\.env([^[:alnum:]_]|$)'; then
  echo "BLOCKED by guard-secrets: commands may not reference .env files. Ask the user to run it themselves with '! <command>' if it is really needed." >&2
  exit 2
fi

if printf '%s' "$scrubbed" | grep -Eqi 'client_secret'; then
  echo "BLOCKED by guard-secrets: commands may not reference client_secret files." >&2
  exit 2
fi

exit 0
