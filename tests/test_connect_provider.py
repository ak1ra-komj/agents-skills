"""End-to-end tests for the connect-opencode-provider skill script."""

from __future__ import annotations

import json
import os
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
PROVIDER_PACKAGE = "@opencode/ai/providers/openai-compatible"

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
    process_env.pop("PROVIDER_API_KEY", None)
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


class ConnectProviderTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory(prefix="connect-provider-test-")
        self.temp = Path(self._temp.name)

    def tearDown(self) -> None:
        self._temp.cleanup()

    def test_tokenplus_like_paginated_provider_output(self) -> None:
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

        with LocalRelay(responder) as relay:
            result = run_script(
                [
                    "--base-url",
                    relay.base_url,
                    "--api-key",
                    "test-key",
                    "--provider-id",
                    "tokenplus",
                    "--provider-name",
                    "TokenPlus",
                ]
            )
        self.assertEqual(result.returncode, 0, result.stderr + "\n" + result.stdout)
        output = json_output(result)
        self.assertTrue(output["ok"])
        self.assertEqual(output["baseUrl"], relay.base_url + "/v1")
        self.assertEqual(output["providerId"], "tokenplus")
        self.assertEqual(output["providerName"], "TokenPlus")
        self.assertEqual(output["keyFileName"], "tokenplus.key")
        self.assertEqual(output["modelCount"], 3)
        self.assertEqual(output["skippedModels"], {"nonText": 1, "invalid": 0})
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
        self.assertEqual(
            output["provider"],
            {
                "name": "TokenPlus",
                "package": PROVIDER_PACKAGE,
                "settings": {
                    "baseURL": relay.base_url + "/v1",
                    "apiKey": "{file:tokenplus.key}",
                },
                "models": {
                    "no-context": {
                        "name": "no-context",
                        "capabilities": {
                            "tools": True,
                            "input": ["text"],
                            "output": ["text"],
                        },
                    },
                    "text-fast": {
                        "name": "Fast Text",
                        "capabilities": {
                            "tools": True,
                            "input": ["text", "pdf"],
                            "output": ["text"],
                        },
                        "limit": {"context": 128000, "output": 16384},
                    },
                    "vision-lite": {
                        "name": "vision-lite",
                        "capabilities": {
                            "tools": True,
                            "input": ["text", "image"],
                            "output": ["text"],
                        },
                        "limit": {"context": 4096, "output": 4096},
                    },
                },
            },
        )
        self.assertEqual(list(self.temp.iterdir()), [])

    def test_plain_openai_filter_and_created_provider(self) -> None:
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

        with LocalRelay(responder) as relay:
            result = run_script(
                [
                    "--base-url",
                    relay.base_url + "/v1/",
                    "--api-key",
                    "plain-key",
                ]
            )
        self.assertEqual(result.returncode, 0, result.stderr + "\n" + result.stdout)
        output = json_output(result)
        self.assertEqual(output["providerId"], "relay")
        self.assertEqual(output["providerName"], "Relay")
        self.assertEqual(output["keyFileName"], "relay.key")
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
        self.assertEqual(
            output["provider"],
            {
                "name": "Relay",
                "package": PROVIDER_PACKAGE,
                "settings": {
                    "baseURL": relay.base_url + "/v1",
                    "apiKey": "{file:relay.key}",
                },
                "models": {
                    "gpt-4o-mini": {
                        "name": "gpt-4o-mini",
                        "capabilities": {
                            "tools": True,
                            "input": ["text"],
                            "output": ["text"],
                        },
                    }
                },
            },
        )

    def test_openrouter_like_metadata(self) -> None:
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

        with LocalRelay(responder) as relay:
            result = run_script(
                [
                    "--base-url",
                    relay.base_url,
                    "--api-key",
                    "rich-key",
                    "--provider-id",
                    "openrouter",
                ]
            )
        self.assertEqual(result.returncode, 0, result.stderr + "\n" + result.stdout)
        output = json_output(result)
        self.assertEqual(output["providerName"], "Openrouter")
        self.assertEqual(output["modelCount"], 3)
        self.assertEqual(output["skippedModels"], {"nonText": 2, "invalid": 0})
        self.assertEqual(
            output["metadata"],
            {
                "withContextLimit": 1,
                "withToolMetadata": 1,
                "withModalityMetadata": 2,
            },
        )
        models = output["provider"]["models"]
        self.assertEqual(
            sorted(models),
            [
                "vendor/missing-meta",
                "vendor/modality-only",
                "vendor/vision-chat",
            ],
        )
        self.assertEqual(
            models["vendor/vision-chat"],
            {
                "name": "Vision Chat",
                "capabilities": {
                    "tools": True,
                    "input": ["text", "image"],
                    "output": ["text"],
                },
                "limit": {"context": 200000, "output": 32000},
            },
        )
        self.assertEqual(
            models["vendor/modality-only"],
            {
                "name": "Modality Only",
                "capabilities": {
                    "tools": True,
                    "input": ["text"],
                    "output": ["text"],
                },
            },
        )
        self.assertEqual(
            models["vendor/missing-meta"],
            {
                "name": "vendor/missing-meta",
                "capabilities": {
                    "tools": True,
                    "input": ["text"],
                    "output": ["text"],
                },
            },
        )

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

        with LocalRelay(responder) as relay:
            result = run_script(
                [
                    "--base-url",
                    relay.base_url,
                    "--api-key",
                    "example-key",
                    "--provider-id",
                    "tokenplus",
                    "--provider-name",
                    "TokenPlus",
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
        models = output["provider"]["models"]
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

        with LocalRelay(responder) as relay:
            result = run_script(
                [
                    "--base-url",
                    relay.base_url,
                    "--api-key",
                    "example-key",
                    "--provider-id",
                    "deepseek",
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
        models = output["provider"]["models"]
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

        with LocalRelay(responder) as relay:
            result = run_script(
                [
                    "--base-url",
                    relay.base_url,
                    "--api-key",
                    "links-key",
                ]
            )
        self.assertEqual(result.returncode, 0, result.stderr + "\n" + result.stdout)
        output = json_output(result)
        self.assertEqual(output["modelCount"], 2)
        self.assertFalse(
            any("pagination stopped" in warning for warning in output["warnings"])
        )
        self.assertEqual(len(queries), 2)
        self.assertEqual(queries[1], {"cursor": ["page2"]})
        self.assertEqual(
            sorted(output["provider"]["models"]),
            ["model-a", "model-b"],
        )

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

        with LocalRelay(responder) as relay:
            result = run_script(
                [
                    "--base-url",
                    relay.base_url + "/v1",
                    "--api-key",
                    "anthropic-key",
                ]
            )
        self.assertEqual(result.returncode, 0, result.stderr + "\n" + result.stdout)
        output = json_output(result)
        self.assertEqual(output["modelCount"], 2)
        self.assertEqual(len(queries), 2)
        models = output["provider"]["models"]
        self.assertEqual(
            sorted(models),
            ["claude-opus-4-1-20250805", "claude-sonnet-4-20250514"],
        )
        self.assertEqual(models["claude-sonnet-4-20250514"]["name"], "Claude Sonnet 4")
        self.assertNotIn("limit", models["claude-sonnet-4-20250514"])

    def test_auth_failure_returns_json_error(self) -> None:
        def responder(
            method: str,
            path: str,
            query: dict[str, list[str]],
            auth: str | None,
            body: str,
        ) -> tuple[int, Any]:
            return 401, {"error": "invalid key"}

        with LocalRelay(responder) as relay:
            result = run_script(
                [
                    "--base-url",
                    relay.base_url,
                    "--api-key",
                    "bad-key",
                ]
            )
        self.assertEqual(result.returncode, 3)
        output = json_output(result)
        self.assertFalse(output["ok"])
        self.assertEqual(output["error"]["code"], "auth_failed")
        self.assertEqual(len(output["error"]["details"]["attempts"]), 3)

    def test_no_usable_models_returns_error(self) -> None:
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

        with LocalRelay(responder) as relay:
            result = run_script(
                [
                    "--base-url",
                    relay.base_url,
                    "--api-key",
                    "key",
                ]
            )
        self.assertEqual(result.returncode, 5)
        output = json_output(result)
        self.assertEqual(output["error"]["code"], "no_text_models")

    def test_missing_api_key_returns_error(self) -> None:
        result = run_script(
            [
                "--base-url",
                "http://127.0.0.1:9",
            ]
        )
        self.assertEqual(result.returncode, 2)
        output = json_output(result)
        self.assertEqual(output["error"]["code"], "api_key_missing")

    def test_api_key_from_default_env_and_file(self) -> None:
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
            if auth != "Bearer secret-key":
                return 401, {"error": "bad key"}
            return 200, fixture

        key_path = self.temp / "key.txt"
        key_path.write_text("secret-key\n", encoding="utf-8")
        with LocalRelay(responder) as relay:
            env_result = run_script(
                ["--base-url", relay.base_url],
                env={"PROVIDER_API_KEY": "secret-key"},
            )
            file_result = run_script(
                [
                    "--base-url",
                    relay.base_url,
                    "--api-key-file",
                    str(key_path),
                ]
            )
        self.assertEqual(
            env_result.returncode,
            0,
            env_result.stderr + "\n" + env_result.stdout,
        )
        self.assertEqual(
            file_result.returncode,
            0,
            file_result.stderr + "\n" + file_result.stdout,
        )
        self.assertEqual(json_output(env_result)["modelCount"], 1)
        self.assertEqual(json_output(file_result)["modelCount"], 1)

    def test_relay_http_error(self) -> None:
        def responder(
            method: str,
            path: str,
            query: dict[str, list[str]],
            auth: str | None,
            body: str,
        ) -> tuple[int, Any]:
            return 404, {"error": "not found"}

        with LocalRelay(responder) as relay:
            result = run_script(
                [
                    "--base-url",
                    relay.base_url,
                    "--api-key",
                    "key",
                ]
            )
        self.assertEqual(result.returncode, 4)
        output = json_output(result)
        self.assertEqual(output["error"]["code"], "relay_http_error")


if __name__ == "__main__":
    unittest.main()
