from cue_lite import db
from cue_lite.db import Store


def test_upsert_douban_adds_updates_and_hides_missing(tmp_path):
    s = Store(tmp_path)
    s.upsert_douban([{"subject_id": "1", "title": "A", "year": 2024}, {"subject_id": "2", "title": "B"}])
    assert [m["title"] for m in s.movies()] == ["A", "B"]
    s.upsert_douban([{"subject_id": "2", "title": "B2", "year": 2020}])
    movies = {m["subject_id"]: m for m in s.movies()}
    assert list(movies) == ["2"]
    assert movies["2"]["title"] == "B2"


def test_sync_list_actions_and_retry(tmp_path):
    s = Store(tmp_path)
    s.upsert_douban([{"subject_id": "1", "title": "沙丘2", "year": 2024}])
    movie = s.movie_by_subject("1")
    assert movie["state"] == db.IDLE and movie["in_sync"] == 0

    added = s.add_to_sync(movie["id"])
    assert added["in_sync"] == 1 and added["state"] == db.QUEUED

    claimed = s.claim_queued()
    assert claimed["id"] == movie["id"] and s.movie(movie["id"])["state"] == db.SEARCHING
    assert s.claim_queued() is None

    s.update_movie(movie["id"], state=db.FAILED, message="夸克网盘空间不足")
    retried = s.retry(movie["id"])
    assert retried["state"] == db.QUEUED and retried["message"] == "已安排重新搜索"

    removed = s.remove_from_sync(movie["id"])
    assert removed["in_sync"] == 0 and removed["state"] == db.IDLE


def test_remove_from_sync_keeps_completed_state(tmp_path):
    s = Store(tmp_path)
    s.upsert_douban([{"subject_id": "1", "title": "沙丘2"}])
    movie = s.movie_by_subject("1")
    s.update_movie(movie["id"], in_sync=1, state=db.COMPLETED, message="已入库：1 个视频文件")
    removed = s.remove_from_sync(movie["id"])
    assert removed["in_sync"] == 0
    assert removed["state"] == db.COMPLETED
    assert removed["message"] == "已入库：1 个视频文件"


def test_retry_rejected_for_completed(tmp_path):
    s = Store(tmp_path)
    s.upsert_douban([{"subject_id": "1", "title": "沙丘2"}])
    movie = s.movie_by_subject("1")
    s.update_movie(movie["id"], state=db.COMPLETED)
    try:
        s.retry(movie["id"])
        raise AssertionError("expected ValueError")
    except ValueError:
        pass


def test_settings_defaults(tmp_path):
    s = Store(tmp_path)
    assert s.root_dir() == "/Cue影音"
    s.set_setting("root_dir", "/Movies")
    assert s.root_dir() == "/Movies"


def test_add_all_to_sync_skips_known_and_existing(tmp_path):
    s = Store(tmp_path)
    s.upsert_douban(
        [
            {"subject_id": "1", "title": "未追更A"},
            {"subject_id": "2", "title": "未找到B"},
            {"subject_id": "3", "title": "失败C"},
            {"subject_id": "4", "title": "夸克已有D"},
            {"subject_id": "5", "title": "已入库E"},
            {"subject_id": "6", "title": "已在同步F"},
        ]
    )
    by_title = {m["title"]: m for m in s.movies()}
    s.update_movie(by_title["未找到B"]["id"], state=db.NO_RESOURCE)
    s.update_movie(by_title["失败C"]["id"], state=db.FAILED)
    s.update_movie(by_title["夸克已有D"]["id"], state=db.EXISTS)
    s.update_movie(by_title["已入库E"]["id"], state=db.COMPLETED)
    s.add_to_sync(by_title["已在同步F"]["id"])

    assert s.add_all_to_sync() == 3
    movies = {m["title"]: m for m in s.movies()}
    for title in ("未追更A", "未找到B", "失败C"):
        assert movies[title]["in_sync"] == 1 and movies[title]["state"] == db.QUEUED
    assert movies["夸克已有D"]["in_sync"] == 0 and movies["夸克已有D"]["state"] == db.EXISTS
    assert movies["已入库E"]["in_sync"] == 0
    assert s.add_all_to_sync() == 0


def test_unchecked_for_quark_and_reset(tmp_path):
    s = Store(tmp_path)
    s.upsert_douban([{"subject_id": "1", "title": "A"}, {"subject_id": "2", "title": "B"}])
    by_title = {m["title"]: m for m in s.movies()}
    s.update_movie(by_title["A"]["id"], quark_checked_at=100)
    s.update_movie(by_title["B"]["id"], state=db.EXISTS, quark_path="/Cue影音/B [x]", quark_checked_at=100)
    assert s.unchecked_for_quark() == []

    s.reset_quark_check()
    movies = {m["title"]: m for m in s.movies()}
    assert movies["A"]["quark_checked_at"] == 0
    assert movies["B"]["state"] == db.IDLE and movies["B"]["quark_path"] == ""
    assert [m["title"] for m in s.unchecked_for_quark()] == ["A", "B"]


def test_manual_task_lifecycle(tmp_path):
    store = Store(tmp_path)
    task = store.create_manual_task(
        title="沙丘2", name="沙丘2.mkv", share_url="https://pan.quark.cn/s/a", folder="/Cue影音/沙丘2 [x]", now=100
    )
    assert task["state"] == "transferring"
    updated = store.update_manual_task(task["id"], quark_task_id="task1", message="已提交")
    assert updated["quark_task_id"] == "task1"
    assert store.manual_task_by_share("https://pan.quark.cn/s/a")["id"] == task["id"]
    assert [t["id"] for t in store.transferring_manual()] == [task["id"]]
    assert store.manual_tasks()[0]["id"] == task["id"]

    store.update_manual_task(task["id"], state="failed", message="失败")
    assert store.manual_task_by_share("https://pan.quark.cn/s/a") is None
    assert store.transferring_manual() == []

    # 失败后可以重新提交
    again = store.create_manual_task(title="沙丘2", name="沙丘2.mkv", share_url="https://pan.quark.cn/s/a", folder="/f")
    assert again["id"] != task["id"]

    import pytest

    with pytest.raises(ValueError):
        store.update_manual_task(task["id"], id=1)
