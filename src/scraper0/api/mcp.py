"""``POST /mcp``: scraper0's MCP server for Zer0 (Streamable HTTP, stateless, JSON responses only; SMA-128).

Not behind the dashboard sign-in, but EVERY request is authenticated here with ``Authorization: Bearer <token>``
against ``SCRAPER0_MCP_TOKEN`` (comma-separated allowed; constant-time compare). With no token configured the
endpoint is off: it answers 401, it is never open.

Zer0 identity (contract A, zer0 spec/identity.md): EVERY ``tools/call`` must carry ``X-Zer0-Identity``, verified
against Zer0's JWKS (``aud`` scraper0, ``typ`` zer0-identity, ``tenant`` = SCRAPER0_ZER0_TENANT) with the person's
scraper0 role at least viewer. All tools are read-only (services/mcp_tools.py). Refusals are ``isError`` tool results
with a plain reason. Tokens are never logged; ``sub``, ``tenant``, tool and decision are.
"""
from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from scraper0 import __version__
from scraper0.config import get_settings
from scraper0.core import zer0
from scraper0.db.session import session_scope
from scraper0.services.mcp_tools import BY_NAME, TOOLS, ToolError, scope_for

router = APIRouter()
log = structlog.get_logger("scraper0.mcp")

SUPPORTED_VERSIONS = ("2025-06-18", "2025-03-26")
IDENTITY_HEADER = "x-zer0-identity"
_HEADERS = {"Cache-Control": "no-store"}

NO_ACCESS = "You don't have access to scraper0. Ask a Zer0 admin."
NEEDS_IDENTITY = "scraper0 needs to know who is asking: this call carried no Zer0 identity. Ask a Zer0 admin."
NOT_VERIFIED = ("Your Zer0 identity could not be verified ({reason}), so scraper0 refused the call. Try again; if it "
                "keeps failing, ask a Zer0 admin.")
WRONG_TENANT = "You don't have access to scraper0 for this organisation. Ask a Zer0 admin."
UNAVAILABLE = "scraper0 could not check your Zer0 identity right now (Zer0 unreachable). Try again shortly."
NOT_CONFIGURED = ("scraper0 cannot verify Zer0 identities: SCRAPER0_ZER0_ISSUER and SCRAPER0_ZER0_TENANT are not set. "
                  "Ask a scraper0 admin.")


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


def authorized(header: str, tokens: list[str]) -> bool:
    scheme, _, supplied = header.partition(" ")
    if scheme.lower() != "bearer" or not supplied.strip():
        return False
    given = _digest(supplied.strip())
    ok = False
    for t in tokens:                 # no early exit: constant work per configured token
        ok |= hmac.compare_digest(given, _digest(t))
    return ok


def _rpc_error(id_: Any, code: int, message: str, status: int = 200, headers: dict | None = None) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}},
                        status_code=status, headers={**_HEADERS, **(headers or {})})


def _result(id_: Any, result: dict) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": id_, "result": result}, headers=_HEADERS)


def _tool_result(payload: dict, *, is_error: bool = False) -> dict:
    text = json.dumps(payload, ensure_ascii=False, default=str)
    out: dict[str, Any] = {"content": [{"type": "text", "text": text}], "isError": is_error}
    if not is_error:
        out["structuredContent"] = json.loads(text)
    return out


class Refusal(Exception):
    def __init__(self, message: str, decision: str) -> None:
        super().__init__(message)
        self.message, self.decision = message, decision


def _identity(header: str | None) -> zer0.Identity:
    """The verified caller, or Refusal. Never logs the token."""
    if header is None or not header.strip():
        raise Refusal(NEEDS_IDENTITY, "refused_no_identity")
    st = get_settings()
    if not (st.zer0_issuer and st.zer0_tenant):
        log.warning("mcp_identity_not_configured")
        raise Refusal(NOT_CONFIGURED, "refused_not_configured")
    try:
        identity = zer0.verify_identity_header(header.strip(), issuer=st.zer0_issuer, tenant=st.zer0_tenant)
    except zer0.Zer0Error as exc:
        if exc.reason == "tenant":
            raise Refusal(WRONG_TENANT, "refused_tenant") from None
        if exc.reason == "unavailable":
            raise Refusal(UNAVAILABLE, "refused_unavailable") from None
        raise Refusal(NOT_VERIFIED.format(reason=exc.message.rstrip(".").lower()),
                      f"refused_invalid_{exc.reason}") from None
    if identity.role is None:          # viewer < editor < admin: every tool is a read and needs at least viewer
        raise Refusal(NO_ACCESS, "refused_no_role")
    return identity


def call_tool(params: dict, identity_header: str | None) -> dict:
    name = params.get("name")
    tool = BY_NAME.get(name) if isinstance(name, str) else None
    if tool is None:
        return _tool_result({"error": f"Unknown tool: {name!r}"}, is_error=True)
    args = params.get("arguments") or {}
    if not isinstance(args, dict):
        return _tool_result({"error": "arguments must be an object"}, is_error=True)
    # Zer0 may inject extra arguments (audience, conversation, ...) only into tools that declare them: ignore strays.
    args = {k: v for k, v in args.items() if k in tool.input_schema.get("properties", {})}
    identity: zer0.Identity | None = None
    try:
        identity = _identity(identity_header)
    except Refusal as refused:
        log.warning("mcp_tool_call", tool=tool.name, decision=refused.decision)
        return _tool_result({"error": refused.message}, is_error=True)
    who = {"tool": tool.name, "sub": identity.sub, "tenant": identity.tenant, "role": identity.role}
    try:
        with session_scope() as s:
            scope = scope_for(s, identity)
            result = tool.run(s, scope, args)
    except ToolError as exc:
        log.info("mcp_tool_call", **who, decision="rejected")
        return _tool_result({"error": str(exc)}, is_error=True)
    except Exception:  # noqa: BLE001 - a tool failure is a tool error, never a transport error
        log.exception("mcp_tool_failed", **who)
        return _tool_result({"error": "The tool failed unexpectedly."}, is_error=True)
    log.info("mcp_tool_call", **who, decision="allowed")
    return _tool_result(result)


@router.get("/mcp")
def mcp_get() -> Response:
    return Response(status_code=405, headers={"Allow": "POST", **_HEADERS})


@router.post("/mcp")
async def mcp_post(request: Request) -> Response:
    tokens = get_settings().mcp_tokens
    if not tokens or not authorized(request.headers.get("authorization", ""), tokens):
        if tokens:
            log.warning("mcp_auth_rejected")
        return _rpc_error(None, -32001, "Unauthorized: a valid bearer token is required.", 401,
                          {"WWW-Authenticate": "Bearer"})
    try:
        msg = json.loads(await request.body())
    except ValueError:
        return _rpc_error(None, -32700, "Parse error", 400)
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        return _rpc_error(None, -32600, "Invalid request (batches are not supported)", 400)
    method, id_ = msg["method"], msg.get("id")
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
    if "id" not in msg:                # a notification (notifications/initialized, ...): accepted, no body
        return Response(status_code=202, headers=_HEADERS)
    if method == "initialize":
        asked = params.get("protocolVersion")
        return _result(id_, {"protocolVersion": asked if asked in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0],
                             "capabilities": {"tools": {}},
                             "serverInfo": {"name": "scraper0", "version": get_settings().version or __version__}})
    if method == "ping":
        return _result(id_, {})
    if method == "tools/list":
        return _result(id_, {"tools": [{"name": t.name, "description": t.description, "inputSchema": t.input_schema,
                                        "annotations": {"readOnlyHint": True}} for t in TOOLS]})
    if method == "tools/call":
        return _result(id_, await run_in_threadpool(call_tool, params, request.headers.get(IDENTITY_HEADER)))
    return _rpc_error(id_, -32601, f"Method not found: {method}")
