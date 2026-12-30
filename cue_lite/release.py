"""Release-name parsing, title matching and candidate ranking."""

from __future__ import annotations

import re
import unicodedata

# ---------- release name parsing ----------


def parse_release(name: str) -> dict:
    raw_name = re.sub(r"\.torrent$", "", name or "", flags=re.I)
    work = raw_name
    lead_m = re.match(r"^\s*(\d{3,6})[\s._-]+(?=[A-Za-z\u4e00-\u9fff\[【])", work)
    if lead_m:
        work = work[lead_m.end() :]

    tech_split = re.search(
        r"(?i)(?:^|[\s._\-\[\]【】()]|(?<=[\u4e00-\u9fff]))"
        r"(2160p|4k|uhd|1080[pi]|720p|480p|blu-?ray|bdmv|remux|web-?dl|webrip|hdtv|s\d{2}(?:e\d{2})?)(?![A-Za-z0-9])",
        work,
    )
    tech_pos = tech_split.start() if tech_split else len(work)

    year = None
    cut_pos = None
    for ym in re.finditer(r"(?<!\d)((?:19|20)\d{2})(?!\d)", work):
        yr_val = int(ym.group(1))
        if not (1888 <= yr_val <= 2100):
            continue
        if ym.start() == 0:
            continue
        if ym.start() <= tech_pos + 12:
            year = yr_val
            cut_pos = ym.start()

    if cut_pos is not None:
        raw_title = work[:cut_pos]
    elif tech_split and tech_split.start() > 0:
        raw_title = work[: tech_split.start()]
    else:
        raw_title = work

    clean_title = raw_title.replace(".", " ").strip(" ._-()[]")
    if not clean_title:
        clean_title = work.split(".")[0].replace("_", " ").strip(" ._-()[]") or raw_name.strip()

    res_m = re.search(r"(?i)(2160|1080|720)p(?![A-Za-z0-9])", raw_name)
    if res_m:
        res_num = int(res_m.group(1))
    elif re.search(r"(?i)(?:^|[\s._\-\[\]【】()]|(?<=[\u4e00-\u9fff]))(?:4k|uhd)(?=$|(?![A-Za-z0-9]))", raw_name):
        res_num = 2160
    else:
        res_num = 0

    return {"title": clean_title, "year": year, "resolution": res_num, "name": raw_name}


def parse_size(value: str) -> int:
    match = re.search(r"(\d+(?:\.\d+)?)\s*(TB|GB|MB|T|G|M)(?![A-Za-z])", value or "", re.I)
    if not match:
        return 0
    number = float(match.group(1))
    unit = match.group(2).upper()
    if unit.startswith("T"):
        return int(number * 1024**4)
    if unit.startswith("G"):
        return int(number * 1024**3)
    return int(number * 1024**2)


# ---------- title normalization & matching ----------

_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def normalize(text: str) -> str:
    return re.sub(r"[^\w]|_", "", unicodedata.normalize("NFKC", text or "").casefold())


def _parse_cn_or_int(token: str) -> int | None:
    t = (token or "").strip()
    if not t:
        return None
    if t.isdigit():
        return int(t)
    if t == "十":
        return 10
    if "十" in t:
        parts = t.split("十", 1)
        tens = _CN_DIGITS.get(parts[0], 1) if parts[0] else 1
        ones = _CN_DIGITS.get(parts[1], 0) if parts[1] else 0
        return tens * 10 + ones
    if len(t) == 1 and t in _CN_DIGITS:
        return _CN_DIGITS[t]
    return None


def _extract_seasons(text: str) -> set[int]:
    s = unicodedata.normalize("NFKC", text or "")
    seasons: set[int] = set()
    for m in re.finditer(r"全\s*([一二两三四五六七八九十\d]{1,3})\s*季", s):
        n = _parse_cn_or_int(m.group(1))
        if n and 1 <= n <= 50:
            seasons.update(range(1, n + 1))
    for m in re.finditer(
        r"第?\s*([一二两三四五六七八九十\d]{1,2})\s*[-~至到]\s*第?\s*([一二两三四五六七八九十\d]{1,2})\s*季", s
    ):
        a, b = _parse_cn_or_int(m.group(1)), _parse_cn_or_int(m.group(2))
        if a and b and 1 <= a <= b <= 50:
            seasons.update(range(a, b + 1))
    for m in re.finditer(r"第\s*([一二两三四五六七八九十\d]{1,3})\s*季", s):
        n = _parse_cn_or_int(m.group(1))
        if n and 1 <= n <= 50:
            seasons.add(n)
    for m in re.finditer(r"(?i)(?<![A-Za-z0-9])S(\d{1,2})\s*[-~]\s*S?(\d{1,2})(?![A-Za-z0-9])", s):
        a, b = int(m.group(1)), int(m.group(2))
        if 1 <= a <= b <= 50:
            seasons.update(range(a, b + 1))
    for m in re.finditer(
        r"(?i)(?:^|[\s._\-\[\]【】()]|(?<=[\u4e00-\u9fff]))S(\d{1,2})(?:E\d{1,3}|(?![A-Za-z0-9]))", s
    ):
        n = int(m.group(1))
        if 1 <= n <= 50:
            seasons.add(n)
    for m in re.finditer(r"(?i)(?:(?<![A-Za-z0-9])|(?<=[\u4e00-\u9fff]))Season\s*(\d{1,2})(?![A-Za-z0-9])", s):
        n = int(m.group(1))
        if 1 <= n <= 50:
            seasons.add(n)
    return seasons


def _strip_season_words(text: str) -> str:
    s = re.sub(r"全\s*[一二两三四五六七八九十\d]{1,4}\s*[季集话期]", " ", text or "")
    s = re.sub(r"(?:更新?至|更至)\s*\d{1,4}\s*[集话期]", " ", s)
    s = re.sub(
        r"第?\s*[一二两三四五六七八九十\d]{1,2}\s*[-~至到]\s*第?\s*[一二两三四五六七八九十\d]{1,2}\s*季", " ", s
    )
    s = re.sub(r"第\s*[一二两三四五六七八九十\d]{1,3}\s*季", " ", s)
    s = re.sub(
        r"(?i)(?:(?<![A-Za-z0-9])|(?<=[\u4e00-\u9fff]))(?:Season\s*\d{1,2}|S\d{1,2}(?:\s*[-~]\s*S?\d{1,2})?)(?![A-Za-z0-9])",
        " ",
        s,
    )
    return re.sub(r"\s+", " ", s).strip()


_CAND_MOD_BRACKET_RE = re.compile(
    r"[\[【][^\]】]*(?:字幕|音轨|国语|国英|粤语|双语|简繁|中字|中英|特效|帧|高码|版本|杜比|HDR|原盘|BDMV|ISO|DIY|"
    r"全\s*\d+\s*[集期话季]|更至|更新|完结|集|4ksj|cmct|rarbg|dreamhd|parkhd|chd|frds|www\.|\.com|\.cn|\.net|"
    r"\d+(?:\.\d+)?\s*[GGT M]B?)[^\]】]*[\]】]",
    re.I,
)
_CAND_TECH_STOP_RE = re.compile(
    r"(?i)(?:^|[\s._\-()]|(?<=[\u4e00-\u9fff]))(?:2160p|1080[pi]|720p|480p|4K|UHD|ULTRAHD|Blu-?Ray|BDMV|BDRip|"
    r"WEB-?DL|WEBRip|HDTV|REMUX|HEVC|AVC|x264|x265|H\.?26[45]|Atmos|TrueHD|DTS(?:-HD)?|DDP?\d|DoVi|HDR\d*\+?|"
    r"120fps|60fps|Repack|Proper|Complete)(?![A-Za-z0-9])"
)
_EDITION_SUFFIX_RE = re.compile(r"(?:导演剪辑版|加长版|未删减版|大师修复版|4K修复版|修复版|重制版|纪念版|终极版|剧场版)?$")
_RAW_DISC_RE = re.compile(
    r"(?i)(?:(?<![A-Za-z0-9])(?:BDMV|ISO|BDISO|DVDISO|DISC\s*\d+)(?![A-Za-z0-9])|蓝光原盘|蓝光\s*ISO|\.iso(?![A-Za-z0-9]))"
)
_SINGLE_EP_RE = re.compile(
    r"(?i)(?:(?:(?<![A-Za-z0-9])|(?<=[\u4e00-\u9fff]))(?:S\d{1,2}E\d{1,3}(?:\s*[-~]\s*E?\d{1,3})?|EP?\s*\d{1,3})(?![A-Za-z0-9])"
    r"|第\s*\d{1,4}\s*[集话期])"
)
_FULL_PACK_RE = re.compile(
    r"(?i)(?:全\s*[一二两三四五六七八九十\d]{1,4}\s*[集话期季]|完结|合集|(?<![A-Za-z0-9])Complete(?![A-Za-z0-9])|"
    r"(?<![A-Za-z0-9])S\d{1,2}\s*[-~]\s*S?\d{1,2}(?![A-Za-z0-9]))"
)


def is_raw_disc(name: str) -> bool:
    return bool(_RAW_DISC_RE.search(name or ""))


def is_single_episode(name: str) -> bool:
    text = name or ""
    return bool(_SINGLE_EP_RE.search(text)) and not bool(_FULL_PACK_RE.search(text))


def _zh_contains_equivalent_number(zh_text: str, num_token: str) -> bool:
    digits = re.sub(r"\D", "", num_token or "")
    if not digits:
        return False
    if digits in zh_text:
        return True
    num_val = int(digits)
    for m in re.finditer(r"[零一二两三四五六七八九十]{1,3}", zh_text):
        if _parse_cn_or_int(m.group(0)) == num_val:
            return True
    return False


def _split_bilingual_segment(seg: str) -> list[tuple[str, str]]:
    if not re.search(r"[\u4e00-\u9fff]", seg):
        return []
    pairs: list[tuple[str, str]] = []
    m_num_en = re.match(
        r"^(.+?[\u4e00-\u9fff季部篇）)】!?！？])\s+(\d+%?\s+[A-Za-z][A-Za-z0-9\s'&:,.\-/!?]*)$", seg
    )
    if m_num_en:
        zh_p, en_p = m_num_en.group(1).strip(" :："), m_num_en.group(2).strip()
        first_num = en_p.split()[0]
        if len(re.findall(r"[A-Za-z]", en_p)) >= 2 and _zh_contains_equivalent_number(zh_p, first_num):
            pairs.append((zh_p, en_p))
    m_en = re.match(
        r"^(.+?[\u4e00-\u9fff\d%季部篇）)】!?！？])(?:\s+|[：:]\s*)([A-Za-z'\"][A-Za-z0-9\s'\"&:,.\-/!?]*)$", seg
    )
    if m_en:
        zh_p, en_p = m_en.group(1).strip(" :："), m_en.group(2).strip()
        if zh_p and len(re.findall(r"[A-Za-z]", en_p)) >= 2:
            pair = (zh_p, en_p)
            if pair not in pairs:
                pairs.append(pair)
    return pairs


def candidate_title_variants(raw_text: str, target_norm: str) -> list[str]:
    s = unicodedata.normalize("NFKC", str(raw_text or "")).strip()
    if not s:
        return []
    s = re.sub(r"\.(?:torrent|mkv|mp4|avi|iso|ts|m2ts)$", "", s, flags=re.I)
    lead_m = re.match(r"^\s*(\d{3,6})[\s._-]+(?=[A-Za-z\u4e00-\u9fff\[【])", s)
    if lead_m and not target_norm.startswith(lead_m.group(1)):
        s = s[lead_m.end() :]
    s = _CAND_MOD_BRACKET_RE.sub(" ", s)
    if re.match(r"^[\[【][^\]】]+[\]】]", s):
        s = re.sub(r"^[\[【]([^\]】]+)[\]】]", r"\1 ", s, count=1)
    s = re.sub(r"[\[【][^\]】]*[\]】]", " ", s)
    s = re.sub(r"(?:全\s*[一二两三四五六七八九十\d]{1,4}\s*[集话期]|更新?至\s*\d{1,4}\s*[集话期])", " ", s)
    s = re.sub(
        r"(?<=[\u4e00-\u9fff])(?:4k|2160p|1080p|720p|uhd|hdr\d*\+?|dovi|bdmv|remux|bd|hd)(?=$|[\s._\-/]|[A-Za-z])",
        " ",
        s,
        flags=re.I,
    )
    m_tech = _CAND_TECH_STOP_RE.search(s)
    if m_tech and m_tech.start() > 0:
        s = s[: m_tech.start()]
    for ym in re.finditer(r"(?:^|[\s._\-()])((?:19|20)\d{2})(?=$|[\s._\-()])", s):
        yr_str = ym.group(1)
        if yr_str not in target_norm and ym.start() > 0:
            s = s[: ym.start()]
            break
    s = re.sub(r"-\d{4,6}$", "", s)
    variants: list[str] = []
    for part in s.split("/"):
        seg = re.sub(r"[._]+", " ", part)
        seg = re.sub(r"\s+", " ", seg).strip(" ._-()[]【】")
        if not seg:
            continue
        variants.append(seg)
        for zh_part, en_part in _split_bilingual_segment(seg):
            if zh_part:
                variants.append(zh_part)
            if en_part:
                variants.append(en_part)
    extra: list[str] = []
    for v in variants:
        stripped_ed = _EDITION_SUFFIX_RE.sub("", v).strip()
        if stripped_ed and stripped_ed != v:
            extra.append(stripped_ed)
    variants.extend(extra)
    return variants


def candidate_matches(title: str, year: int | None, r: dict) -> bool:
    norm_target = normalize(title)
    if not norm_target:
        return False
    full_cand_text = f"{r.get('title', '')} {r.get('name', '')}"
    t_seasons = _extract_seasons(title)
    c_seasons = _extract_seasons(full_cand_text)
    if t_seasons:
        if c_seasons and not (t_seasons & c_seasons):
            return False
        if not c_seasons and 1 not in t_seasons:
            return False
    else:
        if c_seasons and not (1 in c_seasons and len(c_seasons) == 1) and any(x >= 2 for x in c_seasons):
            return False

    r_year = r.get("year")
    if not r_year:
        ym = re.search(r"(?<!\d)((?:19|20)\d{2})(?!\d)", str(r.get("name") or ""))
        if ym and ym.group(1) not in norm_target:
            r_year = int(ym.group(1))
    is_multi_season_pack = bool(t_seasons and len(c_seasons) > 1 and (t_seasons & c_seasons))
    if year and r_year and not is_multi_season_pack and abs(int(r_year) - int(year)) > 1:
        return False

    norm_base_target = normalize(_strip_season_words(title))
    season_verified = bool(t_seasons and c_seasons and (t_seasons & c_seasons))
    for field in (r.get("name", ""), r.get("title", "")):
        for v in candidate_title_variants(field, norm_target):
            nv = normalize(v)
            if not nv:
                continue
            if nv == norm_target:
                return True
            if season_verified and norm_base_target and normalize(_strip_season_words(v)) == norm_base_target:
                return True
    return False


def extract_size_bytes(r: dict) -> int:
    sz = int(r.get("size") or 0)
    if sz > 0:
        return sz
    return parse_size(str(r.get("name") or ""))


def extract_resolution(r: dict) -> int:
    res = int(r.get("resolution") or 0)
    if res > 0:
        return res
    name = str(r.get("name") or "")
    if re.search(r"(?i)(?:(?<![A-Za-z0-9])|(?<=[\u4e00-\u9fff]))(?:2160p|4k|uhd)(?![A-Za-z0-9])", name):
        return 2160
    if re.search(r"(?i)(?:(?<![A-Za-z0-9])|(?<=[\u4e00-\u9fff]))1080[pi](?![A-Za-z0-9])", name):
        return 1080
    if re.search(r"(?i)(?:(?<![A-Za-z0-9])|(?<=[\u4e00-\u9fff]))720p(?![A-Za-z0-9])", name):
        return 720
    return 0


_TINY_SIZE = 200 * 1024**2


def choose_candidate(title: str, year: int | None, candidates: list[dict]) -> dict | None:
    """Pick the best resource: higher resolution first, then smaller file size within the same resolution."""
    eligible = [
        r
        for r in candidates
        if candidate_matches(title, year, r)
        and not is_single_episode(f"{r.get('name', '')} {r.get('title', '')}")
    ]
    if not eligible:
        return None

    def rank_key(r: dict):
        name = f"{r.get('name', '')} {r.get('title', '')}"
        res = extract_resolution(r)
        size = extract_size_bytes(r)
        known = size > 0
        usable_size = known and size >= _TINY_SIZE
        r_year = r.get("year")
        exact_year = 1 if (year and r_year and int(r_year) == int(year)) else 0
        has_cn_sub = 1 if re.search(r"中字|中文字幕|简繁|双语|国英|国粤|特效字幕", name) else 0
        return (res, 1 if usable_size else 0, -size if known else 0, exact_year, has_cn_sub)

    return max(eligible, key=rank_key)


_FOLDER_HASH_RE = re.compile(r"\s*\[[0-9a-f]{8}\]\s*$", re.I)


def name_matches_title(name: str, title: str, year: int | None = None) -> bool:
    """Whether a Quark folder/file name refers to the given movie title."""
    cleaned = _FOLDER_HASH_RE.sub("", str(name or "").strip())
    norm_target = normalize(title)
    if not norm_target:
        return False
    for v in candidate_title_variants(cleaned, norm_target):
        if normalize(v) == norm_target:
            return True
    base_target = normalize(_strip_season_words(title))
    for v in candidate_title_variants(cleaned, norm_target):
        if base_target and normalize(_strip_season_words(v)) == base_target:
            return True
    return False
