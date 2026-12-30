from cue_lite.release import (
    choose_candidate,
    name_matches_title,
    parse_release,
)


def _cand(name, resolution=0, size=0, year=None):
    parsed = parse_release(name)
    return {
        "name": name,
        "title": parsed["title"],
        "year": year if year is not None else parsed["year"],
        "resolution": resolution or parsed["resolution"],
        "size": size,
        "share_url": "https://pan.quark.cn/s/" + str(abs(hash(name)) % 10**8),
    }


def test_parse_release_extracts_title_year_resolution():
    parsed = parse_release("沙丘2.Dune.Part.Two.2024.2160p.WEB-DL.H265.HDR.mkv")
    assert parsed["title"] == "沙丘2 Dune Part Two"
    assert parsed["year"] == 2024
    assert parsed["resolution"] == 2160


def test_choose_candidate_prefers_4k_then_smaller_size():
    candidates = [
        _cand("沙丘2.2024.1080p.WEB-DL.mkv", size=2 * 1024**3),
        _cand("沙丘2.2024.2160p.WEB-DL.BIG.mkv", size=40 * 1024**3),
        _cand("沙丘2.2024.2160p.WEB-DL.SMALL.mkv", size=12 * 1024**3),
    ]
    chosen = choose_candidate("沙丘2", 2024, candidates)
    assert chosen["name"] == "沙丘2.2024.2160p.WEB-DL.SMALL.mkv"


def test_choose_candidate_prefers_1080p_over_720p_even_if_larger():
    candidates = [
        _cand("沙丘2.2024.720p.WEB-DL.mkv", size=1 * 1024**3),
        _cand("沙丘2.2024.1080p.WEB-DL.mkv", size=6 * 1024**3),
    ]
    assert choose_candidate("沙丘2", 2024, candidates)["name"] == "沙丘2.2024.1080p.WEB-DL.mkv"


def test_choose_candidate_ignores_wrong_title_year_and_single_episode():
    candidates = [
        _cand("沙丘2.2024.S01E01.2160p.mkv", size=10 * 1024**3),
        _cand("沙丘2.1999.2160p.mkv", size=10 * 1024**3),
        _cand("完全无关的电影.2024.2160p.mkv", size=10 * 1024**3),
    ]
    assert choose_candidate("沙丘2", 2024, candidates) is None


def test_choose_candidate_deprioritizes_tiny_files():
    candidates = [
        _cand("沙丘2.2024.2160p.TRAILER.mkv", size=30 * 1024**2),
        _cand("沙丘2.2024.2160p.WEB-DL.mkv", size=15 * 1024**3),
    ]
    assert choose_candidate("沙丘2", 2024, candidates)["name"] == "沙丘2.2024.2160p.WEB-DL.mkv"


def test_name_matches_title_for_quark_folders():
    assert name_matches_title("沙丘2 [a1b2c3d4]", "沙丘2", 2024)
    assert name_matches_title("沙丘2 Dune Part Two (2024)", "沙丘2", 2024)
    assert name_matches_title("沙丘2.2024.2160p.WEB-DL.mkv", "沙丘2", 2024)
    assert not name_matches_title("沙丘", "沙丘2", 2024)
    assert not name_matches_title("别的电影 [a1b2c3d4]", "沙丘2", 2024)
