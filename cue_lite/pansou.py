"""PanSou-backed search for Quark share links."""

from __future__ import annotations

import json

import httpx

from .netutil import compact_tls_context
from .release import parse_release, parse_size

_TLS_CTX = compact_tls_context()


class PansouClient:
    """Queries a self-hosted PanSou instance and returns Quark share resources."""

    def __init__(self, url: str, token: str = "", http: httpx.Client | None = None):
        self.url = str(url or "").strip().rstrip("/")
        self.token = str(token or "").strip()
        self.http = http or httpx.Client(verify=_TLS_CTX, timeout=httpx.Timeout(45.0, connect=8.0), trust_env=False)

    def close(self):
        self.http.close()

    def _search_payload(self, query: str) -> dict:
        if not self.url:
            raise ValueError("PanSou 地址未配置")
        headers = {"Accept": "application/json, text/plain, */*"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        try:
            resp = self.http.post(
                self.url + "/api/search",
                json={"kw": query, "cloud_types": ["quark"], "res": "merge"},
                headers=headers,
            )
            if resp.status_code == 401:
                raise ValueError("PanSou 访问令牌无效或已过期")
            resp.raise_for_status()
            data = resp.json()
        except httpx.HTTPError:
            raise ValueError("PanSou 搜索服务暂不可用，请检查容器地址与网络") from None
        except json.JSONDecodeError:
            raise ValueError("PanSou 返回格式异常，请检查服务版本") from None
        if not isinstance(data, dict):
            raise ValueError("PanSou 返回格式异常")
        code = data.get("code")
        if code not in (None, 0, "0", 200, "200"):
            message = str(data.get("message") or data.get("error") or "").strip()
            raise ValueError(f"PanSou 搜索失败：{message or code}")
        return data

    @staticmethod
    def _payload(data: dict) -> dict:
        nested = data.get("data")
        return nested if isinstance(nested, dict) else data

    @classmethod
    def _raw_items(cls, data: dict) -> list[dict]:
        payload = cls._payload(data)
        merged = payload.get("merged_by_type")
        if isinstance(merged, dict) and isinstance(merged.get("quark"), list):
            return [item for item in merged["quark"] if isinstance(item, dict)]
        out: list[dict] = []
        for row in payload.get("results") or []:
            if not isinstance(row, dict):
                continue
            for link in row.get("links") or []:
                if isinstance(link, dict) and link.get("type") == "quark":
                    merged_link = dict(link)
                    merged_link.setdefault("note", link.get("work_title") or row.get("title") or "")
                    out.append(merged_link)
        return out

    def search(self, query: str) -> list[dict]:
        data = self._search_payload(query)
        seen: set[str] = set()
        result: list[dict] = []
        for item in self._raw_items(data):
            share_url = str(item.get("url") or "").strip()
            if not share_url or "quark.cn" not in share_url:
                continue
            password = str(item.get("password") or "").strip()
            if password and "pwd=" not in share_url:
                share_url = f"{share_url}{'&' if '?' in share_url else '?'}pwd={password}"
            if share_url in seen:
                continue
            seen.add(share_url)
            note = str(item.get("note") or item.get("work_title") or item.get("title") or "").strip()
            parsed = parse_release(note) if note else {}
            title = str(parsed.get("title") or note or query).strip()
            result.append(
                {
                    "title": title,
                    "name": note or title,
                    "year": parsed.get("year"),
                    "resolution": int(parsed.get("resolution") or 0),
                    "size": parse_size(note),
                    "share_url": share_url,
                    "passcode": password,
                }
            )
            if len(result) >= 200:
                break
        return result
