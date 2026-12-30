"""FastAPI application: JSON API and the single-page UI."""

from __future__ import annotations

import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import __version__
from .db import Store, default_data_dir
from .douban import extract_douban_user_id
from .netutil import normalize_cloud_path
from .quark import QuarkDirect, qr_poll, qr_start
from .worker import Worker

STATIC_DIR = Path(__file__).parent / "static"


class SettingsBody(BaseModel):
    douban: str | None = None
    pansou_url: str | None = None
    pansou_token: str | None = None
    root_dir: str | None = None


class QrPollBody(BaseModel):
    token: str


class CookieBody(BaseModel):
    cookie: str


class SearchBody(BaseModel):
    query: str


class ManualTransferBody(BaseModel):
    share_url: str
    name: str = ""
    title: str = ""
    passcode: str = ""


def _manual_json(t: dict) -> dict:
    return {
        "id": t["id"],
        "title": t["title"],
        "name": t["name"],
        "folder": t["folder"],
        "state": t["state"],
        "message": t["message"],
        "created": t["created"],
        "updated": t["updated"],
    }


def _movie_json(m: dict) -> dict:
    return {
        "id": m["id"],
        "subject_id": m["subject_id"],
        "title": m["title"],
        "year": m["year"],
        "in_sync": bool(m["in_sync"]),
        "state": m["state"],
        "message": m["message"],
        "resource_name": m["resource_name"],
        "resource_size": m["resource_size"],
        "resource_resolution": m["resource_resolution"],
        "folder": m["folder"],
        "quark_path": m["quark_path"],
        "quark_checked_at": m["quark_checked_at"],
        "last_search": m["last_search"],
        "marked_date": m["marked_date"],
    }


def _float_setting(store: Store, key: str) -> float:
    try:
        return float(store.get_setting(key, "0") or 0)
    except ValueError:
        return 0.0


def _state(store: Store, worker: Worker) -> dict:
    return {
        "version": __version__,
        "settings": {
            "douban_user_id": store.get_setting("douban_user_id"),
            "douban_nickname": store.get_setting("douban_nickname"),
            "douban_last_sync": _float_setting(store, "douban_last_sync"),
            "douban_last_message": store.get_setting("douban_last_message"),
            "douban_syncing": bool(worker.douban_syncing),
            "quark_bound": bool(store.get_setting("quark_cookie")),
            "quark_account": store.get_setting("quark_account"),
            "root_dir": store.root_dir(),
            "pansou_url": store.pansou_url(),
            "pansou_token_set": bool(store.get_setting("pansou_token")),
        },
        "movies": [_movie_json(m) for m in store.movies()],
        "manual_tasks": [_manual_json(t) for t in store.manual_tasks()],
    }


def create_app(data_dir: str | None = None, start_worker: bool = True) -> FastAPI:
    store = Store(data_dir or default_data_dir())
    worker = Worker(store)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if start_worker:
            worker.start()
        try:
            yield
        finally:
            worker.stop()

    app = FastAPI(title="Cue Lite", lifespan=lifespan)
    app.state.store = store
    app.state.worker = worker

    @app.exception_handler(ValueError)
    async def _value_error(_request, exc: ValueError):
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @app.get("/healthz")
    def healthz():
        return {"ok": True, "version": __version__}

    @app.get("/")
    def index():
        return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/api/state")
    def api_state():
        return _state(store, worker)

    @app.post("/api/settings")
    def api_settings(body: SettingsBody):
        if body.douban is not None:
            raw = body.douban.strip()
            if raw:
                uid = extract_douban_user_id(raw)
                store.set_setting("douban_user_id", uid)
                store.delete_setting("douban_backoff_until")
            else:
                store.delete_setting("douban_user_id")
                store.delete_setting("douban_nickname")
                store.delete_setting("douban_last_message")
        if body.pansou_url is not None:
            store.set_setting("pansou_url", body.pansou_url.strip())
        if body.pansou_token is not None:
            store.set_setting("pansou_token", body.pansou_token.strip())
        if body.root_dir is not None and body.root_dir.strip():
            new_root = normalize_cloud_path(body.root_dir.strip())
            if new_root != store.root_dir():
                store.set_setting("root_dir", new_root)
                store.reset_quark_check()
        worker.wake()
        return _state(store, worker)

    @app.post("/api/quark/recheck")
    def api_quark_recheck():
        if not store.get_setting("quark_cookie"):
            raise ValueError("请先在设置里绑定夸克网盘")
        store.reset_quark_check()
        worker._last_auto_check = 0
        worker.wake()
        return {"ok": True}

    @app.post("/api/douban/sync")
    def api_douban_sync():
        worker._last_douban_attempt = time.time()
        result = worker.sync_douban()
        worker.wake()
        return result

    @app.post("/api/search")
    def api_search(body: SearchBody):
        query = body.query.strip()
        if not query:
            raise ValueError("请输入要搜索的资源名")
        return {"query": query, "results": worker.search_resources(query)}

    @app.post("/api/search/transfer")
    def api_search_transfer(body: ManualTransferBody):
        task = worker.transfer_manual(body.share_url, body.name, body.title, body.passcode)
        worker.wake()
        return _manual_json(task)

    @app.post("/api/movies/sync-all")
    def api_movies_sync_all():
        count = store.add_all_to_sync()
        worker.wake()
        return {"ok": True, "count": count}

    @app.post("/api/movies/{movie_id}/sync")
    def api_movie_sync(movie_id: int):
        movie = store.add_to_sync(movie_id)
        if not movie:
            raise HTTPException(status_code=404, detail="影片不存在")
        worker.wake()
        return _movie_json(movie)

    @app.delete("/api/movies/{movie_id}/sync")
    def api_movie_unsync(movie_id: int):
        movie = store.remove_from_sync(movie_id)
        if not movie:
            raise HTTPException(status_code=404, detail="影片不存在")
        worker.wake()
        return _movie_json(movie)

    @app.post("/api/movies/{movie_id}/retry")
    def api_movie_retry(movie_id: int):
        if not store.movie(movie_id):
            raise HTTPException(status_code=404, detail="影片不存在")
        movie = store.retry(movie_id)
        worker.wake()
        return _movie_json(movie)

    @app.post("/api/movies/{movie_id}/check-quark")
    def api_movie_check_quark(movie_id: int):
        result = worker.check_quark(movie_id)
        return {**result, "movie": _movie_json(store.movie(movie_id))}

    @app.post("/api/quark/qr/start")
    def api_quark_qr_start():
        return qr_start()

    @app.post("/api/quark/qr/poll")
    def api_quark_qr_poll(body: QrPollBody):
        res = qr_poll(body.token)
        if res.get("state") == "confirmed":
            store.set_setting("quark_cookie", res["cookie"])
            store.set_setting("quark_account", res["account"])
            store.set_setting("quark_uid", res.get("user_id", ""))
            store.reset_quark_check()
            worker.wake()
            return {"state": "confirmed", "account": res["account"]}
        return res

    @app.post("/api/quark/cookie")
    def api_quark_cookie(body: CookieBody):
        cookie = body.cookie.strip()
        if not cookie:
            raise ValueError("Cookie 不能为空")
        direct = QuarkDirect({"cookie": cookie})
        try:
            info = direct.user_info()
        finally:
            direct.close()
        store.set_setting("quark_cookie", cookie)
        store.set_setting("quark_account", info["account"])
        store.set_setting("quark_uid", info.get("uid", ""))
        store.reset_quark_check()
        worker.wake()
        return {"ok": True, "account": info["account"]}

    @app.post("/api/quark/logout")
    def api_quark_logout():
        store.delete_setting("quark_cookie")
        store.delete_setting("quark_account")
        store.delete_setting("quark_uid")
        return {"ok": True}

    return app
