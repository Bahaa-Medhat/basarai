import inspect
import json
import re
import time
from base64 import urlsafe_b64encode
from datetime import UTC, datetime
from hashlib import sha256
from urllib.parse import parse_qsl, urlencode, urlsplit
from uuid import UUID, uuid4

import jwt
from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, RedirectResponse
from postgrest.exceptions import APIError
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app.config import settings
from app.core.auth import get_current_user
from app.core.supabase import get_service_client


class ToolContent(BaseModel):
    data: dict
    blocks: list[dict]


router = APIRouter()
PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26")
SCOPES = ["read", "modify", "generate"]


def issuer(request: Request):
    return settings.MCP_ISSUER.rstrip("/")


@router.get("/.well-known/oauth-protected-resource/mcp")
def resource_metadata(request: Request):
    root = issuer(request)
    return {
        "resource": root + "/mcp",
        "authorization_servers": [root],
        "scopes_supported": SCOPES,
        "bearer_methods_supported": ["header"],
    }


@router.get("/.well-known/oauth-authorization-server")
def server_metadata(request: Request):
    root = issuer(request)
    return {
        "issuer": root,
        "authorization_endpoint": root + "/oauth/authorize",
        "token_endpoint": root + "/oauth/token",
        "registration_endpoint": root + "/oauth/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code"],
        "token_endpoint_auth_methods_supported": ["none"],
        "code_challenge_methods_supported": ["S256"],
        "scopes_supported": SCOPES,
    }


def unauthorized(request):
    return HTTPException(
        401,
        "Invalid or missing access token",
        headers={
            "WWW-Authenticate": f'Bearer resource_metadata="{issuer(request)}/.well-known/oauth-protected-resource/mcp"'
        },
    )


@router.post("/mcp")
async def mcp(request: Request):
    if request.headers.get("mcp-protocol-version", PROTOCOLS[0]) not in PROTOCOLS:
        raise HTTPException(400, "Unsupported MCP protocol version")
    origin = request.headers.get("origin")
    if origin and origin not in [
        issuer(request),
        settings.MCP_WEB_URL.rstrip("/"),
        *map(str.strip, settings.CORS_ORIGINS.split(",")),
    ]:
        raise HTTPException(403, "Untrusted origin")
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise unauthorized(request)
    try:
        claims = verify(token, issuer(request) + "/mcp")
        connection_id = claims["connection_id"]
        user_id = claims["sub"]
        scopes = set(claims["scopes"])
    except (jwt.InvalidTokenError, KeyError, TypeError):
        raise unauthorized(request) from None

    def lookup():
        return (
            get_service_client()
            .table("agent_connections")
            .select("user_id, scopes, revoked_at")
            .eq("id", connection_id)
            .execute()
            .data
        )

    rows = await run_in_threadpool(lookup)
    if not rows or rows[0]["user_id"] != user_id or rows[0]["revoked_at"] is not None:
        raise unauthorized(request)
    scopes.intersection_update(rows[0]["scopes"])
    try:
        msg = await request.json()
    except ValueError:
        return error(None, -32700, "Parse error")
    if (
        not isinstance(msg, dict)
        or msg.get("jsonrpc") != "2.0"
        or not isinstance(msg.get("method"), str)
    ):
        return error(None, -32600, "Invalid request")
    if "id" not in msg:
        return Response(status_code=202)
    ident = msg["id"]
    method = msg["method"]
    params = msg.get("params", {})
    if not isinstance(params, dict):
        return error(ident, -32602, "Invalid parameters")
    if method == "initialize":
        version = params.get("protocolVersion")
        if version not in PROTOCOLS:
            version = "2025-11-25"
        result = {
            "protocolVersion": version,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "Basar", "version": "1"},
        }
    elif method == "tools/list":
        result = {
            "tools": [spec for scope, spec, _ in registry.values() if scope in scopes]
        }
    elif method == "tools/call":
        name = params.get("name")
        args = params.get("arguments", {})
        if (
            not isinstance(name, str)
            or not isinstance(args, dict)
            or {"user_id", "connection_id"} & args.keys()
        ):
            return error(ident, -32602, "Invalid tool arguments")
        tool = registry.get(name)
        if not tool or tool[0] not in scopes:
            return error(
                ident, -32602, "Tool unavailable. Check connection permissions."
            )
        handler = tool[2]
        try:
            value = await run_in_threadpool(handler, user_id, connection_id, args)
            if inspect.isawaitable(value):
                value = await value
            blocks = []
            if isinstance(value, ToolContent):
                blocks = value.blocks
                value = value.data
            payload = jsonable_encoder(value)
            result = {
                "content": [
                    {"type": "text", "text": json.dumps(payload, allow_nan=False)}
                ]
            }
            result["content"].extend(blocks)
            if isinstance(payload, dict):
                result["structuredContent"] = payload
        except Exception:  # noqa: BLE001
            result = {
                "isError": True,
                "content": [{"type": "text", "text": "Tool execution failed"}],
            }
    elif method == "ping":
        result = {}
    else:
        return error(ident, -32601, "Unknown method")
    return {"jsonrpc": "2.0", "id": ident, "result": result}


def error(ident, code, message):
    return {"jsonrpc": "2.0", "id": ident, "error": {"code": code, "message": message}}


def signing_key():
    if len(settings.MCP_SIGNING_KEY) < 32:
        raise HTTPException(503, "Agent authorization not configured")
    return settings.MCP_SIGNING_KEY


def sign(kind, data, lifetime):
    return jwt.encode(
        {
            **data,
            "iss": settings.MCP_ISSUER.rstrip("/"),
            "aud": kind,
            "exp": int(time.time()) + lifetime,
        },
        signing_key(),
        algorithm="HS256",
    )


def verify(value, kind):
    return jwt.decode(
        value,
        signing_key(),
        algorithms=["HS256"],
        issuer=settings.MCP_ISSUER.rstrip("/"),
        audience=kind,
        options={"require": ["exp", "iss", "aud"], "strict_aud": True},
    )


def checked(value, kind):
    try:
        return verify(value, kind)
    except jwt.InvalidTokenError:
        raise HTTPException(400, "Invalid or expired authorization request") from None


class Registration(BaseModel):
    client_name: str = Field(default="Unnamed client", min_length=1, max_length=100)
    redirect_uris: list[str] = Field(min_length=1, max_length=10)
    token_endpoint_auth_method: str = "none"


@router.post("/oauth/register", status_code=201)
def register(body: Registration):
    for uri in body.redirect_uris:
        try:
            u = urlsplit(uri)
            valid = u.hostname and (
                u.scheme == "https"
                or (
                    u.scheme == "http"
                    and u.hostname in ("localhost", "127.0.0.1", "::1")
                )
            )
            valid = valid and not u.username and not u.password and u.port != 0
        except ValueError:
            valid = False
        if (
            not valid
            or "#" in uri
            or "\\" in uri
            or re.search(r"[\s\x00-\x1f]", uri)
            or any(
                k in ("code", "state", "error")
                for k, _ in parse_qsl(u.query, keep_blank_values=True)
            )
        ):
            raise HTTPException(400, {"error": "invalid_redirect_uri"})
    if body.token_endpoint_auth_method != "none":
        raise HTTPException(400, {"error": "invalid_client_metadata"})
    return {
        **body.model_dump(),
        "client_id": sign("client", body.model_dump(), 31536000),
    }


@router.get("/oauth/authorize")
def authorize(
    request: Request,
    client_id: str,
    redirect_uri: str,
    response_type: str,
    code_challenge: str,
    code_challenge_method: str,
    resource: str,
    scope: str = "read",
    state: str | None = None,
):
    client = checked(client_id, "client")
    scopes = scope.split()
    if (
        redirect_uri not in client["redirect_uris"]
        or response_type != "code"
        or resource != issuer(request) + "/mcp"
        or code_challenge_method != "S256"
        or not re.fullmatch("[A-Za-z0-9_-]{43}", code_challenge)
        or not scopes
        or not set(scopes) <= set(SCOPES)
    ):
        raise HTTPException(400, {"error": "invalid_request"})
    ticket = sign(
        "consent",
        {
            "client_name": client["client_name"],
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "challenge": code_challenge,
            "resource": resource,
            "scopes": list(dict.fromkeys(scopes)),
            "state": state,
        },
        600,
    )
    return RedirectResponse(
        settings.MCP_WEB_URL.rstrip("/") + "/connect?ticket=" + ticket, 303
    )


@router.get("/oauth/consent")
def details(ticket: str, user=Depends(get_current_user)):
    data = checked(ticket, "consent")
    return {k: data[k] for k in ("client_name", "redirect_uri", "scopes")}


class Decision(BaseModel):
    ticket: str
    scopes: list[str]


@router.post("/oauth/consent")
def consent(body: Decision, user=Depends(get_current_user)):
    data = checked(body.ticket, "consent")
    if not set(body.scopes) <= set(data["scopes"]):
        raise HTTPException(400, {"error": "invalid_scope"})
    params = {"error": "access_denied"}
    if body.scopes:
        params = {
            "code": sign(
                "code",
                {
                    **data,
                    "scopes": list(dict.fromkeys(body.scopes)),
                    "sub": user.id,
                    "jti": str(uuid4()),
                },
                90,
            )
        }
    if data["state"] is not None:
        params["state"] = data["state"]
    uri = data["redirect_uri"]
    return {"redirect": uri + ("&" if "?" in uri else "?") + urlencode(params)}


@router.post("/oauth/token")
def exchange(
    request: Request,
    code: str = Form(""),
    client_id: str = Form(""),
    redirect_uri: str = Form(""),
    resource: str = Form(""),
    grant_type: str = Form(""),
    code_verifier: str = Form(""),
):
    invalid = HTTPException(400, {"error": "invalid_grant"})
    try:
        data = verify(code, "code")
    except jwt.InvalidTokenError:
        raise invalid from None
    challenge = (
        urlsafe_b64encode(sha256(code_verifier.encode()).digest()).decode().rstrip("=")
    )
    if (
        grant_type != "authorization_code"
        or not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", code_verifier)
        or challenge != data["challenge"]
        or client_id != data["client_id"]
        or redirect_uri != data["redirect_uri"]
        or resource != data["resource"]
        or resource != issuer(request) + "/mcp"
    ):
        raise invalid
    # The unique connection ID atomically consumes this code across workers.
    try:
        get_service_client().table("agent_connections").insert(
            {
                "id": data["jti"],
                "user_id": data["sub"],
                "client_name": data["client_name"],
                "scopes": data["scopes"],
            }
        ).execute()
    except APIError as exc:
        if exc.code == "23505":
            raise invalid from None
        raise HTTPException(503, "Authorization unavailable") from None
    token = sign(
        resource,
        {"sub": data["sub"], "connection_id": data["jti"], "scopes": data["scopes"]},
        3600,
    )
    return JSONResponse(
        {
            "access_token": token,
            "token_type": "Bearer",
            "expires_in": 3600,
            "scope": " ".join(data["scopes"]),
        },
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


registry = {}


def register_tool(name, scope, description, input_schema, handler):
    """Register a sync or async handler(user_id, connection_id, arguments)."""
    if scope not in SCOPES or name in registry:
        raise ValueError("Unknown scope or duplicate tool")
    registry[name] = (
        scope,
        {"name": name, "description": description, "inputSchema": input_schema},
        handler,
    )
    return lambda: registry.pop(name, None)


@router.get("/me/agent-connections")
def list_agent_connections(user=Depends(get_current_user)):
    return (
        get_service_client()
        .table("agent_connections")
        .select("id, client_name, scopes, created_at")
        .eq("user_id", user.id)
        .is_("revoked_at", "null")
        .execute()
        .data
    )


@router.delete("/me/agent-connections/{connection_id}", status_code=204)
def revoke_agent_connection(connection_id: UUID, user=Depends(get_current_user)):
    # A missing, foreign or already revoked connection is the same no-op.
    (
        get_service_client()
        .table("agent_connections")
        .update({"revoked_at": datetime.now(UTC).isoformat()})
        .eq("user_id", user.id)
        .eq("id", str(connection_id))
        .is_("revoked_at", "null")
        .execute()
    )
