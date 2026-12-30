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
