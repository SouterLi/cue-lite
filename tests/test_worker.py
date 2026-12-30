from cue_lite import db
from cue_lite.db import Store
from cue_lite.quark import QuarkCapacityError
from cue_lite.worker import Worker


class FakeDouban:
    nickname = "测试用户"

    def __init__(self, items):
        self.items = items

    def fetch_wish(self, user_id):
        return self.items

    def close(self):
        pass


class FakePansou:
    def __init__(self, items):
        self.items = items
        self.queries = []

    def search(self, query):
        self.queries.append(query)
        return self.items

    def close(self):
        pass


class FakeQuark:
    def __init__(self):
        self.folders = []  # (name, path) inside root
        self.submitted = []
        self.statuses = {}  # remote_id -> status
        self.files = {}
        self.submit_error = None

    def ls(self, path):
        return [{"name": name, "is_dir": True, "size": 0, "path": p} for name, p in self.folders]

    def submit(self, share_url, folder):
        if self.submit_error:
            raise self.submit_error
        self.submitted.append((share_url, folder))
        task_id = f"task{len(self.submitted)}"
        self.statuses[task_id] = "downloading"
        return task_id

    def status_task(self, task):
        return {"status": self.statuses.get(task["remote_id"], "unknown"), "progress": 50.0}

    def media_files(self, folder):
        return self.files.get(folder, [])

    def close(self):
        pass


def _candidates():
    return [
        {
            "name": "沙丘2.2024.2160p.WEB-DL.BIG.mkv",
            "title": "沙丘2",
            "year": 2024,
            "resolution": 2160,
            "size": 40 * 1024**3,
            "share_url": "https://pan.quark.cn/s/big",
        },
        {
            "name": "沙丘2.2024.2160p.WEB-DL.SMALL.mkv",
            "title": "沙丘2",
            "year": 2024,
            "resolution": 2160,
            "size": 12 * 1024**3,
            "share_url": "https://pan.quark.cn/s/small",
        },
    ]


def make_worker(tmp_path, quark=None, pansou=None, douban=None):
    store = Store(tmp_path)
    store.set_setting("douban_user_id", "1234567")
    store.set_setting("quark_cookie", "__puus=test")
    quark = quark or FakeQuark()
    pansou = pansou or FakePansou(_candidates())
    douban = douban or FakeDouban([{"subject_id": "1", "title": "沙丘2", "year": 2024}])
    worker = Worker(
        store,
        douban_factory=lambda: douban,
        pansou_factory=lambda: pansou,
        quark_factory=lambda: quark,
        douban_interval=600,
    )
    return store, worker, quark, pansou


def test_douban_sync_adds_movies_not_in_sync_list(tmp_path):
    store, worker, _, _ = make_worker(tmp_path)
    worker.sync_douban(now=1000)
    movie = store.movie_by_subject("1")
    assert movie["title"] == "沙丘2"
    assert movie["in_sync"] == 0 and movie["state"] == db.IDLE
    assert store.get_setting("douban_nickname") == "测试用户"


def test_auto_sync_runs_every_ten_minutes(tmp_path):
    _, worker, _, _ = make_worker(tmp_path)
    calls = []
    original = worker.sync_douban

    def counting_sync(now=None):
        calls.append(now)
        return original(now=now)

    worker.sync_douban = counting_sync
    worker.step(now=10000)
    worker.step(now=10000 + 599)
    assert len(calls) == 1
    worker.step(now=10000 + 600)
    assert len(calls) == 2


def test_sync_movie_searches_and_transfers_then_completes(tmp_path):
    store, worker, quark, pansou = make_worker(tmp_path)
    worker.sync_douban(now=1000)
    movie = store.movie_by_subject("1")
    store.add_to_sync(movie["id"])

    worker.step(now=2000)
    movie = store.movie(movie["id"])
    assert movie["state"] == db.TRANSFERRING
    assert pansou.queries == ["沙丘2"]
    assert len(quark.submitted) == 1
    share_url, folder = quark.submitted[0]
    assert share_url == "https://pan.quark.cn/s/small"
    assert folder.startswith("/Cue影音/沙丘2 [")
    assert movie["quark_task_id"] == "task1"
    assert movie["resource_name"] == "沙丘2.2024.2160p.WEB-DL.SMALL.mkv"

    quark.statuses["task1"] = "finished"
    quark.files[folder] = ["/沙丘2/a.mkv"]
    worker.poll_transfers()
    movie = store.movie(movie["id"])
    assert movie["state"] == db.COMPLETED
    assert "已入库" in movie["message"]


def test_finished_without_media_files_is_not_completed(tmp_path):
    store, worker, quark, _ = make_worker(tmp_path)
    worker.sync_douban(now=1000)
    movie = store.movie_by_subject("1")
    store.add_to_sync(movie["id"])
    worker.step(now=2000)
    folder = quark.submitted[0][1]
    quark.statuses["task1"] = "finished"
    quark.files[folder] = []
    worker.poll_transfers()
    assert store.movie(movie["id"])["state"] == db.TRANSFERRING
    assert "验证" in store.movie(movie["id"])["message"]


def test_quota_error_marks_failed_and_retry_requeues(tmp_path):
    quark = FakeQuark()
    quark.submit_error = QuarkCapacityError("转存夸克分享失败：夸克网盘空间不足，请清理空间或扩容")
    store, worker, quark, _ = make_worker(tmp_path, quark=quark)
    worker.sync_douban(now=1000)
    movie = store.movie_by_subject("1")
    store.add_to_sync(movie["id"])
    worker.step(now=2000)
    movie = store.movie(movie["id"])
    assert movie["state"] == db.FAILED
    assert "夸克网盘空间不足" in movie["message"]

    # 清理空间后手动重试
    quark.submit_error = None
    store.retry(movie["id"])
    worker.step(now=3000)
    movie = store.movie(movie["id"])
    assert movie["state"] == db.TRANSFERRING
    assert len(quark.submitted) == 1


def test_quark_existing_resource_is_marked_exists_without_transfer(tmp_path):
    quark = FakeQuark()
    quark.folders = [("沙丘2 [a1b2c3d4]", "/Cue影音/沙丘2 [a1b2c3d4]")]
    store, worker, quark, pansou = make_worker(tmp_path, quark=quark)
    worker.sync_douban(now=1000)
    movie = store.movie_by_subject("1")
    store.add_to_sync(movie["id"])
    worker.step(now=2000)
    movie = store.movie(movie["id"])
    assert movie["state"] == db.EXISTS
    assert movie["quark_path"] == "/Cue影音/沙丘2 [a1b2c3d4]"
    assert pansou.queries == []
    assert quark.submitted == []


def test_no_resource_sets_next_retry(tmp_path):
    store, worker, _, _ = make_worker(tmp_path, pansou=FakePansou([]))
    worker.sync_douban(now=1000)
    movie = store.movie_by_subject("1")
    store.add_to_sync(movie["id"])
    worker.step(now=2000)
    movie = store.movie(movie["id"])
    assert movie["state"] == db.NO_RESOURCE
    assert movie["next_search_at"] == 2000 + 6 * 3600


def test_check_quark_updates_state(tmp_path):
    quark = FakeQuark()
    quark.folders = [("沙丘2 [a1b2c3d4]", "/Cue影音/沙丘2 [a1b2c3d4]")]
    store, worker, _, _ = make_worker(tmp_path, quark=quark)
    worker.sync_douban(now=1000)
    movie = store.movie_by_subject("1")
    res = worker.check_quark(movie["id"])
    assert res["found"] is True
    assert store.movie(movie["id"])["state"] == db.EXISTS

    quark.folders = []
    res = worker.check_quark(movie["id"])
    assert res["found"] is False
    assert store.movie(movie["id"])["state"] == db.IDLE


def test_missing_quark_keeps_movie_queued(tmp_path):
    store = Store(tmp_path)
    store.set_setting("douban_user_id", "1234567")
    worker = Worker(store, douban_factory=lambda: FakeDouban([]), pansou_factory=lambda: FakePansou([]))
    store.upsert_douban([{"subject_id": "1", "title": "沙丘2", "year": 2024}])
    movie = store.movie_by_subject("1")
    store.add_to_sync(movie["id"])
    worker.step(now=2000)
    movie = store.movie(movie["id"])
    assert movie["state"] == db.QUEUED
    assert "夸克" in movie["message"]
