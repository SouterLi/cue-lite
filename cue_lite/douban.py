"""Douban public wish-list reader (no login required)."""

from __future__ import annotations

import re
import time
from urllib.parse import parse_qs, quote, unquote, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from .netutil import classify_resolved_ip, compact_tls_context, discover_system_http_proxy

BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36"
)
_TLS_CTX = compact_tls_context()
_TIMEOUT = httpx.Timeout(22.0, connect=8.0)
_POSTER_HOST = re.compile(r"img\d*\.doubanio\.com")


class DoubanRateLimitError(ValueError):
    """Raised when Douban triggers 302 sec.douban.com, 403/418/429 throttling, or a captcha page."""


def safe_cover_url(value: str) -> str:
    try:
        u = urlsplit((value or "").strip())
        if (
            u.scheme != "https"
            or not u.hostname
            or not _POSTER_HOST.fullmatch(u.hostname)
            or u.port not in (None, 443)
            or u.username
            or u.password
            or not u.path.startswith("/")
        ):
            return ""
        return u._replace(fragment="").geturl().replace("/s_ratio_poster/", "/m_ratio_poster/")
    except (ValueError, AttributeError):
        return ""


def is_valid_douban_uid(uid: str) -> bool:
    if not uid or not (1 <= len(uid) <= 80):
        return False
    if uid.startswith(".") or uid.endswith(".") or ".." in uid:
        return False
    return bool(re.fullmatch(r"[A-Za-z0-9._-]{1,80}", uid))


def _resolve_douban_shortlink(short_url: str, http=None) -> str:
    own = http is None
    host_in = urlsplit(short_url).hostname or ""
    proxy_url = ""
    if own and classify_resolved_ip(host_in) == "fake_ip":
        proxy_url = discover_system_http_proxy(allow_port_probe=True)
    client = http or httpx.Client(
        verify=_TLS_CTX,
        timeout=httpx.Timeout(5.0, connect=3.0),
        follow_redirects=False,
        trust_env=False,
        proxy=proxy_url or None,
        headers={"User-Agent": BROWSER_UA},
    )
    try:
        with client.stream("GET", short_url) as resp:
            loc = (resp.headers.get("location") or "").strip()
        if not loc:
            return ""
        u = urlsplit(loc)
        host = (u.hostname or "").lower()
        if u.scheme not in ("http", "https") or not (host == "douban.com" or host.endswith(".douban.com")):
            raise ValueError("短链目标不是有效的豆瓣主页地址")
        return loc
    except ValueError:
        raise
    except Exception:
        return ""
    finally:
        if own:
            client.close()


def extract_douban_user_id(raw: str, http=None) -> str:
    """Accept a Douban profile URL, share text or bare user ID and return the user ID."""
    text = (raw or "").strip()
    if not text:
        raise ValueError("没识别出豆瓣 ID，直接粘贴豆瓣主页链接或数字 ID 就行")
    short_m = re.search(r"https?://douc\.cc/[A-Za-z0-9_-]{1,32}", text)
    if short_m:
        expanded = _resolve_douban_shortlink(short_m.group(0), http=http)
        if expanded:
            text = f"{expanded} {text}"
    for url_m in re.finditer(r"(?:https?://)?(?:[A-Za-z0-9-]+\.)?douban\.com/[^\s\"'<>]+", text):
        raw_url = url_m.group(0)
        if "://" not in raw_url:
            raw_url = f"https://{raw_url}"
        u = urlsplit(raw_url)
        host = (u.hostname or "").lower()
        if host == "douban.com" or host.endswith(".douban.com"):
            for uri_val in parse_qs(u.query).get("uri", []):
                dm = re.search(r"/(?:people|user)/([A-Za-z0-9._-]{1,80})", unquote(uri_val))
                if dm:
                    cand = dm.group(1).strip(".")
                    if is_valid_douban_uid(cand):
                        return cand
    decoded_text = unquote(text)
    for target in (text, decoded_text):
        for pat in (
            r"douban://douban\.com/(?:people|user)/([A-Za-z0-9._-]{1,80})",
            r"(?:^|https?://)(?:[A-Za-z0-9-]+\.)?douban\.com/(?:people|user)/([A-Za-z0-9._-]{1,80})",
        ):
            m = re.search(pat, target)
            if m:
                cand = m.group(1).strip(".")
                if is_valid_douban_uid(cand):
                    return cand
    if "://" in text or "/" in text.strip("/"):
        raise ValueError("没识别出豆瓣 ID，直接粘贴豆瓣主页链接或数字 ID 就行")
    cleaned = text.strip("/@ \t\r\n")
    if is_valid_douban_uid(cleaned):
        return cleaned
    raise ValueError("没识别出豆瓣 ID，直接粘贴豆瓣主页链接或数字 ID 就行")


class DoubanSource:
    """Fetches the public 'wish' list of a Douban user."""

    def __init__(self, http=None, sleep=time.sleep, max_pages: int = 100):
        self._custom_http = http is not None
        if http is None:
            host_state = classify_resolved_ip("movie.douban.com")
            proxy_url = (
                discover_system_http_proxy(allow_port_probe=True) if host_state == "fake_ip" else ""
            )
            self.http = httpx.Client(
                verify=_TLS_CTX,
                timeout=_TIMEOUT,
                follow_redirects=False,
                trust_env=False,
                proxy=proxy_url or None,
                headers={
                    "User-Agent": BROWSER_UA,
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                },
            )
        else:
            self.http = http
        self.sleep = sleep
        self.max_pages = max_pages
        self.nickname = ""

    def close(self):
        if not self._custom_http:
            self.http.close()

    def _fetch_html(self, url: str, limit: int = 2 * 1024 * 1024) -> str:
        try:
            with self.http.stream("GET", url) as response:
                if response.status_code in (403, 418, 429):
                    raise DoubanRateLimitError("豆瓣暂时限制访问（反爬保护），已自动退避，请稍后再试")
                if response.is_redirect or response.status_code in (301, 302, 303, 307, 308):
                    loc = (response.headers.get("location") or "").lower()
                    if "sec.douban.com" in loc or "captcha" in loc or "misc/sorry" in loc:
                        raise DoubanRateLimitError("豆瓣触发安全验证，已暂停同步并自动退避；请稍后再试")
                    if "accounts.douban.com" in loc or "/login" in loc or "passport" in loc:
                        raise ValueError("豆瓣片单需要登录或未公开，请确认豆瓣主页片单对所有人可见")
                    raise ValueError("豆瓣页面发生异常跳转，已停止同步")
                try:
                    response.raise_for_status()
                except httpx.HTTPStatusError as exc:
                    status = exc.response.status_code
                    if status == 404:
                        raise ValueError("豆瓣用户不存在或主页未公开，请检查豆瓣 ID") from None
                    raise ValueError(f"豆瓣服务异常（HTTP {status}），请稍后再试") from None
                buf = bytearray()
                for block in response.iter_bytes():
                    buf.extend(block)
                    if len(buf) > limit:
                        raise ValueError("豆瓣页面响应超过大小限制")
                return bytes(buf).decode("utf-8", errors="replace")
        except httpx.TransportError:
            raise ValueError("豆瓣访问失败，请检查网络连接") from None

    def fetch_wish(self, user_id: str) -> list[dict]:
        if not is_valid_douban_uid(user_id):
            raise ValueError("豆瓣用户 ID 格式不正确")
        items: dict[str, dict] = {}
        self.nickname = ""
        url = f"https://movie.douban.com/people/{quote(user_id)}/wish"
        visited: set[str] = set()
        for page in range(self.max_pages):
            if url in visited:
                raise ValueError("豆瓣分页循环，结果不完整")
            visited.add(url)
            text = self._fetch_html(url)
            soup = BeautifulSoup(text, "html.parser")
            if page == 0:
                heading = soup.find("h1") or soup.find("title")
                heading_text = heading.get_text(" ", strip=True) if heading else ""
                nick_m = re.match(r"^(.+?)\s*(?:想看|在看|看过)的(?:电影|影视|电视剧|剧集)", heading_text)
                if nick_m:
                    nick = nick_m.group(1).strip()
                    if nick and nick != "我":
                        self.nickname = nick[:60]
            if re.search(r"captcha|安全验证|异常请求|访问豆瓣的方式有点像机器人", text, re.I):
                raise DoubanRateLimitError("豆瓣要求验证，已停止同步；请稍后在豆瓣处理")
            containers = soup.select(".grid-view .item, .list-view .item") or soup.select(".item")
            count = 0
            for item in containers:
                a = (
                    item.select_one('.title a[href*="/subject/"]')
                    or item.select_one('.info a[href*="/subject/"]')
                    or next((el for el in item.select('a[href*="/subject/"]') if el.get_text(" ", strip=True)), None)
                )
                if not a:
                    continue
                match = re.search(r"/subject/(\d+)/", a.get("href", ""))
                if not match:
                    continue
                raw_title = a.get_text(" ", strip=True) or (a.get("title") or "").strip()
                if not raw_title:
                    img_alt = item.select_one("img[alt]")
                    if img_alt:
                        raw_title = (img_alt.get("alt") or "").strip()
                titles = [v.strip() for v in raw_title.split(" / ") if v.strip()]
                primary_title = titles[0] if titles else raw_title.strip()
                if not primary_title:
                    continue
                intro = item.select_one(".intro")
                year_m = re.search(r"(?<!\d)((?:19|20)\d{2})(?!\d)", intro.get_text() if intro else "")
                img = item.select_one(".pic img") or item.select_one('img[src*="doubanio.com"]')
                date_el = item.select_one(".date")
                items.setdefault(
                    match[1],
                    {
                        "subject_id": match[1],
                        "title": primary_title,
                        "year": int(year_m[1]) if year_m else None,
                        "cover": safe_cover_url(img.get("src", "")) if img else "",
                        "marked_date": date_el.get_text(strip=True) if date_el else "",
                    },
                )
                count += 1
            if not count and not (soup.select_one(".grid-view") or "还没有" in text or "尚未" in text):
                raise ValueError("无法读取豆瓣公开片单")
            next_link = soup.select_one('.next a[href], a[rel="next"][href]')
            if not next_link:
                break
            next_url = urljoin(url, next_link["href"])
            u = urlsplit(next_url)
            if u.scheme != "https" or u.netloc != "movie.douban.com" or f"/people/{quote(user_id)}/wish" not in unquote(
                u.path
            ):
                raise ValueError("豆瓣分页地址异常")
            url = next_url
            self.sleep(0.5)
        return list(items.values())
