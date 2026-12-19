"""Server-side guard on /api/delete and /api/move: nothing outside the scan, and
nothing that is not YES deleted without the explicit force the UI sends after
the user typed DELETE. A refused request touches no file."""
import json

import pytest
from fastapi import HTTPException

import api.main as main


@pytest.fixture
def scan(tmp_path, monkeypatch):
    """A result file with one YES, one NO and one MAYBE photo, all on disk,
    plus a file on disk that the scan never saw."""
    monkeypatch.setattr(main, "RESULTS_DIR", tmp_path)
    monkeypatch.setattr("send2trash.send2trash", lambda p: __import__("os").remove(p))
    photos = tmp_path / "photos"
    photos.mkdir()
    files = {}
    for name in ("yes.jpg", "no.jpg", "maybe.jpg", "outside.jpg"):
        f = photos / name
        f.write_bytes(b"x")
        files[name] = f
    records = [
        {"filename": "yes.jpg", "path": str(files["yes.jpg"]), "safe_to_delete": "YES"},
        {"filename": "no.jpg", "path": str(files["no.jpg"]), "safe_to_delete": "NO"},
        {"filename": "maybe.jpg", "path": str(files["maybe.jpg"]), "safe_to_delete": "MAYBE"},
    ]
    (tmp_path / "S.json").write_text(json.dumps(records))
    return files


def _delete(paths, force=False):
    return main.delete_files(main.DeleteBody(paths=[str(p) for p in paths], slug="S", force=force))


def _remaining():
    return {r["filename"] for r in json.loads((main.RESULTS_DIR / "S.json").read_text())}


def test_yes_without_force_is_trashed(scan):
    out = _delete([scan["yes.jpg"]])
    assert out["deleted"] == [str(scan["yes.jpg"])]
    assert not scan["yes.jpg"].exists()
    assert _remaining() == {"no.jpg", "maybe.jpg"}


@pytest.mark.parametrize("name", ["no.jpg", "maybe.jpg"])
def test_not_yes_without_force_is_refused(scan, name):
    with pytest.raises(HTTPException) as exc:
        _delete([scan[name]])
    assert exc.value.status_code == 403
    assert scan[name].exists()
    assert _remaining() == {"yes.jpg", "no.jpg", "maybe.jpg"}


@pytest.mark.parametrize("name", ["no.jpg", "maybe.jpg"])
def test_not_yes_with_force_is_trashed(scan, name):
    out = _delete([scan[name]], force=True)
    assert out["deleted"] == [str(scan[name])]
    assert not scan[name].exists()


@pytest.mark.parametrize("force", [False, True])
def test_path_outside_scan_refused_even_with_force(scan, force):
    with pytest.raises(HTTPException) as exc:
        _delete([scan["outside.jpg"]], force=force)
    assert exc.value.status_code == 403
    assert scan["outside.jpg"].exists()


def test_mixed_request_refused_whole(scan):
    """One bad path refuses the whole request: the YES next to it stays too."""
    with pytest.raises(HTTPException):
        _delete([scan["yes.jpg"], scan["no.jpg"]])
    assert scan["yes.jpg"].exists() and scan["no.jpg"].exists()


def test_move_refuses_path_outside_scan(scan, tmp_path):
    dest = tmp_path / "dest"
    with pytest.raises(HTTPException) as exc:
        main.move_files(main.MoveBody(paths=[str(scan["outside.jpg"])], dest=str(dest), slug="S"))
    assert exc.value.status_code == 403
    assert scan["outside.jpg"].exists()
    assert not dest.exists()


def test_move_of_scanned_no_photo_still_works(scan, tmp_path):
    """The deliberate 'move NO/MAYBE elsewhere' path of the UI keeps working."""
    dest = tmp_path / "dest"
    out = main.move_files(main.MoveBody(paths=[str(scan["no.jpg"])], dest=str(dest), slug="S"))
    assert out["moved"] == [str(scan["no.jpg"])]
    assert (dest / "no.jpg").exists()
