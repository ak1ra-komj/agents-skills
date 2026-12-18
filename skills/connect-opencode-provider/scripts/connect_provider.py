#!/usr/bin/env python3
"""Fetch an OpenAI-compatible relay's models and print an OpenCode V2 provider.

Standard library only; Python 3.11+. This script never reads or writes OpenCode
config files or API keys; it prints a JSON result to stdout.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PROVIDER_PACKAGE = "@opencode/ai/providers/openai-compatible"
DEFAULT_OUTPUT_LIMIT = 32000
DEFAULT_API_KEY_ENV = "PROVIDER_API_KEY"
USER_AGENT = "opencode-connect-provider/1.0"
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


class ProviderError(Exception):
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
            output = (
                self.max_output if self.max_output is not None else DEFAULT_OUTPUT_LIMIT
            )
            definition["limit"] = {
                "context": self.context,
                "output": min(output, self.context),
            }
        return definition


def redact(text: str, secret: str) -> str:
    return text.replace(secret, "***") if secret else text


def snippet(text: str, limit: int = 240) -> str:
    cleaned = " ".join(text.split())
    return cleaned if len(cleaned) <= limit else cleaned[:limit] + "..."


def positive_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = int(value)
        return number if number > 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        number = int(value.strip())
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
    raw_inputs = architecture.get("input_modalities") or item.get("input_modalities")
    raw_outputs = architecture.get("output_modalities") or item.get("output_modalities")
    modality = architecture.get("modality") or item.get("modality")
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


def validate_provider_id(value: str) -> str:
    if not value or not PROVIDER_ID_RE.fullmatch(value):
        raise ProviderError(
            "invalid_provider_id",
            "Provider id must match ^[a-z0-9][a-z0-9._-]*$ (for example 'tokenplus').",
            2,
        )
    return value


def derive_provider_id(base_url: str) -> str:
    host = (urllib.parse.urlsplit(base_url).hostname or "").lower()
    if not host:
        raise ProviderError("invalid_base_url", "Base URL must include a host.", 2)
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
    slug = re.sub(r"[^a-z0-9._-]+", "-", raw).strip("-._") or "relay"
    return validate_provider_id(slug)


def default_provider_name(provider_id: str) -> str:
    parts = [part for part in re.split(r"[-_.]+", provider_id) if part]
    return " ".join(part[:1].upper() + part[1:] for part in parts) or provider_id


def normalize_base_url_input(value: str) -> str:
    url = value.strip()
    if not url:
        raise ProviderError("invalid_base_url", "--base-url is required.", 2)
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ProviderError(
            "invalid_base_url",
            f"Base URL '{value}' must start with http:// or https:// and include a host.",
            2,
        )
    path = parsed.path.rstrip("/").removesuffix("/models").rstrip("/")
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
    return {value for item in items if (value := item_id(item)) is not None}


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
            items, envelope = extract_models_payload(json.loads(response.body))
        except (json.JSONDecodeError, ValueError) as exc:
            invalid_schema_seen = True
            attempts.append({"url": url, "status": response.status, "error": str(exc)})
            continue
        selected = candidate
        selected_payload = envelope
        selected_items = list(items)
        break

    if selected is None:
        if auth_seen:
            raise ProviderError(
                "auth_failed",
                "The relay rejected the API key (HTTP 401/403). Check the key and try again.",
                3,
                {"attempts": attempts},
            )
        if invalid_schema_seen:
            raise ProviderError(
                "relay_invalid_response",
                "The relay responded but did not return an OpenAI-compatible model list.",
                4,
                {"attempts": attempts},
            )
        if attempts and all("status" in attempt for attempt in attempts):
            raise ProviderError(
                "relay_http_error",
                "No candidate URL returned a usable model list. Check the base URL and relay availability.",
                4,
                {"attempts": attempts},
            )
        raise ProviderError(
            "relay_unreachable",
            "Could not reach the relay. Check the base URL, network, and proxy settings.",
            4,
            {"attempts": attempts},
        )

    warnings: list[str] = []

    def fetch_page(url: str) -> tuple[list[Any], dict[str, Any]]:
        response = http_get(url, api_key, timeout)
        if response.status is None:
            raise ProviderError(
                "relay_unreachable",
                f"Could not reach '{url}': {redact(response.error or 'network error', api_key)}",
                4,
            )
        if response.status in (401, 403):
            raise ProviderError(
                "auth_failed",
                "The relay rejected the API key while fetching more models (HTTP 401/403).",
                3,
            )
        if not 200 <= response.status < 300:
            raise ProviderError(
                "relay_http_error",
                f"Fetching '{url}' failed with HTTP {response.status}: "
                f"{redact(snippet(response.body), api_key)}",
                4,
            )
        try:
            return extract_models_payload(json.loads(response.body))
        except (json.JSONDecodeError, ValueError) as exc:
            raise ProviderError(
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


def resolve_api_key(args: argparse.Namespace) -> str:
    if args.api_key is not None:
        key = args.api_key.strip()
        if not key:
            raise ProviderError("api_key_missing", "--api-key cannot be empty.", 2)
        return key
    if args.api_key_file is not None:
        path = Path(args.api_key_file).expanduser()
        try:
            raw = path.read_text(encoding="utf-8-sig")
        except OSError as exc:
            raise ProviderError(
                "api_key_missing", f"Could not read API key file '{path}': {exc}", 2
            )
        key = raw.strip()
        if not key:
            raise ProviderError(
                "api_key_missing", f"API key file '{path}' is empty.", 2
            )
        return key
    variable = args.api_key_env
    raw = os.environ.get(variable)
    if raw is None or not raw.strip():
        raise ProviderError(
            "api_key_missing",
            f"Environment variable '{variable}' is not set or is empty; "
            "pass --api-key-env, --api-key-file, or --api-key.",
            2,
        )
    return raw.strip()


def run(args: argparse.Namespace) -> dict[str, Any]:
    if not 1 <= args.page_size <= 1000:
        raise ProviderError(
            "invalid_arguments", "--page-size must be between 1 and 1000.", 2
        )
    if args.timeout <= 0:
        raise ProviderError("invalid_arguments", "--timeout must be positive.", 2)

    base_input = normalize_base_url_input(args.base_url)
    provider_id = (
        validate_provider_id(args.provider_id)
        if args.provider_id is not None
        else derive_provider_id(base_input)
    )
    if args.provider_name is not None:
        provider_name = args.provider_name.strip()
        if not provider_name:
            raise ProviderError(
                "invalid_arguments", "--provider-name cannot be empty.", 2
            )
    else:
        provider_name = default_provider_name(provider_id)

    api_key = resolve_api_key(args)
    fetch_result = fetch_models(base_input, api_key, args.timeout, args.page_size)
    models, stats, model_warnings = normalize_models(fetch_result.items)
    warnings = [*fetch_result.warnings, *model_warnings]

    if not fetch_result.items:
        raise ProviderError(
            "no_text_models",
            "The relay returned no models for this API key.",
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
        raise ProviderError(
            "no_text_models",
            "The relay returned models, but none were usable text chat models.",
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

    key_file_name = f"{provider_id}.key"
    provider = {
        "name": provider_name,
        "package": PROVIDER_PACKAGE,
        "settings": {
            "baseURL": fetch_result.base_url,
            "apiKey": "{file:" + key_file_name + "}",
        },
        "models": {model_id: model.definition() for model_id, model in models.items()},
    }
    return {
        "ok": True,
        "baseUrl": fetch_result.base_url,
        "providerId": provider_id,
        "providerName": provider_name,
        "keyFileName": key_file_name,
        "provider": provider,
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
        "warnings": warnings,
    }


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
            "Fetch an OpenAI-compatible relay's /models list and print an OpenCode "
            "V2 providers.<id> entry as JSON. Does not write files."
        )
    )
    parser.add_argument(
        "--base-url",
        required=True,
        help="Relay API base URL, for example https://api.tokenplus.cn/v1.",
    )
    parser.add_argument(
        "--provider-id",
        help="OpenCode provider id (lowercase letters, digits, . _ -). "
        "Defaults to one derived from the base URL host.",
    )
    parser.add_argument(
        "--provider-name",
        help="Provider display name. Defaults to a title-cased provider id.",
    )
    key_group = parser.add_mutually_exclusive_group()
    key_group.add_argument(
        "--api-key",
        help="API key directly. Prefer --api-key-env or --api-key-file.",
    )
    key_group.add_argument(
        "--api-key-file",
        metavar="PATH",
        help="Read the API key from a file.",
    )
    parser.add_argument(
        "--api-key-env",
        metavar="VAR",
        default=DEFAULT_API_KEY_ENV,
        help=f"Read the API key from environment variable VAR (default {DEFAULT_API_KEY_ENV}).",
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
    return parser.parse_args(argv)


def print_error_json(error: ProviderError) -> None:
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


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        result = run(args)
    except ProviderError as exc:
        print_error_json(exc)
        return exc.exit_code
    except KeyboardInterrupt:
        print_error_json(ProviderError("interrupted", "Interrupted.", 130))
        return 130
    except Exception as exc:  # noqa: BLE001 - CLI boundary; report instead of traceback
        error = ProviderError(
            "internal_error", f"Unexpected error: {type(exc).__name__}: {exc}", 1
        )
        print_error_json(error)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
