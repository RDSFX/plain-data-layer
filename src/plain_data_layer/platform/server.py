"""ThreadingHTTPServer REST API + static Web Console UI for plain-data-layer."""

from __future__ import annotations

import hmac
import json
import mimetypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

from ..agents.runtime import CollaborativeOrchestrator
from ..agents.sandbox import SandboxPermissionError
from .routes import RequestContext, dispatch_route
from .service import PlatformService
from .store import StorageUnavailable


WEB_DIR = Path(__file__).resolve().parent / "web"


def create_server(
    project_root: str | Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    data_dir: str | Path | None = None,
    default_mock_base_url: str | None = None,
    pg_dsn: str | None = None,
    enable_pg: bool | None = None,
    auth_token: str | None = None,
) -> tuple[ThreadingHTTPServer, PlatformService]:
    required_token = (auth_token or "").strip()
    if required_token and not (required_token.isascii() and required_token.isprintable()):
        raise ValueError("API token must contain only printable ASCII characters")

    service = PlatformService(project_root, data_dir=data_dir, pg_dsn=pg_dsn, enable_pg=enable_pg)
    orchestrator = CollaborativeOrchestrator(service)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def end_headers(self) -> None:
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
            )
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            super().end_headers()

        def _send_json(self, code: int, payload: Any) -> None:
            raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _send_bytes(self, code: int, data: bytes, content_type: str, download_name: str | None = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            if download_name:
                self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(download_name, safe='')}")
            self.end_headers()
            self.wfile.write(data)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if not length:
                return {}
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {}

        def _handle_error(self, exc: Exception) -> None:
            if isinstance(exc, StorageUnavailable):
                self._send_json(503, {"error": "storage_unavailable", "message": str(exc)})
            elif isinstance(exc, SandboxPermissionError):
                self._send_json(403, {"error": "forbidden", "message": str(exc)})
            elif isinstance(exc, (KeyError, FileNotFoundError)):
                self._send_json(404, {"error": "not_found", "message": str(exc)})
            elif isinstance(exc, ValueError):
                self._send_json(400, {"error": "bad_request", "message": str(exc)})
            else:
                self._send_json(500, {"error": "internal_error", "message": "Internal server error"})

        def _check_auth(self, path: str) -> bool:
            if not required_token:
                return True
            if self.command == "GET" and (path in ("/", "/index.html", "/api/health") or path.startswith("/assets/")):
                return True
            candidate = ""
            auth_hdr = (self.headers.get("Authorization") or "").strip()
            if auth_hdr.lower().startswith("bearer "):
                candidate = auth_hdr[7:].strip()
            if not candidate:
                candidate = (self.headers.get("X-API-Token") or "").strip()
            if candidate and candidate.isascii() and hmac.compare_digest(candidate, required_token):
                return True
            raw = json.dumps(
                {"error": "unauthorized", "message": "Invalid or missing API token"},
                ensure_ascii=False,
                indent=2,
            ).encode("utf-8")
            self.send_response(401)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("WWW-Authenticate", "Bearer")
            self.end_headers()
            self.wfile.write(raw)
            return False

        def _serve_static(self, path: str) -> bool:
            if path == "/" or path == "/index.html":
                self._send_bytes(200, (WEB_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
                return True
            if path.startswith("/assets/"):
                fname = path[len("/assets/") :].lstrip("/")
                fp = (WEB_DIR / fname).resolve()
                if fp.exists() and fp.is_file() and fp.is_relative_to(WEB_DIR.resolve()):
                    ctype, _ = mimetypes.guess_type(str(fp))
                    if fp.suffix == ".svg":
                        ctype = "image/svg+xml"
                    elif fp.suffix == ".css":
                        ctype = "text/css"
                    elif fp.suffix == ".js":
                        ctype = "application/javascript"
                    self._send_bytes(200, fp.read_bytes(), (ctype or "application/octet-stream") + "; charset=utf-8")
                    return True
                self._send_json(404, {"error": "asset not found"})
                return True
            return False

        def _dispatch(self, method: str, unknown_msg: str, *, read_body: bool = False) -> None:
            parsed = urlsplit(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            if not self._check_auth(path):
                return
            try:
                if method == "GET" and self._serve_static(path):
                    return
                body = self._read_json_body() if read_body else {}
                ctx = RequestContext(
                    handler=self,
                    service=service,
                    orchestrator=orchestrator,
                    default_mock_base_url=default_mock_base_url,
                    path=path,
                    qs=qs,
                    body=body,
                )
                if not dispatch_route(method, ctx):
                    self._send_json(404, {"error": f"{unknown_msg}: {path}"})
            except Exception as exc:
                self._handle_error(exc)

        def do_GET(self) -> None:  # noqa: N802
            self._dispatch("GET", "Unknown endpoint")

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch("POST", "Unknown POST endpoint", read_body=True)

        def do_DELETE(self) -> None:  # noqa: N802
            self._dispatch("DELETE", "Unknown DELETE endpoint")

    srv = ThreadingHTTPServer((host, port), Handler)
    return srv, service
