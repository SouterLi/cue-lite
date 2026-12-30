import httpx

from cue_lite.pansou import PansouClient


def test_pansou_search_parses_quark_results():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/search"
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "merged_by_type": {
                        "quark": [
                            {
                                "url": "https://pan.quark.cn/s/abc123",
                                "password": "8888",
                                "note": "沙丘2.2024.2160p.WEB-DL.H265.mkv",
                            },
                            {"url": "https://pan.quark.cn/s/abc123", "password": "8888", "note": "重复"},
                            {"url": "https://example.com/not-quark", "note": "忽略"},
                        ]
                    }
                },
            },
        )

    client = PansouClient("http://pansou:8888", http=httpx.Client(transport=httpx.MockTransport(handler)))
    items = client.search("沙丘2")
    assert len(items) == 1
    item = items[0]
    assert item["share_url"] == "https://pan.quark.cn/s/abc123?pwd=8888"
    assert item["resolution"] == 2160
    assert item["year"] == 2024


def test_pansou_search_supports_top_level_merged_by_type():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"merged_by_type": {"quark": [{"url": "https://pan.quark.cn/s/xyz", "note": "沙丘2 1080p"}]}},
        )

    client = PansouClient("http://pansou:8888", http=httpx.Client(transport=httpx.MockTransport(handler)))
    items = client.search("沙丘2")
    assert len(items) == 1
    assert items[0]["resolution"] == 1080


def test_pansou_error_code_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 500, "message": "boom"})

    client = PansouClient("http://pansou:8888", http=httpx.Client(transport=httpx.MockTransport(handler)))
    try:
        client.search("x")
        raise AssertionError("expected ValueError")
    except ValueError as exc:
        assert "PanSou 搜索失败" in str(exc)
