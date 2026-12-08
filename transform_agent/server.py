"""Small offline HTTP server for synthetic JSON/CSV transformations."""

from __future__ import annotations

import json
import os
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .adapters import FallbackAdapter, customer_reference_transform
from .demo import load_skill
from .dsl import TransformError
from .registry import EpisodeLog, SkillRegistry
from .router import TransformRouter


class TransformServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_handler(
    router: TransformRouter,
    auth_token: str,
    max_request_bytes: int = 1_000_000,
):
    class Handler(BaseHTTPRequestHandler):
        server_version = "TransformAgent/1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _authorized(self) -> bool:
            supplied = self.headers.get("Authorization", "")
            if not supplied.startswith("Bearer "):
                return False
            return secrets.compare_digest(supplied[7:], auth_token)

        def _write_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, sort_keys=True).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path == "/health":
                self._write_json(200, {"status": "ok", "synthetic_only": True})
                return
            self._write_json(404, {"error": "not found"})

        def do_POST(self) -> None:
            if self.path != "/transform":
                self._write_json(404, {"error": "not found"})
                return
            if not self._authorized():
                self._write_json(401, {"error": "unauthorized"})
                return
            if self.headers.get("X-Synthetic-Only") != "true":
                self._write_json(400, {"error": "X-Synthetic-Only: true is required"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._write_json(400, {"error": "invalid Content-Length"})
                return
            if length < 1 or length > max_request_bytes:
                self._write_json(413, {"error": "request exceeds size limit"})
                return
            raw = self.rfile.read(length)
            try:
                request = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._write_json(400, {"error": "invalid UTF-8 JSON"}) 
                return
            if not isinstance(request, dict):
                self._write_json(400, {"error": "request must be an object"})
                return
            payload = request.get("payload")
            source_format = request.get("format")
            skill_id = request.get("skill_id")
            if not isinstance(payload, str) or source_format not in {"json", "csv"}:
                self._write_json(400, {"error": "payload and format are required"})
                return
            if not isinstance(skill_id, str) or not skill_id:
                self._write_json(400, {"error": "skill_id is required"})
                return
            try:
                result = router.route(
                    payload,
                    source_format,
                    skill_id=skill_id,
                    task_id=request.get("task_id", "http"),
                    synthetic=True,
                )
            except TransformError as exc:
                self._write_json(422, {"error": str(exc)})
                return
            self._write_json(
                200,
                {
                    "route": result.route,
                    "fallback_reason": result.fallback_reason,
                    "output": result.output,
                },
            )

    return Handler


def serve(
    *,
    host: str = "127.0.0.1",
    port: int = 8787,
    registry_path: str | Path | None = None,
    episode_path: str | Path | None = None,
    auth_token: str | None = None,
) -> TransformServer:
    token = auth_token or os.environ.get("TRANSFORM_AGENT_TOKEN")
    if not token:
        raise ValueError("TRANSFORM_AGENT_TOKEN is required")
    if len(token) < 32:
        raise ValueError("TRANSFORM_AGENT_TOKEN must be at least 32 characters")
    registry = SkillRegistry(registry_path)
    episodes = EpisodeLog(episode_path) if episode_path else None
    router = TransformRouter(
        registry,
        FallbackAdapter(customer_reference_transform),
        episodes,
    )
    server = TransformServer((host, port), make_handler(router, token))
    return server
