# slider-agent in Slack

Branch: `feature/p5-slack` · Plan phase: [`docs/agent-plan.md` § Phase 5](../../agent-plan.md)

## Context
The agent core (`agent/`) is transport-agnostic. It is used by the terminal chat
(`agent/cli.py`) and measured by `evals/`. This feature adds a second transport, Slack, with
several users at once. Two open items from earlier reviews come due here:
1. **Unconfirmed replace.** `generate_report` checks for an existing deck, then claims a run;
   these are two steps. `slides.create_deck` always trashes the month's existing deck. If a
   deck appears in between (another user's run finishes), it is trashed with no
   confirmation, breaking D5.
2. **Shared history.** `run_agent` copies the history and commits it at the end (last writer
   wins), so two concurrent turns in one conversation would lose one of them.

Decisions made for this spec:
- **Surfaces:** @mentions in allow-listed channels (the reply goes in the thread) and direct
  messages.
- **Confirmation (D5):** Yes/No buttons that only the requester may press. After 2 minutes
  without an answer, the result is `declined`.
- **Concurrency:** one lock around model calls, so users are served in order, plus a lock per
  conversation.
- **Memory:** in memory, per thread or DM, dropped after 1 hour idle and lost on restart.

## Requirements

**FR-1 Replace only when confirmed** (fixes context item 1; `pipeline.py`, `slides.py`,
`agent/tools.py`)
- `pipeline.Run` gets a `replace: bool` field.
  `claim_run(report_key, month, *, replace=True)` stores it. `True` is the default so the batch
  CLI (`main.py`) keeps its behaviour.
- `execute_run` passes it to `create_deck(..., replace=run.replace)`. With `replace=False`,
  `slides.create_deck` raises `DeckExists` if the month already has an untrashed deck of that
  type, instead of trashing it. The run is then recorded as `failed` with a clear message.
- `generate_report` claims with `replace=regenerate`. When a deck is known to exist,
  `regenerate=true` already requires the harness's confirmation (D5). So a plain request can
  never trash a deck, not even one that appears while it runs. Decided in task 1: "replace
  only after a yes" would block a month forever if an orphan deck from a failed run exists.
  There is no successful run on record, so regenerating asks nothing and can't confirm.
  - **AC-1.1** With `replace=False` and an existing deck, `create_deck` trashes nothing and
    raises `DeckExists` (unit test with a fake Drive session).
  - **AC-1.2** `generate_report` with `regenerate=false` claims with `replace=False`.
    `regenerate=true` claims with `replace=True`, after a yes if a deck is on record.
    Declined → no claim.
  - **AC-1.3** `run_report` / `main.py` behaviour is unchanged.

**FR-2 Per-run notification** (`agent/jobs.py`)
- `JobRunner.submit(run, notify=None)`: a per-run `notify` overrides the constructor's. The
  terminal chat keeps passing none.
  - **AC-2.1** Two runs submitted with different `notify` each report to their own.

**FR-3 Slack transport** (`slack_app.py`, `slack-bolt` `AsyncApp` + `AsyncSocketModeHandler`)
- **Events:**
  - `app_mention` in a channel on `SLACK_ALLOWED_CHANNELS` (comma-separated IDs). Mentions
    elsewhere get one short "not enabled in this channel" reply in the thread. This only
    works in channels the bot is a member of: Slack sends no event from the others (found in
    task 5).
  - `message` in a DM (`channel_type == "im"`).
- **Ignored:**
  - messages from bots, including itself, and edits (any `subtype`);
  - events whose `event_id` was already seen (Slack retries); seen ids are kept for 10 minutes.
- **Conversation key:**
  - channel: `(channel, thread_ts or ts)`, and the reply goes in that thread;
  - DM: `(channel, thread_ts)` if threaded, otherwise `(channel,)`.
- **Text:** `<@BOTID>` mentions are stripped and whitespace collapsed. Empty text gets a
  one-line hint.
- **Flow per message:**
  1. Bolt acks at once. Handlers never block the event loop (CLAUDE.md § Async).
  2. Add a 👀 reaction to the user's message.
  3. Under the conversation's lock, call `run_agent` with a per-turn `ToolContext`:
     - `jobs` is the shared `JobRunner`, with `notify` posting to this conversation;
     - `confirm` is FR-4.
  4. Post the reply to the conversation.
- A turn that raises → log it with the traceback, and reply "Something went wrong (Type).
  Please try again." No traceback goes to Slack.
- **Rate limit per user:** at most 10 messages per 5 minutes. Over the limit, reply once with
  a short notice; the agent doesn't run.
  - **AC-3.1** Mention stripping, conversation keys (channel thread, top-level mention, DM,
    threaded DM).
  - **AC-3.2** Duplicate `event_id`, bot messages and subtypes are ignored. A channel not on
    the allow-list gets the notice and the agent doesn't run.
  - **AC-3.3** A job's notification lands in the thread that started it, also when two
    threads have jobs at once.
  - **AC-3.4** The rate limit triggers on the 11th message in 5 minutes and resets after.

**FR-4 Confirmation buttons** (D5)
- `confirm(question)` posts the question with **Yes, replace** / **No, keep it** buttons. The
  `value` carries a one-off token. It awaits an `asyncio.Future` stored under that token,
  together with the requester's user id.
- The `@app.action` handler:
  - **requester:** resolve the future. The waiting `confirm` then edits the message to show the
    choice and remove the buttons. It owns the message, so the edit happens exactly once,
    whether answered or timed out (decided in task 4);
  - **anyone else:** an ephemeral "only <@user> can confirm this";
  - **unknown or expired token:** an ephemeral "this question has expired".
- **Timeout:** after 120 s → `False`; the message is edited to "No answer, kept the existing
  deck".
  - **AC-4.1** Requester Yes → `True`; No → `False`; another user → no effect plus an
    ephemeral notice; timeout → `False` and the message is edited.

**FR-5 Concurrency and memory**
- **Model lock:** one `asyncio.Lock` around each `llm.chat` call (a `SerializedLLM` wrapper),
  so Ollama gets one request at a time. Turns interleave between steps.
- **Conversation lock:** one `asyncio.Lock` per conversation around `run_agent` (fixes context
  item 2).
- **Store:** `ConversationStore` keeps `Conversation` objects with last-used time. Entries
  idle for over 1 hour are dropped on access. Its clock can be injected for tests.
  - **AC-5.1** Two conversations with scripted LLMs run at the same time and each gets its
    own answer and history. Model calls never overlap.
  - **AC-5.2** Two messages in one conversation run one after the other, and both turns are
    in the history.
  - **AC-5.3** An idle conversation expires after the TTL.

**NFR-1** No blocking calls in handlers. Pipeline, DB and Google calls stay behind
`asyncio.to_thread`. **NFR-2** Secrets only from env (`SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN`),
never logged. **NFR-3** No tracebacks or tool errors with internals posted to Slack.
**NFR-4** Layering: `slack_app.py` imports `agent/`; nothing imports `slack_app.py`.

## Design
- **Data model / migrations:** none (Run's `replace` isn't stored).
- **Interfaces:**
  - `slack_app.py`:
    - `build_app(env) -> AsyncApp`;
    - pure helpers: `strip_mention`, `conversation_key`, `RateLimiter`, `ConversationStore`,
      `Confirmations`;
    - `handle_message(event, client, deps)`, testable with a fake client;
    - `main()`.
  - `agent/llm.py`: `SerializedLLM(llm)`.
  - `agent/jobs.py`: `submit(run, notify=None)`.
- **Files:**
  - Add: `slack_app.py`, `tests/slack/test_slack_app.py`, `tests/unit/test_slides_replace.py`
    (or added to existing tests).
  - Change:
    - `pipeline.py`, `slides.py` (FR-1)
    - `agent/tools.py`, `agent/jobs.py`, `agent/llm.py`
    - `pyproject.toml`/`uv.lock` (`slack-bolt`, `aiohttp`)
    - `CLAUDE.md` (commands, config `SLACK_*`, `SLACK_ALLOWED_CHANNELS`)
    - `docs/agent-plan.md` (status; D5 now has buttons)
  - Must not change: `reports/`, `insights.py`, `evals/` behaviour.
- **Failure modes:**
  - **Ollama down:** "model unavailable" reply in the thread.
  - **Slack disconnect:** Socket Mode reconnects by itself, and events missed meanwhile are
    re-sent by Slack (dedup by `event_id`).
  - **Process restart:** conversations and pending confirmations are lost; running reports
    are left for stale cleanup, as in the terminal chat (documented). A question asked before
    the restart keeps its buttons, and pressing one gets "this question has expired".
  - **A deck appears mid-run without confirmation:** the run is `failed` with "a deck for
    <month> already exists; ask me to regenerate it". The notification says so.
- **Testing:**
  - pytest with a fake async Slack client recording calls, and `ScriptedLLM` (from
    `tests/agent`) for turns. No network.
  - FR-1 through a fake `AuthorizedSession`.
  - Evals: unchanged code scored 150/159. The manual run found the "declined" reply gap, so
    task 5 added one prompt rule and the `redo-declined` case: 156/165 (`evals/README.md`).

## Task breakdown
1. FR-1 (replace only when confirmed) and FR-2 (per-run notify), with tests. This is useful
   for the terminal chat too.
2. **You:** create the Slack app from the manifest below and install it to a free
   workspace. Put `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN` and `SLACK_ALLOWED_CHANNELS` in `.env`,
   and invite the bot to a channel.
3. `slack_app.py` core: pure helpers, `ConversationStore`, `SerializedLLM`, message handling,
   per-thread notify. Tests via `test-author` (AC-3.*, AC-5.*).
4. Confirmation buttons (FR-4) and tests.
5. Manual run against the real workspace (scenarios below). Then the evals once, the docs and
   the plan status.

Manual scenarios:
- `@slider-agent create an operations review for September` → 👀, then "started", then the
  link in the same thread.
- In a DM: "did the September operations review finish?"
- "Redo the September business review" → buttons, then Yes → started. Then again with No, and
  again letting it time out.
- Two threads at once (two channels, or a channel and a DM): each answer goes to its own
  thread.
- A mention in a channel that isn't allowed → notice.

## Out of scope
- Persistent conversations.
- A Docker/compose service for the bot (run it locally with `uv run python slack_app.py`).
- Slash commands, Home tab, file uploads.
- Cancelling a running report.
- Multi-workspace distribution.
- Fixing the eval gaps (no-type/no-month requests).

## Open questions
- Slack doesn't render Markdown links in `chat_postMessage` `text`; replies are plain text, so
  deck URLs show as raw links. Check in task 5 whether that looks fine.
- Should the bot also handle `message` events in channels without a mention, inside threads
  it's already part of? Not now; mentions only.

## Definition of Done
- [x] AC-1.* through AC-5.* covered by passing tests
- [x] `make check` clean, `make test` green; evals still 150/159 or better (156/165)
- [x] No changes to `reports/`, `insights.py`
- [x] Manual scenarios done in a real workspace; a mention gets 👀 at once and the deck link
      about a minute later in the same thread
- [x] `CLAUDE.md` (commands, config) and `docs/agent-plan.md` (status, D5) updated

## Appendix: Slack app manifest
In api.slack.com/apps, choose **Create New App → From an app manifest**, pick your workspace,
and paste:

```yaml
display_information:
  name: slider-agent
  description: Monthly report decks on request
features:
  bot_user:
    display_name: slider-agent
    always_online: true
  app_home:
    messages_tab_enabled: true
    messages_tab_read_only_enabled: false
oauth_config:
  scopes:
    bot:
      - app_mentions:read
      - chat:write
      - im:history
      - reactions:write
settings:
  event_subscriptions:
    bot_events:
      - app_mention
      - message.im
  interactivity:
    is_enabled: true
  socket_mode_enabled: true
```

Then:
1. **Basic Information → App-Level Tokens:** create one with `connections:write`. That is
   `SLACK_APP_TOKEN` (`xapp-…`).
2. **Install App:** install it. The Bot User OAuth Token is `SLACK_BOT_TOKEN` (`xoxb-…`).
3. In a channel, run `/invite @slider-agent`. Then copy the channel ID (channel name → *View
   channel details*, at the bottom) into `SLACK_ALLOWED_CHANNELS`.
