#!/usr/bin/env python3
"""Sync an OpenAI-compatible relay's models into an OpenCode V2 config.

Standard library only; Python 3.11+.
"""

from __future__ import annotations

import argparse
import getpass
import ipaddress
import json
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

PROVIDER_PACKAGE = "@opencode/ai/providers/openai-compatible"
DEFAULT_SCHEMA = "https://opencode.ai/config.json"
DEFAULT_OUTPUT_LIMIT = 32000
USER_AGENT = "opencode-relay-sync/1.0"
GET_RETRIES = 1
MAX_PAGE_REQUESTS = 100
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
PROVIDER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
NON_CHAT_ID_PATTERN = re.compile(
    r"(?:^|[-_/.])(?:"
    r"embed|embedding|embeddings|rerank|reranker|"
    r"moderation|whisper|tts|transcribe|transcription|speech|audio|realtime|"
    r"dall-?e|dalle|imagen|image|images|gpt-image|flux|sdxl|midjourney|"
    r"sora|video|veo|bge|m3e|e5|gte|text-similarity"
    r")(?=[-_/.]|$|\d)",
    re.IGNORECASE,
)


class SyncError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        exit_code: int = 1,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code
        self.details = details or {}


@dataclass
class FetchResult:
    base_url: str
    items: list[Any]
    warnings: list[str] = field(default_factory=list)


@dataclass
class HttpResponse:
    status: int | None
    body: str
    error: str | None = None


@dataclass
class NormalizedModel:
    id: str
    name: str
    tools: bool
    inputs: list[str]
    outputs: list[str]
    context: int | None
    max_output: int | None
    has_tools_metadata: bool
    has_modality_metadata: bool

    def _output_limit(self) -> int | None:
        if self.context is None:
            return None
        output = (
            self.max_output if self.max_output is not None else DEFAULT_OUTPUT_LIMIT
        )
        return min(output, self.context)

    def definition(self) -> dict[str, Any]:
        definition: dict[str, Any] = {
            "name": self.name,
            "capabilities": {
                "tools": self.tools,
                "input": self.inputs,
                "output": self.outputs,
            },
        }
        if self.context is not None:
            definition["limit"] = {
                "context": self.context,
                "output": self._output_limit(),
            }
        return definition

    def summary(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "tools": self.tools,
            "input": self.inputs,
            "output": self.outputs,
            "context": self.context,
            "maxOutput": self._output_limit(),
        }


def redact(text: str, secret: str) -> str:
    if not secret:
        return text
    return text.replace(secret, "***")


def snippet(text: str, limit: int = 240) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[:limit] + "..."


def positive_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, float):
        number = int(value)
        return number if number > 0 else None
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            number = int(text)
            return number if number > 0 else None
    return None


def first_positive_int(*values: Any) -> int | None:
    for value in values:
        parsed = positive_int(value)
        if parsed is not None:
            return parsed
    return None


def raw_modalities(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        pieces: list[Any] = re.split(r"[+,]", raw)
    elif isinstance(raw, (list, tuple, set)):
        pieces = list(raw)
    else:
        return []
    values: list[str] = []
    for piece in pieces:
        if not isinstance(piece, str):
            continue
        value = piece.strip().lower()
        if not value:
            continue
        if value == "file":
            value = "pdf"
        if value not in values:
            values.append(value)
    return values


def normalize_modality_list(raw: Any, default: str) -> list[str]:
    values = raw_modalities(raw)
    return values if values else [default]


def extract_modalities(item: dict[str, Any]) -> tuple[list[str], list[str], bool, bool]:
    architecture = item.get("architecture")
    if not isinstance(architecture, dict):
        architecture = {}
    raw_inputs = architecture.get("input_modalities")
    if not raw_inputs:
        raw_inputs = item.get("input_modalities")
    raw_outputs = architecture.get("output_modalities")
    if not raw_outputs:
        raw_outputs = item.get("output_modalities")
    modality = architecture.get("modality")
    if not modality:
        modality = item.get("modality")
    if (
        not raw_inputs
        and not raw_outputs
        and isinstance(modality, str)
        and "->" in modality
    ):
        left, right = modality.split("->", 1)
        raw_inputs = left.split("+")
        raw_outputs = right.split("+")
    inputs = normalize_modality_list(raw_inputs, "text")
    outputs = normalize_modality_list(raw_outputs, "text")
    has_inputs = bool(raw_modalities(raw_inputs))
    has_outputs = bool(raw_modalities(raw_outputs))
    return inputs, outputs, has_inputs or has_outputs, has_outputs


def extract_tools(item: dict[str, Any]) -> tuple[bool, bool]:
    parameters = item.get("supported_parameters")
    if isinstance(parameters, list) and parameters:
        names = {value for value in parameters if isinstance(value, str)}
        # Absence of "tools" from an otherwise populated parameter list is
        # treated as incomplete relay metadata, not as an explicit negative.
        if "tools" in names or "tool_choice" in names:
            return True, True
    capabilities = item.get("capabilities")
    if isinstance(capabilities, dict) and isinstance(capabilities.get("tools"), bool):
        return capabilities["tools"], True
    supports_tools = item.get("supports_tools")
    if isinstance(supports_tools, bool):
        return supports_tools, True
    return True, False


def extract_limits(item: dict[str, Any]) -> tuple[int | None, int | None]:
    top_provider = item.get("top_provider")
    if not isinstance(top_provider, dict):
        top_provider = {}
    context = first_positive_int(
        item.get("context_length"),
        item.get("context_window"),
        item.get("max_context_length"),
        item.get("input_token_limit"),
        top_provider.get("context_length"),
    )
    max_output = first_positive_int(
        item.get("max_output_tokens"),
        item.get("max_completion_tokens"),
        item.get("output_token_limit"),
        top_provider.get("max_completion_tokens"),
        item.get("max_tokens"),
    )
    return context, max_output


def normalize_models(
    items: list[Any],
) -> tuple[dict[str, NormalizedModel], dict[str, int], list[str]]:
    models: dict[str, NormalizedModel] = {}
    skipped_non_text = 0
    skipped_invalid = 0
    duplicates = 0

    for item in items:
        if not isinstance(item, dict):
            skipped_invalid += 1
            continue
        raw_id = item.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            skipped_invalid += 1
            continue
        model_id = raw_id.strip()

        inputs, outputs, has_modalities, has_output_modalities = extract_modalities(
            item
        )
        if has_output_modalities and "text" not in outputs:
            skipped_non_text += 1
            continue
        if not has_output_modalities and NON_CHAT_ID_PATTERN.search(model_id):
            skipped_non_text += 1
            continue

        tools, has_tools_metadata = extract_tools(item)
        context, max_output = extract_limits(item)
        raw_name = item.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            raw_name = item.get("display_name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            raw_name = model_id

        if model_id in models:
            duplicates += 1
        models[model_id] = NormalizedModel(
            id=model_id,
            name=raw_name.strip(),
            tools=tools,
            inputs=inputs,
            outputs=outputs,
            context=context,
            max_output=max_output,
            has_tools_metadata=has_tools_metadata,
            has_modality_metadata=has_modalities,
        )

    ordered = dict(sorted(models.items()))
    stats = {
        "skippedNonText": skipped_non_text,
        "skippedInvalid": skipped_invalid,
        "duplicateIds": duplicates,
        "withContextLimit": sum(
            1 for model in ordered.values() if model.context is not None
        ),
        "withToolMetadata": sum(
            1 for model in ordered.values() if model.has_tools_metadata
        ),
        "withModalityMetadata": sum(
            1 for model in ordered.values() if model.has_modality_metadata
        ),
    }
    warnings: list[str] = []
    if duplicates:
        warnings.append(
            f"Relay returned {duplicates} duplicate model id(s); the last entry won."
        )
    return ordered, stats, warnings


def strip_jsonc(text: str) -> tuple[str, bool, bool]:
    """Strip // and /* */ comments and trailing commas outside strings."""
    out: list[str] = []
    in_string = False
    escaped = False
    had_comments = False
    index = 0
    length = len(text)

    while index < length:
        char = text[index]
        if in_string:
            out.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            out.append(char)
            index += 1
            continue
        if char == "/" and index + 1 < length:
            next_char = text[index + 1]
            if next_char == "/":
                had_comments = True
                index += 2
                while index < length and text[index] not in "\r\n":
                    index += 1
                continue
            if next_char == "*":
                had_comments = True
                index += 2
                while index + 1 < length and not (
                    text[index] == "*" and text[index + 1] == "/"
                ):
                    if text[index] in "\r\n":
                        out.append(text[index])
                    index += 1
                index += 2
                continue
        out.append(char)
        index += 1

    without_comments = "".join(out)
    result: list[str] = []
    in_string = False
    escaped = False
    had_trailing_comma = False
    index = 0
    length = len(without_comments)

    while index < length:
        char = without_comments[index]
        if in_string:
            result.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            result.append(char)
            index += 1
            continue
        if char == ",":
            probe = index + 1
            while probe < length and without_comments[probe].isspace():
                probe += 1
            if probe < length and without_comments[probe] in "}]":
                had_trailing_comma = True
                index += 1
                continue
        result.append(char)
        index += 1

    return "".join(result), had_comments, had_trailing_comma


def validate_provider_id(value: str) -> str:
    if not value or not PROVIDER_ID_RE.fullmatch(value):
        raise SyncError(
            "invalid_provider_id",
            "Provider id must match ^[a-z0-9][a-z0-9._-]*$ (for example 'tokenplus').",
            2,
        )
    return value


def derive_provider_id(base_url: str) -> str:
    host = (urllib.parse.urlsplit(base_url).hostname or "").lower()
    if not host:
        raise SyncError("invalid_base_url", "Base URL must include a host.", 2)
    try:
        ipaddress.ip_address(host)
        return "relay"
    except ValueError:
        pass
    labels = [label for label in host.split(".") if label]
    while len(labels) > 1 and re.fullmatch(
        r"(?:api|www|openapi|gateway|proxy)\d*", labels[0]
    ):
        labels.pop(0)
    raw = labels[0] if labels else host
    slug = re.sub(r"[^a-z0-9._-]+", "-", raw).strip("-._")
    if not slug:
        slug = "relay"
    return validate_provider_id(slug)


def default_provider_name(provider_id: str) -> str:
    parts = [part for part in re.split(r"[-_.]+", provider_id) if part]
    return " ".join(part[:1].upper() + part[1:] for part in parts) or provider_id


def normalize_base_url_input(value: str) -> str:
    url = value.strip()
    if not url:
        raise SyncError("invalid_base_url", "--base-url is required.", 2)
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise SyncError(
            "invalid_base_url",
            f"Base URL '{value}' must start with http:// or https:// and include a host.",
            2,
        )
    path = parsed.path.rstrip("/")
    path = path.removesuffix("/models")
    path = path.rstrip("/")
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def base_url_candidates(base_url: str) -> list[str]:
    path = urllib.parse.urlsplit(base_url).path.rstrip("/")
    candidates: list[str] = []

    def add(value: str) -> None:
        candidate = value.rstrip("/")
        if candidate and candidate not in candidates:
            candidates.append(candidate)

    if path.endswith("/v1"):
        add(base_url)
        parent = base_url[: -len("/v1")].rstrip("/")
        if parent:
            add(parent)
    else:
        add(base_url + "/v1")
        add(base_url + "/api/v1")
        add(base_url)
    return candidates


def http_get(url: str, api_key: str, timeout: float) -> HttpResponse:
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    last_error: str | None = None
    for attempt in range(GET_RETRIES + 1):
        request = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body = response.read().decode("utf-8", errors="replace")
                return HttpResponse(response.status, body)
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read().decode("utf-8", errors="replace")
            except OSError:
                body = ""
            if exc.code in RETRYABLE_STATUS and attempt < GET_RETRIES:
                last_error = f"HTTP {exc.code}"
                time.sleep(0.4 * (attempt + 1))
                continue
            return HttpResponse(exc.code, body)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = str(getattr(exc, "reason", exc))
            if attempt < GET_RETRIES:
                time.sleep(0.4 * (attempt + 1))
                continue
            return HttpResponse(None, "", error=last_error)
    return HttpResponse(None, "", error=last_error or "request failed")


def http_post_json(
    url: str, api_key: str, payload: dict[str, Any], timeout: float
) -> HttpResponse:
    data = json.dumps(payload).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
    }
    request = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", errors="replace")
            return HttpResponse(response.status, body)
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except OSError:
            body = ""
        return HttpResponse(exc.code, body)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return HttpResponse(None, "", error=str(getattr(exc, "reason", exc)))


def extract_models_payload(payload: Any) -> tuple[list[Any], dict[str, Any]]:
    if isinstance(payload, list):
        return payload, {}
    if isinstance(payload, dict) and isinstance(payload.get("data"), list):
        return payload["data"], payload
    raise ValueError("response is not an OpenAI model list (missing a data array)")


def extract_next_link(envelope: Any) -> str | None:
    if not isinstance(envelope, dict):
        return None
    links = envelope.get("links")
    if not isinstance(links, dict):
        return None
    next_link = links.get("next")
    if isinstance(next_link, str) and next_link.strip():
        return next_link.strip()
    return None


def item_id(item: Any) -> str | None:
    if not isinstance(item, dict):
        return None
    raw = item.get("id")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def item_id_set(items: list[Any]) -> set[str]:
    ids: set[str] = set()
    for item in items:
        value = item_id(item)
        if value is not None:
            ids.add(value)
    return ids


def fetch_models(
    base_url: str,
    api_key: str,
    timeout: float,
    page_size: int,
) -> FetchResult:
    candidates = base_url_candidates(base_url)
    attempts: list[dict[str, Any]] = []
    selected: str | None = None
    selected_payload: dict[str, Any] = {}
    selected_items: list[Any] = []
    auth_seen = False
    invalid_schema_seen = False

    for candidate in candidates:
        url = f"{candidate}/models"
        response = http_get(url, api_key, timeout)
        if response.status is None:
            attempts.append(
                {
                    "url": url,
                    "error": redact(response.error or "network error", api_key),
                }
            )
            continue
        if response.status in (401, 403):
            auth_seen = True
            attempts.append(
                {
                    "url": url,
                    "status": response.status,
                    "body": redact(snippet(response.body), api_key),
                }
            )
            continue
        if not 200 <= response.status < 300:
            attempts.append(
                {
                    "url": url,
                    "status": response.status,
                    "body": redact(snippet(response.body), api_key),
                }
            )
            continue
        try:
            payload = json.loads(response.body)
            items, envelope = extract_models_payload(payload)
        except (json.JSONDecodeError, ValueError) as exc:
            invalid_schema_seen = True
            attempts.append(
                {
                    "url": url,
                    "status": response.status,
                    "error": f"invalid model list: {exc}",
                    "body": redact(snippet(response.body), api_key),
                }
            )
            continue
        selected = candidate
        selected_payload = envelope
        selected_items = list(items)
        break

    if selected is None:
        if auth_seen:
            raise SyncError(
                "auth_failed",
                "The relay rejected the API key (HTTP 401/403). Check the key and try again; nothing was modified.",
                3,
                {"attempts": attempts},
            )
        if invalid_schema_seen:
            raise SyncError(
                "relay_invalid_response",
                "The relay responded but did not return an OpenAI-compatible model list.",
                4,
                {"attempts": attempts},
            )
        if attempts and all("status" in attempt for attempt in attempts):
            raise SyncError(
                "relay_http_error",
                "No candidate URL returned a usable model list. Check the base URL and relay availability.",
                4,
                {"attempts": attempts},
            )
        raise SyncError(
            "relay_unreachable",
            "Could not reach the relay. Check the base URL, network, and proxy settings.",
            4,
            {"attempts": attempts},
        )

    warnings: list[str] = []

    def fetch_page(url: str) -> tuple[list[Any], dict[str, Any]]:
        response = http_get(url, api_key, timeout)
        if response.status is None:
            raise SyncError(
                "relay_unreachable",
                f"Could not reach '{url}': {redact(response.error or 'network error', api_key)}",
                4,
            )
        if response.status in (401, 403):
            raise SyncError(
                "auth_failed",
                "The relay rejected the API key while fetching more models (HTTP 401/403).",
                3,
            )
        if not 200 <= response.status < 300:
            raise SyncError(
                "relay_http_error",
                f"Fetching '{url}' failed with HTTP {response.status}: "
                f"{redact(snippet(response.body), api_key)}",
                4,
            )
        try:
            payload = json.loads(response.body)
            return extract_models_payload(payload)
        except (json.JSONDecodeError, ValueError) as exc:
            raise SyncError(
                "relay_invalid_response",
                f"Response from '{url}' was not an OpenAI-compatible model list: {exc}",
                4,
            )

    all_items = list(selected_items)
    total_count = positive_int(selected_payload.get("total_count"))
    has_more = bool(selected_payload.get("has_more"))
    next_link = extract_next_link(selected_payload)
    request_count = 0

    if next_link is not None:
        origin = urllib.parse.urlsplit(selected)
        current_url: str | None = urllib.parse.urljoin(f"{selected}/models", next_link)
        pending_next: str | None = next_link
        while current_url and request_count < MAX_PAGE_REQUESTS:
            parsed_next = urllib.parse.urlsplit(current_url)
            if (parsed_next.scheme, parsed_next.netloc) != (
                origin.scheme,
                origin.netloc,
            ):
                warnings.append(
                    "Refused to follow a pagination link outside the relay origin."
                )
                pending_next = None
                break
            page_items, page_envelope = fetch_page(current_url)
            request_count += 1
            before_ids = item_id_set(all_items)
            all_items.extend(page_items)
            after_ids = item_id_set(all_items)
            pending_next = extract_next_link(page_envelope)
            if not page_items or after_ids == before_ids:
                if pending_next is not None:
                    warnings.append(
                        "Relay signalled more model pages, but pagination stopped before completion."
                    )
                break
            current_url = (
                urllib.parse.urljoin(current_url, pending_next)
                if pending_next is not None
                else None
            )
        if (
            pending_next is not None
            and current_url
            and request_count >= MAX_PAGE_REQUESTS
        ):
            warnings.append(
                "Relay signalled more model pages, but pagination stopped before completion."
            )
    elif total_count is not None and len(all_items) < total_count:
        offset = len(all_items)
        while len(all_items) < total_count and request_count < MAX_PAGE_REQUESTS:
            query = urllib.parse.urlencode({"limit": page_size, "offset": offset})
            page_items, _ = fetch_page(f"{selected}/models?{query}")
            request_count += 1
            if not page_items:
                break
            before_ids = item_id_set(all_items)
            all_items.extend(page_items)
            after_ids = item_id_set(all_items)
            offset += len(page_items)
            if after_ids == before_ids:
                break
        if len(all_items) < total_count:
            warnings.append(
                f"Relay reported total_count={total_count}, but only {len(all_items)} "
                "model entries were fetched."
            )
    elif has_more:
        cursor = selected_payload.get("last_id")
        if not isinstance(cursor, str) or not cursor.strip():
            cursor = item_id(all_items[-1]) if all_items else None
        while has_more and cursor and request_count < MAX_PAGE_REQUESTS:
            query = urllib.parse.urlencode({"limit": page_size, "after_id": cursor})
            page_items, page_envelope = fetch_page(f"{selected}/models?{query}")
            request_count += 1
            if not page_items:
                break
            before_ids = item_id_set(all_items)
            all_items.extend(page_items)
            after_ids = item_id_set(all_items)
            next_cursor = page_envelope.get("last_id")
            if not isinstance(next_cursor, str) or not next_cursor.strip():
                next_cursor = item_id(page_items[-1])
            has_more = bool(page_envelope.get("has_more"))
            if after_ids == before_ids or next_cursor == cursor:
                break
            cursor = next_cursor
        if has_more:
            warnings.append(
                "Relay signalled more model pages, but pagination stopped before completion."
            )

    return FetchResult(base_url=selected, items=all_items, warnings=warnings)


def verify_chat(base_url: str, api_key: str, model: str, timeout: float) -> None:
    url = f"{base_url}/chat/completions"
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": "Reply with OK."}],
        "stream": False,
    }
    response = http_post_json(url, api_key, payload, timeout)
    if response.status is None:
        raise SyncError(
            "verify_failed",
            f"Chat verification for '{model}' could not reach the relay: "
            f"{redact(response.error or 'network error', api_key)}",
            4,
            {"model": model},
        )
    if response.status in (401, 403):
        raise SyncError(
            "auth_failed",
            f"The relay rejected the API key during chat verification (HTTP {response.status}). "
            "Nothing was modified.",
            3,
            {"model": model},
        )
    if not 200 <= response.status < 300:
        body = redact(snippet(response.body), api_key)
        raise SyncError(
            "verify_failed",
            f"Chat verification for model '{model}' failed with HTTP {response.status}: {body}",
            4,
            {"model": model, "status": response.status},
        )
    try:
        parsed = json.loads(response.body)
    except json.JSONDecodeError as exc:
        raise SyncError(
            "verify_failed",
            f"Chat verification for model '{model}' returned invalid JSON: {exc}",
            4,
            {"model": model},
        )
    if (
        not isinstance(parsed, dict)
        or not isinstance(parsed.get("choices"), list)
        or not parsed["choices"]
    ):
        raise SyncError(
            "verify_failed",
            f"Chat verification for model '{model}' did not return a chat completion.",
            4,
            {"model": model},
        )


def resolve_config_path(requested: str | None) -> Path:
    if requested is not None and requested.strip():
        path = Path(requested).expanduser()
    else:
        env_path = os.environ.get("OPENCODE_CONFIG")
        if env_path and env_path.strip():
            path = Path(env_path).expanduser()
        else:
            config_dir = Path.home() / ".config" / "opencode"
            json_path = config_dir / "opencode.json"
            jsonc_path = config_dir / "opencode.jsonc"
            has_json = json_path.exists()
            has_jsonc = jsonc_path.exists()
            if has_json and has_jsonc:
                raise SyncError(
                    "config_conflict",
                    f"Both '{json_path}' and '{jsonc_path}' exist; pass --config to choose one.",
                    2,
                )
            path = jsonc_path if has_jsonc else json_path

    if path.exists() and path.is_dir():
        raise SyncError(
            "config_invalid",
            f"Config path '{path}' is a directory, not a file.",
            2,
        )
    try:
        return path.resolve() if path.exists() else path.absolute()
    except OSError:
        return path


def create_config_backup(path: Path) -> Path:
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = path.with_name(f"{path.name}.{timestamp}.bak")
    counter = 1
    while backup.exists():
        backup = path.with_name(f"{path.name}.{timestamp}-{counter}.bak")
        counter += 1
    try:
        shutil.copy2(path, backup)
    except OSError as exc:
        raise SyncError(
            "write_failed",
            f"Could not back up '{path}': {exc}",
            2,
        )
    return backup


def load_existing_config(
    path: Path, dry_run: bool
) -> tuple[dict[str, Any], bool, bool]:
    if not path.exists():
        return {"$schema": DEFAULT_SCHEMA}, False, False
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise SyncError(
            "config_invalid",
            f"Could not read config '{path}': {exc}",
            2,
        )
    cleaned, had_comments, had_trailing = strip_jsonc(raw)
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        backup_path: Path | None = None
        if not dry_run:
            try:
                backup_path = create_config_backup(path)
            except SyncError:
                backup_path = None
        message = (
            f"Failed to parse existing config '{path}' (line {exc.lineno}, column {exc.colno}); "
            "it was not modified."
        )
        if backup_path:
            message += f" A backup was saved to '{backup_path}'."
        raise SyncError(
            "config_invalid",
            message,
            2,
            {
                "line": exc.lineno,
                "column": exc.colno,
                "backupPath": str(backup_path) if backup_path else None,
            },
        )
    if not isinstance(parsed, dict):
        backup_path = None
        if not dry_run:
            try:
                backup_path = create_config_backup(path)
            except SyncError:
                backup_path = None
        message = f"Root of existing config '{path}' is not a JSON object; it was not modified."
        if backup_path:
            message += f" A backup was saved to '{backup_path}'."
        raise SyncError(
            "config_invalid",
            message,
            2,
            {"backupPath": str(backup_path) if backup_path else None},
        )
    return parsed, had_comments, had_trailing


def resolve_api_key(args: argparse.Namespace, key_path: Path) -> tuple[str, bool]:
    if args.api_key is not None:
        key = args.api_key.strip()
        if not key:
            raise SyncError("api_key_missing", "--api-key cannot be empty.", 2)
        return key, False
    if args.api_key_env is not None:
        variable = args.api_key_env
        raw = os.environ.get(variable)
        if raw is None or not raw.strip():
            raise SyncError(
                "api_key_missing",
                f"Environment variable '{variable}' is not set or is empty.",
                2,
            )
        return raw.strip(), False
    if args.api_key_file is not None:
        path = Path(args.api_key_file).expanduser()
        try:
            raw = path.read_text(encoding="utf-8-sig")
        except OSError as exc:
            raise SyncError(
                "api_key_missing",
                f"Could not read API key file '{path}': {exc}",
                2,
            )
        key = raw.strip()
        if not key:
            raise SyncError(
                "api_key_missing",
                f"API key file '{path}' is empty.",
                2,
            )
        return key, False
    if key_path.exists():
        if not key_path.is_file():
            raise SyncError(
                "api_key_missing",
                f"Saved key path '{key_path}' is not a file.",
                2,
            )
        try:
            raw = key_path.read_text(encoding="utf-8-sig")
        except OSError as exc:
            raise SyncError(
                "api_key_missing",
                f"Could not read saved key file '{key_path}': {exc}",
                2,
            )
        key = raw.strip()
        if key:
            return key, True
    if sys.stdin.isatty():
        try:
            key = getpass.getpass("Enter relay API key: ").strip()
        except (EOFError, KeyboardInterrupt):
            key = ""
        if key:
            return key, False
        raise SyncError(
            "api_key_missing",
            "No API key entered. Nothing was modified.",
            2,
        )
    raise SyncError(
        "api_key_missing",
        "No API key available. Pass --api-key-env VAR or --api-key-file PATH "
        "(or sync once interactively).",
        2,
    )


def merge_provider(
    config: dict[str, Any],
    provider_id: str,
    provider_name: str,
    base_url: str,
    key_file_name: str,
    models: dict[str, NormalizedModel],
) -> tuple[list[str], bool, bool]:
    warnings: list[str] = []
    if "providers" not in config:
        providers = {}
        config["providers"] = providers
    else:
        providers = config["providers"]
        if not isinstance(providers, dict):
            raise SyncError(
                "config_invalid",
                "Existing configuration has an invalid 'providers' field; nothing was modified.",
                2,
            )

    legacy_removed = False
    legacy = config.get("provider")
    if isinstance(legacy, dict) and provider_id in legacy:
        legacy.pop(provider_id)
        legacy_removed = True
        if not legacy:
            config.pop("provider", None)
        warnings.append(f"Removed legacy V1 provider '{provider_id}' from 'provider'.")

    existing = providers.get(provider_id)
    if existing is not None and not isinstance(existing, dict):
        raise SyncError(
            "config_invalid",
            f"Existing provider '{provider_id}' is not an object; nothing was modified.",
            2,
        )
    updated_existing = isinstance(existing, dict)
    provider = dict(existing) if updated_existing else {}
    provider["name"] = provider_name
    provider["package"] = PROVIDER_PACKAGE
    existing_settings = provider.get("settings")
    if not isinstance(existing_settings, dict):
        existing_settings = {}
    settings = dict(existing_settings)
    settings["baseURL"] = base_url
    settings["apiKey"] = "{file:" + key_file_name + "}"
    provider["settings"] = settings
    provider["models"] = {
        model_id: model.definition() for model_id, model in models.items()
    }
    providers[provider_id] = provider
    return warnings, legacy_removed, updated_existing


def format_clean_json(value: Any, indent_level: int = 0, indent_size: int = 2) -> str:
    indent = " " * (indent_level * indent_size)
    child_indent = " " * ((indent_level + 1) * indent_size)

    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, dict):
        if not value:
            return "{}"
        lines = []
        for key, item in value.items():
            key_json = json.dumps(str(key), ensure_ascii=False)
            value_json = format_clean_json(item, indent_level + 1, indent_size)
            lines.append(f"{child_indent}{key_json}: {value_json}")
        return "{\n" + ",\n".join(lines) + f"\n{indent}}}"
    if isinstance(value, (list, tuple)):
        items = list(value)
        if not items:
            return "[]"
        all_scalar = all(not isinstance(item, (dict, list, tuple)) for item in items)
        if all_scalar and len(items) <= 8:
            encoded = [format_clean_json(item, 0, indent_size) for item in items]
            return "[" + ", ".join(encoded) + "]"
        lines = [
            child_indent + format_clean_json(item, indent_level + 1, indent_size)
            for item in items
        ]
        return "[\n" + ",\n".join(lines) + f"\n{indent}]"
    return json.dumps(str(value), ensure_ascii=False)


def write_text_atomic(path: Path, text: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(temp_name, mode)
        except OSError:
            pass
        os.replace(temp_name, path)
        try:
            os.chmod(path, mode)
        except OSError:
            pass
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def write_key_file(path: Path, api_key: str) -> None:
    try:
        write_text_atomic(path, api_key, 0o600)
    except OSError as exc:
        raise SyncError(
            "write_failed",
            f"Could not write API key file '{path}': {exc}",
            2,
        )


def write_config_file(path: Path, text: str) -> None:
    mode = 0o644
    try:
        if path.exists():
            mode = path.stat().st_mode & 0o777
    except OSError:
        pass
    try:
        write_text_atomic(path, text, mode)
    except OSError as exc:
        raise SyncError(
            "write_failed",
            f"Could not write config '{path}': {exc}",
            2,
        )


def run(args: argparse.Namespace) -> dict[str, Any]:
    if not 1 <= args.page_size <= 1000:
        raise SyncError(
            "invalid_arguments",
            "--page-size must be between 1 and 1000.",
            2,
        )
    if args.timeout <= 0:
        raise SyncError("invalid_arguments", "--timeout must be positive.", 2)
    if args.verify_model is not None and not args.verify_model.strip():
        raise SyncError(
            "invalid_arguments",
            "--verify-model requires a non-empty model id.",
            2,
        )

    base_input = normalize_base_url_input(args.base_url)
    provider_id = (
        validate_provider_id(args.provider_id)
        if args.provider_id is not None
        else derive_provider_id(base_input)
    )
    config_path = resolve_config_path(args.config)
    existing_config, had_comments, had_trailing = load_existing_config(
        config_path, args.dry_run
    )

    existing_provider: dict[str, Any] = {}
    if "providers" in existing_config:
        providers = existing_config["providers"]
        if not isinstance(providers, dict):
            raise SyncError(
                "config_invalid",
                "Existing configuration has an invalid 'providers' field; nothing was modified.",
                2,
            )
        if provider_id in providers:
            candidate = providers[provider_id]
            if not isinstance(candidate, dict):
                raise SyncError(
                    "config_invalid",
                    f"Existing provider '{provider_id}' is not an object; nothing was modified.",
                    2,
                )
            existing_provider = candidate
    if args.provider_name is not None:
        provider_name = args.provider_name.strip()
        if not provider_name:
            raise SyncError(
                "invalid_arguments",
                "--provider-name cannot be empty.",
                2,
            )
    elif (
        isinstance(existing_provider.get("name"), str)
        and existing_provider["name"].strip()
    ):
        provider_name = existing_provider["name"].strip()
    else:
        provider_name = default_provider_name(provider_id)

    key_path = config_path.parent / f"{provider_id}.key"
    api_key, using_saved_key = resolve_api_key(args, key_path)

    fetch_result = fetch_models(
        base_input,
        api_key,
        args.timeout,
        args.page_size,
    )
    models, stats, model_warnings = normalize_models(fetch_result.items)
    warnings = [*fetch_result.warnings, *model_warnings]

    if not fetch_result.items:
        raise SyncError(
            "no_text_models",
            "The relay returned no models for this API key; nothing was modified.",
            5,
            {
                "baseUrl": fetch_result.base_url,
                "skippedModels": {
                    "nonText": stats["skippedNonText"],
                    "invalid": stats["skippedInvalid"],
                },
            },
        )
    if not models:
        raise SyncError(
            "no_text_models",
            "The relay returned models, but none were usable text chat models; "
            "nothing was modified.",
            5,
            {
                "baseUrl": fetch_result.base_url,
                "skippedModels": {
                    "nonText": stats["skippedNonText"],
                    "invalid": stats["skippedInvalid"],
                },
            },
        )
    if stats["skippedInvalid"]:
        warnings.append(
            f"Skipped {stats['skippedInvalid']} invalid model entry/entries."
        )

    verify_id: str | None = None
    if args.verify_model is not None:
        verify_id = args.verify_model.strip()
        if verify_id not in models:
            available = list(models.keys())
            raise SyncError(
                "model_not_found",
                f"Model '{verify_id}' is not in the fetched text model list; "
                f"choose one of the {len(available)} available model(s).",
                2,
                {"model": verify_id, "availableModels": available[:50]},
            )
        verify_chat(
            fetch_result.base_url,
            api_key,
            verify_id,
            args.timeout,
        )

    merge_warnings, legacy_removed, updated_existing = merge_provider(
        existing_config,
        provider_id,
        provider_name,
        fetch_result.base_url,
        key_path.name,
        models,
    )
    warnings.extend(merge_warnings)

    total = len(models)
    if stats["withContextLimit"] < total:
        warnings.append(
            f"{total - stats['withContextLimit']} of {total} models have no context "
            "length metadata; their limit section is omitted."
        )
    if stats["withToolMetadata"] < total:
        warnings.append(
            f"{total - stats['withToolMetadata']} of {total} models have no tool "
            "support metadata; capabilities.tools defaults to true."
        )
    if stats["withModalityMetadata"] < total:
        warnings.append(
            f"{total - stats['withModalityMetadata']} of {total} models have no "
            "modality metadata; non-chat models were filtered by model id "
            "heuristics only."
        )

    backup_path: Path | None = None
    if config_path.exists() and (had_comments or had_trailing):
        if args.dry_run:
            warnings.append(
                f"Comments or trailing commas in '{config_path}' would be lost; "
                "a backup would be created."
            )
        else:
            backup_path = create_config_backup(config_path)
            warnings.append(
                f"Comments or trailing commas in '{config_path}' were not preserved; "
                f"backup saved to '{backup_path}'."
            )

    if not args.dry_run:
        write_key_file(key_path, api_key)
        config_text = format_clean_json(existing_config) + "\n"
        write_config_file(config_path, config_text)

    summary: dict[str, Any] = {
        "ok": True,
        "dryRun": bool(args.dry_run),
        "baseUrl": fetch_result.base_url,
        "providerId": provider_id,
        "providerName": provider_name,
        "configPath": str(config_path),
        "keyPath": str(key_path),
        "usingSavedKey": using_saved_key,
        "modelCount": len(models),
        "skippedModels": {
            "nonText": stats["skippedNonText"],
            "invalid": stats["skippedInvalid"],
        },
        "metadata": {
            "withContextLimit": stats["withContextLimit"],
            "withToolMetadata": stats["withToolMetadata"],
            "withModalityMetadata": stats["withModalityMetadata"],
        },
        "updatedExistingProvider": updated_existing,
        "legacyProviderRemoved": legacy_removed,
        "verifiedModel": verify_id,
        "backupPath": str(backup_path) if backup_path else None,
        "warnings": warnings,
    }
    if args.show_models:
        summary["models"] = [model.summary() for model in models.values()]
    return summary


def parse_page_size(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if not 1 <= number <= 1000:
        raise argparse.ArgumentTypeError("must be between 1 and 1000")
    return number


def parse_timeout(value: str) -> float:
    try:
        number = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a number") from exc
    if number <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Configure an OpenAI-compatible relay as an OpenCode V2 provider and "
            "sync its text chat models into opencode.json or opencode.jsonc."
        )
    )
    parser.add_argument(
        "--base-url",
        required=True,
        help="Relay API base URL, for example https://api.tokenplus.cn/v1.",
    )
    key_group = parser.add_mutually_exclusive_group()
    key_group.add_argument(
        "--api-key",
        help="API key directly. Prefer --api-key-env or --api-key-file.",
    )
    key_group.add_argument(
        "--api-key-env",
        metavar="VAR",
        help="Read the API key from environment variable VAR.",
    )
    key_group.add_argument(
        "--api-key-file",
        metavar="PATH",
        help="Read the API key from a file.",
    )
    parser.add_argument(
        "--provider-id",
        help="OpenCode provider id (lowercase letters, digits, . _ -). "
        "Defaults to one derived from the base URL host.",
    )
    parser.add_argument(
        "--provider-name",
        help="Provider display name. Defaults to the existing name or a title-cased id.",
    )
    parser.add_argument(
        "--config",
        help="OpenCode config path. Defaults to OPENCODE_CONFIG or "
        "~/.config/opencode/opencode.json(c).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch and plan the change without writing the key or config.",
    )
    parser.add_argument(
        "--show-models",
        action="store_true",
        help="Include normalized models in the result.",
    )
    parser.add_argument(
        "--verify-model",
        metavar="MODEL",
        help="Run a minimal chat completion with MODEL before writing config.",
    )
    parser.add_argument(
        "--page-size",
        type=parse_page_size,
        default=1000,
        metavar="N",
        help="Models requested per pagination page (1-1000, default 1000).",
    )
    parser.add_argument(
        "--timeout",
        type=parse_timeout,
        default=30.0,
        metavar="SECONDS",
        help="HTTP request timeout in seconds (default 30).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print a machine-readable JSON result.",
    )
    return parser.parse_args(argv)


def print_error_json(error: SyncError) -> None:
    payload: dict[str, Any] = {
        "ok": False,
        "error": {
            "code": error.code,
            "message": error.message,
            "exitCode": error.exit_code,
        },
    }
    if error.details:
        payload["error"]["details"] = error.details
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def print_human(summary: dict[str, Any], args: argparse.Namespace) -> None:
    if summary["dryRun"]:
        print(
            f"Dry run: would update {summary['configPath']} with "
            f"{summary['modelCount']} model(s) for provider "
            f"{summary['providerId']} ({summary['providerName']})."
        )
        print(f"Would save API key to: {summary['keyPath']}")
    else:
        print(
            f"Synced {summary['modelCount']} model(s) to {summary['configPath']} "
            f"for provider {summary['providerId']} ({summary['providerName']})."
        )
        print(f"API key saved to: {summary['keyPath']}")
    print(f"Relay base URL: {summary['baseUrl']}")
    skipped = summary["skippedModels"]
    if skipped["nonText"] or skipped["invalid"]:
        print(
            "Skipped models: "
            f"{skipped['nonText']} non-text/filtered, {skipped['invalid']} invalid."
        )
    if summary["usingSavedKey"]:
        print("Used the saved API key.")
    if summary["verifiedModel"]:
        print(f"Verified chat completion with model: {summary['verifiedModel']}")
    for warning in summary["warnings"]:
        print(f"Warning: {warning}")
    if args.show_models:
        print("Models:")
        for model in summary["models"]:
            context = model["context"] if model["context"] is not None else "unknown"
            output = model["maxOutput"] if model["maxOutput"] is not None else "unknown"
            print(
                f"  - {model['id']} (name={model['name']}, "
                f"tools={str(model['tools']).lower()}, "
                f"context={context}, output={output})"
            )
    if not summary["dryRun"]:
        print("Restart OpenCode if the provider or models do not appear.")


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        summary = run(args)
    except SyncError as exc:
        if args.json:
            print_error_json(exc)
        else:
            print(f"Error [{exc.code}]: {exc.message}", file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:
        if args.json:
            print_error_json(SyncError("interrupted", "Interrupted.", 130))
        else:
            print("Interrupted.", file=sys.stderr)
        return 130
    except Exception as exc:  # noqa: BLE001 - CLI boundary; report instead of traceback
        error = SyncError(
            "internal_error",
            f"Unexpected error: {type(exc).__name__}: {exc}",
            1,
        )
        if args.json:
            print_error_json(error)
        else:
            print(f"Error [{error.code}]: {error.message}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print_human(summary, args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
