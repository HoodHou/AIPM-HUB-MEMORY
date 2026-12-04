"""Publish the stdlib MCP bridge client, launcher, and local hook collector as exact content-addressed bytes."""

import ast
import hashlib
import os
import re
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse, Response

router = APIRouter(prefix="/client")
CLIENT_DIR = Path(__file__).resolve().parent.parent / "client"
RELEASE_VERSION = re.compile(r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}")
MAX_PAYLOAD = 1024 * 1024


def read_release() -> tuple[bytes, dict[str, str | int]]:
    source = Path(os.environ.get("AIPM_MEMORY_CLIENT_FILE", CLIENT_DIR / "mem.py"))
    try:
        with source.open("rb") as stream:
            payload = stream.read(MAX_PAYLOAD + 1)
        if len(payload) > MAX_PAYLOAD:
            raise ValueError("client release exceeds size limit")
        versions = [
            ast.literal_eval(statement.value)
            for statement in ast.parse(payload).body
            if isinstance(statement, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "VERSION" for target in statement.targets)
        ]
        if len(versions) != 1 or not isinstance(versions[0], str) or not RELEASE_VERSION.fullmatch(versions[0]):
            raise ValueError("expected one literal client VERSION")
    except (OSError, SyntaxError, ValueError) as error:
        raise HTTPException(503, "Client release unavailable") from error

    digest = hashlib.sha256(payload).hexdigest()
    manifest: dict[str, str | int] = {
        "version": versions[0],
        "path": f"/client/releases/{digest}/mem.py",
        "sha256": digest,
        "size": len(payload),
    }
    try:
        hook = read_hook()
    except (OSError, ValueError):
        # Without these two fields the launcher installs the MCP client and reports that there is no hook.
        return payload, manifest
    manifest["hook_sha256"] = hashlib.sha256(hook).hexdigest()
    manifest["hook_size"] = len(hook)
    return payload, manifest


def read_hook() -> bytes:
    """The bytes served at /client/hook.py; the launcher accepts them only when they match the manifest."""
    with (CLIENT_DIR / "hook.py").open("rb") as stream:
        payload = stream.read(MAX_PAYLOAD + 1)
    if not payload or len(payload) > MAX_PAYLOAD:
        raise ValueError("hook script is empty or exceeds size limit")
    return payload


@router.get("/manifest.json")
def client_manifest() -> JSONResponse:
    _, manifest = read_release()
    return JSONResponse(manifest, headers={"Cache-Control": "no-store"})


@router.get("/launcher.py")
def client_launcher() -> Response:
    try:
        launcher = (CLIENT_DIR / "launcher.py").read_bytes()
    except OSError as error:
        raise HTTPException(503, "Client launcher unavailable") from error
    return Response(
        launcher,
        media_type="application/octet-stream",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/hook.py")
def client_hook() -> Response:
    try:
        hook_bytes = read_hook()
    except (OSError, ValueError) as error:
        raise HTTPException(503, "Hook script unavailable") from error
    return Response(
        hook_bytes,
        media_type="application/octet-stream",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/releases/{digest}/mem.py")
def client_payload(digest: str) -> Response:
    payload, manifest = read_release()
    if digest != manifest["sha256"]:
        raise HTTPException(404, "Client release not found")
    return Response(
        payload,
        media_type="application/octet-stream",
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )
