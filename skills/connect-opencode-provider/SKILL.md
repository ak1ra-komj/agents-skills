---
name: connect-opencode-provider
description: Use when connecting an OpenAI-compatible API relay or proxy as an OpenCode provider, saving its API key, or syncing its /models list into opencode.json or opencode.jsonc.
---

# connect-opencode-provider

Connect an OpenAI-compatible relay as an OpenCode V2 provider with the bundled
`scripts/connect_provider.py` script. Run the script from this skill directory or
use its absolute path. Use this when the relay is not available through OpenCode's
built-in `/connect` provider catalog. The script probes the base URL, fetches and
normalizes `/models`, stores the API key in a sidecar file, and updates only the
target provider in the existing config.

## Prerequisites

- The agent can run local shell commands and edit files in the user's OpenCode
  config directory.
- Python 3.11+ is available as `python3`, `py -3`, or `uv run python`. If no
  Python runtime is available, ask the user before installing one.
- Get the relay API base URL (usually ending in `/v1`) and API key from the user.
  Ask for missing values only. Do not repeat the API key in replies or summaries.

## Workflow

### 1. Preview the model list

Use `--dry-run --show-models --json` first when the base URL is uncertain, the
relay has many models, or the user wants to preview before writing:

```bash
RELAY_API_KEY='<key>' python3 scripts/connect_provider.py \
  --base-url '<relay-base-url>' \
  --api-key-env RELAY_API_KEY \
  --dry-run --show-models --json
```

### 2. Sync the provider

Run the sync without `--dry-run` to write the key and config:

```bash
RELAY_API_KEY='<key>' python3 scripts/connect_provider.py \
  --base-url '<relay-base-url>' \
  --api-key-env RELAY_API_KEY \
  --json
```

Pass the API key through `--api-key-env` (set the variable for that command) or
`--api-key-file PATH`. Use `--api-key` only when neither is practical. After a
successful sync, the key is saved as `<provider-id>.key` beside the config and
later runs can omit the key flags to reuse it.

### 3. Review the result

Read the JSON result:

- `ok`, `providerId`, `providerName`, `baseUrl`, `configPath`, `keyPath`
- `modelCount`, `skippedModels`, `metadata`, `warnings`
- Report the provider name/id, model count, config path, and any warnings. Do
  not print the key. Tell the user to restart OpenCode if the provider does not
  appear.

### 4. Handle failures

On failure, use the exit code and `error.code`:

- exit 2: `config_invalid`, `config_conflict`, `api_key_missing`,
  `invalid_base_url`, `invalid_provider_id`, `model_not_found` - fix the input
  or ask the user.
- exit 3: `auth_failed` - ask the user to recheck or regenerate the key.
- exit 4: `relay_unreachable`, `relay_http_error`,
  `relay_invalid_response`, `verify_failed` - confirm the base URL, network, or
  whether the relay supports OpenAI Chat Completions.
- exit 5: `no_text_models` - the key has no usable text chat models, or the
  relay is not OpenAI-compatible.
- Relay, auth, and verification failures write nothing; an unparseable existing
  config is backed up before reporting the error.

### 5. Verify a model (optional)

To verify that a model actually answers before writing, add
`--verify-model <model-id>`. It sends one minimal non-streaming chat completion
and consumes a small amount of quota. Use it when `/models` works but chat may
not, or when the user asks for verification. Choose the model id from the dry-run
`models` list.

### 6. Update an existing provider

If the provider already exists, rerunning updates its base URL, API key, and
model list in place. For another relay, rerun with its `--base-url`. Provider ids
are derived from the host; override with `--provider-id` and `--provider-name`
when needed. Existing unrelated providers, settings, and top-level keys are
preserved.

## Options

| Option                 | Purpose                                                                              |
| ---------------------- | ------------------------------------------------------------------------------------ |
| `--base-url URL`       | Relay API base URL; `/v1` is probed automatically. Required.                         |
| `--api-key-env VAR`    | Read key from environment variable. Preferred.                                       |
| `--api-key-file PATH`  | Read key from file.                                                                  |
| `--api-key KEY`        | Inline key; visible in process and command history.                                  |
| `--provider-id ID`     | Lowercase id matching `^[a-z0-9][a-z0-9._-]*$`.                                      |
| `--provider-name NAME` | Display name; defaults to existing name or title-cased id.                           |
| `--config PATH`        | Config file; defaults to `OPENCODE_CONFIG` or `~/.config/opencode/opencode.json(c)`. |
| `--dry-run`            | Fetch and plan without writing files.                                                |
| `--show-models`        | Include normalized models in JSON output.                                            |
| `--verify-model MODEL` | Send a minimal chat completion before writing.                                       |
| `--page-size N`        | Models per pagination page, 1-1000 (default 1000).                                   |
| `--timeout SECONDS`    | HTTP timeout (default 30).                                                           |
| `--json`               | Print machine-readable JSON.                                                         |

## What the script writes

- Provider entry under `providers.<provider-id>` using
  `@opencode/ai/providers/openai-compatible`.
- `settings.baseURL` set to the probed base URL and `settings.apiKey` set to
  `{file:<provider-id>.key}`.
- Model definitions with `name`, `capabilities.tools`, `capabilities.input`,
  `capabilities.output`, and `limit` when context length metadata exists.
- `<provider-id>.key` beside the config, with mode 0600 on POSIX.
- A timestamped backup when existing JSONC comments or trailing commas would be
  removed, or when parsing fails.

## Safety and limits

- Treat `/models` as OpenAI-compatible baseline: only `data[].id` is required.
  OpenRouter-style metadata (`name`, `context_length`, `max_output_tokens`,
  `architecture`, `supported_parameters`, `top_provider`) and DeepSeek-style
  top-level fields (`context_window`, `input_modalities`, `output_modalities`)
  are used when present; missing metadata falls back to text modalities,
  `tools=true`, and no `limit`. Absence of `tools` from a populated
  `supported_parameters` list is treated as incomplete metadata, not as an
  explicit unsupported signal.
- Non-text models are excluded from `output_modalities` when present, otherwise
  by model id keywords. Review `skippedModels` if an expected model is missing.
- The relay must support OpenAI-compatible `GET /models` and, for real use, Chat
  Completions. `/models` working does not prove tool calling works.
- The API key enters the agent conversation and tool logs. Recommend a per-user
  or quota-limited relay key, never echo the key, and point out that it is stored
  in the sidecar file next to the config.
- The default config lookup checks `opencode.json` and `opencode.jsonc`; if both
  exist, pass `--config` explicitly.

## Reference

Load [references/relay-formats.md](references/relay-formats.md) when diagnosing
unusual `/models` responses, pagination, capability metadata, or filtering.
