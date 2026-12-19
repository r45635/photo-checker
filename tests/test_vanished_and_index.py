"""Vanished files between two scans of a folder, and OneDrive index freshness."""
import json
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
import asyncio

import api.main as main
import photo_checker as real_pc


# ── _vanished_since ───────────────────────────────────────────────────────────

def test_vanished_since_keeps_only_files_gone_from_disk(tmp_path):
    kept = tmp_path / "kept.jpg"
    kept.write_bytes(b"x")
    moved_in_scan = tmp_path / "rescanned.jpg"
    moved_in_scan.write_bytes(b"x")
    previous = [
        {"filename": "kept.jpg", "path": str(kept), "safe_to_delete": "NO"},        # still on disk
        {"filename": "gone.jpg", "path": str(tmp_path / "gone.jpg"), "safe_to_delete": "NO"},
        {"filename": "yes.jpg", "path": str(tmp_path / "yes.jpg"), "safe_to_delete": "YES"},
        {"filename": "rescanned.jpg", "path": str(moved_in_scan), "safe_to_delete": "MAYBE"},
    ]
    current = [{"path": str(moved_in_scan)}]
    gone = main._vanished_since(previous, current)
    assert [g["filename"] for g in gone] == ["gone.jpg", "yes.jpg"]
    assert main._unbacked(gone) == 1


# ── end to end through /api/scan ──────────────────────────────────────────────

@pytest.fixture
def app_env(tmp_path, monkeypatch):
    """A results dir, a photo folder, and a fake _do_scan listing what is on disk."""
    results = tmp_path / "results"
    folder = tmp_path / "Famille"
    folder.mkdir()
    monkeypatch.setattr(main, "RESULTS_DIR", results)
    monkeypatch.setattr(main, "library_access_problem", lambda: None)
    monkeypatch.setattr(main, "_check_photos_permission", lambda: "ok")
    status = {}

    def fake_scan(folder_path, recursive, onedrive=False, on_progress=None,
                  refresh_onedrive=None, scan_info=None):
        recs = [{"filename": p.name, "path": str(p), "size_kb": 1,
                 "safe_to_delete": status.get(p.name, "NO"), "found_in": "—"}
                for p in sorted(folder_path.iterdir())]
        return "log", recs

    monkeypatch.setattr(main, "_do_scan", fake_scan)
    return None, folder, status


def _post_scan(**body) -> str:
    async def run():
        resp = await main.scan(main.ScanBody(**body))
        return "".join([c if isinstance(c, str) else c.decode() async for c in resp.body_iterator])
    return asyncio.run(run())


def _scan(client, folder):
    text = _post_scan(folder=str(folder))
    assert '"type": "done"' in text
    return [x for x in main.list_results() if x["folder"] == str(folder.resolve())][0]


def test_rescan_flags_files_vanished_outside_the_app(app_env):
    client, folder, status = app_env
    for n in ("a.jpg", "b.jpg", "c.jpg"):
        (folder / n).write_bytes(b"x")
    status["c.jpg"] = "YES"
    first = _scan(client, folder)
    assert first["vanished"] == 0

    (folder / "a.jpg").unlink()   # NO photo, gone outside the app
    (folder / "c.jpg").unlink()   # YES photo, gone too
    second = _scan(client, folder)
    assert second["vanished"] == 2
    assert second["vanished_unbacked"] == 1
    assert second["vanished_since"]
    v = main.get_vanished(second["slug"])
    assert {r["filename"] for r in v["records"]} == {"a.jpg", "c.jpg"}


def test_vanished_list_survives_a_second_rescan_until_dismissed(app_env):
    client, folder, _ = app_env
    for n in ("a.jpg", "b.jpg"):
        (folder / n).write_bytes(b"x")
    _scan(client, folder)
    (folder / "a.jpg").unlink()
    slug = _scan(client, folder)["slug"]
    assert _scan(client, folder)["vanished"] == 1          # still shown
    assert main.dismiss_vanished(slug) == {"status": "dismissed"}
    assert _scan(client, folder)["vanished"] == 0          # dismissed, not re-raised
    assert main.get_vanished(slug)["records"] == []


def test_file_back_on_disk_is_no_longer_vanished(app_env):
    client, folder, _ = app_env
    (folder / "a.jpg").write_bytes(b"x")
    _scan(client, folder)
    (folder / "a.jpg").unlink()
    assert _scan(client, folder)["vanished"] == 1
    (folder / "a.jpg").write_bytes(b"x")                   # restored
    assert _scan(client, folder)["vanished"] == 0


def test_scan_meta_remembers_onedrive_and_recursive(app_env):
    client, folder, _ = app_env
    (folder / "a.jpg").write_bytes(b"x")
    assert '"type": "done"' in _post_scan(folder=str(folder), recursive=True, onedrive=True)
    item = main.list_results()[0]
    assert item["onedrive"] is True and item["recursive"] is True


# ── OneDrive index freshness ──────────────────────────────────────────────────

def _write_cache(tmp_path, monkeypatch, age_hours, remote="onedrive", path="Images", version=None):
    cache = tmp_path / "od.json"
    cache.write_text(json.dumps({
        "version": real_pc.ONEDRIVE_CACHE_VERSION if version is None else version,
        "fetched_at": (datetime.now() - timedelta(hours=age_hours)).isoformat(),
        "remote": remote, "path": path, "files": {"a.jpg": [1], "b.jpg": [2]},
    }))
    monkeypatch.setattr(real_pc, "ONEDRIVE_CACHE_FILE", cache)


def test_cache_info_reports_age_and_count(tmp_path, monkeypatch):
    _write_cache(tmp_path, monkeypatch, age_hours=7)
    info = real_pc.onedrive_cache_info("onedrive", "Images")
    assert info["count"] == 2
    assert 6.9 < info["age_hours"] < 7.1


@pytest.mark.parametrize("kw", [{"remote": "other"}, {"path": "Docs"}, {"version": 1}])
def test_cache_info_none_for_another_index(tmp_path, monkeypatch, kw):
    _write_cache(tmp_path, monkeypatch, age_hours=0, **kw)
    assert real_pc.onedrive_cache_info("onedrive", "Images") is None


def test_cache_info_none_without_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(real_pc, "ONEDRIVE_CACHE_FILE", tmp_path / "missing.json")
    assert real_pc.onedrive_cache_info("onedrive", "Images") is None
    assert real_pc.onedrive_needs_refresh("onedrive", "Images") is True


@pytest.mark.parametrize("age,needs", [(0.2, False), (real_pc.ONEDRIVE_AUTO_REFRESH_HRS + 0.1, True), (7, True)])
def test_needs_refresh_by_age(tmp_path, monkeypatch, age, needs):
    _write_cache(tmp_path, monkeypatch, age_hours=age)
    assert real_pc.onedrive_needs_refresh("onedrive", "Images") is needs


@pytest.mark.parametrize("requested,stale,expected", [
    (None, True, True),     # automatic, stale → refresh
    (None, False, False),   # automatic, fresh → reuse
    (False, True, False),   # user unticked
    (True, False, True),    # user forced
])
def test_do_scan_refresh_decision(tmp_path, monkeypatch, requested, stale, expected):
    img = tmp_path / "a.jpg"
    img.write_bytes(b"\xff\xd8\xff\xd9")
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"onedrive": {"remote": "onedrive", "path": "Images"}}))
    monkeypatch.setattr(main, "_CONFIG_FILE", cfg)
    pc = MagicMock()
    pc.scan_folder.return_value = [img]
    pc.load_apple_photos_filenames.return_value = None
    pc._check_apple_detail.return_value = (False, "none", "not found")
    pc.load_onedrive_filenames.return_value = {}
    pc.check_onedrive.side_effect = lambda name, idx: name.lower() in idx
    pc.status_label.side_effect = real_pc.status_label
    pc.onedrive_match.side_effect = real_pc.onedrive_match
    pc.decide_status.side_effect = real_pc.decide_status
    pc.file_capture_time.return_value = None
    pc.onedrive_needs_refresh.return_value = stale
    pc.onedrive_cache_info.return_value = {"fetched_at": "2026-12-19T06:00:00", "age_hours": 0, "count": 0}
    info: dict = {}
    with (patch.dict("sys.modules", {"photo_checker": pc}),
          patch.object(main, "_find_apple_photo", return_value=None)):
        main._do_scan(tmp_path, recursive=False, onedrive=True,
                      refresh_onedrive=requested, scan_info=info)
    assert pc.load_onedrive_filenames.call_args.kwargs["force_refresh"] is expected
    assert info["onedrive_index_at"] == "2026-12-19T06:00:00"


# ── upload folder indexed with the scanned folder ─────────────────────────────

@pytest.mark.parametrize("path,upload,expected", [
    ("Images", "PhotoChecker", ["PhotoChecker"]),
    ("Images", None, ["PhotoChecker"]),               # default upload folder
    ("", "PhotoChecker", []),                         # whole drive covers it
    ("Images", "Images", []),
    ("Images", "Images/PhotoChecker", []),            # inside the indexed folder
    ("/Images/", "/PhotoChecker/", ["PhotoChecker"]),
])
def test_onedrive_extra_paths(path, upload, expected):
    if upload is None:
        assert real_pc.onedrive_extra_paths(path) == expected
    else:
        assert real_pc.onedrive_extra_paths(path, upload) == expected


@pytest.fixture
def od(tmp_path, monkeypatch):
    monkeypatch.setattr(real_pc, "ONEDRIVE_CACHE_FILE", tmp_path / "od.json")
    monkeypatch.setattr(real_pc, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(real_pc, "rclone_available", lambda: True)
    monkeypatch.setattr(real_pc, "onedrive_remotes", lambda: ["onedrive"])
    listings = {"Images": {"a.jpg": [1], "same.jpg": [5]}, "PhotoChecker": {"up.jpg": [2], "same.jpg": [6]}}
    calls = []

    def fake_fetch(remote, path="", on_progress=None):
        calls.append(path)
        if path not in listings:
            raise RuntimeError("rclone lsf exited with code 3")
        return {k: list(v) for k, v in listings[path].items()}

    monkeypatch.setattr(real_pc, "_fetch_onedrive_filenames", fake_fetch)
    return listings, calls


def test_index_merges_upload_folder(od):
    _, calls = od
    files = real_pc.load_onedrive_filenames("onedrive", "Images", extra_paths=["PhotoChecker"])
    assert files["up.jpg"] == [2] and files["a.jpg"] == [1]
    assert sorted(files["same.jpg"]) == [5, 6]
    assert calls == ["Images", "PhotoChecker"]
    info = real_pc.onedrive_cache_info("onedrive", "Images", ["PhotoChecker"])
    assert info["count"] == 3 and info["paths"] == ["Images", "PhotoChecker"]


def test_missing_upload_folder_is_skipped_not_fatal(od):
    files = real_pc.load_onedrive_filenames("onedrive", "Images", extra_paths=["Nope"])
    assert files is not None and "a.jpg" in files


def test_cache_without_upload_folder_is_rebuilt(od):
    _, calls = od
    real_pc.load_onedrive_filenames("onedrive", "Images")
    assert real_pc.onedrive_cache_info("onedrive", "Images", ["PhotoChecker"]) is None
    real_pc.load_onedrive_filenames("onedrive", "Images", extra_paths=["PhotoChecker"])
    assert calls == ["Images", "Images", "PhotoChecker"]          # not served from the old cache


def test_cache_add_records_an_upload(od):
    real_pc.load_onedrive_filenames("onedrive", "Images", extra_paths=["PhotoChecker"])
    real_pc.onedrive_cache_add("onedrive", "New Photo.JPG", 42)
    files = real_pc.load_onedrive_filenames("onedrive", "Images", extra_paths=["PhotoChecker"])
    assert files["new photo.jpg"] == [42]
    assert real_pc.onedrive_match("New Photo.JPG", 42, files) == "size"


# ── end-of-scan notification ──────────────────────────────────────────────────

def _recs(*statuses):
    return [{"safe_to_delete": s} for s in statuses]


def test_short_scan_no_notification():
    assert main.scan_notification("F", _recs("YES"), [], main.NOTIFY_MIN_SECONDS - 1) is None


def test_long_scan_counts():
    title, body = main.scan_notification("Famille", _recs("YES", "YES", "MAYBE", "NO"), [], 60)
    assert title == "Scan terminé : Famille"
    assert body == "2 YES · 1 MAYBE · 1 NO"


def test_long_scan_with_vanished_unbacked():
    _, body = main.scan_notification("F", _recs("YES"), _recs("NO", "MAYBE", "YES"), 60)
    assert "⚠ 3 fichiers disparus, dont 2 sauvegardés nulle part" in body


def test_long_scan_with_one_vanished_backed_up():
    _, body = main.scan_notification("F", _recs("YES"), _recs("YES"), 60)
    assert body.endswith("⚠ 1 fichier disparu")


def test_failed_long_scan():
    title, body = main.scan_notification("F", [], [], 60, error="rclone exploded")
    assert title == "Scan échoué : F" and body == "rclone exploded"


class _FakeNotifier:
    def __init__(self, fail=False):
        self.prepared, self.sent, self.fail = 0, [], fail

    def prepare(self):
        self.prepared += 1

    def notify(self, title, body, slug=None):
        if self.fail:
            raise RuntimeError("UN center gone")
        self.sent.append((title, body, slug))


def test_scan_prepares_then_notifies_with_slug(app_env, monkeypatch):
    _, folder, _ = app_env
    (folder / "a.jpg").write_bytes(b"x")
    n = _FakeNotifier()
    monkeypatch.setattr(main, "_notifier", n)
    monkeypatch.setattr(main, "NOTIFY_MIN_SECONDS", 0)
    slug = _scan(None, folder)["slug"]
    assert n.prepared == 1
    assert n.sent == [("Scan terminé : Famille", "0 YES · 0 MAYBE · 1 NO", slug)]


def test_notification_failure_does_not_fail_the_scan(app_env, monkeypatch):
    _, folder, _ = app_env
    (folder / "a.jpg").write_bytes(b"x")
    monkeypatch.setattr(main, "_notifier", _FakeNotifier(fail=True))
    monkeypatch.setattr(main, "NOTIFY_MIN_SECONDS", 0)
    assert _scan(None, folder)["total"] == 1


def test_no_notifier_in_dev(app_env, monkeypatch):
    _, folder, _ = app_env
    (folder / "a.jpg").write_bytes(b"x")
    monkeypatch.setattr(main, "_notifier", None)
    assert _scan(None, folder)["total"] == 1


def test_notifications_state(monkeypatch):
    monkeypatch.setattr(main, "_notifier", None)
    assert main.notifications_state() == {"state": "unavailable"}

    class N:
        def refresh(self):
            pass

        def state(self):
            return "denied"
    monkeypatch.setattr(main, "_notifier", N())
    assert main.notifications_state() == {"state": "denied"}
