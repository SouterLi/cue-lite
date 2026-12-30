import httpx

from cue_lite import quark
from cue_lite.quark import QuarkCapacityError, QuarkDirect


def _ok(data):
    return {"status": 200, "code": 0, "success": True, "data": data}


def test_parse_and_normalize_share_url():
    assert quark.parse_share_url("https://pan.quark.cn/s/abcdef?pwd=1234") == ("abcdef", "1234", "0")
    assert quark.parse_share_url("https://pan.quark.cn/s/abcdef") == ("abcdef", "", "0")
    assert quark.with_passcode("https://pan.quark.cn/s/abcdef", "1234") == "https://pan.quark.cn/s/abcdef?pwd=1234"


def test_submit_share_and_poll_status():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        url = str(request.url)
        if "file/info/path_list" in url:
            return httpx.Response(200, json=_ok([{"fid": "555"}]))
        if "share/sharepage/token" in url:
            return httpx.Response(200, json=_ok({"stoken": "stoken1"}))
        if "share/sharepage/detail" in url:
            return httpx.Response(
                200,
                json=_ok({"list": [{"fid": "sf1", "share_fid_token": "token1", "file_name": "a.mkv", "dir": False}]}),
            )
        if "share/sharepage/save" in url:
            return httpx.Response(200, json=_ok({"task_id": "task123"}))
        if "/clouddrive/task" in url:
            return httpx.Response(200, json=_ok({"status": 2}))
        raise AssertionError(url)

    client = httpx.Client(transport=httpx.MockTransport(handler), headers={"Cookie": "__puus=abc"})
    direct = QuarkDirect({"cookie": "__puus=abc"}, http=client)
    assert direct.submit("https://pan.quark.cn/s/abcdef?pwd=1234", "/Cue影音") == "task123"
    assert direct.status_task({"remote_id": "task123", "folder": "/Cue影音"})["status"] == "finished"


def test_capacity_error_raises_dedicated_exception():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": 200, "code": 32003, "success": False, "message": "capacity"})

    client = httpx.Client(transport=httpx.MockTransport(handler), headers={"Cookie": "__puus=abc"})
    direct = QuarkDirect({"cookie": "__puus=abc"}, http=client)
    try:
        direct.status_task({"remote_id": "t1", "folder": "/Cue影音"})
        raise AssertionError("expected QuarkCapacityError")
    except QuarkCapacityError as exc:
        assert "夸克网盘空间不足" in str(exc)


def test_ls_lists_folders_and_files():
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "file/info/path_list" in url:
            return httpx.Response(200, json=_ok([{"fid": "555"}]))
        if "file/sort" in url:
            return httpx.Response(
                200,
                json=_ok(
                    {
                        "list": [
                            {"file_name": "沙丘2 [a1b2c3d4]", "fid": "d1", "dir": True, "size": 0},
                            {"file_name": "readme.txt", "fid": "f1", "dir": False, "size": 10},
                        ]
                    }
                ),
            )
        raise AssertionError(url)

    client = httpx.Client(transport=httpx.MockTransport(handler), headers={"Cookie": "__puus=abc"})
    direct = QuarkDirect({"cookie": "__puus=abc"}, http=client)
    items = direct.ls("/Cue影音")
    assert [i["name"] for i in items] == ["沙丘2 [a1b2c3d4]", "readme.txt"]
    assert items[0]["path"] == "/Cue影音/沙丘2 [a1b2c3d4]" and items[0]["is_dir"] is True


def test_ls_missing_dir_raises_not_found():
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "file/info/path_list" in url:
            return httpx.Response(200, json=_ok([]))
        raise AssertionError(url)

    client = httpx.Client(transport=httpx.MockTransport(handler), headers={"Cookie": "__puus=abc"})
    direct = QuarkDirect({"cookie": "__puus=abc"}, http=client)
    try:
        direct.ls("/不存在的目录")
        raise AssertionError("expected QuarkNotFoundError")
    except quark.QuarkNotFoundError as exc:
        assert "找不到目录" in str(exc)


def test_quark_tls_context_does_not_pin_x25519(monkeypatch):
    # pan.quark.cn 拒绝 X25519 固定握手（TLSV1_ALERT_INTERNAL_ERROR），夸克请求必须用 OpenSSL 默认上下文
    import importlib
    import ssl

    pinned: list[str] = []
    real_set_curve = ssl.SSLContext.set_ecdh_curve

    def spy(self, curve):
        pinned.append(curve)
        return real_set_curve(self, curve)

    monkeypatch.setattr(ssl.SSLContext, "set_ecdh_curve", spy)
    importlib.reload(quark)
    assert pinned == []
    monkeypatch.undo()
    importlib.reload(quark)
