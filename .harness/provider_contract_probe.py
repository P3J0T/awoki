"""Offline request-contract checks: loopback only, synthetic data and keys only.

Embeddings/reranking use Awoki's real runtime clients. Chat uses the compiled
OpenCode provider options with a small HTTP probe by default. With an explicit
V2 binary, chat uses its real public generation API against the loopback fixture.
"""
from __future__ import annotations

from contextlib import redirect_stdout
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import runpy
import socket
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


class OpenCodeFixture:
    """Disposable credential-free V2 host, never an existing running service."""

    def __init__(self, binary: str, root: Path, config: Path, variables: dict | None = None):
        self.binary, self.root, self.config = binary, root, config
        self.variables = variables or {}
        self.process = None
        self.client = None
        self.home = None

    def __enter__(self):
        import httpx

        # The pinned CLI exposes project discovery controls, not system/global
        # controls. A fresh HOME excludes user state, but never /etc/opencode.
        # Refuse even a dangling system-config symlink; no operator files read.
        if sys.platform != "linux" or os.path.lexists("/etc/opencode"):
            raise RuntimeError("system configuration cannot be excluded; refusing fixture launch")
        self.home = tempfile.TemporaryDirectory(prefix="awoki-v2-home-")
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        environment = {
            "HOME": self.home.name,
            "TMPDIR": tempfile.gettempdir(),
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "LANG": "C.UTF-8",
            "OPENCODE_CONFIG": str(self.config),
            "OPENCODE_CONFIG_CONTENT": self.config.read_text(encoding="utf-8"),
            "OPENCODE_CONFIG_PROJECT_DISABLE": "1",
            "OPENCODE_PASSWORD": "synthetic-loopback-host-only",
            "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
            "OPENCODE_DISABLE_AUTOUPDATE": "1",
            "OPENCODE_DISABLE_MODELS_FETCH": "1",
            "OPENCODE_DISABLE_CLAUDE_CODE": "1",
            "OPENCODE_DISABLE_FILEWATCHER": "1",
            **self.variables,
        }
        try:
            self.process = subprocess.Popen(
                [self.binary, "serve", "--hostname", "127.0.0.1", "--port", str(port)],
                cwd=self.root, env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            self.client = httpx.Client(base_url=f"http://127.0.0.1:{port}", auth=("opencode", "synthetic-loopback-host-only"), timeout=30, trust_env=False)
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                if self.process.poll() is not None:
                    raise RuntimeError("isolated OpenCode V2 host exited during startup")
                try:
                    if self.client.get("/api/info").is_success:
                        return self
                except httpx.TransportError:
                    pass
                time.sleep(0.05)
            raise RuntimeError("isolated OpenCode V2 host startup deadline exceeded")
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def get(self, path: str, *, directory: str | None = None):
        assert self.client is not None
        response = self.client.get(path, params={"location[directory]": directory} if directory else None)
        if not response.is_success:
            raise RuntimeError(f"V2 fixture API GET failed ({response.status_code})")
        return response.json()

    def generate(self, provider: str, model: str) -> None:
        assert self.client is not None
        assert self.home is not None
        # Stateless generation uses the global-config Location, not the server
        # CWD. Each Location settles plugins independently; wait for its model
        # catalog, never retry provider requests to hide a missing registration.
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            models = self.get("/api/model", directory=str(Path(self.home.name) / ".config/opencode"))["data"]
            if any(item["providerID"] == provider and item["id"] == model for item in models):
                break
            time.sleep(0.05)
        else:
            raise RuntimeError("V2 generation Location model catalog did not settle")
        response = self.client.post("/api/experimental/generate/text", json={
            "prompt": "synthetic request", "model": {"providerID": provider, "id": model},
        })
        if not response.is_success or response.json().get("data", {}).get("text") != "OK":
            raise RuntimeError(f"V2 loopback generation failed ({response.status_code}); response omitted")

    def __exit__(self, *_):
        if self.client is not None:
            self.client.close()
        if self.process is not None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        if self.home is not None:
            self.home.cleanup()


def check_contract(mode: str, header: str, *, opencode_bin: str | None = None, native: bool = False) -> list[dict]:
    import httpx
    import rag_backend

    captured = []

    class Endpoint(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            captured.append((self.path, self.headers, body))
            if self.path == "/v1/embeddings":
                payload = {"data": [{"index": 0, "embedding": [1.0] + [0.0] * 63}], "model": body["model"], "usage": {"prompt_tokens": 1, "total_tokens": 1}}
            elif self.path == "/rerank":
                payload = {"results": [{"index": 0, "relevance_score": 0.9}]}
            elif self.path == "/v1/chat/completions":
                payload = {"id": "synthetic-chat", "object": "chat.completion", "created": 1, "model": body["model"], "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}
            else:
                self.send_error(404)
                return
            streaming = self.path == "/v1/chat/completions" and body.get("stream") is True
            if streaming:
                chunks = [
                    {"id": "synthetic-chat", "object": "chat.completion.chunk", "created": 1, "model": body["model"], "choices": [{"index": 0, "delta": {"role": "assistant", "content": "OK"}, "finish_reason": None}]},
                    {"id": "synthetic-chat", "object": "chat.completion.chunk", "created": 1, "model": body["model"], "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}},
                ]
                encoded = ("".join("data: " + json.dumps(chunk) + "\n\n" for chunk in chunks) + "data: [DONE]\n\n").encode()
            else:
                encoded = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream" if streaming else "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Endpoint)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        with tempfile.TemporaryDirectory(prefix="awoki-provider-contract-") as temporary:
            root = Path(temporary)
            script = ROOT / ".harness/bin/awoki-ai-configure"
            compiler = runpy.run_path(str(script))
            env = {"AWOKI_ROOT": str(root), "AWOKI_AI_API_KEY": "synthetic-contract-token"}
            args = [str(script), "--non-interactive", "--base-url", f"http://127.0.0.1:{server.server_port}/v1", "--auth-mode", mode, "--auth-header", header, "--vector-size", "64"]
            if native:
                config_path = root / ".opencode-state/config/opencode.jsonc"
                config_path.parent.mkdir(parents=True)
                config_path.write_text('{"providers": {}}')
            with patch.dict(os.environ, env, clear=True), patch.object(sys, "argv", args), redirect_stdout(io.StringIO()):
                compiler["main"]()
            _, runtime = compiler["_read_env"](root / ".env")
            from jsonc import loads
            config = loads((root / ".opencode-state/config/opencode.jsonc").read_text())
            with patch.dict(os.environ, runtime, clear=True):
                rag_backend.embed_texts(["synthetic document"])
                hits = rag_backend.rerank_hits("synthetic query", [{"preview": "synthetic document"}])
                if not hits or hits[0].get("rerank_fallback"):
                    raise RuntimeError("reranker contract failed")
            if opencode_bin:
                with OpenCodeFixture(opencode_bin, root, root / ".opencode-state/config/opencode.jsonc", {"AWOKI_EMBEDDING_API_KEY": runtime["AWOKI_EMBEDDING_API_KEY"]}) as host:
                    # Check effective model limits via the public model API, not
                    # just the source-listing config/debug command.
                    deadline = time.monotonic() + 15
                    while time.monotonic() < deadline:
                        models = host.get("/api/model")["data"]
                        model = next((model for model in models if model["providerID"] == "custom-openai" and model["id"] == runtime["AWOKI_OPENCODE_MODEL"]), None)
                        if model is not None:
                            break
                        time.sleep(0.05)
                    else:
                        raise RuntimeError("compiled V2 model did not become available")
                    if model["limit"]["context"] != int(runtime["AWOKI_OPENCODE_CONTEXT"]) or model["limit"]["output"] != int(runtime["AWOKI_OPENCODE_OUTPUT"]):
                        raise RuntimeError("V2 effective model limits changed")
                    host.generate("custom-openai", runtime["AWOKI_OPENCODE_MODEL"])
            else:
                provider = config["providers" if native else "provider"]["custom-openai"]
                options = provider["settings" if native else "options"]
                saved_headers = provider["headers"] if native else options["headers"]
                headers = {key: value.replace("{env:AWOKI_EMBEDDING_API_KEY}", runtime["AWOKI_EMBEDDING_API_KEY"]) for key, value in saved_headers.items()}
                response = httpx.post(options["baseURL"] + "/chat/completions", headers=headers, json={"model": runtime["AWOKI_OPENCODE_MODEL"], "messages": [{"role": "user", "content": "synthetic request"}]}, timeout=5, trust_env=False)
                response.raise_for_status()
            expected_header = "Authorization" if mode == "bearer" else header
            expected_value = ("Bearer " if mode == "bearer" else "") + "synthetic-contract-token"
            expected = [
                ("/v1/embeddings", runtime["AWOKI_EMBEDDING_MODEL"], "input", "runtime-client"),
                ("/rerank", runtime["AWOKI_RERANK_MODEL"], "documents", "runtime-client"),
                ("/v1/chat/completions", runtime["AWOKI_OPENCODE_MODEL"], "messages", "opencode-v2-public-api" if opencode_bin else "config-derived-http"),
            ]
            if len(captured) != len(expected):
                raise RuntimeError("expected exactly three local provider requests")
            results = []
            for (path, headers, body), (expected_path, model, field, transport) in zip(captured, expected):
                if path != expected_path or body.get("model") != model or not body.get(field):
                    raise RuntimeError("provider request path/model/body contract failed")
                if headers.get_all(expected_header) != [expected_value]:
                    raise RuntimeError("provider authentication header contract failed")
                if expected_header.lower() != "authorization" and headers.get_all("authorization"):
                    raise RuntimeError("unexpected Authorization header in custom-header mode")
                results.append({"path": path, "model": model, "auth_mode": mode, "header": expected_header, "transport": transport, "status": "ok"})
            return results
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--opencode-bin", help="explicit official V2 binary for real loopback chat transport")
    parser.add_argument("--native", action="store_true", help="exercise saved native V2 provider format")
    args = parser.parse_args()
    for mode, header in (("bearer", "Authorization"), ("header", "Authorization"), ("header", "authorization"), ("header", "X-API-Key")):
        for result in check_contract(mode, header, opencode_bin=args.opencode_bin, native=args.native):
            print(json.dumps(result))
    print("awoki_provider_contracts=ok (synthetic loopback only; no real key validation, model quality or Docker acceptance)")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ImportError:
        raise SystemExit("Install Awoki requirements in your development environment, or run this check in the Awoki image.")
