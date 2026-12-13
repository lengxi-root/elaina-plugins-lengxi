"""通过框架现有 Web 端口向外部 AI 开放短期会话。"""

import asyncio
import hashlib
import json
import re
import secrets
import time
from dataclasses import dataclass
from ipaddress import ip_address
from urllib.parse import urlsplit

from aiohttp import web
from core.base.logger import EXTENSION, get_logger
from core.plugin.web_pages import register_route, unregister_route

from ..runtime import use_previous_bot_binding
from ..services import config as aiconfig
from ..services import external_tools

_PREFIX = "/api/ext/aidev/external"
_MAX_BODY = 16 * 1024
_MAX_CALL_BODY = 768 * 1024
_BEARER = re.compile(r"(?i:Bearer) (ead[ks]_[A-Za-z0-9_-]{43})", re.ASCII)
_HEADERS = {"Cache-Control": "no-store"}
_TRANSPORT_ERROR = "请使用 HTTPS，或由管理员在受信任的网络中开启 HTTP 接入。"
log = get_logger(EXTENSION, "ai_dev")


@dataclass
class _Grant:
    digest: bytes
    expires_at: float
    deadline: float
    session: bool = False


_grant: _Grant | None = None
_registered = False
_call_lock = asyncio.Lock()


def revoke() -> None:
    global _grant
    _grant = None


def _current_grant() -> _Grant | None:
    if _grant is not None and time.monotonic() >= _grant.deadline:
        revoke()
    return _grant


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode("ascii")).digest()


def _authenticated(request: web.Request, *, session: bool) -> _Grant | None:
    grant = _current_grant()
    authorizations = request.headers.getall("Authorization", [])
    match = _BEARER.fullmatch(authorizations[0]) if len(authorizations) == 1 else None
    if grant is None or grant.session != session or match is None:
        return None
    return grant if secrets.compare_digest(grant.digest, _digest(match[1])) else None


def _available() -> bool:
    enabled = _registered and aiconfig.enabled()
    if not enabled:
        revoke()
    return enabled


def _loopback(host: str | None) -> bool:
    if host == "localhost":
        return True
    try:
        ip = ip_address(host)
    except ValueError:
        return False
    return (getattr(ip, "ipv4_mapped", None) or ip).is_loopback


def _secure_transport(request: web.Request) -> bool:
    if request.secure:
        return True
    peer = request.transport.get_extra_info("peername") if request.transport else None
    if not isinstance(peer, tuple) or not _loopback(peer[0]):
        return False
    # TLS 可由同机代理终止。代理必须覆盖 X-Forwarded-Proto。
    schemes = request.headers.getall("X-Forwarded-Proto", [])
    if schemes:
        return schemes == ["https"]
    if "Forwarded" in request.headers or "X-Forwarded-For" in request.headers:
        return False
    try:
        return _loopback(urlsplit(f"//{request.host}").hostname)
    except ValueError:
        return False


def _response(data: dict, status: int = 200) -> web.Response:
    headers = (
        {**_HEADERS, "WWW-Authenticate": 'Bearer realm="aidev"'}
        if status == 401
        else _HEADERS
    )
    return web.json_response(
        {"success": status < 400, **data}, status=status, headers=headers
    )


def _status(grant: _Grant | None) -> dict:
    if grant is None:
        return {"state": "inactive", "expires_at": None}
    return {
        "state": "connected" if grant.session else "pending",
        "expires_at": grant.expires_at,
    }


def _authorize(request: web.Request, *, session: bool) -> web.Response | None:
    if not (_secure_transport(request) or aiconfig.external_http_enabled()):
        return _response({"error": _TRANSPORT_ERROR}, 403)
    if not _available():
        return _response({"error": "AI 开发助手已停用"}, 503)
    if _authenticated(request, session=session) is None:
        return _response({"error": "凭据无效、已使用或已过期"}, 401)
    return None


def _reject_json_constant(value):
    raise ValueError(f"不支持的 JSON 常量: {value}")


async def _json_object(request: web.Request, limit=_MAX_BODY) -> dict:
    if request.content_type != "application/json":
        raise external_tools.OperationError("请提交 application/json 请求体", 415)
    if request.content_length is not None and request.content_length > limit:
        raise external_tools.OperationError("请求体过大", 413)
    body = bytearray()
    async for block in request.content.iter_chunked(4096):
        body.extend(block)
        if len(body) > limit:
            raise external_tools.OperationError("请求体过大", 413)
    try:
        data = json.loads(body, parse_constant=_reject_json_constant)
    except (ValueError, RecursionError):
        raise external_tools.OperationError("无效的 JSON 请求体") from None
    if not isinstance(data, dict):
        raise external_tools.OperationError("请求体必须是 JSON 对象")
    return data


def _access_status(request: web.Request) -> dict:
    enabled = _available()
    allow_http = aiconfig.external_http_enabled()
    transport_allowed = _secure_transport(request) or allow_http
    unavailable_reason = ""
    if not enabled:
        unavailable_reason = "AI 开发助手已停用"
    elif not transport_allowed:
        unavailable_reason = _TRANSPORT_ERROR
    return {
        **_status(_current_grant()),
        "available": enabled and transport_allowed,
        "allow_http": allow_http,
        "unavailable_reason": unavailable_reason,
    }


async def _get_access(request: web.Request) -> web.Response:
    return _response(_access_status(request))


async def _set_transport(request: web.Request) -> web.Response:
    try:
        data = await _json_object(request)
    except external_tools.OperationError as error:
        return _response({"error": str(error)}, error.status)
    allow_http = data.get("allow_http")
    if type(allow_http) is not bool:
        return _response({"error": "请选择开启或关闭 HTTP 接入"}, 400)
    if allow_http != aiconfig.external_http_enabled():
        try:
            aiconfig.set_runtime({"external_allow_http": allow_http})
        except OSError:
            log.exception("保存外部 AI 接入设置失败")
            return _response({"error": "保存外部接入设置失败"}, 500)
        revoke()
        log.info("管理员已%s HTTP 接入，现有接入授权已撤销", "开启" if allow_http else "关闭")
    return _response(_access_status(request))


async def _issue(request: web.Request) -> web.Response:
    global _grant
    try:
        data = await _json_object(request)
    except external_tools.OperationError as error:
        return _response({"error": str(error)}, error.status)
    if not (_secure_transport(request) or aiconfig.external_http_enabled()):
        return _response({"error": _TRANSPORT_ERROR}, 403)
    if not _available():
        return _response({"error": "AI 开发助手已停用"}, 503)
    hours = data.get("hours")
    if type(hours) is not int or not 1 <= hours <= 24:
        return _response({"error": "有效期必须为 1–24 小时（整数）"}, 400)
    lifetime = hours * 3600
    key = f"eadk_{secrets.token_urlsafe(32)}"
    _grant = _Grant(_digest(key), time.time() + lifetime, time.monotonic() + lifetime)
    log.info("管理员已签发外部 AI 接入密钥，有效期 %s 小时", hours)
    return _response({**_access_status(request), "key": key}, 201)


async def _revoke(request: web.Request) -> web.Response:
    revoke()
    log.info("管理员已撤销外部 AI 接入授权")
    return await _get_access(request)


async def _exchange(request: web.Request) -> web.Response:
    denied = _authorize(request, session=False)
    if denied is not None:
        return denied
    # 换票在事件循环中的同一个同步段完成，并发请求只能成功一次。
    grant = _grant
    assert grant is not None
    token = f"eads_{secrets.token_urlsafe(32)}"
    grant.digest = _digest(token)
    grant.session = True
    log.info("外部 AI 已兑换接入会话")
    return _response(
        {"access_token": token, "token_type": "Bearer", "expires_at": grant.expires_at},
        201,
    )


async def _list_tools(request: web.Request) -> web.Response:
    denied = _authorize(request, session=True)
    return (
        denied
        if denied is not None
        else _response({"tools": external_tools.tool_schemas()})
    )


async def _list_interfaces(request: web.Request) -> web.Response:
    denied = _authorize(request, session=True)
    if denied is not None:
        return denied
    return _response({"interfaces": external_tools.framework_interfaces()})


async def _call_tool(request: web.Request) -> web.Response:
    denied = _authorize(request, session=True)
    if denied is not None:
        return denied
    try:
        data = await _json_object(request, _MAX_CALL_BODY)
        name, args = data.get("name"), data.get("arguments", {})
        call = external_tools.resolve_call(name, args)
    except external_tools.OperationError as error:
        return _response({"error": str(error)}, error.status)
    denied = _authorize(request, session=True)
    if denied is not None:
        return denied
    if _call_lock.locked():
        return _response({"error": "已有外部操作正在执行"}, 409)
    async with _call_lock:
        log.info("外部 AI 调用框架工具: %s", name)
        try:
            return _response({"result": await call(**args)})
        except external_tools.OperationError as error:
            return _response({"error": str(error)}, error.status)
        except Exception:
            log.exception("外部 AI 工具执行失败: %s", name)
            return _response(
                {"error": "框架工具执行失败，请查看框架日志及当前状态"}, 500
            )


_ROUTES = (
    ("POST", "/settings", _set_transport, True),
    ("GET", "/access", _get_access, True),
    ("POST", "/access", _issue, True),
    ("DELETE", "/access", _revoke, True),
    ("POST", "/session", _exchange, False),
    ("GET", "/tools", _list_tools, False),
    ("GET", "/interfaces", _list_interfaces, False),
    ("POST", "/call", use_previous_bot_binding(_call_tool), False),
)


def start() -> None:
    global _registered
    for method, path, handler, admin_only in _ROUTES:
        register_route(method, _PREFIX + path, handler, auth=admin_only)
    _registered = True


def stop() -> None:
    global _registered
    _registered = False
    revoke()
    for method, path, _, _ in _ROUTES:
        unregister_route(method, _PREFIX + path)
