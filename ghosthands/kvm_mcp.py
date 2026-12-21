"""Zero-dependency Python stdlib MCP stdio adapter for Ghosthands KVM.

Speaks JSON-RPC 2.0 over stdin/stdout and forwards tool calls to the local
or tailnet Ghosthands KVM HTTP API using `GH_KVM_URL` and `GH_KVM_TOKEN`.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, TextIO

DEFAULT_KVM_URL = "http://127.0.0.1:4420"
SERVER_NAME = "ghosthands-kvm"
SERVER_VERSION = "0.1.0"
DEFAULT_PROTOCOL_VERSION = "2024-11-05"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "kvm_status",
        "description": "Get Ghosthands KVM status (Pico HID, Eyes/TCC, displays, active lease, kill switch, audit count).",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "kvm_screenshot",
        "description": "Capture a live screenshot of the Mac Studio display as an image block plus dimension metadata.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "max_width": {"type": "integer", "minimum": 160, "maximum": 4096, "default": 1600},
                "format": {"type": "string", "enum": ["jpeg", "png"], "default": "jpeg"},
                "quality": {"type": "number", "minimum": 0.1, "maximum": 1.0, "default": 0.78},
                "display": {"type": "integer", "minimum": 0, "default": 0},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "kvm_windows",
        "description": "List on-screen macOS windows and alert/modal layers via GhosthandsEyes.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "kvm_wake",
        "description": "Wake the Mac Studio display from sleep using caffeinate -u (with optional harmless Pico shift-key fallback if still asleep).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "duration_s": {"type": "integer", "minimum": 1, "maximum": 300, "default": 15},
                "wait_s": {"type": "number", "minimum": 0, "maximum": 15, "default": 4.0},
                "pico_fallback": {"type": "boolean", "default": True},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "kvm_lease",
        "description": "Acquire, renew, or release the single-driver KVM input lease.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "op": {"type": "string", "enum": ["acquire", "renew", "release"]},
                "ttl_s": {"type": "number", "minimum": 1, "maximum": 3600},
                "force": {"type": "boolean", "default": False},
            },
            "required": ["op"],
            "additionalProperties": False,
        },
    },
    {
        "name": "kvm_move",
        "description": "Move the hardware USB-HID pointer to normalized coordinates (0..1).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "x": {"type": "number", "minimum": 0, "maximum": 1},
                "y": {"type": "number", "minimum": 0, "maximum": 1},
                "auto_lease": {"type": "boolean", "default": False},
            },
            "required": ["x", "y"],
            "additionalProperties": False,
        },
    },
    {
        "name": "kvm_click",
        "description": "Click a mouse button via USB-HID (optionally moving to normalized x,y first).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "x": {"type": "number", "minimum": 0, "maximum": 1},
                "y": {"type": "number", "minimum": 0, "maximum": 1},
                "button": {"type": "string", "enum": ["left", "right", "middle"], "default": "left"},
                "auto_lease": {"type": "boolean", "default": False},
                "capture_after": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "kvm_double_click",
        "description": "Double-click via USB-HID (optionally moving to normalized x,y first).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "x": {"type": "number", "minimum": 0, "maximum": 1},
                "y": {"type": "number", "minimum": 0, "maximum": 1},
                "auto_lease": {"type": "boolean", "default": False},
                "capture_after": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "kvm_scroll",
        "description": "Scroll vertically via USB-HID (positive=up, negative=down).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "amount": {"type": "integer", "minimum": -100, "maximum": 100},
                "steps_per_notch": {"type": "integer", "minimum": 1, "maximum": 20},
                "pace": {"type": "number", "minimum": 0, "maximum": 1},
                "auto_lease": {"type": "boolean", "default": False},
            },
            "required": ["amount"],
            "additionalProperties": False,
        },
    },
    {
        "name": "kvm_type",
        "description": "Type text via USB-HID keyboard. Set sensitive=true to redact text in the audit log.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "minLength": 1},
                "sensitive": {"type": "boolean", "default": False},
                "auto_lease": {"type": "boolean", "default": False},
                "capture_after": {"type": "boolean", "default": False},
            },
            "required": ["text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "kvm_key",
        "description": "Send a key or key chord via USB-HID (e.g., 'cmd+space', 'enter', or ['cmd', 'w']).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "keys": {
                    "oneOf": [
                        {"type": "string", "minLength": 1},
                        {"type": "array", "items": {"type": "string", "minLength": 1}, "minItems": 1},
                    ]
                },
                "auto_lease": {"type": "boolean", "default": False},
                "capture_after": {"type": "boolean", "default": False},
            },
            "required": ["keys"],
            "additionalProperties": False,
        },
    },
]


class KVMHTTPError(RuntimeError):
    """Raised when the upstream KVM HTTP API returns a non-2xx response."""

    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"HTTP {status}: {body}")
        self.status = status
        self.body = body


class KVMClient:
    """Thin stdlib HTTP client for Ghosthands KVM."""

    def __init__(self, base_url: str, token: str, timeout: float = 15.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
    ) -> tuple[bytes, dict[str, str]]:
        url = f"{self.base_url}{path}"
        headers = {"Accept": "application/json, image/*"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        data: bytes | None = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                return resp.read(), resp_headers
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            raise KVMHTTPError(exc.code, err_body) from exc

    def get_json(self, path: str) -> dict[str, Any]:
        raw, _ = self._request("GET", path)
        return json.loads(raw.decode("utf-8"))

    def post_json(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        raw, _ = self._request("POST", path, body=payload)
        return json.loads(raw.decode("utf-8"))

    def get_frame(
        self,
        *,
        max_width: int = 1600,
        fmt: str = "jpeg",
        quality: float = 0.78,
        display: int = 0,
    ) -> tuple[bytes, dict[str, str]]:
        qs = urllib.parse.urlencode(
            {
                "max_width": max_width,
                "format": fmt,
                "quality": quality,
                "display": display,
            }
        )
        return self._request("GET", f"/api/frame?{qs}")


def _text_result(data: Any, *, is_error: bool = False) -> dict[str, Any]:
    text = data if isinstance(data, str) else json.dumps(data, indent=2)
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


class MCPServer:
    """JSON-RPC 2.0 MCP server handler."""

    def __init__(self, client: KVMClient) -> None:
        self.client = client

    def _call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "kvm_status":
            return _text_result(self.client.get_json("/api/status"))

        if name == "kvm_screenshot":
            max_width = int(args.get("max_width", 1600))
            fmt = str(args.get("format", "jpeg"))
            quality = float(args.get("quality", 0.78))
            display = int(args.get("display", 0))
            raw, headers = self.client.get_frame(
                max_width=max_width, fmt=fmt, quality=quality, display=display
            )
            mime = headers.get("content-type", f"image/{fmt}").split(";", 1)[0].strip()
            summary = {
                "mime": mime,
                "bytes": len(raw),
                "width": headers.get("x-frame-width"),
                "height": headers.get("x-frame-height"),
                "display_width": headers.get("x-display-width"),
                "display_height": headers.get("x-display-height"),
                "ts": headers.get("x-frame-ts"),
            }
            return {
                "content": [
                    {
                        "type": "image",
                        "data": base64.b64encode(raw).decode("ascii"),
                        "mimeType": mime,
                    },
                    {"type": "text", "text": json.dumps(summary)},
                ],
                "isError": False,
            }

        if name == "kvm_windows":
            return _text_result(self.client.get_json("/api/windows"))

        if name == "kvm_wake":
            payload: dict[str, Any] = {}
            for field in ("duration_s", "wait_s", "pico_fallback"):
                if field in args:
                    payload[field] = args[field]
            return _text_result(self.client.post_json("/api/wake", payload))

        if name == "kvm_lease":
            payload: dict[str, Any] = {"op": args["op"]}
            if "ttl_s" in args:
                payload["ttl_s"] = args["ttl_s"]
            if "force" in args:
                payload["force"] = bool(args["force"])
            return _text_result(self.client.post_json("/api/lease", payload))

        if name == "kvm_move":
            payload = {"action": "move", "x": args["x"], "y": args["y"]}
            if "auto_lease" in args:
                payload["auto_lease"] = bool(args["auto_lease"])
            return _text_result(self.client.post_json("/api/action", payload))

        if name == "kvm_click":
            payload = {"action": "click", "button": args.get("button", "left")}
            for field in ("x", "y", "auto_lease", "capture_after"):
                if field in args:
                    payload[field] = args[field]
            return _text_result(self.client.post_json("/api/action", payload))

        if name == "kvm_double_click":
            payload = {"action": "double_click"}
            for field in ("x", "y", "auto_lease", "capture_after"):
                if field in args:
                    payload[field] = args[field]
            return _text_result(self.client.post_json("/api/action", payload))

        if name == "kvm_scroll":
            payload = {"action": "scroll", "amount": args["amount"]}
            for field in ("steps_per_notch", "pace", "auto_lease"):
                if field in args:
                    payload[field] = args[field]
            return _text_result(self.client.post_json("/api/action", payload))

        if name == "kvm_type":
            payload = {"action": "type", "text": args["text"]}
            for field in ("sensitive", "auto_lease", "capture_after"):
                if field in args:
                    payload[field] = bool(args[field])
            return _text_result(self.client.post_json("/api/action", payload))

        if name == "kvm_key":
            payload = {"action": "key", "keys": args["keys"]}
            for field in ("auto_lease", "capture_after"):
                if field in args:
                    payload[field] = bool(args[field])
            return _text_result(self.client.post_json("/api/action", payload))

        raise KeyError(f"Unknown tool: {name}")

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        if not isinstance(msg, dict):
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request"},
            }
        has_id = "id" in msg
        req_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}

        # Notifications carry no id and expect no reply.
        if method == "notifications/initialized" or not has_id:
            return None

        if method == "initialize":
            proto = params.get("protocolVersion") or DEFAULT_PROTOCOL_VERSION
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

        if method == "tools/call":
            if not isinstance(params, dict) or not isinstance(params.get("name"), str):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": "Missing tool name"},
                }
            tool_name = params["name"]
            tool_args = params.get("arguments") or {}
            if not isinstance(tool_args, dict):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": "Tool arguments must be an object"},
                }
            try:
                result = self._call_tool(tool_name, tool_args)
                return {"jsonrpc": "2.0", "id": req_id, "result": result}
            except KeyError as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": str(exc)},
                }
            except KVMHTTPError as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": _text_result(str(exc), is_error=True),
                }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": _text_result(f"Tool error: {exc}", is_error=True),
                }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def serve_stdio(self, stdin: TextIO, stdout: TextIO) -> int:
        for line in stdin:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                msg = json.loads(stripped)
            except json.JSONDecodeError:
                err = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "Parse error"},
                }
                stdout.write(json.dumps(err) + "\n")
                stdout.flush()
                continue
            reply = self.handle_message(msg)
            if reply is not None:
                stdout.write(json.dumps(reply) + "\n")
                stdout.flush()
        return 0


def main() -> int:
    url = os.environ.get("GH_KVM_URL", DEFAULT_KVM_URL)
    token = os.environ.get("GH_KVM_TOKEN", "")
    client = KVMClient(base_url=url, token=token)
    server = MCPServer(client)
    return server.serve_stdio(sys.stdin, sys.stdout)


if __name__ == "__main__":
    raise SystemExit(main())
