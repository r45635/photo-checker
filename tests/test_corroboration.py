"""A filename match is corroborated by file size / capture time.

Same name + different size AND different capture time = probably another photo
(two cameras both writing IMG_0001.JPG) → confidence "low", never auto-YES.
"""
from pathlib import Path

import pytest

from photo_checker import (
    _apple_local_time,
    _check_apple_detail,
    _corroborate,
    _same_capture,
)

T = "2019:07:14 10:20:30"


def _file(tmp_path: Path, name: str, size: int) -> Path:
    p = tmp_path / name
    p.write_bytes(b"x" * size)
    return p


def _meta(name: str, entries: list) -> dict:
    stem = Path(name).stem
    return {"name": {name: entries}, "stem": {stem: entries}}


def _check(tmp_path, local_name, local_size, lib_name, entries, ctime):
    f = _file(tmp_path, local_name, local_size)
    names = {lib_name}
    stems = {Path(lib_name).stem}
    return _check_apple_detail(
        local_name, names, stem_idx=stems, filepath=f,
        meta_idx=_meta(lib_name, entries), capture_time=ctime,
    )


# ── time helpers ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("a,b,same", [
    (T, T, True),
    (T, "2019:07:14 10:20:32", True),      # ±2 s
    (T, "2019:07:14 16:20:30", True),      # 6 h clock-zone shift
    (T, "2019:07:14 10:50:30", True),      # 30-min zone (India, Newfoundland)
    (T, "2019:07:14 10:21:30", False),     # one minute later = another shot
    (T, "2019:07:16 10:20:30", False),     # 48 h: beyond any zone shift
])
def test_same_capture(a, b, same):
    assert _same_capture(a, b) is same


def test_apple_local_time_prefers_exif_string():
    assert _apple_local_time("2018:07:23 19:20:35", 0, 0) == "2018:07:23 19:20:35"


def test_apple_local_time_from_utc_plus_offset():
    # 2018-07-23 17:20:35 UTC = Core Data 554059235; +7200 s → 19:20:35 local
    assert _apple_local_time(None, 554059235, 7200) == "2018:07:23 19:20:35"


def test_apple_local_time_unknown_without_offset():
    assert _apple_local_time(None, 554059235, None) is None


def test_corroborate_kinds():
    assert _corroborate([(100, None)], 100, None) == ("size", 100)
    assert _corroborate([(999, T)], 100, T) == ("date", 999)
    assert _corroborate([(999, None)], 100, T) == ("unknown", None)
    assert _corroborate([(999, "2001:01:01 00:00:00")], 100, T) == ("mismatch", None)
    # one of two homonyms agrees → not a mismatch
    assert _corroborate([(999, "2001:01:01 00:00:00"), (5, T)], 100, T)[0] == "date"


# ── verdicts ──────────────────────────────────────────────────────────────────

def test_exact_name_same_size_is_high(tmp_path):
    found, conf, reason = _check(tmp_path, "IMG_0001.JPG", 50, "img_0001.jpg", [(50, None)], None)
    assert (found, conf) == (True, "high")
    assert "same file size" in reason


def test_exact_name_same_time_smaller_local_is_high(tmp_path):
    found, conf, _ = _check(tmp_path, "IMG_0001.JPG", 50, "img_0001.jpg", [(900, T)], T)
    assert (found, conf) == (True, "high")


def test_exact_name_same_time_larger_local_is_medium(tmp_path):
    """Photos may hold a reduced copy: deleting the bigger local file loses quality."""
    found, conf, reason = _check(tmp_path, "IMG_0001.JPG", 900, "img_0001.jpg", [(50, T)], T)
    assert (found, conf) == (True, "medium")
    assert "larger" in reason


def test_exact_name_not_comparable_is_medium(tmp_path):
    found, conf, _ = _check(tmp_path, "clip.mov", 50, "clip.mov", [(900, None)], None)
    assert (found, conf) == (True, "medium")


def test_name_collision_is_low(tmp_path):
    found, conf, reason = _check(
        tmp_path, "IMG_0001.JPG", 50, "img_0001.jpg", [(900, "2005:01:01 08:00:00")], T)
    assert (found, conf) == (True, "low")
    assert "different photo" in reason


def test_cross_format_same_time_is_high(tmp_path):
    """JPG backup of a HEIC: sizes always differ, the capture time decides."""
    found, conf, _ = _check(tmp_path, "IMG_1495.JPG", 900, "img_1495.heic", [(50, T)], T)
    assert (found, conf) == (True, "high")


def test_cross_format_different_time_is_low(tmp_path):
    found, conf, _ = _check(
        tmp_path, "IMG_1495.JPG", 900, "img_1495.heic", [(50, "2005:01:01 08:00:00")], T)
    assert (found, conf) == (True, "low")


def test_copy_suffix_same_size_is_high(tmp_path):
    found, conf, _ = _check(tmp_path, "IMG_7 (1).jpg", 70, "img_7.jpg", [(70, None)], None)
    assert (found, conf) == (True, "high")


def test_no_meta_keeps_legacy_name_only(tmp_path):
    f = _file(tmp_path, "IMG_0001.JPG", 50)
    found, conf, _ = _check_apple_detail("IMG_0001.JPG", {"img_0001.jpg"}, filepath=f)
    assert (found, conf) == (True, "high")


# ── decide_status: one rule for scan, CLI and import/upload patches ──────────

from photo_checker import decide_status, status_from_record  # noqa: E402


@pytest.mark.parametrize("apple,conf,od,od_match,err,expected", [
    (True, "high", None, None, False, "YES"),
    (True, "medium", True, "name", False, "YES"),     # Apple carries it
    (True, "low", True, "size", False, "YES"),        # OneDrive holds the same file
    (True, "low", None, None, False, "MAYBE"),        # Apple homonym only
    (False, "none", True, "name", False, "MAYBE"),    # OneDrive homonym only
    (False, "none", True, "unknown", False, "MAYBE"),
    (False, "none", True, "size", False, "YES"),
    (False, "none", True, None, False, "YES"),        # legacy record, no size info
    (True, "high", None, None, True, "MAYBE"),        # a check errored
    (False, "none", False, None, False, "NO"),
])
def test_decide_status(apple, conf, od, od_match, err, expected):
    status, reason = decide_status(apple, conf, od, od_match, err)
    assert status == expected
    assert reason


def test_status_from_record_after_upload():
    rec = {"apple_photos": "no", "match_confidence": "none", "google_photos": "skipped",
           "onedrive": "yes", "onedrive_match": "size"}
    assert status_from_record(rec)[0] == "YES"


# ── renamed in Photos: found by size + capture time under another name ────────

BIG = 60_000  # above _RENAMED_MIN_SIZE


def _renamed(tmp_path, local_size, ctime, lib_entries, other_names=None):
    """lib_entries: [(library_name, size, local_time)] — none share the local name."""
    f = _file(tmp_path, "IMG-20190714-WA0003.jpg", local_size)
    meta = {"name": {}, "stem": {}, "size": {}, "time": {}}
    names = set(other_names or [])
    for name, size, t in lib_entries:
        key = name.lower()
        names.add(key)
        meta["name"].setdefault(key, []).append((size, t))
        meta["stem"].setdefault(Path(key).stem, []).append((size, t))
        if size:
            meta["size"].setdefault(size, []).append((name, t))
        if t:
            meta["time"].setdefault(t, []).append((name, size))
    out: dict = {}
    res = _check_apple_detail(f.name, names, stem_idx={Path(n).stem for n in names},
                              filepath=f, meta_idx=meta, capture_time=ctime, out=out)
    return res, out


def test_renamed_same_size_and_time_is_medium(tmp_path):
    (found, conf, reason), out = _renamed(tmp_path, BIG, T, [("IMG_0420.JPG", BIG, "2019:07:14 10:20:31")])
    assert (found, conf) == (True, "medium")
    assert "Renamed" in reason and "IMG_0420.JPG" in reason
    assert out["apple_name"] == "IMG_0420.JPG"


def test_renamed_same_time_other_size_is_low(tmp_path):
    (found, conf, reason), out = _renamed(tmp_path, BIG, T, [("IMG_0420.JPG", 3 * BIG, T)])
    assert (found, conf) == (True, "low")
    assert "same second" in reason
    assert out["apple_name"] == "IMG_0420.JPG"


def test_renamed_same_size_time_unknown_is_low(tmp_path):
    (found, conf, reason), _ = _renamed(tmp_path, BIG, None, [("Export.png", BIG, None)])
    assert (found, conf) == (True, "low")
    assert "same size" in reason


def test_renamed_same_size_but_other_time_is_no(tmp_path):
    (found, conf, _), out = _renamed(tmp_path, BIG, T, [("IMG_0420.JPG", BIG, "2005:01:01 08:00:00")])
    assert (found, conf) == (False, "none")
    assert "apple_name" not in out


def test_renamed_small_same_size_alone_is_ignored(tmp_path):
    (found, conf, _), _ = _renamed(tmp_path, 500, None, [("icon.png", 500, None)])
    assert (found, conf) == (False, "none")


def test_renamed_medium_beats_name_homonym(tmp_path):
    """A homonym that differs, plus the real photo renamed elsewhere: trust the latter."""
    f = _file(tmp_path, "IMG_0001.JPG", BIG)
    meta = {"name": {"img_0001.jpg": [(900, "2005:01:01 08:00:00")]},
            "stem": {"img_0001": [(900, "2005:01:01 08:00:00")]},
            "size": {BIG: [("DSC_9.JPG", T)], 900: [("IMG_0001.JPG", "2005:01:01 08:00:00")]},
            "time": {T: [("DSC_9.JPG", BIG)]}}
    out: dict = {}
    found, conf, reason = _check_apple_detail(
        f.name, {"img_0001.jpg", "dsc_9.jpg"}, stem_idx={"img_0001", "dsc_9"},
        filepath=f, meta_idx=meta, capture_time=T, out=out)
    assert (found, conf) == (True, "medium")
    assert out["apple_name"] == "DSC_9.JPG"


def test_renamed_lead_status_is_maybe_with_its_reason():
    status, reason = decide_status(True, "low", None, None, False,
                                   "A photo taken at the same second is in Photos as X.JPG, with another size")
    assert status == "MAYBE"
    assert "same second" in reason and "X.JPG" in reason


def test_name_homonym_status_reason_unchanged():
    status, reason = decide_status(True, "low", None, None, False,
                                   "Same name in Photos, but different size and capture time")
    assert status == "MAYBE"
    assert "same name in apple photos" in reason.lower()
