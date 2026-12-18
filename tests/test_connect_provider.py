"""End-to-end tests for the connect-opencode-provider skill script."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Self

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = (
    ROOT / "skills" / "connect-opencode-provider" / "scripts" / "connect_provider.py"
)
FIXTURES = Path(__file__).resolve().parent / "fixtures"

Responder = Callable[
    [str, str, dict[str, list[str]], str | None, str],
    tuple[int, Any],
]


def load_fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class LocalRelay:
    def __init__(self, responder: Responder) -> None:
        self.responder = responder
        self.requests: list[dict[str, Any]] = []
        self.base_url = ""
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                outer._handle(self, "GET")

            def do_POST(self) -> None:
                outer._handle(self, "POST")

            def log_message(self, format: str, *args: Any) -> None:
                return

        self._handler = Handler
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def _handle(self, request: BaseHTTPRequestHandler, method: str) -> None:
        parsed = urllib.parse.urlsplit(request.path)
        query = urllib.parse.parse_qs(parsed.query)
        length = int(request.headers.get("Content-Length", "0") or 0)
        body = request.rfile.read(length).decode("utf-8") if length else ""
        auth = request.headers.get("Authorization")
        self.requests.append(
            {
                "method": method,
                "path": parsed.path,
                "query": query,
                "auth": auth,
                "body": body,
            }
        )
        status, payload = self.responder(method, parsed.path, query, auth, body)
        if isinstance(payload, (dict, list)):
            encoded = json.dumps(payload).encode("utf-8")
            content_type = "application/json"
        elif isinstance(payload, str):
            encoded = payload.encode("utf-8")
            content_type = "text/plain"
        elif isinstance(payload, bytes):
            encoded = payload
            content_type = "application/octet-stream"
        else:
            encoded = b""
            content_type = "application/octet-stream"
        request.send_response(status)
        request.send_header("Content-Type", content_type)
        request.send_header("Content-Length", str(len(encoded)))
        request.end_headers()
        try:
            request.wfile.write(encoded)
        except BrokenPipeError:
            pass

    def __enter__(self) -> Self:
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._handler)
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            daemon=True,
        )
        self._thread.start()
        host, port = self._httpd.server_address[:2]
        self.base_url = f"http://{host}:{port}"
        return self

    def __exit__(self, *args: object) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)


def run_script(
    args: list[str], env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    process_env = os.environ.copy()
    process_env.pop("OPENCODE_CONFIG", None)
    process_env.pop("RELAY_TEST_KEY", None)
    if env:
        process_env.update(env)
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
        env=process_env,
    )


def json_output(result: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    try:
        value = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(
            f"stdout was not valid JSON: {result.stdout!r}\nstderr: {result.stderr!r}"
        ) from exc
    if not isinstance(value, dict):
        raise TypeError(f"expected a JSON object, got {value!r}")
    return value


class RelaySyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory(prefix="relay-sync-test-")
        self.temp = Path(self._temp.name)

    def tearDown(self) -> None:
        self._temp.cleanup()

    def test_sync_tokenplus_like_paginated_relay_preserves_config(self) -> None:
        page1 = load_fixture("tokenplus_page1.json")
        page2 = load_fixture("tokenplus_page2.json")

        def responder(
            method: str,
            path: str,
            query: dict[str, list[str]],
            auth: str | None,
            body: str,
        ) -> tuple[int, Any]:
            if method != "GET" or path != "/v1/models":
                return 404, {"error": "not found"}
            if auth != "Bearer test-key":
                return 401, {"error": "bad key"}
            if not query:
                return 200, page1
            if query.get("offset") == ["2"] and query.get("limit") == ["1000"]:
                return 200, page2
            return 400, {"error": "unexpected query"}

        config_path = self.temp / "opencode.jsonc"
        original = """{
  // keep me in the backup
  "$schema": "https://opencode.ai/config.json",
  "theme": "system",
  "providers": {
    "existing": {
      "name": "Existing",
      "package": "@opencode/ai/providers/openai-compatible",
      "settings": {"baseURL": "https://example.invalid/v1", "apiKey": "{env:OTHER_KEY}"},
      "models": {"old-model": {"name": "Old Model"}}
    },
    "tokenplus": {
      "name": "Old TokenPlus",
      "customFlag": true,
      "settings": {"baseURL": "https://old.invalid/v1", "apiKey": "{file:old.key}", "timeout": 120},
      "models": {"stale": {"name": "Stale"}}
    }
  },
  "provider": {"tokenplus": {"npm": "legacy"}, "legacy-only": {"npm": "keep"}},
}
"""
        config_path.write_text(original, encoding="utf-8")
        with LocalRelay(responder) as relay:
            result = run_script(
                [
                    "--base-url",
                    relay.base_url,
                    "--api-key",
                    "test-key",
                    "--config",
                    str(config_path),
                    "--provider-id",
                    "tokenplus",
                    "--provider-name",
                    "TokenPlus",
                    "--json",
                ]
            )
        self.assertEqual(result.returncode, 0, result.stderr + "\n" + result.stdout)
        output = json_output(result)
        self.assertTrue(output["ok"])
        self.assertFalse(output["dryRun"])
        self.assertEqual(output["baseUrl"], relay.base_url + "/v1")
        self.assertEqual(output["modelCount"], 3)
        self.assertEqual(output["skippedModels"], {"nonText": 1, "invalid": 0})
        self.assertTrue(output["updatedExistingProvider"])
        self.assertTrue(output["legacyProviderRemoved"])
        self.assertEqual(
            output["metadata"],
            {
                "withContextLimit": 2,
                "withToolMetadata": 2,
                "withModalityMetadata": 3,
            },
        )
        self.assertTrue(
            any("context length" in warning for warning in output["warnings"])
        )
        self.assertTrue(
            any("legacy V1 provider" in warning for warning in output["warnings"])
        )

        raw_config = config_path.read_text(encoding="utf-8")
        self.assertNotIn("test-key", raw_config)
        config = json.loads(raw_config)
        self.assertEqual(config["theme"], "system")
        self.assertEqual(
            config["providers"]["existing"],
            {
                "name": "Existing",
                "package": "@opencode/ai/providers/openai-compatible",
                "settings": {
                    "baseURL": "https://example.invalid/v1",
                    "apiKey": "{env:OTHER_KEY}",
                },
                "models": {"old-model": {"name": "Old Model"}},
            },
        )
        provider = config["providers"]["tokenplus"]
        self.assertEqual(provider["name"], "TokenPlus")
        self.assertEqual(provider["customFlag"], True)
        self.assertEqual(
            provider["package"],
            "@opencode/ai/providers/openai-compatible",
        )
        self.assertEqual(provider["settings"]["baseURL"], relay.base_url + "/v1")
        self.assertEqual(provider["settings"]["apiKey"], "{file:tokenplus.key}")
        self.assertEqual(provider["settings"]["timeout"], 120)
        self.assertEqual(
            sorted(provider["models"]),
            ["no-context", "text-fast", "vision-lite"],
        )
        self.assertEqual(
            provider["models"]["text-fast"],
            {
                "name": "Fast Text",
                "capabilities": {
                    "tools": True,
                    "input": ["text", "pdf"],
                    "output": ["text"],
                },
                "limit": {"context": 128000, "output": 16384},
            },
        )
        self.assertEqual(
            provider["models"]["vision-lite"],
            {
                "name": "vision-lite",
                "capabilities": {
                    "tools": True,
                    "input": ["text", "image"],
                    "output": ["text"],
                },
                "limit": {"context": 4096, "output": 4096},
            },
        )
        self.assertEqual(
            provider["models"]["no-context"],
            {
                "name": "no-context",
                "capabilities": {
                    "tools": True,
                    "input": ["text"],
                    "output": ["text"],
                },
            },
        )
        self.assertEqual(sorted(config["provider"]), ["legacy-only"])

        key_path = self.temp / "tokenplus.key"
        self.assertEqual(key_path.read_text(encoding="utf-8"), "test-key")
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(key_path.stat().st_mode), 0o600)
        self.assertIsNotNone(output["backupPath"])
        backup_path = Path(output["backupPath"])
        self.assertTrue(backup_path.exists())
        self.assertEqual(backup_path.read_text(encoding="utf-8"), original)

    def test_plain_openai_filter_and_created_config(self) -> None:
        fixture = load_fixture("openai_plain.json")

        def responder(
            method: str,
            path: str,
            query: dict[str, list[str]],
            auth: str | None,
            body: str,
        ) -> tuple[int, Any]:
            if path != "/v1/models":
                return 404, {"error": "not found"}
            if auth != "Bearer plain-key":
                return 401, {"error": "bad key"}
            return 200, fixture

        config_path = self.temp / "opencode.json"
        with LocalRelay(responder) as relay:
            result = run_script(
                [
                    "--base-url",
                    relay.base_url + "/v1/",
                    "--api-key",
                    "plain-key",
                    "--config",
                    str(config_path),
                    "--json",
                ]
            )
        self.assertEqual(result.returncode, 0, result.stderr + "\n" + result.stdout)
        output = json_output(result)
        self.assertEqual(output["providerId"], "relay")
        self.assertEqual(output["providerName"], "Relay")
        self.assertEqual(output["modelCount"], 1)
        self.assertEqual(output["skippedModels"], {"nonText": 3, "invalid": 0})
        self.assertEqual(
            output["metadata"],
            {
                "withContextLimit": 0,
                "withToolMetadata": 0,
                "withModalityMetadata": 0,
            },
        )
        self.assertFalse(output["updatedExistingProvider"])
        config = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertEqual(config["$schema"], "https://opencode.ai/config.json")
        provider = config["providers"]["relay"]
        self.assertEqual(provider["name"], "Relay")
        self.assertEqual(provider["settings"]["baseURL"], relay.base_url + "/v1")
        self.assertEqual(provider["settings"]["apiKey"], "{file:relay.key}")
        self.assertEqual(
            provider["models"],
            {
                "gpt-4o-mini": {
                    "name": "gpt-4o-mini",
                    "capabilities": {
                        "tools": True,
                        "input": ["text"],
                        "output": ["text"],
                    },
                }
            },
        )
        self.assertTrue((self.temp / "relay.key").exists())

    def test_openrouter_like_metadata_dry_run_and_sync(self) -> None:
        fixture = load_fixture("openrouter_like.json")

        def responder(
            method: str,
            path: str,
            query: dict[str, list[str]],
            auth: str | None,
            body: str,
        ) -> tuple[int, Any]:
            if path != "/v1/models":
                return 404, {"error": "not found"}
            if auth != "Bearer rich-key":
                return 401, {"error": "bad key"}
            return 200, fixture

        config_path = self.temp / "cfg" / "opencode.json"
        with LocalRelay(responder) as relay:
            dry = run_script(
                [
                    "--base-url",
                    relay.base_url,
                    "--api-key",
                    "rich-key",
                    "--config",
                    str(config_path),
                    "--provider-id",
                    "openrouter",
                    "--dry-run",
                    "--show-models",
                    "--json",
                ]
            )
            self.assertEqual(dry.returncode, 0, dry.stderr + "\n" + dry.stdout)
            dry_output = json_output(dry)
            self.assertTrue(dry_output["dryRun"])
            self.assertFalse(config_path.exists())
            self.assertFalse(config_path.parent.exists())
            self.assertEqual(dry_output["modelCount"], 3)
            self.assertEqual(dry_output["skippedModels"], {"nonText": 2, "invalid": 0})
            self.assertEqual(
                dry_output["metadata"],
                {
                    "withContextLimit": 1,
                    "withToolMetadata": 1,
                    "withModalityMetadata": 2,
                },
            )
            models = {item["id"]: item for item in dry_output["models"]}
            self.assertEqual(
                set(models),
                {
                    "vendor/vision-chat",
                    "vendor/modality-only",
                    "vendor/missing-meta",
                },
            )
            self.assertEqual(
                models["vendor/vision-chat"],
                {
                    "id": "vendor/vision-chat",
                    "name": "Vision Chat",
                    "tools": True,
                    "input": ["text", "image"],
                    "output": ["text"],
                    "context": 200000,
                    "maxOutput": 32000,
                },
            )
            self.assertEqual(
                models["vendor/modality-only"],
                {
                    "id": "vendor/modality-only",
                    "name": "Modality Only",
                    "tools": True,
                    "input": ["text"],
                    "output": ["text"],
                    "context": None,
                    "maxOutput": None,
                },
            )
            self.assertEqual(
                models["vendor/missing-meta"],
                {
                    "id": "vendor/missing-meta",
                    "name": "vendor/missing-meta",
                    "tools": True,
                    "input": ["text"],
                    "output": ["text"],
                    "context": None,
                    "maxOutput": None,
                },
            )

            actual = run_script(
                [
                    "--base-url",
                    relay.base_url,
                    "--api-key",
                    "rich-key",
                    "--config",
                    str(config_path),
                    "--provider-id",
                    "openrouter",
                    "--json",
                ]
            )
            self.assertEqual(actual.returncode, 0, actual.stderr + "\n" + actual.stdout)
            actual_output = json_output(actual)
            self.assertEqual(actual_output["modelCount"], 3)
            config = json.loads(config_path.read_text(encoding="utf-8"))
            provider = config["providers"]["openrouter"]
            self.assertEqual(
                provider["models"]["vendor/vision-chat"]["limit"],
                {"context": 200000, "output": 32000},
            )
            self.assertNotIn("limit", provider["models"]["vendor/modality-only"])
            self.assertNotIn("limit", provider["models"]["vendor/missing-meta"])
            self.assertEqual(
                provider["models"]["vendor/missing-meta"]["capabilities"],
                {"tools": True, "input": ["text"], "output": ["text"]},
            )

    def test_auth_failure_leaves_files_untouched(self) -> None:
        def responder(
            method: str,
            path: str,
            query: dict[str, list[str]],
            auth: str | None,
            body: str,
        ) -> tuple[int, Any]:
            return 401, {"error": "invalid key"}

        config_path = self.temp / "opencode.json"
        original = '{"theme": "system"}\n'
        config_path.write_text(original, encoding="utf-8")
        with LocalRelay(responder) as relay:
            result = run_script(
                [
                    "--base-url",
                    relay.base_url,
                    "--api-key",
                    "bad-key",
                    "--config",
                    str(config_path),
                    "--json",
                ]
            )
        self.assertEqual(result.returncode, 3)
        output = json_output(result)
        self.assertFalse(output["ok"])
        self.assertEqual(output["error"]["code"], "auth_failed")
        self.assertEqual(config_path.read_text(encoding="utf-8"), original)
        self.assertFalse((self.temp / "relay.key").exists())

    def test_no_usable_models_does_not_write(self) -> None:
        def responder(
            method: str,
            path: str,
            query: dict[str, list[str]],
            auth: str | None,
            body: str,
        ) -> tuple[int, Any]:
            return 200, {
                "object": "list",
                "data": [{"id": "text-embedding-3-small", "object": "model"}],
            }

        config_path = self.temp / "opencode.json"
        with LocalRelay(responder) as relay:
            result = run_script(
                [
                    "--base-url",
                    relay.base_url,
                    "--api-key",
                    "key",
                    "--config",
                    str(config_path),
                    "--json",
                ]
            )
        self.assertEqual(result.returncode, 5)
        output = json_output(result)
        self.assertEqual(output["error"]["code"], "no_text_models")
        self.assertFalse(config_path.exists())
        self.assertFalse((self.temp / "relay.key").exists())

    def test_saved_key_is_reused(self) -> None:
        fixture = load_fixture("openai_plain.json")

        def responder(
            method: str,
            path: str,
            query: dict[str, list[str]],
            auth: str | None,
            body: str,
        ) -> tuple[int, Any]:
            if path != "/v1/models":
                return 404, {"error": "not found"}
            if auth != "Bearer saved-secret":
                return 401, {"error": "bad key"}
            return 200, fixture

        config_path = self.temp / "opencode.json"
        with LocalRelay(responder) as relay:
            base_args = [
                "--base-url",
                relay.base_url,
                "--config",
                str(config_path),
                "--json",
            ]
            first = run_script(
                [*base_args, "--api-key-env", "RELAY_TEST_KEY"],
                env={"RELAY_TEST_KEY": "saved-secret"},
            )
            self.assertEqual(first.returncode, 0, first.stderr + "\n" + first.stdout)
            first_output = json_output(first)
            self.assertFalse(first_output["usingSavedKey"])
            second = run_script(base_args)
            self.assertEqual(second.returncode, 0, second.stderr + "\n" + second.stdout)
            second_output = json_output(second)
            self.assertTrue(second_output["usingSavedKey"])
            self.assertTrue(second_output["updatedExistingProvider"])
        self.assertEqual(
            [request["auth"] for request in relay.requests],
            ["Bearer saved-secret", "Bearer saved-secret"],
        )

    def test_missing_api_key_returns_config_error(self) -> None:
        config_path = self.temp / "opencode.json"
        result = run_script(
            [
                "--base-url",
                "http://127.0.0.1:9",
                "--config",
                str(config_path),
                "--json",
            ]
        )
        self.assertEqual(result.returncode, 2)
        output = json_output(result)
        self.assertEqual(output["error"]["code"], "api_key_missing")
        self.assertFalse(config_path.exists())

    def test_has_more_pagination_with_after_id(self) -> None:
        page1 = load_fixture("anthropic_page1.json")
        page2 = load_fixture("anthropic_page2.json")
        queries: list[dict[str, list[str]]] = []

        def responder(
            method: str,
            path: str,
            query: dict[str, list[str]],
            auth: str | None,
            body: str,
        ) -> tuple[int, Any]:
            if path != "/v1/models":
                return 404, {"error": "not found"}
            if auth != "Bearer anthropic-key":
                return 401, {"error": "bad key"}
            queries.append(query)
            if not query:
                return 200, page1
            if query.get("after_id") == ["claude-sonnet-4-20250514"] and query.get(
                "limit"
            ) == ["1000"]:
                return 200, page2
            return 400, {"error": "unexpected query"}

        config_path = self.temp / "opencode.json"
        with LocalRelay(responder) as relay:
            result = run_script(
                [
                    "--base-url",
                    relay.base_url + "/v1",
                    "--api-key",
                    "anthropic-key",
                    "--config",
                    str(config_path),
                    "--json",
                ]
            )
        self.assertEqual(result.returncode, 0, result.stderr + "\n" + result.stdout)
        output = json_output(result)
        self.assertEqual(output["modelCount"], 2)
        self.assertEqual(output["skippedModels"], {"nonText": 0, "invalid": 0})
        self.assertEqual(len(queries), 2)
        config = json.loads(config_path.read_text(encoding="utf-8"))
        models = config["providers"]["relay"]["models"]
        self.assertEqual(
            sorted(models),
            ["claude-opus-4-1-20250805", "claude-sonnet-4-20250514"],
        )
        self.assertEqual(models["claude-sonnet-4-20250514"]["name"], "Claude Sonnet 4")
        self.assertNotIn("limit", models["claude-sonnet-4-20250514"])

    def test_verify_chat_model_success_and_failure_are_atomic(self) -> None:
        fixture = load_fixture("openai_plain.json")
        state = {"fail": False}
        chat_requests: list[dict[str, Any]] = []

        def responder(
            method: str,
            path: str,
            query: dict[str, list[str]],
            auth: str | None,
            body: str,
        ) -> tuple[int, Any]:
            if method == "GET" and path == "/v1/models":
                if auth != "Bearer verify-key":
                    return 401, {"error": "bad key"}
                return 200, fixture
            if method == "POST" and path == "/v1/chat/completions":
                chat_requests.append(json.loads(body))
                if auth != "Bearer verify-key":
                    return 401, {"error": "bad key"}
                if state["fail"]:
                    return 500, {"error": "boom"}
                return 200, {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "OK",
                            }
                        }
                    ]
                }
            return 404, {"error": "not found"}

        config_path = self.temp / "opencode.json"
        with LocalRelay(responder) as relay:
            args = [
                "--base-url",
                relay.base_url,
                "--api-key",
                "verify-key",
                "--config",
                str(config_path),
                "--verify-model",
                "gpt-4o-mini",
                "--json",
            ]
            success = run_script(args)
            self.assertEqual(
                success.returncode, 0, success.stderr + "\n" + success.stdout
            )
            success_output = json_output(success)
            self.assertEqual(success_output["verifiedModel"], "gpt-4o-mini")
            self.assertEqual(chat_requests[0]["model"], "gpt-4o-mini")
            self.assertTrue(config_path.exists())
            config_before = config_path.read_text(encoding="utf-8")

            state["fail"] = True
            failure = run_script(args)
            self.assertEqual(failure.returncode, 4)
            failure_output = json_output(failure)
            self.assertEqual(failure_output["error"]["code"], "verify_failed")
            self.assertEqual(config_path.read_text(encoding="utf-8"), config_before)
        self.assertEqual(len(chat_requests), 2)

    def test_real_tokenplus_example_shape(self) -> None:
        fixture = load_fixture("tokenplus_example.json")

        def responder(
            method: str,
            path: str,
            query: dict[str, list[str]],
            auth: str | None,
            body: str,
        ) -> tuple[int, Any]:
            if path != "/v1/models":
                return 404, {"error": "not found"}
            if auth != "Bearer example-key":
                return 401, {"error": "bad key"}
            return 200, fixture

        config_path = self.temp / "opencode.json"
        with LocalRelay(responder) as relay:
            result = run_script(
                [
                    "--base-url",
                    relay.base_url,
                    "--api-key",
                    "example-key",
                    "--config",
                    str(config_path),
                    "--provider-id",
                    "tokenplus",
                    "--provider-name",
                    "TokenPlus",
                    "--json",
                ]
            )
        self.assertEqual(result.returncode, 0, result.stderr + "\n" + result.stdout)
        output = json_output(result)
        self.assertEqual(output["modelCount"], 46)
        self.assertEqual(output["skippedModels"], {"nonText": 0, "invalid": 0})
        self.assertEqual(
            output["metadata"],
            {
                "withContextLimit": 46,
                "withToolMetadata": 6,
                "withModalityMetadata": 46,
            },
        )
        self.assertTrue(
            any(
                "40 of 46 models have no tool support metadata" in warning
                for warning in output["warnings"]
            )
        )
        config = json.loads(config_path.read_text(encoding="utf-8"))
        models = config["providers"]["tokenplus"]["models"]
        self.assertEqual(len(models), 46)
        self.assertEqual(
            models["baidu/ernie-5.1"],
            {
                "name": "ERNIE 5.1",
                "capabilities": {
                    "tools": True,
                    "input": ["text"],
                    "output": ["text"],
                },
                "limit": {"context": 128000, "output": 32000},
            },
        )
        self.assertEqual(
            models["deepseek/deepseek-v4.1-flash-1017"]["capabilities"],
            {
                "tools": True,
                "input": ["pdf", "image", "text"],
                "output": ["text"],
            },
        )
        self.assertEqual(
            models["deepseek/deepseek-v4.1-flash-1017"]["limit"],
            {"context": 1000000, "output": 32000},
        )
        self.assertTrue(models["deepseek/deepseek-v4-flash"]["capabilities"]["tools"])

    def test_real_deepseek_example_shape(self) -> None:
        fixture = load_fixture("deepseek_example.json")

        def responder(
            method: str,
            path: str,
            query: dict[str, list[str]],
            auth: str | None,
            body: str,
        ) -> tuple[int, Any]:
            if path != "/v1/models":
                return 404, {"error": "not found"}
            if auth != "Bearer example-key":
                return 401, {"error": "bad key"}
            return 200, fixture

        config_path = self.temp / "opencode.json"
        with LocalRelay(responder) as relay:
            result = run_script(
                [
                    "--base-url",
                    relay.base_url,
                    "--api-key",
                    "example-key",
                    "--config",
                    str(config_path),
                    "--provider-id",
                    "deepseek",
                    "--json",
                ]
            )
        self.assertEqual(result.returncode, 0, result.stderr + "\n" + result.stdout)
        output = json_output(result)
        self.assertEqual(output["modelCount"], 2)
        self.assertEqual(output["skippedModels"], {"nonText": 0, "invalid": 0})
        self.assertEqual(
            output["metadata"],
            {
                "withContextLimit": 2,
                "withToolMetadata": 0,
                "withModalityMetadata": 2,
            },
        )
        self.assertTrue(
            any(
                "2 of 2 models have no tool support metadata" in warning
                for warning in output["warnings"]
            )
        )
        config = json.loads(config_path.read_text(encoding="utf-8"))
        models = config["providers"]["deepseek"]["models"]
        self.assertEqual(
            models["deepseek-flash"],
            {
                "name": "DeepSeek-V4.1-Flash",
                "capabilities": {
                    "tools": True,
                    "input": ["text", "image"],
                    "output": ["text"],
                },
                "limit": {"context": 1048576, "output": 393216},
            },
        )
        self.assertEqual(
            models["deepseek-v4-pro"],
            {
                "name": "DeepSeek-V4-Pro",
                "capabilities": {
                    "tools": True,
                    "input": ["text"],
                    "output": ["text"],
                },
                "limit": {"context": 1048576, "output": 393216},
            },
        )

    def test_links_next_pagination(self) -> None:
        page1 = load_fixture("links_page1.json")
        page2 = load_fixture("links_page2.json")
        queries: list[dict[str, list[str]]] = []

        def responder(
            method: str,
            path: str,
            query: dict[str, list[str]],
            auth: str | None,
            body: str,
        ) -> tuple[int, Any]:
            if path != "/v1/models":
                return 404, {"error": "not found"}
            if auth != "Bearer links-key":
                return 401, {"error": "bad key"}
            queries.append(query)
            if not query:
                return 200, page1
            if query.get("cursor") == ["page2"]:
                return 200, page2
            return 400, {"error": "unexpected query"}

        config_path = self.temp / "opencode.json"
        with LocalRelay(responder) as relay:
            result = run_script(
                [
                    "--base-url",
                    relay.base_url,
                    "--api-key",
                    "links-key",
                    "--config",
                    str(config_path),
                    "--json",
                ]
            )
        self.assertEqual(result.returncode, 0, result.stderr + "\n" + result.stdout)
        output = json_output(result)
        self.assertEqual(output["modelCount"], 2)
        self.assertEqual(output["skippedModels"], {"nonText": 0, "invalid": 0})
        self.assertFalse(
            any("pagination stopped" in warning for warning in output["warnings"])
        )
        self.assertEqual(len(queries), 2)
        self.assertEqual(queries[1], {"cursor": ["page2"]})
        config = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertEqual(
            sorted(config["providers"]["relay"]["models"]),
            ["model-a", "model-b"],
        )

    def test_invalid_json_config_is_backed_up_and_untouched(self) -> None:
        config_path = self.temp / "opencode.json"
        original = '{"theme": "system", invalid\n'
        config_path.write_text(original, encoding="utf-8")
        result = run_script(
            [
                "--base-url",
                "http://127.0.0.1:9/v1",
                "--api-key",
                "x",
                "--config",
                str(config_path),
                "--json",
            ]
        )
        self.assertEqual(result.returncode, 2)
        output = json_output(result)
        self.assertEqual(output["error"]["code"], "config_invalid")
        self.assertEqual(config_path.read_text(encoding="utf-8"), original)
        backup_path = output["error"]["details"]["backupPath"]
        self.assertIsNotNone(backup_path)
        self.assertEqual(Path(backup_path).read_text(encoding="utf-8"), original)


if __name__ == "__main__":
    unittest.main()
