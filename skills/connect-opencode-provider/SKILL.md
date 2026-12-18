---
name: connect-opencode-provider
description: Use when connecting an OpenAI-compatible API relay or proxy as an OpenCode provider, saving its API key, or syncing its /models list into opencode.json or opencode.jsonc.
---

# connect-opencode-provider

Connect an OpenAI-compatible relay as an OpenCode V2 provider. Use this when the
relay is not available through OpenCode's built-in `/connect` provider catalog.

The bundled `scripts/connect_provider.py` script probes the base URL, fetches
and normalizes `/models`, and prints a complete `providers.<id>` entry plus
summary as JSON. It does not read or write OpenCode config files or API keys.
You (the agent) merge the provider entry, write the API key sidecar file, and
handle backups and atomic writes.

Run the script from this skill directory or use its absolute path.

## Prerequisites

- Local shell and filesystem access to the user's OpenCode config directory.
- Python 3.11+ available as `python3`, `py -3`, or `uv run python`. If no Python
  runtime is available, ask the user before installing one.
- The relay API base URL (usually ending in `/v1`) and API key. Ask for missing
  values only. Do not repeat the API key in replies or summaries.

## Config Path

Resolve the OpenCode config before starting:

1. Use a user-provided path if given; otherwise check `OPENCODE_CONFIG`, then
   `~/.config/opencode/opencode.json` and `opencode.jsonc`.
2. If both `opencode.json` and `opencode.jsonc` exist, ask the user which one to
   edit.
3. If neither exists, plan to create `opencode.json` with
   `{"$schema": "https://opencode.ai/config.json"}`.
4. Read the existing config to find whether this relay is already configured.
   If so, reuse its provider id and name, and reuse `<provider-id>.key` beside
   the config unless the user supplied a new key.

## Workflow

### 1. Fetch the provider entry

Pass the API key through the default `PROVIDER_API_KEY` environment variable or
`--api-key-file PATH`. Use `--api-key` only when neither is practical.

```bash
PROVIDER_API_KEY='<key>' python3 scripts/connect_provider.py \
  --base-url '<relay-base-url>' \
  --provider-id '<provider-id>'
```

Pass `--provider-name '<name>'` when preserving an existing display name or when
the derived name is unclear. Redirect stdout to a temporary JSON file if the
model list is large, then read its summary fields.

### 2. Review the JSON result

The script prints one JSON document:

- `ok`, `baseUrl`, `providerId`, `providerName`, `keyFileName`, `provider`
- `modelCount`, `skippedModels`, `metadata`, `warnings`
- `provider` is the complete `providers.<providerId>` object with `name`,
  `package`, `settings.baseURL`, `settings.apiKey` set to
  `{file:<providerId>.key}`, and normalized `models`

Check `skippedModels` and `warnings`; report missing metadata or skipped models
when relevant. Never print the API key. The script writes no files, so no change
has been made yet.

### 3. Handle failures

Use the exit code and `error.code`:

- exit 2: `invalid_arguments`, `api_key_missing`, `invalid_base_url`,
  `invalid_provider_id` - fix the input or ask the user.
- exit 3: `auth_failed` - ask the user to recheck or regenerate the key.
- exit 4: `relay_unreachable`, `relay_http_error`,
  `relay_invalid_response` - confirm the base URL, network, or whether the relay
  supports OpenAI-compatible `GET /models`.
- exit 5: `no_text_models` - the key has no usable text chat models, or the
  relay is not OpenAI-compatible.

Nothing has been written on failure. Do not edit the config or key file.

### 4. Write the API key sidecar

Write the trimmed API key to `<config-dir>/<keyFileName>` with no extra content.
On POSIX set mode `0600`; on Windows keep it inside the user profile directory
and do not copy it elsewhere. The config must reference it via
`{file:<keyFileName>}`, never contain the raw key. Do not echo the key in
commands or responses when a file or environment variable can be used.

### 5. Merge the provider into OpenCode config

Before changing an existing config, create a timestamped backup beside it
(for example `opencode.json.<timestamp>.bak`). Then:

- If the config does not exist, create it with `$schema` and the new provider:
  `{"$schema": "https://opencode.ai/config.json", "providers": {"<id>": ...}}`.
- Otherwise preserve all unrelated top-level keys, other providers, and unknown
  fields. Add or update only `providers.<providerId>`: set `name`, `package`,
  `settings.baseURL`, `settings.apiKey`, and `models` from the script result;
  keep other existing keys under that provider and its `settings` (for example
  custom headers or timeouts).
- Remove a legacy V1 `provider.<providerId>` entry if one exists while keeping
  other legacy entries; remove `provider` only if it becomes empty.
- For plain JSON, parse, merge, and write atomically via a temporary file in the
  same directory and a replace operation, preserving the existing file mode.
- If the config contains comments or trailing commas, prefer a targeted edit
  that preserves unrelated text and comments over parsing and re-serializing
  the whole file. Validate the result afterward.
- If the existing config is malformed, stop, keep a backup, and report the parse
  error; never overwrite it.

Before writing, tell the user the provider id/name, model count, config path,
key path, and warnings. Write only after that summary; if the user asked to
review first, wait for confirmation.

### 6. Verify and report

Re-read the written config and confirm the target provider exists and unrelated
providers remain. If validation fails, restore the backup and report it. Report
the provider id/name, model count, config path, and key path without echoing the
key. Tell the user to restart OpenCode if the provider or models do not appear.

## Options

| Option                 | Purpose                                                          |
| ---------------------- | ---------------------------------------------------------------- |
| `--base-url URL`       | Relay API base URL; `/v1` is probed automatically. Required.     |
| `--provider-id ID`     | Lowercase id matching `^[a-z0-9][a-z0-9._-]*$`.                  |
| `--provider-name NAME` | Display name; defaults to a title-cased id.                      |
| `--api-key-env VAR`    | Read key from environment variable (default `PROVIDER_API_KEY`). |
| `--api-key-file PATH`  | Read key from a file.                                            |
| `--api-key KEY`        | Inline key; visible in process and command history.              |
| `--page-size N`        | Models per pagination page, 1-1000 (default 1000).               |
| `--timeout SECONDS`    | HTTP timeout (default 30).                                       |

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
- The script only reads `GET /models`. It does not verify Chat Completions,
  streaming, or tool calls. `/models` working does not prove tool calling works.
- The API key enters the agent conversation and tool logs. Recommend a per-user
  or quota-limited relay key, never echo the key, and keep the sidecar file
  private.
- If `opencode.json` and `opencode.jsonc` both exist, do not guess; ask the user.

## Reference

Load [references/relay-formats.md](references/relay-formats.md) when diagnosing
unusual `/models` responses, pagination, capability metadata, or filtering.
