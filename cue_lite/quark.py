"""Quark Cloud Drive client: QR login, folder listing, share save and transfer polling."""

from __future__ import annotations

import contextlib
import json
import logging
import posixpath
import random
import re
import ssl
import threading
import time
import uuid
from urllib.parse import parse_qs, quote, urlencode, urlsplit, urlunsplit

import httpx

from .netutil import classify_resolved_ip, discover_system_http_proxy, normalize_cloud_path

logger = logging.getLogger("cue_lite.quark")

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) quark-cloud-drive/3.14.2 Chrome/112.0.5615.165 "
    "Electron/24.1.3.8 Safari/537.36 Channel/pckk_other_ch"
)
BASE_PC = "https://drive-pc.quark.cn"
BASE_H = "https://drive-h.quark.cn"
BASE_DRIVE = "https://drive.quark.cn"
QR_CLIENT_ID = "532"
QR_BIZ = "S:custom|OPT:SAREA@0|OPT:IMMERSIVE@1|OPT:BACK_BTN_STYLE@0"
MEDIA_EXTS = {".mkv", ".mp4", ".avi", ".mov", ".m4v", ".ts", ".m2ts", ".iso", ".wmv", ".flv", ".webm", ".rmvb"}
_AUTH_CODES = {401, 31001, 11001, 10001}
# compact_tls_context() pins ECDH to X25519 to work around a Cloudflare/OpenSSL 3.5 ClientHello issue,
# but pan.quark.cn rejects that handshake (TLSV1_ALERT_INTERNAL_ERROR), so Quark requests use OpenSSL defaults.
_QUARK_TLS_CTX = ssl.create_default_context()

_QR_SESSIONS: dict[str, dict] = {}
_QR_SESSIONS_LOCK = threading.Lock()
_QR_SESSION_TTL = 300.0
_MAX_QR_SESSIONS = 8


class QuarkAuthError(ValueError):
    """Raised when the saved Quark cookie is missing, expired, or redirected to login."""


class QuarkCapacityError(ValueError):
    """Raised when Quark rejects a request because cloud storage capacity is exhausted."""


class QuarkNotFoundError(ValueError):
    """Raised when a Quark cloud path does not exist."""


def _now_ms() -> int:
    return int(time.time() * 1000)


def _dt_value() -> str:
    return str(int(random.uniform(1, 5) * 60 * 1000))


def _http_client(cookie: str = "", host_hint: str = "uop.quark.cn") -> httpx.Client:
    headers = {
        "User-Agent": BROWSER_UA,
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Origin": "https://pan.quark.cn",
        "Referer": "https://pan.quark.cn/",
    }
    if cookie:
        headers["Cookie"] = cookie
    proxy_url = ""
    if classify_resolved_ip(host_hint) == "fake_ip":
        proxy_url = discover_system_http_proxy(allow_port_probe=True)
    return httpx.Client(
        verify=_QUARK_TLS_CTX,
        timeout=httpx.Timeout(30.0, connect=8.0),
        follow_redirects=True,
        trust_env=False,
        proxy=proxy_url or None,
        headers=headers,
    )


def _json_or_error(resp: httpx.Response, action: str) -> dict:
    ctype = (resp.headers.get("content-type") or "").lower()
    if resp.status_code in (401, 403) or "text/html" in ctype:
        raise QuarkAuthError("夸克登录已失效，请重新扫码绑定")
    try:
        obj = resp.json()
    except (ValueError, json.JSONDecodeError):
        raise QuarkAuthError(f"{action}失败：夸克登录可能已失效，请重新扫码绑定") from None
    if not isinstance(obj, dict):
        raise ValueError(f"{action}返回格式异常")
    return obj


def _api_error(obj: dict) -> str:
    for key in ("message", "msg", "error", "error_info", "agent_msg"):
        value = obj.get(key)
        if value:
            return str(value)
    return ""


def _is_success(obj: dict) -> bool:
    if obj.get("success") is True:
        return True
    if obj.get("success") is False:
        return False
    code = obj.get("code")
    if str(code or "").upper() == "OK":
        return True
    status = obj.get("status")
    return code in (0, "0", None) and status in (200, "200", None)


def _is_auth_error(obj: dict) -> bool:
    code = obj.get("code")
    status = obj.get("status")
    try:
        if int(code) in _AUTH_CODES or int(status) in (401, 403):
            return True
    except (TypeError, ValueError):
        pass
    text = f"{_api_error(obj)} {obj.get('error_info') or ''}".lower()
    return any(word in text for word in ("登录", "未登录", "登录态", "token invalid", "invalid token", "过期"))


def _cookie_map(header: str) -> dict[str, str]:
    cookies: dict[str, str] = {}
    for part in str(header or "").split(";"):
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        name = name.strip()
        if name:
            cookies[name] = value.strip()
    return cookies


def _cookie_header_from_map(cookies: dict[str, str]) -> str:
    return "; ".join(f"{key}={value}" for key, value in cookies.items())


def _merge_client_cookies(cookies: dict[str, str], client: httpx.Client) -> None:
    for cookie in client.cookies.jar:
        domain = (cookie.domain or "").lstrip(".").lower()
        if domain == "quark.cn" or domain.endswith(".quark.cn"):
            cookies[cookie.name] = cookie.value


def _build_login_url(token: str) -> str:
    query = urlencode(
        {
            "token": token,
            "client_id": QR_CLIENT_ID,
            "ssb": "weblogin",
            "uc_param_str": "",
            "uc_biz_str": QR_BIZ,
        }
    )
    return f"https://su.quark.cn/4_eMHBJ?{query}"


def _store_qr_session(token: str, request_id: str, cookies: dict[str, str]) -> None:
    now = time.time()
    with _QR_SESSIONS_LOCK:
        for key, session in list(_QR_SESSIONS.items()):
            if now - float(session.get("created", 0)) > _QR_SESSION_TTL:
                _QR_SESSIONS.pop(key, None)
        while len(_QR_SESSIONS) >= _MAX_QR_SESSIONS:
            oldest = min(_QR_SESSIONS, key=lambda key: float(_QR_SESSIONS[key].get("created", 0)))
            _QR_SESSIONS.pop(oldest, None)
        _QR_SESSIONS[token] = {
            "cookies": dict(cookies),
            "request_id": request_id,
            "service_ticket": "",
            "created": now,
            "scanned_logged": False,
        }


def _get_qr_session(token: str) -> dict | None:
    now = time.time()
    with _QR_SESSIONS_LOCK:
        session = _QR_SESSIONS.get(token)
        if not session:
            return None
        if now - float(session.get("created", 0)) > _QR_SESSION_TTL:
            _QR_SESSIONS.pop(token, None)
            return None
        return {
            "cookies": dict(session.get("cookies") or {}),
            "request_id": str(session.get("request_id") or ""),
            "service_ticket": str(session.get("service_ticket") or ""),
            "created": float(session.get("created", 0)),
            "scanned_logged": bool(session.get("scanned_logged", False)),
        }


def _update_qr_session(token: str, cookies: dict[str, str], **flags: object) -> None:
    with _QR_SESSIONS_LOCK:
        session = _QR_SESSIONS.get(token)
        if not session:
            return
        session.setdefault("cookies", {}).update(cookies)
        session.update(flags)


def _drop_qr_session(token: str) -> None:
    with _QR_SESSIONS_LOCK:
        _QR_SESSIONS.pop(token, None)


def qr_start() -> dict:
    request_id = str(uuid.uuid4())
    url = (
        "https://uop.quark.cn/cas/ajax/getTokenForQrcodeLogin"
        f"?client_id={QR_CLIENT_ID}&v=1.2&request_id={quote(request_id)}"
    )
    cookies: dict[str, str] = {}
    try:
        with _http_client(host_hint="uop.quark.cn") as http:
            resp = http.get(url)
            resp.raise_for_status()
            obj = _json_or_error(resp, "获取夸克登录二维码")
            _merge_client_cookies(cookies, http)
    except httpx.HTTPError:
        raise ValueError("无法连接夸克登录服务，请检查网络后重试") from None
    members = (obj.get("data") or {}).get("members") or {}
    token = str(members.get("token") or (obj.get("data") or {}).get("token") or "")
    if not token:
        raise ValueError("无法获取夸克登录二维码，请稍后重试")
    _store_qr_session(token, request_id, cookies)
    return {
        "token": token,
        "login_url": _build_login_url(token),
        "expires_in": int(_QR_SESSION_TTL),
    }


def _parse_account_info(obj: dict) -> dict:
    data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
    code = str(obj.get("code") or "").upper()
    success = bool(obj.get("success")) or code in ("OK", "0", "")
    nickname = str(data.get("nickname") or data.get("username") or "").strip()
    if not success or not nickname:
        raise QuarkAuthError("夸克登录已失效，请重新扫码绑定或粘贴新的 Cookie")
    return {"account": nickname, "uid": str(data.get("user_id") or data.get("uid") or "")}


def _account_info_with_client(http: httpx.Client) -> dict:
    resp = http.get("https://pan.quark.cn/account/info", params={"fr": "pc", "platform": "pc"})
    return _parse_account_info(_json_or_error(resp, "读取夸克账号状态"))


def _complete_cookie(service_ticket: str, initial_cookies: dict[str, str] | None = None) -> tuple[str, str, str]:
    cookies: dict[str, str] = dict(initial_cookies or {})
    try:
        def fetch(url: str, params: dict | None = None) -> httpx.Response:
            with _http_client(host_hint="pan.quark.cn") as http:
                if cookies:
                    http.headers["Cookie"] = _cookie_header_from_map(cookies)
                response = http.get(url, params=params)
                _merge_client_cookies(cookies, http)
                return response

        account_info = None
        ticket_response = fetch("https://pan.quark.cn/account/info", {"st": service_ticket, "lw": "scan"})
        with contextlib.suppress(QuarkAuthError, ValueError):
            account_info = _parse_account_info(_json_or_error(ticket_response, "换取夸克登录态"))
        fetch(
            f"{BASE_PC}/1/clouddrive/file/sort",
            {
                "pr": "ucpro",
                "fr": "pc",
                "uc_param_str": "",
                "pdir_fid": "0",
                "_page": "1",
                "_size": "1",
                "_fetch_total": "1",
                "_fetch_sub_dirs": "0",
                "_sort": "file_type:asc,updated_at:desc",
            },
        )
        if not cookies:
            raise QuarkAuthError("夸克登录确认未返回 Cookie，请重试")
        cookie = _cookie_header_from_map(cookies)
        if account_info is None:
            with _http_client(cookie, host_hint="pan.quark.cn") as verify_http:
                account_info = _account_info_with_client(verify_http)
        return cookie, account_info["account"], account_info["uid"]
    except QuarkAuthError:
        raise
    except httpx.HTTPError as exc:
        host = ""
        with contextlib.suppress(Exception):
            host = exc.request.url.host
        logger.warning("Quark login exchange HTTP failure: type=%s host=%s", type(exc).__name__, host)
        raise ValueError("夸克登录确认超时，请刷新二维码重试") from None


def qr_poll(token: str) -> dict:
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", token or ""):
        raise ValueError("无效的二维码标识")
    session = _get_qr_session(token)
    if session is None:
        return {"state": "expired", "message": "二维码会话已过期，请点击刷新"}
    cookies = session["cookies"]
    request_id = session["request_id"]
    service_ticket = session["service_ticket"]
    if not service_ticket:
        url = (
            "https://uop.quark.cn/cas/ajax/getServiceTicketByQrcodeToken"
            f"?client_id={QR_CLIENT_ID}&v=1.2&token={quote(token)}&request_id={quote(request_id)}"
        )
        try:
            with _http_client(_cookie_header_from_map(cookies), host_hint="uop.quark.cn") as http:
                resp = http.get(url)
                resp.raise_for_status()
                obj = _json_or_error(resp, "轮询夸克登录状态")
                _merge_client_cookies(cookies, http)
        except httpx.HTTPError:
            _update_qr_session(token, cookies)
            return {"state": "waiting", "message": "等待手机扫码确认"}
        _update_qr_session(token, cookies)
        members = (obj.get("data") or {}).get("members") or {}
        data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
        service_ticket = str(
            members.get("service_ticket") or data.get("service_ticket") or obj.get("service_ticket") or ""
        )
        if not service_ticket:
            try:
                status = int(obj.get("status") or obj.get("code") or 0)
            except (TypeError, ValueError):
                status = 0
            if status == 50004001:
                return {"state": "waiting", "message": "等待手机扫码确认"}
            if status == 50004003:
                _update_qr_session(token, cookies, scanned_logged=True)
                return {"state": "waiting", "message": "已扫码，请在手机上点击确认登录"}
            if status == 50004002:
                _drop_qr_session(token)
                return {"state": "expired", "message": "二维码已过期，请点击刷新"}
            if status == 50004004:
                _drop_qr_session(token)
                return {"state": "expired", "message": "手机端已取消登录，请刷新二维码"}
            if status == 50001:
                _drop_qr_session(token)
                return {"state": "expired", "message": "二维码已失效，请刷新二维码"}
            message = _api_error(obj)
            if "过期" in message or "expire" in message.lower() or "not found" in message.lower():
                _drop_qr_session(token)
                return {"state": "expired", "message": "二维码已过期，请刷新重试"}
            _drop_qr_session(token)
            return {"state": "expired", "message": f"扫码失败：{message or status}"}
        _update_qr_session(token, cookies, service_ticket=service_ticket)
    try:
        cookie, account, uid = _complete_cookie(service_ticket, cookies)
    except QuarkAuthError as exc:
        _drop_qr_session(token)
        return {"state": "expired", "message": str(exc)}
    except ValueError as exc:
        _update_qr_session(token, cookies, service_ticket=service_ticket)
        logger.warning("Quark QR ticket exchange failed temporarily: %s", exc)
        return {"state": "waiting", "message": "登录已确认，正在完成网盘绑定，请稍候"}
    _drop_qr_session(token)
    return {"state": "confirmed", "cookie": cookie, "account": account, "user_id": uid}


def parse_share_url(share_url: str) -> tuple[str, str, str]:
    """Return (pwd_id, passcode, pdir_fid) for a Quark share link."""
    value = str(share_url or "").strip()
    parsed = urlsplit(value)
    host = (parsed.hostname or "").lower()
    if host != "quark.cn" and not host.endswith(".quark.cn"):
        raise ValueError("不是有效的夸克分享链接")
    match = re.search(r"/s/([A-Za-z0-9]+)", parsed.path)
    if not match:
        raise ValueError("夸克分享链接缺少分享标识")
    pwd_id = match.group(1)
    passcode = (parse_qs(parsed.query).get("pwd") or [""])[0]
    pdir_fid = "0"
    if "#/list/share/" in value:
        tail = value.split("#/list/share/", 1)[1].strip("/")
        if tail:
            last = tail.split("/")[-1]
            candidate = last.split("-", 1)[0]
            if candidate and candidate not in {"share", pwd_id}:
                pdir_fid = candidate
    return pwd_id, passcode, pdir_fid


def with_passcode(share_url: str, passcode: str = "") -> str:
    value = str(share_url or "").strip()
    parsed = urlsplit(value)
    query = parse_qs(parsed.query)
    password = (passcode or (query.get("pwd") or [""])[0]).strip()
    query.pop("pwd", None)
    pairs: list[tuple[str, str]] = []
    for key, values in query.items():
        for item in values:
            pairs.append((key, item))
    if password:
        pairs.append(("pwd", password))
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(pairs), parsed.fragment))


class QuarkDirect:
    """Quark adapter: prepare / ls / media_files / submit / status_task."""

    def __init__(self, config: dict, http: httpx.Client | None = None):
        self.config = dict(config or {})
        self.cookie = str(self.config.get("cookie") or "").strip()
        if not self.cookie:
            raise ValueError("尚未扫码登录夸克网盘")
        self.http = http or _http_client(self.cookie, host_hint="drive-pc.quark.cn")
        self._own_http = http is None
        self._fid_cache: dict[str, str] = {"/": "0"}
        self._retry_index: dict[str, int] = {}

    def close(self):
        if self._own_http:
            self.http.close()

    def _request_json(
        self,
        method: str,
        url: str,
        *,
        params: dict | None = None,
        json_body: dict | None = None,
        action: str = "访问夸克网盘",
        retry: bool = True,
    ) -> dict:
        try:
            resp = self.http.request(method, url, params=params, json=json_body)
        except httpx.HTTPError:
            raise ValueError("夸克网盘连接失败，请检查网络后重试") from None
        try:
            obj = _json_or_error(resp, action)
        except QuarkAuthError:
            if retry:
                self._refresh_cookie()
                return self._request_json(
                    method, url, params=params, json_body=json_body, action=action, retry=False
                )
            raise
        if not _is_success(obj):
            if _is_auth_error(obj):
                if retry:
                    self._refresh_cookie()
                    return self._request_json(
                        method, url, params=params, json_body=json_body, action=action, retry=False
                    )
                raise QuarkAuthError("夸克登录已失效，请重新扫码绑定")
            message = _api_error(obj)
            code = obj.get("code")
            if code in (32003, 32004):
                raise QuarkCapacityError(f"{action}失败：夸克网盘空间不足，请清理空间或扩容")
            if code == 41007:
                message = "夸克分享链接已失效"
            elif code == 41008:
                message = "夸克分享令牌已失效，请重新搜索"
            raise ValueError(f"{action}失败：{message or '请稍后重试'}")
        return obj

    def _refresh_cookie(self) -> None:
        try:
            self.http.get(
                f"{BASE_PC}/1/clouddrive/file/sort",
                params={
                    "pr": "ucpro",
                    "fr": "pc",
                    "uc_param_str": "",
                    "pdir_fid": "0",
                    "_page": "1",
                    "_size": "1",
                    "_fetch_total": "1",
                    "_fetch_sub_dirs": "0",
                    "_sort": "file_type:asc,updated_at:desc",
                },
            )
        except httpx.HTTPError:
            raise QuarkAuthError("夸克登录已失效，请重新扫码绑定") from None
        merged = _cookie_map(self.cookie)
        _merge_client_cookies(merged, self.http)
        fresh = _cookie_header_from_map(merged)
        if fresh:
            self.cookie = fresh
            self.http.headers["Cookie"] = fresh

    def user_info(self) -> dict:
        obj: dict | None = None
        for attempt in range(2):
            try:
                resp = self.http.get("https://pan.quark.cn/account/info", params={"fr": "pc", "platform": "pc"})
                obj = _json_or_error(resp, "读取夸克账号状态")
            except httpx.HTTPError:
                raise ValueError("夸克网盘连接失败，请检查网络后重试") from None
            except QuarkAuthError:
                if attempt == 0:
                    self._refresh_cookie()
                    continue
                raise
            if not _is_success(obj):
                if attempt == 0 and _is_auth_error(obj):
                    self._refresh_cookie()
                    continue
                if _is_auth_error(obj):
                    raise QuarkAuthError("夸克登录已失效，请重新扫码绑定")
                raise ValueError("读取夸克账号失败：Cookie 可能无效或已过期")
            break
        data = (obj or {}).get("data") if isinstance((obj or {}).get("data"), dict) else {}
        account = str(data.get("nickname") or self.config.get("account") or "我的夸克")
        uid = str(data.get("user_id") or data.get("uid") or "")
        if not data.get("nickname") and not uid:
            raise QuarkAuthError("夸克 Cookie 无效或已过期，请重新登录")
        return {"ok": True, "account": account, "uid": uid}

    def _list_dir(self, fid: str, page_size: int = 100, max_pages: int = 50) -> list[dict]:
        rows: list[dict] = []
        total: int | None = None
        for page in range(1, max_pages + 1):
            obj = self._request_json(
                "GET",
                f"{BASE_PC}/1/clouddrive/file/sort",
                params={
                    "pr": "ucpro",
                    "fr": "pc",
                    "uc_param_str": "",
                    "pdir_fid": str(fid),
                    "_page": str(page),
                    "_size": str(page_size),
                    "_fetch_total": "1",
                    "_fetch_sub_dirs": "0",
                    "_sort": "file_type:asc,updated_at:desc",
                    "fetch_all_file": "1",
                    "fetch_risk_file_name": "1",
                },
                action="读取夸克目录",
            )
            data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
            items = data.get("list") if isinstance(data, dict) else None
            if not isinstance(items, list):
                break
            rows.extend(item for item in items if isinstance(item, dict))
            metadata = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else {}
            if total is None and isinstance(metadata.get("_total"), int):
                total = int(metadata["_total"])
            if not items or (total is not None and len(rows) >= total) or len(items) < page_size:
                break
        return rows

    def _path_list(self, paths: list[str]) -> list[dict]:
        out: list[dict] = []
        for offset in range(0, len(paths), 50):
            obj = self._request_json(
                "POST",
                f"{BASE_PC}/1/clouddrive/file/info/path_list",
                params={"pr": "ucpro", "fr": "pc"},
                json_body={"file_path": paths[offset : offset + 50], "namespace": "0"},
                action="读取夸克目录",
            )
            data = obj.get("data")
            if isinstance(data, list):
                out.extend(item for item in data if isinstance(item, dict))
        return out

    def _mkdir(self, path: str) -> str:
        clean = "/" + path.strip("/")
        obj = self._request_json(
            "POST",
            f"{BASE_PC}/1/clouddrive/file",
            params={"pr": "ucpro", "fr": "pc", "uc_param_str": ""},
            json_body={"pdir_fid": "0", "file_name": "", "dir_path": clean, "dir_init_lock": False},
            action="创建夸克目录",
        )
        data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
        fid = str(data.get("fid") or "")
        if not fid:
            rows = self._path_list([clean])
            if rows:
                fid = str(rows[0].get("fid") or "")
        if not fid:
            raise ValueError(f"无法在夸克创建目录 {clean}")
        return fid

    def _resolve_fid(self, path: str, create: bool = False) -> str:
        norm = normalize_cloud_path(path or "/", default="/")
        if norm in self._fid_cache:
            return self._fid_cache[norm]
        if norm == "/":
            self._fid_cache[norm] = "0"
            return "0"
        for row in self._path_list([norm]):
            fid = str(row.get("fid") or "")
            if fid:
                self._fid_cache[norm] = fid
                return fid
        if not create:
            raise QuarkNotFoundError(f"夸克网盘中找不到目录 {norm}")
        fid = self._mkdir(norm)
        self._fid_cache[norm] = fid
        return fid

    def prepare(self, folder: str) -> str:
        return self._resolve_fid(normalize_cloud_path(folder, default="/"), create=True)

    def ls(self, path: str = "/") -> list[dict]:
        norm = normalize_cloud_path(path or "/", default="/")
        fid = self._resolve_fid(norm, create=False)
        out: list[dict] = []
        for item in self._list_dir(fid):
            name = str(item.get("file_name") or item.get("name") or "")
            if not name:
                continue
            is_dir = bool(item.get("dir"))
            out.append(
                {
                    "name": name,
                    "is_dir": is_dir,
                    "size": int(item.get("size") or 0),
                    "path": (norm.rstrip("/") + "/" + name) if norm != "/" else ("/" + name),
                }
            )
        return out

    def _walk_media(self, fid: str, rel_prefix: str, depth: int, out: list[str]) -> None:
        if depth > 5:
            return
        for item in self._list_dir(fid):
            name = str(item.get("file_name") or item.get("name") or "")
            if not name:
                continue
            full = f"{rel_prefix}/{name}" if rel_prefix else name
            if bool(item.get("dir")):
                self._walk_media(str(item.get("fid") or ""), full, depth + 1, out)
            else:
                ext = posixpath.splitext(name)[1].lower()
                if ext in MEDIA_EXTS and int(item.get("size") or 0) > 0:
                    out.append(full)

    def media_files(self, folder: str) -> list[str]:
        norm = normalize_cloud_path(folder, default="/")
        fid = self._resolve_fid(norm, create=False)
        found: list[str] = []
        self._walk_media(fid, norm.rstrip("/"), 0, found)
        return found

    # ---------- share transfer ----------

    def _share_token(self, pwd_id: str, passcode: str) -> str:
        obj = self._request_json(
            "POST",
            f"{BASE_H}/1/clouddrive/share/sharepage/token",
            params={"pr": "ucpro", "fr": "pc"},
            json_body={"pwd_id": pwd_id, "passcode": passcode, "support_visit_limit_private_share": True},
            action="解析夸克分享链接",
        )
        data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
        stoken = str(data.get("stoken") or "")
        if not stoken:
            raise ValueError("夸克分享链接无效或已失效")
        return stoken

    def _share_items(self, pwd_id: str, stoken: str, pdir_fid: str = "0") -> list[dict]:
        rows: list[dict] = []
        total: int | None = None
        for page in range(1, 51):
            obj = self._request_json(
                "GET",
                f"{BASE_H}/1/clouddrive/share/sharepage/detail",
                params={
                    "pr": "ucpro",
                    "fr": "pc",
                    "uc_param_str": "",
                    "_page": str(page),
                    "_size": "100",
                    "pdir_fid": pdir_fid,
                    "pwd_id": pwd_id,
                    "stoken": stoken,
                    "ver": "2",
                    "_sort": "file_type:desc,updated_at:desc",
                },
                action="读取夸克分享内容",
            )
            data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
            items = data.get("list") if isinstance(data, dict) else None
            if not isinstance(items, list) or not items:
                break
            rows.extend(item for item in items if isinstance(item, dict))
            if total is None and isinstance(obj.get("metadata"), dict) and isinstance(obj["metadata"].get("_total"), int):
                total = int(obj["metadata"]["_total"])
            if (total is not None and len(rows) >= total) or len(items) < 100:
                break
        return rows

    def _save_share(self, pwd_id: str, stoken: str, items: list[dict], to_pdir_fid: str) -> list[str]:
        task_ids: list[str] = []
        for offset in range(0, len(items), 100):
            chunk = items[offset : offset + 100]
            obj = self._request_json(
                "POST",
                f"{BASE_DRIVE}/1/clouddrive/share/sharepage/save",
                params={
                    "pr": "ucpro",
                    "fr": "pc",
                    "uc_param_str": "",
                    "app": "clouddrive",
                    "__dt": _dt_value(),
                    "__t": str(_now_ms()),
                },
                json_body={
                    "fid_list": [str(item.get("fid") or "") for item in chunk],
                    "fid_token_list": [str(item.get("share_fid_token") or "") for item in chunk],
                    "to_pdir_fid": to_pdir_fid,
                    "pwd_id": pwd_id,
                    "stoken": stoken,
                    "pdir_fid": "0",
                    "scene": "link",
                },
                action="转存夸克分享",
            )
            data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
            task_id = str(data.get("task_id") or "")
            if task_id:
                task_ids.append(task_id)
        if not task_ids:
            raise ValueError("夸克转存任务创建失败，请稍后重试")
        return task_ids

    def submit(self, share_url: str, folder: str) -> str:
        pwd_id, passcode, pdir_fid = parse_share_url(with_passcode(share_url))
        stoken = self._share_token(pwd_id, passcode)
        items = self._share_items(pwd_id, stoken, pdir_fid)
        if not items:
            raise ValueError("夸克分享中没有可转存的文件")
        target_fid = self._resolve_fid(normalize_cloud_path(folder, default="/"), create=True)
        return ",".join(self._save_share(pwd_id, stoken, items, target_fid))

    def _query_task(self, task_id: str) -> dict:
        retry = self._retry_index.get(task_id, 0)
        self._retry_index[task_id] = retry + 1
        obj = self._request_json(
            "GET",
            f"{BASE_PC}/1/clouddrive/task",
            params={
                "pr": "ucpro",
                "fr": "pc",
                "uc_param_str": "",
                "task_id": task_id,
                "retry_index": str(retry),
                "__dt": _dt_value(),
                "__t": str(_now_ms()),
            },
            action="查询夸克转存进度",
        )
        return obj.get("data") if isinstance(obj.get("data"), dict) else {}

    def status_task(self, task: dict) -> dict:
        ids = [part.strip() for part in str(task.get("remote_id") or "").split(",") if part.strip()]
        if not ids:
            if task.get("folder") and self.media_files(task["folder"]):
                return {"status": "finished", "progress": 100.0}
            return {"status": "unknown", "progress": 0.0}
        states = [int(self._query_task(tid).get("status") or 0) for tid in ids]
        if any(state == 3 for state in states):
            return {"status": "error", "progress": 0.0}
        if all(state == 2 for state in states):
            return {"status": "finished", "progress": 100.0}
        return {"status": "downloading", "progress": 50.0}
