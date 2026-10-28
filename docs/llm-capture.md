# LLM API capture proxy

Optional. Records every Anthropic / OpenAI call an agent makes, with the exact
request, token usage, cost and timing. Off by default; nothing is recorded
unless you start the sidecar with `--llm-capture` and point an agent at it.

```bash
lprism proxy --llm-capture            # MCP proxy + LLM capture on port 4317
```

| Agent | Set |
|---|---|
| Claude Code | `ANTHROPIC_BASE_URL=http://localhost:4317` |
| OpenAI SDK / Codex (API key) | `OPENAI_BASE_URL=http://localhost:4317/v1` |
| Codex signed in with ChatGPT | `base_url = "http://localhost:4317/llm/chatgpt"` (upstream defaults to `https://chatgpt.com/backend-api/codex`) |

Prefixed form for anything else: `/llm/{anthropic|openai|chatgpt}/<path>` is
forwarded to that provider's upstream. Unrecorded paths (`/v1/models`,
`/v1/messages/count_tokens`, ...) are forwarded without recording.

Upstreams default to `https://api.anthropic.com`, `https://api.openai.com`
and the ChatGPT URL above. Override with `LOOPPRISM_ANTHROPIC_UPSTREAM`,
`LOOPPRISM_OPENAI_UPSTREAM`, `LOOPPRISM_CHATGPT_UPSTREAM` or
`[llm.upstreams]` in `~/.loopprism/config.toml`.

## Guarantees

* Request and response bytes are forwarded unchanged (compressed responses
  stay compressed). Auth headers go to the upstream untouched and are never
  stored.
* Recording happens in a background task after the bytes were handed on. A
  parse or database failure is logged and dropped; the agent never notices.
* If the upstream cannot be reached the agent gets a `502`.

## Retention and redaction

Off by default (keep everything, store request bodies). Prompts can be
sensitive, so:

| Setting | CLI | Env | config.toml `[llm]` |
|---|---|---|---|
| Keep newest N calls | `--llm-max-calls N` | `LOOPPRISM_LLM_MAX_CALLS` | `max_calls` |
| Delete calls older than N days | `--llm-retention-days N` | `LOOPPRISM_LLM_RETENTION_DAYS` | `retention_days` |
| Do not store request bodies | `--llm-no-bodies` | `LOOPPRISM_LLM_STORE_BODIES=false` | `store_request_bodies = false` |

`0` means no limit. Without bodies, usage, cost, timing and a small
`request_stats` summary are still recorded. Retention runs at startup and
every 20 inserts.

## Session id

Best effort, first match wins; `session_id_source` says which:

1. header `X-Claude-Code-Session-Id` (Claude Code), then `session_id`,
   `session-id`, `x-session-id`, `conversation_id`
2. `metadata.user_id`: a JSON string with `session_id`, or the legacy
   `..._session_<uuid>` form (Claude Code)
3. body `prompt_cache_key` (Codex uses the conversation id)

This matches the `sessionId` in Claude Code's session files and the Codex
rollout session id, which is how the Sessions views join the two. These names
come from the agents' documented/observed behaviour and could not be checked
against live traffic of every agent version, hence the recorded source.

## What is measured

All times are measured at the proxy, from request arrival, in milliseconds.

* `first_byte_ms`: first response byte.
* `ttft_ms`: first generated token (first `content_block_delta`, Responses
  `*.delta` event or chat chunk with content). `null` for non-streaming.
* `thinking_ms` / `answer_ms` / `tool_use_ms`: summed time inside thinking /
  reasoning blocks, text blocks, tool-call blocks (Anthropic `content_block_*`
  and Responses `output_item.*` events; chat completions derive thinking and
  answer from `reasoning_content` / `content` deltas). `null` for non-streaming.
* `output_tokens_per_s`: `output_tokens / (last token time − first token
  time)`. `null` when there is no streaming window.
* `total_ms`: request arrival to last byte (or abort).

Costs use `loopprism.cost.pricing.usage_cost`; `cost_usd` is `null` for models
without a known price. OpenAI input is stored as uncached tokens (cached
tokens go to `cache_read_tokens`) so one formula prices both providers.
