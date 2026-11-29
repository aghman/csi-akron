"""Dashboard HTTP server (standard library only).

GET  /                    dashboard page
GET  /api/state           full state (config, nodes, links, events, history)
GET  /api/stream          Server-Sent Events, one JSON snapshot every 100 ms
GET  /api/protocols       protocol files available to run
POST /api/label           {"label": "person", "state": "start"|"stop", "note": ""}
POST /api/marker          {"note": "..."}
POST /api/calibrate       {}
POST /api/record          {"action": "start"|"stop", "name": "...", "tags": {...}, "notes": ""}
POST /api/protocol        {"action": "load"|"start"|"next"|"abort", "path": "protocols/x.toml"}
POST /api/node            {"node": 1, "line": "set sound_hz 100"}

POSTs must be application/json, which a cross-site form cannot send without a CORS
preflight (never granted), and the Host header must be local unless the server was
deliberately bound to a LAN address.
"""

from __future__ import annotations

import json
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path

from .live import Pipeline
from .protocols import list_protocols

STATIC = {"/": ("index.html", "text/html; charset=utf-8"),
          "/app.js": ("app.js", "text/javascript; charset=utf-8"),
          "/style.css": ("style.css", "text/css; charset=utf-8")}
LOCAL_HOSTS = {"localhost", "127.0.0.1", "[::1]", "::1"}


def _web_file(name: str) -> bytes:
    return resources.files("csiakron").joinpath("web", name).read_bytes()


class DashboardServer:
    def __init__(self, pipeline: Pipeline, host: str = "127.0.0.1", port: int = 8787,
                 protocols_dir: str | Path = "protocols"):
        self.pipeline = pipeline
        self.host, self.port = host, port
        self.protocols_dir = Path(protocols_dir)
        self.httpd = ThreadingHTTPServer((host, port), self._handler())
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True, name="http")

    @property
    def url(self) -> str:
        h = "localhost" if self.host in ("127.0.0.1", "0.0.0.0", "") else self.host
        return f"http://{h}:{self.port}/"

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def _handler(self):
        server = self
        pipe = self.pipeline
        lan = self.host not in ("127.0.0.1", "localhost", "::1")

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):  # quiet
                pass

            def _host_ok(self) -> bool:
                if lan:
                    return True
                host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
                return host in LOCAL_HOSTS

            def _send(self, code: int, body: bytes, ctype: str = "application/json") -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _json(self, obj, code: int = 200) -> None:
                self._send(code, json.dumps(obj, default=str, allow_nan=False).encode())

            def _err(self, code: int, msg: str) -> None:
                self._json({"ok": False, "error": msg}, code)

            def do_GET(self):  # noqa: N802
                if not self._host_ok():
                    return self._err(HTTPStatus.FORBIDDEN, "bad Host header")
                path = self.path.split("?", 1)[0]
                if path in STATIC:
                    name, ctype = STATIC[path]
                    return self._send(200, _web_file(name), ctype)
                if path == "/api/state":
                    return self._json(_clean(pipe.state()))
                if path == "/api/protocols":
                    return self._json(list_protocols(server.protocols_dir))
                if path == "/api/stream":
                    return self._stream()
                return self._err(HTTPStatus.NOT_FOUND, "not found")

            def _stream(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                seq = pipe._seq
                try:
                    while True:
                        snaps = pipe.wait_snapshots(seq, timeout=1.0)
                        if not snaps:
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                            continue
                        for s in snaps:
                            seq = s["seq"]
                            data = json.dumps(_clean(s), default=str, allow_nan=False)
                            self.wfile.write(f"data: {data}\n\n".encode())
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return

            def do_POST(self):  # noqa: N802
                if not self._host_ok():
                    return self._err(HTTPStatus.FORBIDDEN, "bad Host header")
                if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                    return self._err(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Content-Type must be application/json")
                n = int(self.headers.get("Content-Length") or 0)
                if n > 65536:
                    return self._err(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "body too large")
                try:
                    body = json.loads(self.rfile.read(n) or b"{}")
                    if not isinstance(body, dict):
                        raise ValueError("body must be a JSON object")
                    return self._json(self._post(self.path, body))
                except (ValueError, KeyError, RuntimeError, TimeoutError, OSError) as e:
                    return self._err(HTTPStatus.BAD_REQUEST, str(e))

            def _post(self, path: str, b: dict) -> dict:
                if path == "/api/label":
                    return {"ok": True, "event": pipe.add_label(b["label"], b.get("state", "start"),
                                                                 str(b.get("note", "")))}
                if path == "/api/marker":
                    return {"ok": True, "event": pipe.add_marker(str(b.get("note", "")))}
                if path == "/api/calibrate":
                    pipe.recalibrate()
                    return {"ok": True}
                if path == "/api/record":
                    if b.get("action") == "start":
                        tags = b.get("tags") or {}
                        if not isinstance(tags, dict):
                            raise ValueError("tags must be an object")
                        return {"ok": True, "dir": pipe.start_recording(str(b.get("name") or "session"), tags,
                                                                        str(b.get("notes", "")))}
                    if b.get("action") == "stop":
                        return {"ok": True, "dir": pipe.stop_recording()}
                    raise ValueError("action must be start or stop")
                if path == "/api/protocol":
                    act = b.get("action")
                    pr = pipe.protocol
                    with pipe.lock:
                        if act == "load":
                            p = _safe_protocol_path(server.protocols_dir, str(b.get("path", "")))
                            loaded = pr.load(p)
                            return {"ok": True, "name": loaded.name, "steps": [s.__dict__ for s in loaded.steps]}
                        if act == "start":
                            pr.start()
                        elif act == "next":
                            pr.next()
                        elif act == "abort":
                            pr.abort()
                        else:
                            raise ValueError("action must be load|start|next|abort")
                        return {"ok": True, "status": pr.status()}
                if path == "/api/node":
                    return {"ok": True, "reply": pipe.send_node_command(int(b["node"]), str(b["line"]))}
                raise KeyError(f"unknown endpoint {path}")

        return Handler


def _safe_protocol_path(root: Path, p: str) -> Path:
    cand = Path(p)
    if not cand.is_absolute():
        cand = (root / cand.name) if not (Path.cwd() / cand).exists() else (Path.cwd() / cand)
    cand = cand.resolve()
    if cand.parent != root.resolve() or cand.suffix != ".toml":
        raise ValueError(f"protocol must be a .toml file in {root}")
    return cand


def _clean(obj):
    """Replace NaN/inf (not valid JSON) with None, recursively."""
    if isinstance(obj, float):
        return obj if obj == obj and obj not in (float("inf"), float("-inf")) else None
    if isinstance(obj, dict):
        return {k: _clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean(v) for v in obj]
    if isinstance(obj, set):
        return [_clean(v) for v in sorted(obj)]
    return obj
