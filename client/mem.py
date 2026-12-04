"""Newline-delimited stdio bridge for AIPM-MEMORY's JSON-mode Streamable HTTP MCP."""

import base64
import http.client
import json
import os
from pathlib import Path
import socket
import sys
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener


VERSION = "0.1.0"
DEFAULT_URL = "http://127.0.0.1:18766"
WIRE_VERSION = "io.modelcontextprotocol/protocolVersion"
WIRE_CLIENT = "io.modelcontextprotocol/clientInfo"
NAME_PARAMS = {"tools/call": "name", "prompts/get": "name", "resources/read": "uri"}
MAX_REPLY = 8 * 1024 * 1024
MAX_HEADER = 200


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def reply(message):
    encoded = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    sys.stdout.buffer.write(encoded + b"\n")
    sys.stdout.buffer.flush()


def rpc_error(identifier, code, message):
    return {"jsonrpc": "2.0", "id": identifier, "error": {"code": code, "message": message}}


def header_name(value):
    if value.isascii() and value.isprintable() and value == value.strip() and not value.startswith("=?base64?"):
        return value
    return "=?base64?" + base64.b64encode(value.encode("utf-8")).decode("ascii") + "?="


def client_label(info):
    if not isinstance(info, dict):
        return None
    name = info.get("name")
    if not isinstance(name, str) or not name.strip():
        return None
    name = name.strip()
    version = info.get("version")
    if isinstance(version, str) and version.strip():
        return f"{name}/{version.strip()}"[:MAX_HEADER]
    return name[:MAX_HEADER]


def machine_name():
    try:
        return socket.gethostname().strip()[:MAX_HEADER]
    except OSError:
        return ""


class Bridge:
    def __init__(self, origin, token):
        self.endpoint = origin.rstrip("/") + "/mcp"
        self.opener = build_opener(NoRedirect)
        self.token = token
        self.protocol = None
        self.session = None
        self.agent = None

    def forward(self, message):
        method = message.get("method")
        params = message.get("params")
        if not isinstance(params, dict):
            params = {}
        meta = params.get("_meta")
        if not isinstance(meta, dict):
            meta = {}
        version = meta.get(WIRE_VERSION)
        agent = client_label(meta.get(WIRE_CLIENT))
        if agent is None and method == "initialize":
            agent = client_label(params.get("clientInfo"))
        if agent:
            self.agent = agent
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "Authorization": "Bearer " + self.token,
            "User-Agent": f"aipm-mem/{VERSION}",
        }
        if self.agent:
            headers["AIPM-Agent"] = header_name(self.agent)
        machine = machine_name()
        if machine:
            headers["AIPM-Machine"] = header_name(machine)
        if version:
            headers["MCP-Protocol-Version"] = version
            headers["Mcp-Method"] = method
            name = params.get(NAME_PARAMS.get(method))
            if isinstance(name, str):
                headers["Mcp-Name"] = header_name(name)
        elif self.protocol and method != "initialize":
            headers["MCP-Protocol-Version"] = self.protocol
        if self.session and method != "initialize":
            headers["MCP-Session-Id"] = self.session
        data = json.dumps(message, ensure_ascii=False).encode("utf-8")
        request = Request(self.endpoint, data=data, headers=headers, method="POST")
        try:
            response = self.opener.open(request, timeout=20)
        except HTTPError as error:
            with error:
                if error.headers.get_content_type() == "application/json":
                    body = error.read(MAX_REPLY + 1)
                    if len(body) <= MAX_REPLY:
                        try:
                            failure = json.loads(body)
                        except ValueError:
                            failure = None
                        if isinstance(failure, dict) and isinstance(failure.get("error"), dict):
                            return rpc_error(message.get("id"), failure["error"]["code"], failure["error"]["message"])
            raise ValueError(f"AIPM-MEMORY returned HTTP {error.code}") from error

        with response:
            if response.status == 202:
                if method is not None and "id" in message:
                    raise ValueError("AIPM-MEMORY accepted request without a response")
                return None
            if response.headers.get_content_type() != "application/json":
                raise ValueError("AIPM-MEMORY must enable JSON responses on /mcp")
            raw = response.read(MAX_REPLY + 1)
            if len(raw) > MAX_REPLY:
                raise ValueError("AIPM-MEMORY reply exceeds its size limit")
            result = json.loads(raw)
            if not isinstance(result, dict) or result.get("id") != message.get("id"):
                raise ValueError("Invalid AIPM-MEMORY response ID")
            if method == "initialize" and "result" in result:
                self.protocol = result["result"]["protocolVersion"]
                self.session = response.headers.get("MCP-Session-Id")
            return result


def load_token():
    token = os.environ.get("AIPM_MEMORY_TOKEN", "").strip()
    token_file = os.environ.get("AIPM_MEMORY_TOKEN_FILE")
    if not token and token_file:
        token = Path(token_file).read_text(encoding="utf-8-sig").strip()
    if not token:
        default_file = Path(os.environ.get("AIPM_MEMORY_HOME") or Path.home() / ".aipm-memory") / "token"
        if default_file.is_file():
            token = default_file.read_text(encoding="utf-8-sig").strip()
    if not token or not token.isascii() or not token.isprintable():
        raise ValueError("Provide a printable ASCII token in AIPM_MEMORY_TOKEN or AIPM_MEMORY_TOKEN_FILE")
    return token


def main():
    token = load_token()
    origin = os.environ.get("AIPM_MEMORY_URL", DEFAULT_URL)
    bridge = Bridge(origin, token)
    for line in sys.stdin.buffer:
        try:
            message = json.loads(line)
        except (UnicodeError, ValueError):
            reply(rpc_error(None, -32700, "Invalid JSON"))
            continue
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            reply(rpc_error(None, -32600, "Invalid JSON-RPC message"))
            continue
        try:
            result = bridge.forward(message)
        except (OSError, ValueError, http.client.HTTPException, TypeError, KeyError, AttributeError) as error:
            if "id" not in message:
                print(f"aipm-mem: {error}", file=sys.stderr)
                continue
            result = rpc_error(message["id"], -32000, f"AIPM-MEMORY transport error: {error}")
        if result is not None and "id" in message:
            reply(result)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as exc:
        print(f"aipm-mem: {exc}", file=sys.stderr)
        sys.exit(1)
