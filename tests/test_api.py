from fastapi.testclient import TestClient

from cue_lite.app import create_app


def app(tmp_path):
    application = create_app(tmp_path, start_worker=False)
    return TestClient(application), application.state.store


def test_index_and_health(tmp_path):
    c, _ = app(tmp_path)
    assert c.get("/healthz").json()["ok"] is True
    html = c.get("/").text
    assert "Cue Lite" in html
    assert c.get("/static/app.js").status_code == 200
    assert c.get("/static/style.css").status_code == 200


def test_state_and_settings(tmp_path):
    c, _ = app(tmp_path)
    state = c.get("/api/state").json()
    assert state["movies"] == []
    assert state["settings"]["root_dir"] == "/Cue影音"

    res = c.post(
        "/api/settings",
        json={"douban": "https://www.douban.com/people/1234567/", "root_dir": "/Movies", "pansou_url": "http://pansou:8888"},
    )
    assert res.status_code == 200
    settings = res.json()["settings"]
    assert settings["douban_user_id"] == "1234567"
    assert settings["root_dir"] == "/Movies"

    bad = c.post("/api/settings", json={"douban": "https://example.com/people/123"})
    assert bad.status_code == 400


def test_movie_actions(tmp_path):
    c, store = app(tmp_path)
    store.upsert_douban([{"subject_id": "1", "title": "沙丘2", "year": 2024}])
    movie = store.movie_by_subject("1")

    added = c.post(f"/api/movies/{movie['id']}/sync").json()
    assert added["in_sync"] is True and added["state"] == "queued"

    store.update_movie(movie["id"], state="failed", message="夸克网盘空间不足")
    retried = c.post(f"/api/movies/{movie['id']}/retry").json()
    assert retried["state"] == "queued"

    removed = c.delete(f"/api/movies/{movie['id']}/sync").json()
    assert removed["in_sync"] is False and removed["state"] == "idle"

    assert c.post("/api/movies/9999/retry").status_code == 404
    assert c.post("/api/movies/9999/check-quark").status_code == 400


def test_movies_sync_all_adds_only_missing_ones(tmp_path):
    c, store = app(tmp_path)
    store.upsert_douban(
        [
            {"subject_id": "1", "title": "沙丘2", "year": 2024},
            {"subject_id": "2", "title": "奥本海默", "year": 2023},
            {"subject_id": "3", "title": "已有片"},
        ]
    )
    by_title = {m["title"]: m for m in store.movies()}
    store.update_movie(by_title["已有片"]["id"], state="exists")

    res = c.post("/api/movies/sync-all").json()
    assert res == {"ok": True, "count": 2}
    movies = {m["title"]: m for m in store.movies()}
    assert bool(movies["沙丘2"]["in_sync"]) and movies["沙丘2"]["state"] == "queued"
    assert bool(movies["奥本海默"]["in_sync"])
    assert not movies["已有片"]["in_sync"]

    # 返回的影片数据带 quark_checked_at，前端据此判断是否都已查过夸克
    state = c.get("/api/state").json()
    assert "quark_checked_at" in state["movies"][0]


def test_changing_root_dir_resets_quark_checks(tmp_path):
    c, store = app(tmp_path)
    store.upsert_douban([{"subject_id": "1", "title": "沙丘2"}])
    movie = store.movie_by_subject("1")
    store.update_movie(movie["id"], state="exists", quark_path="/Cue影音/沙丘2 [x]", quark_checked_at=123)

    # 根目录没变：不清空
    c.post("/api/settings", json={"root_dir": "/Cue影音"})
    assert store.movie(movie["id"])["state"] == "exists"

    c.post("/api/settings", json={"root_dir": "/Movies"})
    movie = store.movie(movie["id"])
    assert movie["state"] == "idle" and movie["quark_checked_at"] == 0 and movie["quark_path"] == ""


def test_check_quark_requires_binding(tmp_path):
    c, store = app(tmp_path)
    store.upsert_douban([{"subject_id": "1", "title": "沙丘2"}])
    movie = store.movie_by_subject("1")
    res = c.post(f"/api/movies/{movie['id']}/check-quark")
    assert res.status_code == 400
    assert "夸克" in res.json()["detail"]


def test_douban_sync_requires_user_id(tmp_path):
    c, _ = app(tmp_path)
    res = c.post("/api/douban/sync")
    assert res.status_code == 400
    assert "豆瓣" in res.json()["detail"]


def test_douban_sync_maps_douban_404_to_400(tmp_path, monkeypatch):
    import httpx

    from cue_lite.douban import DoubanSource

    c, store = app(tmp_path)
    store.set_setting("douban_user_id", "1234567")

    def handler(request):
        return httpx.Response(404, text="not found")

    def factory():
        return DoubanSource(http=httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda _: None)

    monkeypatch.setattr("cue_lite.worker.DoubanSource", factory)
    res = c.post("/api/douban/sync")
    assert res.status_code == 400
    assert "不存在" in res.json()["detail"] or "未公开" in res.json()["detail"]


def test_manual_search_and_transfer(tmp_path, monkeypatch):


    c, store = app(tmp_path)
    store.set_setting("quark_cookie", "__puus=test")

    class FakePansou:
        def search(self, query):
            return [
                {"name": "沙丘2.1080p.mkv", "title": "沙丘2", "resolution": 1080, "size": 10, "share_url": "https://pan.quark.cn/s/a"},
                {"name": "沙丘2.4K.mkv", "title": "沙丘2", "resolution": 2160, "size": 20, "share_url": "https://pan.quark.cn/s/b"},
            ]

        def close(self):
            pass

    class FakeQuark:
        def submit(self, share_url, folder):
            self.submitted = (share_url, folder)
            return "task1"

        def close(self):
            pass

    quark = FakeQuark()
    application = c.app
    application.state.worker._pansou_factory = lambda: FakePansou()
    real_quark = application.state.worker._quark
    application.state.worker._quark = lambda: quark

    assert c.post("/api/search", json={"query": "  "}).status_code == 400
    res = c.post("/api/search", json={"query": "沙丘2"})
    assert res.status_code == 200
    body = res.json()
    assert body["query"] == "沙丘2"
    assert [r["name"] for r in body["results"]] == ["沙丘2.4K.mkv", "沙丘2.1080p.mkv"]

    res = c.post(
        "/api/search/transfer",
        json={"share_url": "https://pan.quark.cn/s/b", "name": "沙丘2.4K.mkv", "title": "沙丘2"},
    )
    assert res.status_code == 200
    task = res.json()
    assert task["state"] == "transferring"
    assert "share_url" not in task
    assert quark.submitted[0] == "https://pan.quark.cn/s/b"

    state = c.get("/api/state").json()
    assert [t["id"] for t in state["manual_tasks"]] == [task["id"]]

    # 未绑定夸克时返回 400
    application.state.worker._quark = real_quark
    store.set_setting("quark_cookie", "")
    bad = c.post("/api/search/transfer", json={"share_url": "https://pan.quark.cn/s/c", "name": "x"})
    assert bad.status_code == 400
    assert "绑定夸克" in bad.json()["detail"]


def test_quark_recheck_resets_checks(tmp_path):
    c, store = app(tmp_path)
    store.upsert_douban([{"subject_id": "1", "title": "沙丘2"}, {"subject_id": "2", "title": "空文件夹片"}])
    by_title = {m["title"]: m for m in store.movies()}
    store.update_movie(by_title["沙丘2"]["id"], state="exists", quark_path="/Cue影音/沙丘2 [x]", quark_checked_at=123)
    store.update_movie(by_title["空文件夹片"]["id"], quark_checked_at=123)

    bad = c.post("/api/quark/recheck")
    assert bad.status_code == 400
    assert "绑定夸克" in bad.json()["detail"]

    store.set_setting("quark_cookie", "__puus=test")
    worker = c.app.state.worker
    worker._last_auto_check = 999999
    assert c.post("/api/quark/recheck").json() == {"ok": True}
    by_title = {m["title"]: m for m in store.movies()}
    assert by_title["沙丘2"]["state"] == "idle" and by_title["沙丘2"]["quark_checked_at"] == 0
    assert by_title["沙丘2"]["quark_path"] == ""
    assert by_title["空文件夹片"]["quark_checked_at"] == 0
    assert worker._last_auto_check == 0
