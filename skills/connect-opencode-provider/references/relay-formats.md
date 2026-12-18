# Relay formats and fallbacks

## Baseline: OpenAI Models API

Most OpenAI-compatible relays (One API, New API, and forks) return the OpenAI
list envelope:

```json
{
  "object": "list",
  "data": [
    {
      "id": "model-id",
      "object": "model",
      "created": 1700000000,
      "owned_by": "relay"
    }
  ]
}
```

Only `data[].id` is guaranteed. Authentication is normally
`Authorization: Bearer <key>`. Many relays scope the list to the models allowed
by the key or its group, so an empty or partial list is an authorization result,
not necessarily a server problem.

A bare JSON array with the same item shape is also accepted. Responses without a
`data` array or bare array are rejected as not OpenAI-compatible.

## Optional metadata used when present

The script treats richer model objects as optional enrichment:

| Field                            | Fallbacks                                                                                         | Use                                                                                                                                                              |
| -------------------------------- | ------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `name`                           | `display_name`, then `id`                                                                         | OpenCode model name                                                                                                                                              |
| `architecture.input_modalities`  | `input_modalities`, `architecture.modality` left side, default `text`                             | `capabilities.input`                                                                                                                                             |
| `architecture.output_modalities` | `output_modalities`, `architecture.modality` right side, default `text`                           | `capabilities.output`; any non-text-only list is skipped                                                                                                         |
| `supported_parameters`           | `capabilities.tools`, `supports_tools`, default `true`                                            | `capabilities.tools` is true when the list contains `tools` or `tool_choice`; absence from a populated list is treated as missing metadata, not explicit `false` |
| `context_length`                 | `context_window`, `max_context_length`, `input_token_limit`, `top_provider.context_length`        | `limit.context`; omitted when missing                                                                                                                            |
| `max_output_tokens`              | `max_completion_tokens`, `output_token_limit`, `top_provider.max_completion_tokens`, `max_tokens` | `limit.output`; defaults to 32000 capped by context                                                                                                              |

`architecture.modality` strings such as `text+image->text` are split on `->` and
`+` only when no modality arrays are present. The value `file` in a modality list
is mapped to `pdf`, matching OpenCode's modality names.

OpenRouter-style responses carry `architecture`, `supported_parameters`,
`context_length`, and `top_provider`. TokenPlus extends that shape with
pagination and query filters. DeepSeek-style responses carry top-level
`context_window`, `max_output_tokens`, `input_modalities`, and
`output_modalities` without an `architecture` object. Plain One API/New API
responses often carry none of these fields; the defaults above apply.

## Filtering when modality metadata is absent

When `output_modalities` metadata is missing, model ids containing obvious
non-chat markers are skipped. The categories are embeddings, rerankers,
moderation, speech/audio/realtime, transcription, image/video generation, and
common embedding families such as `bge`, `m3e`, `e5`, and `gte`. This is a
best-effort heuristic: relays that omit metadata can still expose ambiguous
non-chat model ids. Use `--show-models` and `skippedModels` to review the result.

## Pagination

Pagination is detected from the first `/models` response:

- `links.next` is followed, resolving relative links against the models URL.
  Cross-origin links are refused so the API key is not sent to another host.
- `total_count` greater than the returned item count triggers `limit`/`offset`
  pages, as used by TokenPlus.
- `has_more` triggers `after_id` pages using `last_id` (or the last item id), as
  used by Anthropic-style model lists.

Duplicate pages or pages with no new ids stop pagination with a warning instead
of looping. The script caps pagination at 100 follow-up requests.

## Base URL probing

Trailing slashes and a trailing `/models` are removed from the input. Probe
order:

- Base path already ends in `/v1`: the base itself, then the path without `/v1`.
- Otherwise: `<base>/v1`, `<base>/api/v1`, then `<base>`.

The first candidate returning a parseable model list wins, and that candidate is
written to `settings.baseURL`. Auth errors take priority over 404 or network
errors when no candidate succeeds.

## Scope limits

- Native Anthropic and Gemini model list envelopes are not supported unless a
  relay exposes the OpenAI list envelope (`data` array with `id`).
- Relays that only support the OpenAI Responses API or Anthropic Messages API do
  not work with the OpenCode `openai-compatible` provider.
- Capability detection is only as reliable as the relay's metadata. Relays
  without metadata get `tools=true`, text modalities, and no `limit`.
- `--verify-model` checks one minimal non-streaming Chat Completions request. It
  does not test tool calls, streaming, or every model in the list.

## Relationship to models.dev

OpenCode's built-in `/connect` catalog comes from models.dev, whose data is
community-contributed TOML in a GitHub repository, optionally populated by
provider sync modules, validated in CI, and published as generated JSON. A relay
missing from that catalog cannot use `/connect`. This skill reads the live,
key-scoped `/models` endpoint instead, while normalizing the same concepts used
by models.dev provider entries: modalities, tool support, and context/output
limits. It does not import the models.dev catalog because arbitrary relays can
add custom model ids or omit capability metadata.
