"""Network and path helpers shared by the Douban / PanSou / Quark clients."""

from __future__ import annotations

import contextlib
import ipaddress
import os
import posixpath
import re
import socket
import ssl
import urllib.request
from urllib.parse import urlsplit

_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")
_COMMON_LOCAL_HTTP_PROXY_PORTS = (7897, 7890, 7891, 10809, 1080, 20171)


def compact_tls_context() -> ssl.SSLContext:
    """Avoid OpenSSL 3.5+ oversized PQ ClientHello timeouts on some CDN edges."""
    ctx = ssl.create_default_context()
    with contextlib.suppress(Exception):
        ctx.set_ecdh_curve("X25519")
    return ctx


def classify_resolved_ip(host: str) -> str:
    """Detect Clash/Surge Fake-IP (198.18.0.0/15) or DNS sinkhole (127.0.0.0/8, 0.0.0.0)."""
    if not host:
        return ""
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError:
        return "dns_error"
    saw_poison = False
    for info in infos:
        addr = info[4][0]
        try:
            ip_obj = ipaddress.ip_address(addr.split("%")[0])
            if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped:
                ip_obj = ip_obj.ipv4_mapped
        except ValueError:
            continue
        if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _FAKE_IP_NET:
            return "fake_ip"
        if ip_obj.is_loopback or ip_obj.is_unspecified:
            saw_poison = True
    return "poisoned" if saw_poison else ""


def _normalize_http_proxy_url(raw: str) -> str:
    val = (raw or "").strip()
    if not val:
        return ""
    if "://" not in val:
        val = "http://" + val
    u = urlsplit(val)
    if u.scheme in ("http", "https") and u.hostname and u.port:
        return f"{u.scheme}://{u.netloc}"
    return ""


def _probe_tcp_port(host: str, port: int, timeout: float = 0.12) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def discover_system_http_proxy(allow_port_probe: bool = False) -> str:
    """Return an HTTP proxy from env / system settings (used when DNS resolves to Fake-IP)."""
    try:
        sys_proxies = urllib.request.getproxies() or {}
    except Exception:
        sys_proxies = {}
    candidates = [
        sys_proxies.get("https", ""),
        sys_proxies.get("http", ""),
        sys_proxies.get("all", ""),
        os.environ.get("HTTPS_PROXY", ""),
        os.environ.get("https_proxy", ""),
        os.environ.get("HTTP_PROXY", ""),
        os.environ.get("http_proxy", ""),
        os.environ.get("ALL_PROXY", ""),
        os.environ.get("all_proxy", ""),  # noqa: SIM112 - lowercase env vars are common on Linux
    ]
    for raw in candidates:
        norm = _normalize_http_proxy_url(raw)
        if norm:
            return norm
    if allow_port_probe:
        probe_hosts = ["127.0.0.1"]
        if os.path.exists("/.dockerenv"):
            probe_hosts.append("host.docker.internal")
        for ph in probe_hosts:
            for port in _COMMON_LOCAL_HTTP_PROXY_PORTS:
                if _probe_tcp_port(ph, port):
                    return f"http://{ph}:{port}"
    return ""


def normalize_cloud_path(raw: str, default: str = "/Cue影音") -> str:
    val = str(raw if raw is not None else "").strip()
    if not val:
        val = default
    if "\\" in val or ".." in val.split("/"):
        raise ValueError("目标目录须为合法的绝对云盘路径")
    stripped = val.strip("/")
    return "/" if not stripped else posixpath.normpath("/" + stripped)


def safe_folder(title: str) -> str:
    return re.sub(r'[\x00-\x1f/\\:*?"<>|]', "_", str(title or "")).strip(" .")[:100] or "Untitled"


_TECH_CUT_RE = re.compile(
    r"(?i)(?:^|[\s._\-\[\]【】()]|(?<=[\u4e00-\u9fff]))(?:2160p|1080[pi]|720p|480p|UHD|ULTRAHD|Blu-?Ray|BDMV|BDRip|"
    r"WEB-?DL|WEBRip|HDTV|REMUX|HEVC|AVC|x264|x265|H\.?26[45]|Atmos|TrueHD|DTS(?:-HD)?|DDP?\d|DoVi|HDR\d*\+?|"
    r"120fps|60fps)(?![A-Za-z0-9])"
)
_BRACKET_MOD_RE = re.compile(
    r"[\[【][^\]】]*(?:字幕|音轨|国语|国英|粤语|双语|简繁|特效|帧率|高码|版本|杜比|HDR|原盘|BDMV|ISO|DIY|4ksj|cmct|"
    r"rarbg|dreamhd|parkhd|www\.|\.com|\.cn|\.net|\d+(?:\.\d+)?\s*[GM]B?)[^\]】]*[\]】]",
    re.I,
)


def clean_folder_title(title: str) -> str:
    """Turn a messy release/movie title into a clean folder name."""
    s = str(title or "").strip()
    if not s:
        return "Untitled"
    s = re.sub(r"\.(?:torrent|mkv|mp4|avi|iso|ts|m2ts)$", "", s, flags=re.I)
    s = re.sub(r"^\d{3,6}[\s._-]+(?=[A-Za-z\u4e00-\u9fff\[【])", "", s)
    s = _BRACKET_MOD_RE.sub(" ", s)
    if re.match(r"^[\[【][^\]】]+[\]】]", s):
        s = re.sub(r"^[\[【]([^\]】]+)[\]】]", r"\1 ", s, count=1)
    s = re.sub(r"[\[【][^\]】]*[\]】]", " ", s)
    m_tech = _TECH_CUT_RE.search(s)
    if m_tech and m_tech.start() > 0:
        s = s[: m_tech.start()]
    s = re.sub(r"(?<=[\u4e00-\u9fff])(?:4k|2160p|1080[pi]|uhd|bd)(?![A-Za-z0-9])", "", s, flags=re.I)
    s = re.sub(r"[._]+", " ", s)
    s = re.sub(r"-\d{4,6}$", "", s)
    s = re.sub(r"\s+", " ", s).strip(" ._-()[]")
    return s[:100] or str(title).strip()[:100] or "Untitled"
