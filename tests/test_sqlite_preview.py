"""Photos preview without osxphotos: asset from Photos.sqlite, image from the
library's derivatives (osxphotos misses some assets on macOS 27)."""
import io
import sqlite3

import pytest
from PIL import Image

import api.main as main

UUID_A = "A1B2C3D4-0000-0000-0000-000000000001"
UUID_B = "B1B2C3D4-0000-0000-0000-000000000002"
UUID_C = "C1B2C3D4-0000-0000-0000-000000000003"


def _jpeg(path, size=(64, 48)):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, (10, 120, 200)).save(path, "JPEG")


@pytest.fixture
def library(tmp_path, monkeypatch):
    lib = tmp_path / "Photos Library.photoslibrary"
    (lib / "database").mkdir(parents=True)
    db = lib / "database" / "Photos.sqlite"
    con = sqlite3.connect(db)
    con.executescript("""
        CREATE TABLE ZASSET (Z_PK INTEGER PRIMARY KEY, ZUUID TEXT, ZFILENAME TEXT, ZDIRECTORY TEXT,
                             ZDATECREATED REAL, ZFAVORITE INTEGER, ZKIND INTEGER, ZTRASHEDSTATE INTEGER);
        CREATE TABLE ZADDITIONALASSETATTRIBUTES (Z_PK INTEGER PRIMARY KEY, ZASSET INTEGER,
                             ZORIGINALFILENAME TEXT, ZORIGINALFILESIZE INTEGER,
                             ZEXIFTIMESTAMPSTRING TEXT, ZTIMEZONEOFFSET INTEGER);
    """)
    rows = [
        # pk, uuid, stored file, dir, created, fav, kind, trashed, original name, size
        (1, UUID_A, f"{UUID_A}.jpeg", "A", 365943694.0, 1, 0, 0, "2012-08-02 11.28.14.jpg", 1000),
        (2, UUID_B, f"{UUID_B}.heic", "B", 0.0, 0, 0, 0, "IMG_1495.HEIC", 2000),
        (3, UUID_C, f"{UUID_C}.jpeg", "C", 0.0, 0, 0, 0, "Dup.jpg", 3000),   # homonyms:
        (4, UUID_A[:-1] + "9", "x.jpeg", "A", 0.0, 0, 0, 0, "Dup.jpg", 4000),  # sizes decide
        (5, "D0000000-0000-0000-0000-000000000005", "t.jpeg", "D", 0.0, 0, 0, 1, "Trashed.jpg", 1),
    ]
    for pk, uuid, f, d, created, fav, kind, trashed, name, size in rows:
        con.execute("INSERT INTO ZASSET VALUES (?,?,?,?,?,?,?,?)", (pk, uuid, f, d, created, fav, kind, trashed))
        exif = "2012:08:02 11:28:14" if pk == 1 else None
        tz = 7200 if pk == 2 else None
        con.execute("INSERT INTO ZADDITIONALASSETATTRIBUTES VALUES (?,?,?,?,?,?)", (pk, pk, name, size, exif, tz))
    con.commit()
    con.close()
    monkeypatch.setattr(main, "_photos_library_path", lambda: db)
    monkeypatch.setattr(main, "library_access_problem", lambda: None)
    monkeypatch.setattr(main, "_find_apple_photo", lambda *a, **k: None)  # osxphotos misses it
    return lib


def test_asset_found_by_original_name(library):
    a = main._sqlite_asset("2012-08-02 11.28.14.jpg")
    assert a["uuid"] == UUID_A and a["favorite"] is True
    assert a["date"] == "2012-08-02T11:28:14"   # camera local time, not this Mac's zone


def test_asset_cross_format_stem(library):
    a = main._sqlite_asset("IMG_1495.JPG")
    assert a["uuid"] == UUID_B
    assert a["date"] == "2001-01-01T02:00:00"   # no EXIF string: created (UTC) + its offset


def test_asset_copy_suffix(library):
    assert main._sqlite_asset("IMG_1495 (1).HEIC")["uuid"] == UUID_B


def test_homonym_resolved_by_backup_size(library, tmp_path):
    backup = tmp_path / "Dup.jpg"
    backup.write_bytes(b"x" * 4000)
    assert main._sqlite_asset("Dup.jpg", str(backup))["uuid"].endswith("9")


def test_trashed_and_unknown_are_none(library):
    assert main._sqlite_asset("Trashed.jpg") is None
    assert main._sqlite_asset("nothing.jpg") is None


def test_like_wildcards_in_stem_are_literal(library):
    assert main._sqlite_asset("IMG%1495.JPG") is None
    assert main._sqlite_asset("IMG_149_.JPG") is None


def test_source_prefers_largest_derivative(library):
    small = library / "resources" / "derivatives" / "A" / f"{UUID_A}_1_102_o.jpeg"
    big = library / "resources" / "derivatives" / "masters" / "A" / f"{UUID_A}_4_5005_c.jpeg"
    _jpeg(small, (32, 24))
    _jpeg(big, (640, 480))
    src, is_video = main._sqlite_asset_source(main._sqlite_asset("2012-08-02 11.28.14.jpg"))
    assert src == big and is_video is False


def test_source_falls_back_to_local_original(library):
    orig = library / "originals" / "B" / f"{UUID_B}.heic"
    orig.parent.mkdir(parents=True)
    orig.write_bytes(b"x")
    src, _ = main._sqlite_asset_source(main._sqlite_asset("IMG_1495.HEIC"))
    assert src == orig


def test_source_none_without_any_file(library):
    assert main._sqlite_asset_source(main._sqlite_asset("Dup.jpg")) is None


def test_thumbnail_endpoint_uses_derivative(library):
    _jpeg(library / "resources" / "derivatives" / "A" / f"{UUID_A}_1_105_c.jpeg", (800, 600))
    resp = main.get_apple_thumbnail(filename="2012-08-02 11.28.14.jpg", size=200, path=None)
    assert resp.media_type == "image/jpeg"
    assert max(Image.open(io.BytesIO(resp.body)).size) <= 200


def test_apple_info_gives_uuid(library):
    info = main.get_apple_info(filename="2012-08-02 11.28.14.jpg", path=None)
    assert info["uuid"] == UUID_A and info["favorite"] is True
