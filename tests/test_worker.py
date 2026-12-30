import time

import pytest

from cue_lite import db
from cue_lite.db import Store
from cue_lite.quark import QuarkCapacityError, QuarkNotFoundError
from cue_lite.worker import TRANSFER_TIMEOUT, Worker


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
        self.ls_error = None

    def ls(self, path):
        if self.ls_error:
            raise self.ls_error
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
    worker.poll_transfers(now=2030)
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
    worker.poll_transfers(now=2030)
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
    quark.files["/Cue影音/沙丘2 [a1b2c3d4]"] = ["沙丘2.mkv"]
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
    quark.files["/Cue影音/沙丘2 [a1b2c3d4]"] = ["沙丘2.mkv"]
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


def test_no_resource_is_retried_automatically_when_due(tmp_path):
    pansou = FakePansou([])
    store, worker, _, _ = make_worker(tmp_path, pansou=pansou)
    worker.sync_douban(now=1000)
    movie = store.movie_by_subject("1")
    store.add_to_sync(movie["id"])
    worker.step(now=2000)
    assert store.movie(movie["id"])["state"] == db.NO_RESOURCE
    assert len(pansou.queries) == 1

    # 到期前不重新搜索
    worker.process_queue(now=2000 + 6 * 3600 - 1)
    assert store.movie(movie["id"])["state"] == db.NO_RESOURCE
    assert len(pansou.queries) == 1

    # 到期后自动重新搜索
    worker.process_queue(now=2000 + 6 * 3600)
    assert len(pansou.queries) == 2
    assert store.movie(movie["id"])["state"] == db.NO_RESOURCE


def test_no_resource_retry_can_complete(tmp_path):
    pansou = FakePansou([])
    store, worker, quark, _ = make_worker(tmp_path, pansou=pansou)
    worker.sync_douban(now=1000)
    movie = store.movie_by_subject("1")
    store.add_to_sync(movie["id"])
    worker.step(now=2000)
    assert store.movie(movie["id"])["state"] == db.NO_RESOURCE

    pansou.items = _candidates()
    worker.process_queue(now=2000 + 6 * 3600)
    assert store.movie(movie["id"])["state"] == db.TRANSFERRING
    assert len(quark.submitted) == 1


def test_quark_network_error_in_queue_requeues_instead_of_searching(tmp_path):
    quark = FakeQuark()
    quark.ls_error = ValueError("夸克网盘连接失败，请检查网络后重试")
    store, worker, quark, pansou = make_worker(tmp_path, quark=quark)
    worker.sync_douban(now=1000)
    movie = store.movie_by_subject("1")
    store.add_to_sync(movie["id"])
    worker.step(now=2000)
    movie = store.movie(movie["id"])
    assert movie["state"] == db.QUEUED
    assert movie["next_search_at"] == 2000 + 30 * 60
    assert pansou.queries == []
    assert quark.submitted == []


def test_check_quark_network_error_keeps_state(tmp_path):
    quark = FakeQuark()
    quark.folders = [("沙丘2 [a1b2c3d4]", "/Cue影音/沙丘2 [a1b2c3d4]")]
    quark.files["/Cue影音/沙丘2 [a1b2c3d4]"] = ["沙丘2.mkv"]
    store, worker, _, _ = make_worker(tmp_path, quark=quark)
    worker.sync_douban(now=1000)
    movie = store.movie_by_subject("1")
    worker.check_quark(movie["id"])
    assert store.movie(movie["id"])["state"] == db.EXISTS

    quark.folders = []
    quark.ls_error = ValueError("夸克网盘连接失败，请检查网络后重试")
    with pytest.raises(ValueError, match="连接失败"):
        worker.check_quark(movie["id"])
    assert store.movie(movie["id"])["state"] == db.EXISTS


def test_check_quark_missing_root_dir_is_treated_as_empty(tmp_path):
    quark = FakeQuark()
    quark.ls_error = QuarkNotFoundError("夸克网盘中找不到目录 /Cue影音")
    store, worker, _, _ = make_worker(tmp_path, quark=quark)
    worker.sync_douban(now=1000)
    movie = store.movie_by_subject("1")
    res = worker.check_quark(movie["id"])
    assert res["found"] is False


def test_check_quark_does_not_override_transferring_state(tmp_path):
    quark = FakeQuark()
    store, worker, _, _ = make_worker(tmp_path, quark=quark)
    worker.sync_douban(now=1000)
    movie = store.movie_by_subject("1")

    quark.files["/Cue影音/沙丘2 [a1b2c3d4]"] = ["沙丘2.mkv"]

    def ls_and_flip(_path):
        # 模拟：列目录期间后台 worker 已把影片推进到 transferring
        store.update_movie(movie["id"], state=db.TRANSFERRING, quark_task_id="taskX")
        return [{"name": "沙丘2 [a1b2c3d4]", "is_dir": True, "size": 0, "path": "/Cue影音/沙丘2 [a1b2c3d4]"}]

    quark.ls = ls_and_flip
    res = worker.check_quark(movie["id"])
    assert res["found"] is True
    updated = store.movie(movie["id"])
    assert updated["state"] == db.TRANSFERRING
    assert updated["quark_path"] == "/Cue影音/沙丘2 [a1b2c3d4]"


def test_transfer_without_task_id_fails_after_grace(tmp_path):
    store, worker, _, _ = make_worker(tmp_path)
    worker.sync_douban(now=1000)
    movie = store.movie_by_subject("1")
    store.add_to_sync(movie["id"])
    # 模拟置为 transferring 之后、submit 成功之前进程崩溃
    store.update_movie(
        movie["id"], state=db.TRANSFERRING, folder="/Cue影音/沙丘2 [x]", quark_task_id="", transfer_at=1000
    )
    worker.poll_transfers(now=1000 + 60)
    assert store.movie(movie["id"])["state"] == db.TRANSFERRING
    worker.poll_transfers(now=1000 + 180)
    movie = store.movie(movie["id"])
    assert movie["state"] == db.FAILED
    assert "可重试" in movie["message"] or "重试" in movie["message"]


def test_transfer_times_out_when_stuck_downloading(tmp_path):
    store, worker, quark, _ = make_worker(tmp_path)
    worker.sync_douban(now=1000)
    movie = store.movie_by_subject("1")
    store.add_to_sync(movie["id"])
    worker.step(now=2000)
    quark.statuses["task1"] = "downloading"
    worker.poll_transfers(now=2000 + 60)
    assert store.movie(movie["id"])["state"] == db.TRANSFERRING
    worker.poll_transfers(now=2000 + TRANSFER_TIMEOUT + 1)
    movie = store.movie(movie["id"])
    assert movie["state"] == db.FAILED
    assert "超时" in movie["message"]


def test_auto_check_marks_existing_and_checked_in_one_listing(tmp_path):
    quark = FakeQuark()
    quark.folders = [("沙丘2 [a1b2c3d4]", "/Cue影音/沙丘2 [a1b2c3d4]")]
    quark.files["/Cue影音/沙丘2 [a1b2c3d4]"] = ["沙丘2.mkv"]
    douban = FakeDouban(
        [
            {"subject_id": "1", "title": "沙丘2", "year": 2024},
            {"subject_id": "2", "title": "奥本海默", "year": 2023},
        ]
    )
    store, worker, quark, pansou = make_worker(tmp_path, quark=quark, douban=douban)
    worker.sync_douban(now=1000)
    listing_calls = []
    original_ls = quark.ls

    def counting_ls(path):
        listing_calls.append(path)
        return original_ls(path)

    quark.ls = counting_ls
    worker.step(now=2000)

    by_title = {m["title"]: m for m in store.movies()}
    assert by_title["沙丘2"]["state"] == db.EXISTS
    assert by_title["沙丘2"]["quark_path"] == "/Cue影音/沙丘2 [a1b2c3d4]"
    assert by_title["沙丘2"]["quark_checked_at"] == 2000
    assert by_title["奥本海默"]["state"] == db.IDLE
    assert by_title["奥本海默"]["quark_checked_at"] == 2000
    assert len(listing_calls) == 1
    assert pansou.queries == []
    assert quark.submitted == []
    # 已全部确认过，后续不再请求夸克
    worker.step(now=5000)
    assert len(listing_calls) == 1


def test_auto_check_skips_when_quark_unbound(tmp_path):
    store = Store(tmp_path)
    store.set_setting("douban_user_id", "1234567")
    worker = Worker(store, douban_factory=lambda: FakeDouban([]), pansou_factory=lambda: FakePansou([]))
    store.upsert_douban([{"subject_id": "1", "title": "沙丘2"}])
    worker.step(now=2000)
    movie = store.movie_by_subject("1")
    assert movie["state"] == db.IDLE
    assert movie["quark_checked_at"] == 0


def test_auto_check_retries_after_failure(tmp_path):
    quark = FakeQuark()
    quark.ls_error = ValueError("夸克网盘连接失败，请检查网络后重试")
    store, worker, quark, _ = make_worker(tmp_path, quark=quark)
    worker.sync_douban(now=1000)
    worker.step(now=2000)
    movie = store.movie_by_subject("1")
    assert movie["state"] == db.IDLE and movie["quark_checked_at"] == 0

    # 60 秒内不重试
    calls = []

    def ls_ok(path):
        calls.append(path)
        return [{"name": "沙丘2 [a1b2c3d4]", "is_dir": True, "size": 0, "path": "/Cue影音/沙丘2 [a1b2c3d4]"}]

    quark.ls_error = None
    quark.ls = ls_ok
    quark.files["/Cue影音/沙丘2 [a1b2c3d4]"] = ["沙丘2.mkv"]
    worker.step(now=2030)
    assert calls == []
    worker.step(now=2060)
    assert len(calls) == 1
    assert store.movie(movie["id"])["state"] == db.EXISTS


def test_auto_check_does_not_touch_sync_list_movies(tmp_path):
    quark = FakeQuark()
    quark.folders = [("沙丘2 [a1b2c3d4]", "/Cue影音/沙丘2 [a1b2c3d4]")]
    quark.files["/Cue影音/沙丘2 [a1b2c3d4]"] = ["沙丘2.mkv"]
    store, worker, _, _ = make_worker(tmp_path, quark=quark)
    worker.sync_douban(now=1000)
    movie = store.movie_by_subject("1")
    store.add_to_sync(movie["id"])
    # 队列处理会走 _process_movie 并标为 EXISTS，而不是被自动查重跳过
    worker.auto_check_quark(now=1500)
    assert store.movie(movie["id"])["state"] == db.QUEUED
    assert store.unchecked_for_quark() == []


def test_manual_search_sorts_4k_and_larger_first(tmp_path):
    items = [
        {"name": "a.1080p", "title": "a", "resolution": 1080, "size": 50, "share_url": "https://pan.quark.cn/s/a"},
        {"name": "b.2160p.small", "title": "b", "resolution": 2160, "size": 10, "share_url": "https://pan.quark.cn/s/b"},
        {"name": "c.2160p.big", "title": "c", "resolution": 2160, "size": 30, "share_url": "https://pan.quark.cn/s/c"},
    ]
    pansou = FakePansou(items)
    _, worker, _, _ = make_worker(tmp_path, pansou=pansou)
    results = worker.search_resources("沙丘2")
    assert [r["name"] for r in results] == ["c.2160p.big", "b.2160p.small", "a.1080p"]
    assert pansou.queries == ["沙丘2"]


def test_manual_transfer_submits_polls_and_completes(tmp_path):
    _, worker, quark, _ = make_worker(tmp_path)
    task = worker.transfer_manual(
        "https://pan.quark.cn/s/abc", name="沙丘2.2024.2160p.mkv", title="沙丘2", passcode="1234"
    )
    assert task["state"] == db.TRANSFERRING
    assert task["quark_task_id"] == "task1"
    share_url, folder = quark.submitted[0]
    assert share_url == "https://pan.quark.cn/s/abc?pwd=1234"
    assert folder.startswith("/Cue影音/沙丘2 [") and folder.endswith("]")

    # 重复提交同一链接不会重复转存
    again = worker.transfer_manual("https://pan.quark.cn/s/abc?pwd=1234", title="沙丘2")
    assert again["id"] == task["id"]
    assert len(quark.submitted) == 1

    quark.statuses["task1"] = "finished"
    worker.poll_transfers(now=time.time())
    assert worker.store.manual_task(task["id"])["state"] == db.TRANSFERRING  # 还没验证到视频文件

    quark.files[folder] = [{"name": "沙丘2.mkv", "size": 1}]
    worker.poll_transfers(now=time.time())
    done = worker.store.manual_task(task["id"])
    assert done["state"] == db.COMPLETED
    assert "1 个视频文件" in done["message"]


def test_manual_transfer_submit_error_marks_failed(tmp_path):
    _, worker, quark, _ = make_worker(tmp_path)
    quark.submit_error = QuarkCapacityError("夸克网盘空间不足")
    with pytest.raises(ValueError, match="空间不足"):
        worker.transfer_manual("https://pan.quark.cn/s/abc", name="x")
    tasks = worker.store.manual_tasks()
    assert tasks[0]["state"] == db.FAILED
    assert "空间不足" in tasks[0]["message"]


def test_manual_transfer_requires_quark_binding(tmp_path):
    store, worker, _, _ = make_worker(tmp_path)
    store.set_setting("quark_cookie", "")
    with pytest.raises(ValueError, match="绑定夸克"):
        worker.transfer_manual("https://pan.quark.cn/s/abc", name="x")


def test_manual_transfer_verify_missing_files_fails(tmp_path):
    from cue_lite.worker import VERIFY_MAX_TRIES

    _, worker, quark, _ = make_worker(tmp_path)
    task = worker.transfer_manual("https://pan.quark.cn/s/abc", name="x")
    quark.statuses["task1"] = "finished"
    for _ in range(VERIFY_MAX_TRIES):
        worker.poll_transfers(now=time.time())
    final = worker.store.manual_task(task["id"])
    assert final["state"] == db.FAILED
    assert "未检出视频文件" in final["message"]


def test_empty_matching_folder_does_not_count_as_existing(tmp_path):
    quark = FakeQuark()
    quark.folders = [("沙丘2 [a1b2c3d4]", "/Cue影音/沙丘2 [a1b2c3d4]")]  # 只有空文件夹
    store, worker, quark, _ = make_worker(tmp_path, quark=quark)
    worker.sync_douban(now=1000)

    # 手动查夸克：空文件夹不算存在
    movie = store.movie_by_subject("1")
    res = worker.check_quark(movie["id"])
    assert res["found"] is False
    assert store.movie(movie["id"])["state"] == db.IDLE

    # 自动查夸克：标记为已查过，但不是 exists
    store.update_movie(movie["id"], quark_checked_at=0)
    worker.auto_check_quark(now=2000)
    movie = store.movie(movie["id"])
    assert movie["state"] == db.IDLE
    assert movie["quark_checked_at"] == 2000
    assert movie["quark_path"] == ""


def test_empty_folder_falls_back_to_next_matching_folder_with_files(tmp_path):
    quark = FakeQuark()
    quark.folders = [
        ("沙丘2 [empty]", "/Cue影音/沙丘2 [empty]"),
        ("沙丘2 [full]", "/Cue影音/沙丘2 [full]"),
    ]
    quark.files["/Cue影音/沙丘2 [full]"] = ["沙丘2.mkv"]
    store, worker, quark, _ = make_worker(tmp_path, quark=quark)
    worker.sync_douban(now=1000)
    worker.auto_check_quark(now=2000)
    movie = store.movie_by_subject("1")
    assert movie["state"] == db.EXISTS
    assert movie["quark_path"] == "/Cue影音/沙丘2 [full]"


def test_sync_flow_transfers_when_only_empty_folder_exists(tmp_path):
    quark = FakeQuark()
    quark.folders = [("沙丘2 [a1b2c3d4]", "/Cue影音/沙丘2 [a1b2c3d4]")]
    store, worker, quark, pansou = make_worker(tmp_path, quark=quark)
    worker.sync_douban(now=1000)
    movie = store.movie_by_subject("1")
    store.add_to_sync(movie["id"])
    worker.step(now=2000)
    movie = store.movie(movie["id"])
    assert movie["state"] == db.TRANSFERRING
    assert len(quark.submitted) == 1
    assert pansou.queries == ["沙丘2"]
