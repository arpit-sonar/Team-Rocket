"""Isolated HTTP service exposing the company ERP tools inside the sandbox container."""
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(1, str(HERE.parent / "harness"))
from erp import ERP  # noqa: E402

PORT = int(os.environ.get("PORT", "8000"))
MAX_BODY = 8 * 1024 * 1024
STATE = {"erp": None}


def do_reset(body):
    STATE["erp"] = ERP(body["world"])
    return {"ok": True, "world_hash": STATE["erp"].world_hash}


def do_tool(body):
    erp = STATE["erp"]
    if erp is None:
        return {
            "output": json.dumps({"ok": False, "error": {"code": "not_ready", "message": "no episode"}}),
            "is_error": True,
            "submitted": False,
        }
    result, is_error = erp.call(body.get("name"), body.get("args", {}))
    return {"output": json.dumps(result, ensure_ascii=False), "is_error": is_error, "submitted": erp.submitted}


def do_state(_body=None):
    erp = STATE["erp"]
    return erp.state() if erp else {"world_hash": None, "decisions": {}, "submitted": False}


ROUTES_POST = {"/reset": do_reset, "/tool": do_tool}


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, payload):
        data = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/health":
            self._send(200, {"ok": True})
        elif self.path == "/state":
            self._send(200, do_state())
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        handler = ROUTES_POST.get(self.path)
        if handler is None:
            return self._send(404, {"error": "not found"})
        try:
            length = int(self.headers.get("Content-Length", 0))
            if length > MAX_BODY:
                return self._send(413, {"error": "request too large"})
            body = json.loads(self.rfile.read(length) or b"{}")
            self._send(200, handler(body))
        except Exception as exc:
            self._send(400, {"error": f"{type(exc).__name__}: {exc}"})

    def log_message(self, *args):
        pass


def serve(port=PORT):
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"sandbox ERP listening on :{server.server_address[1]}", flush=True)
    return server


if __name__ == "__main__":
    serve().serve_forever()
