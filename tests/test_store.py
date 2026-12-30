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
