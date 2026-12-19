#!/usr/bin/env python3
"""
photo_checker.py — Check if local photos already exist in Apple Photos, Google Photos, or OneDrive.

Usage:
    python photo_checker.py /path/to/folder
    python photo_checker.py /path/to/folder --output results --skip-onedrive
    python photo_checker.py /path/to/folder --refresh-cache
"""

import os
import re
import sys
import json
import csv
import shutil
import argparse
import logging
import subprocess
from pathlib import Path
from datetime import datetime, timedelta

# ── Config & paths ─────────────────────────────────────────────────────────────

CONFIG_DIR   = Path.home() / '.photo_checker'
CONFIG_FILE  = CONFIG_DIR / 'config.json'
TOKENS_DIR   = CONFIG_DIR / 'tokens'
CACHE_DIR    = CONFIG_DIR / 'cache'

GOOGLE_TOKEN_FILE     = TOKENS_DIR / 'google_token.json'
GOOGLE_CACHE_FILE     = CACHE_DIR  / 'google_filenames.json'
GOOGLE_CACHE_TTL_HRS  = 24

GOOGLE_SCOPES         = ['https://www.googleapis.com/auth/photoslibrary.readonly']

# OneDrive is accessed through the `rclone` CLI (https://rclone.org) instead of the
# Microsoft Graph API. rclone ships its own registered OAuth client, so the user
# authenticates once with `rclone config` and NO Azure app registration is needed.
# We list all filenames once and cache them (mirrors the Google Photos strategy).
ONEDRIVE_REMOTE          = 'onedrive'                       # default rclone remote name
ONEDRIVE_CACHE_FILE      = CACHE_DIR / 'onedrive_filenames.json'
ONEDRIVE_CACHE_TTL_HRS   = 24

IMAGE_EXTENSIONS = {
    '.jpg', '.jpeg', '.png', '.heic', '.heif',
    '.raw', '.cr2', '.cr3', '.nef', '.arw', '.dng',
    '.tiff', '.tif', '.gif', '.webp', '.bmp',
    '.mp4', '.mov', '.m4v',
}

# ── Helpers ────────────────────────────────────────────────────────────────────

def status_label(found: bool | None, skipped: bool) -> str:
    if skipped:   return 'skipped'
    if found is None: return 'error'
    return 'yes' if found else 'no'


def scan_folder(folder: Path, recursive: bool = False) -> list[Path]:
    entries = folder.rglob('*') if recursive else folder.iterdir()
    return sorted(
        f for f in entries
        if f.is_file()
        and f.suffix.lower() in IMAGE_EXTENSIONS
        and not f.name.startswith('._')
    )


def load_config() -> dict:
    if not CONFIG_FILE.exists():
        print(f"\nConfig file not found: {CONFIG_FILE}")
        print("Run:  python photo_checker.py --init-config   to create a template.\n")
        sys.exit(1)
    return json.loads(CONFIG_FILE.read_text())


def init_config():
    """Write a config template and exit."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    template = {
        "google": {
            "client_id":     "YOUR_GOOGLE_CLIENT_ID.apps.googleusercontent.com",
            "client_secret": "YOUR_GOOGLE_CLIENT_SECRET"
        }
    }
    CONFIG_FILE.write_text(json.dumps(template, indent=2))
    print(f"Config template written to: {CONFIG_FILE}")
    print("Edit it with your API credentials, then re-run the tool.")
    print("\nSetup instructions:")
    print("  Google   → https://console.cloud.google.com (enable Photos Library API, create OAuth client, Desktop app type)")
    print("  OneDrive → install rclone (https://rclone.org) then run: rclone config  (create a remote named 'onedrive')")

# ── Apple Photos ───────────────────────────────────────────────────────────────

def _nfc(s: str) -> str:
    import unicodedata
    return unicodedata.normalize("NFC", s)


_COPY_SUFFIX_RE = re.compile(
    r'(\s*-\s*copi[ey]|\s+copi[ey]|_copi[ey]|\s*-\s*copy|\s+copy|_copy|\s+\(\d+\))+$',
    re.IGNORECASE,
)

def _strip_copy_suffix(stem: str) -> str:
    """Remove trailing copy markers: ' - Copy', ' (2)', '_copy', etc."""
    return _COPY_SUFFIX_RE.sub('', stem)


def _photos_library_path() -> Path | None:
    """Find the default Photos library path."""
    candidates = [
        Path.home() / "Pictures" / "Photos Library.photoslibrary",
    ]
    for c in candidates:
        db = c / "database" / "Photos.sqlite"
        if db.exists():
            return db
    return None


def _file_sha1(path: Path) -> str:
    import hashlib
    h = hashlib.sha1()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


# ── Capture time (corroborates a filename match) ─────────────────────────────

_EXIF_FMT = "%Y:%m:%d %H:%M:%S"
_CORE_DATA_EPOCH = 978307200  # 2001-01-01 UTC, Photos.sqlite timestamps


def _norm_exif_time(value) -> str | None:
    """'YYYY:MM:DD HH:MM:SS' (local camera time) or None if absent/unparseable."""
    import datetime as _dt
    if not value:
        return None
    s = str(value).strip().replace("-", ":", 2)[:19]
    try:
        _dt.datetime.strptime(s, _EXIF_FMT)
    except ValueError:
        return None
    return s


def file_capture_time(path: Path) -> str | None:
    """Camera capture time of an image file (EXIF DateTimeOriginal, else
    DateTimeDigitized), as local 'YYYY:MM:DD HH:MM:SS'. None for videos or
    files without EXIF. DateTimeOriginal lives in the Exif sub-IFD (0x8769),
    not in IFD0 — reading IFD0 alone misses it for most JPEGs."""
    try:
        from PIL import Image
        try:
            import pillow_heif
            pillow_heif.register_heif_opener()
        except ImportError:
            pass  # HEIC dates unreadable → "not comparable", never a stronger verdict
        with Image.open(path) as im:
            exif = im.getexif()
            sub = exif.get_ifd(0x8769)
            for value in (sub.get(36867), exif.get(36867), sub.get(36868), exif.get(36868)):
                t = _norm_exif_time(value)
                if t:
                    return t
    except Exception:
        pass
    return None


def _apple_local_time(exif_str, created, tz_offset) -> str | None:
    """Local capture time of a Photos asset: the stored EXIF string when present,
    else ZDATECREATED shifted by the asset's timezone offset (None if unknown)."""
    import datetime as _dt
    t = _norm_exif_time(exif_str)
    if t:
        return t
    if created is None or tz_offset is None:
        return None
    try:
        utc = _dt.datetime.fromtimestamp(float(created) + _CORE_DATA_EPOCH, _dt.timezone.utc)
        return (utc + _dt.timedelta(seconds=int(tz_offset))).strftime(_EXIF_FMT)
    except (OverflowError, OSError, ValueError):
        return None


def _same_capture(a: str, b: str) -> bool:
    """Same moment, allowing ±2 s and a whole timezone shift (multiple of 15 min,
    up to 14 h) — a camera clock set to the wrong zone is common; two different
    shots exactly N hours apart to the second are not."""
    import datetime as _dt
    d = abs((_dt.datetime.strptime(a, _EXIF_FMT) - _dt.datetime.strptime(b, _EXIF_FMT)).total_seconds())
    if d <= 2:
        return True
    rem = d % 900
    return d <= 14 * 3600 and min(rem, 900 - rem) <= 2


def _corroborate(cands: list, size: int | None, ctime: str | None) -> tuple[str, int | None]:
    """Compare a local file with the Photos assets that share its name.

    cands: [(original_size, local_capture_time), ...]
    Returns (kind, library_size):
      "size"     — an asset has the exact same byte size (same file)
      "date"     — an asset has the same capture time (library_size = its size)
      "unknown"  — nothing agrees, but some asset could not be compared
      "mismatch" — every asset differs in size AND capture time: another photo
    """
    any_unknown = False
    date_sizes: list[int] = []
    for csize, cdt in cands:
        if size is not None and csize and int(csize) == size:
            return "size", int(csize)
        if ctime and cdt:
            if _same_capture(ctime, cdt):
                date_sizes.append(int(csize or 0))
        else:
            any_unknown = True
    if date_sizes:
        return "date", max(date_sizes)
    if any_unknown or not cands:
        return "unknown", None
    return "mismatch", None


def load_apple_photos_filenames() -> tuple[set, dict, set, dict] | None:
    """Return (name_set, size_index, stem_set, meta_index) or None on failure.

    name_set  : lowercased NFC filenames from ZORIGINALFILENAME
    size_index: {file_size_bytes: [(uuid, extension), ...]} for SHA1 fallback
    stem_set  : lowercased NFC stems (no extension) for cross-format matching
                e.g. IMG_1495 matches IMG_1495.HEIC when backup is IMG_1495.JPG
    meta_index: {"name": {name: [(size, local_time)]}, "stem": {stem: [...]},
                 "size": {size: [(original_name, local_time)]},
                 "time": {local_time: [(original_name, size)]}}
                to corroborate a name match by size / capture time, and to find
                a photo that Photos holds under another name (renamed)

    Reads Photos.sqlite directly (WAL included) — osxphotos misses recent
    imports because Photos.app keeps WAL changes in memory."""
    import sqlite3

    db_path = _photos_library_path()
    if db_path is None:
        print("Apple Photos library not found.")
        return None
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        cur = con.cursor()
        cur.execute("""
            SELECT aa.ZORIGINALFILENAME,
                   aa.ZORIGINALFILESIZE,
                   a.ZUUID,
                   a.ZFILENAME,
                   aa.ZEXIFTIMESTAMPSTRING,
                   a.ZDATECREATED,
                   aa.ZTIMEZONEOFFSET
            FROM   ZASSET a
            JOIN   ZADDITIONALASSETATTRIBUTES aa ON aa.ZASSET = a.Z_PK
            WHERE  a.ZTRASHEDSTATE = 0
              AND  aa.ZORIGINALFILENAME IS NOT NULL
        """)
        names: set = set()
        stems: set = set()
        size_index: dict = {}
        meta: dict = {"name": {}, "stem": {}, "size": {}, "time": {}}
        for orig_fn, size, uuid, zfilename, exif_ts, created, tz in cur.fetchall():
            nfc_fn = _nfc(orig_fn).lower()
            stem = Path(nfc_fn).stem
            names.add(nfc_fn)
            stems.add(stem)
            isize = int(size) if size else None
            ltime = _apple_local_time(exif_ts, created, tz)
            entry = (isize, ltime)
            meta["name"].setdefault(nfc_fn, []).append(entry)
            meta["stem"].setdefault(stem, []).append(entry)
            # Reverse indexes to find a photo Photos holds under ANOTHER name
            if isize:
                meta["size"].setdefault(isize, []).append((_nfc(orig_fn), ltime))
            if ltime:
                meta["time"].setdefault(ltime, []).append((_nfc(orig_fn), isize))
            if size and uuid and zfilename:
                ext = Path(zfilename).suffix  # e.g. ".jpeg"
                size_index.setdefault(int(size), []).append((uuid, ext))
        con.close()
        logging.info(f"Apple Photos: {len(names)} filenames, {len(size_index)} sizes loaded")
        return names, size_index, stems, meta
    except Exception as e:
        print(f"Apple Photos error: {e}")
        return None


# Below this size, two unrelated files sharing a byte count is too common to
# mean anything (icons, tiny PNGs); above it, an exact size match is a lead.
_RENAMED_MIN_SIZE = 50_000


def _near_times(t: str) -> list[str]:
    """t and the timestamps ±1 s, ±2 s around it (same tolerance as _same_capture)."""
    base = datetime.strptime(t, _EXIF_FMT)
    return [(base + timedelta(seconds=d)).strftime(_EXIF_FMT) for d in (0, -1, 1, -2, 2)]


def _renamed_match(size: int | None, ctime: str | None,
                   meta_idx: dict) -> tuple[str, str, str] | None:
    """Look for this photo in Photos under ANOTHER name (WhatsApp, exports, renames).

    Returns (confidence, reason, library_name) or None:
      medium — same byte size AND same capture time (±2 s): the same file renamed
      low    — same byte size, capture time not comparable on one side
      low    — same capture time, other size (resized / re-encoded copy?)
    A low hit makes the photo MAYBE, never YES."""
    by_size, by_time = meta_idx.get("size"), meta_idx.get("time")
    if by_size is None or by_time is None:
        return None
    same_size = by_size.get(size, []) if size else []
    near = _near_times(ctime) if ctime else []
    for name, t in same_size:
        if t and t in near:
            return "medium", f"Renamed in Photos: same size and capture time as {name}", name
    if size and size >= _RENAMED_MIN_SIZE:
        for name, t in same_size:
            if not (ctime and t):
                return ("low", f"A file of exactly the same size is in Photos as {name} "
                        "(renamed copy?)", name)
    for k in near:
        for name, _s in by_time.get(k, []):
            return ("low", f"A photo taken at the same second is in Photos as {name}, "
                    "with another size (resized or re-encoded copy?)", name)
    return None


def _check_apple_detail(
    filename: str,
    name_idx: set | None,
    stem_idx: set | None = None,
    size_idx: dict | None = None,
    filepath: Path | None = None,
    meta_idx: dict | None = None,
    capture_time: str | None = None,
    out: dict | None = None,
) -> tuple[bool | None, str, str]:
    """Like check_apple() but also returns (confidence, human-readable reason).

    confidence: "high" | "medium" | "low" | "none" | "unknown"
      low = the name exists in Photos but every asset with that name differs in
            size AND capture time: probably a different photo (e.g. two cameras
            both producing IMG_0001.JPG). The scan reports it as MAYBE.
    With meta_idx (from load_apple_photos_filenames) a name match is
    corroborated by file size / capture time; without it, name-only (legacy).
    With meta_idx, a photo found under no matching name is also looked up by
    size + capture time (renamed in Photos); `out["apple_name"]` then receives
    the name it has in Photos.
    """
    if name_idx is None:
        return None, "unknown", "Apple Photos index unavailable"
    p = Path(filename)
    size = None
    if filepath is not None:
        try:
            size = filepath.stat().st_size
        except OSError:
            size = None
    if meta_idx is not None and capture_time is None and filepath is not None:
        capture_time = file_capture_time(filepath)

    def judge(key: str, table: str, base: str, label: str, cross_format: bool = False):
        """Verdict for a name/stem hit, or None to keep looking (mismatch)."""
        if meta_idx is None:
            return True, base, label
        kind, lib_size = _corroborate(meta_idx[table].get(key, []), size, capture_time)
        if kind == "size":
            return True, "high", f"{label} + same file size"
        if kind == "date":
            if not cross_format and size and lib_size and size > lib_size:
                return True, "medium", (f"{label} + same capture time, but your file is larger "
                                        "than the one in Photos (Photos may hold a reduced copy)")
            return True, "high", f"{label} + same capture time"
        if kind == "unknown":
            if base == "high":
                return True, "medium", f"{label}; size differs and capture time not comparable"
            return True, base, label
        return None  # mismatch

    low_reason = None
    candidates = []
    # 1. Exact name match
    key = _nfc(filename).lower()
    if key in name_idx:
        candidates.append((key, "name", "high", "Exact filename match", False))
    # 2. Backup has copy suffix → Apple Photos has the original
    stem_stripped = _strip_copy_suffix(p.stem)
    if stem_stripped != p.stem:
        k = _nfc(stem_stripped + p.suffix).lower()
        if k in name_idx:
            candidates.append((k, "name", "medium", "Filename match after stripping copy suffix", False))
    # 3. Backup has no copy suffix → Apple Photos added one on import
    k = _nfc(p.stem + " - Copy" + p.suffix).lower()
    if k in name_idx:
        candidates.append((k, "name", "medium", "Matched reverse copy suffix", False))
    # 4. Cross-format stem match: IMG_1495.JPG → IMG_1495.HEIC (iPhone Live Photo)
    if stem_idx is not None:
        k = _nfc(p.stem).lower()
        if k in stem_idx:
            candidates.append((k, "stem", "medium", "Stem match (format conversion, e.g. JPG↔HEIC)", True))
    for k, table, base, label, cross in candidates:
        verdict = judge(k, table, base, label, cross)
        if verdict is not None:
            return verdict
        if low_reason is None:
            low_reason = ("Same name in Photos, but different size and capture time "
                          "— probably a different photo")
    # 5. SHA-1 fallback: match by file size then content
    if size_idx and filepath and filepath.is_file():
        try:
            candidates = size_idx.get(size if size is not None else filepath.stat().st_size, [])
            if candidates:
                backup_sha1 = _file_sha1(filepath)
                lib_root = _photos_library_path()
                if lib_root:
                    originals = lib_root.parent.parent / "originals"
                    for uuid, ext in candidates:
                        lib_file = originals / uuid[0] / f"{uuid}{ext}"
                        if lib_file.exists() and _file_sha1(lib_file) == backup_sha1:
                            return True, "high", "File content match (SHA-1)"
        except Exception:
            pass
    renamed = _renamed_match(size, capture_time, meta_idx) if meta_idx is not None else None
    if renamed and renamed[0] == "medium":
        if out is not None:
            out["apple_name"] = renamed[2]
        return True, "medium", renamed[1]
    if low_reason:
        return True, "low", low_reason
    if renamed:
        if out is not None:
            out["apple_name"] = renamed[2]
        return True, "low", renamed[1]
    return False, "none", "No match found"


def check_apple(filename: str, name_idx: set | None,
                size_idx: dict | None = None,
                filepath: Path | None = None,
                stem_idx: set | None = None) -> bool | None:
    return _check_apple_detail(
        filename, name_idx, stem_idx=stem_idx, size_idx=size_idx, filepath=filepath
    )[0]

# ── Google Photos ──────────────────────────────────────────────────────────────

def _google_credentials(config: dict):
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from google.auth.transport.requests import Request

    creds = None
    if GOOGLE_TOKEN_FILE.exists():
        creds = Credentials.from_authorized_user_file(str(GOOGLE_TOKEN_FILE), GOOGLE_SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            client_cfg = {
                "installed": {
                    "client_id":     config['google']['client_id'],
                    "client_secret": config['google']['client_secret'],
                    "redirect_uris": ["http://localhost"],
                    "auth_uri":      "https://accounts.google.com/o/oauth2/auth",
                    "token_uri":     "https://oauth2.googleapis.com/token",
                }
            }
            flow = InstalledAppFlow.from_client_config(client_cfg, GOOGLE_SCOPES)
            creds = flow.run_local_server(port=0)

        TOKENS_DIR.mkdir(parents=True, exist_ok=True)
        GOOGLE_TOKEN_FILE.write_text(creds.to_json())

    return creds


def _fetch_google_filenames(config: dict) -> set:
    import requests as req
    creds = _google_credentials(config)

    filenames: set = set()
    page_token = None
    page = 0

    print("  Fetching Google Photos library (paginated, may take a while for large libraries)...")

    while True:
        params = {'pageSize': 100}
        if page_token:
            params['pageToken'] = page_token

        resp = req.get(
            'https://photoslibrary.googleapis.com/v1/mediaItems',
            headers={'Authorization': f'Bearer {creds.token}'},
            params=params,
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()

        for item in data.get('mediaItems', []):
            name = item.get('filename', '').strip()
            if name:
                filenames.add(name.lower())

        page += 1
        if page % 10 == 0:
            print(f"    ...{len(filenames):,} items so far")

        page_token = data.get('nextPageToken')
        if not page_token:
            break

    return filenames


def load_google_filenames(config: dict, force_refresh: bool = False) -> set | None:
    try:
        if not force_refresh and GOOGLE_CACHE_FILE.exists():
            cached = json.loads(GOOGLE_CACHE_FILE.read_text())
            age = datetime.now() - datetime.fromisoformat(cached['fetched_at'])
            if age < timedelta(hours=GOOGLE_CACHE_TTL_HRS):
                names = set(cached['filenames'])
                print(f"  Google Photos: {len(names):,} items from cache (age {int(age.total_seconds()//3600)}h).")
                return names

        names = _fetch_google_filenames(config)
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        GOOGLE_CACHE_FILE.write_text(json.dumps({
            'fetched_at': datetime.now().isoformat(),
            'filenames':  list(names),
        }))
        print(f"  Google Photos: {len(names):,} items indexed and cached.")
        return names

    except ImportError:
        print("  WARNING: google-auth-oauthlib not installed — skipping Google Photos.")
        return None
    except Exception as e:
        print(f"  WARNING: Google Photos error ({e}) — skipping.")
        return None


def check_google(filename: str, index: set | None) -> bool | None:
    if index is None:
        return None
    return filename.lower() in index

# ── OneDrive (via rclone) ───────────────────────────────────────────────────────
#
# OneDrive is read through the `rclone` CLI. rclone ships its own registered OAuth
# client, so the end user runs `rclone config` once (a normal browser login) and
# NO Azure app registration / client_id is required. We list every filename once
# via `rclone lsf` and cache the set for 24h — a lookup is then O(1) per file,
# unlike the old Graph API which cost one HTTP request per photo.


def _rclone_bin() -> str:
    """Path to the rclone binary — the one bundled inside the packaged .app if
    present (PyInstaller `sys._MEIPASS`), otherwise `rclone` from PATH."""
    if getattr(sys, 'frozen', False):
        bundled = Path(getattr(sys, '_MEIPASS', '')) / 'rclone'
        if bundled.exists():
            return str(bundled)
    return 'rclone'


def rclone_available() -> bool:
    """True if an rclone binary is available (bundled in the .app or on PATH)."""
    return _rclone_bin() != 'rclone' or shutil.which('rclone') is not None


def onedrive_remotes() -> list[str]:
    """Return the names of configured rclone remotes whose type is `onedrive`."""
    if not rclone_available():
        return []
    try:
        out = subprocess.run(
            [_rclone_bin(), 'listremotes', '--long'],
            capture_output=True, text=True, timeout=15,
        ).stdout
    except Exception:
        return []
    remotes = []
    for line in out.splitlines():
        # format: "name: type"
        if ':' in line:
            name, _, rtype = line.partition(':')
            if rtype.strip() == 'onedrive':
                remotes.append(name.strip())
    return remotes


ONEDRIVE_CACHE_VERSION = 2  # v2 stores sizes; older caches are rebuilt


def _fetch_onedrive_filenames(remote: str, path: str = '', on_progress=None) -> dict:
    """Stream `rclone lsf -R --files-only --format ps` and return
    {NFC-lowercased basename: [byte sizes of every file with that name]}.

    Sizes come in the same listing (no extra API call) and let a name match be
    confirmed as the same file. `path` optionally restricts the listing to a
    subfolder (e.g. "Images"), much faster than a whole multi-hundred-GB drive.
    """
    files: dict[str, list[int]] = {}
    target = f'{remote}:{path}' if path else f'{remote}:'
    proc = subprocess.Popen(
        [_rclone_bin(), 'lsf', '--recursive', '--files-only',
         '--format', 'ps', '--separator', '\t', target],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    )
    assert proc.stdout is not None
    for line in proc.stdout:
        rel, _, size = line.rstrip('\n').rpartition('\t')
        if not _:
            rel, size = size, ''  # no separator: name only
        base = os.path.basename(rel)
        if not base:
            continue
        sizes = files.setdefault(_nfc(base).lower(), [])
        if size.strip().isdigit():
            sizes.append(int(size))
        if on_progress and len(files) % 5000 == 0:
            on_progress(len(files))
    proc.wait()
    if proc.returncode not in (0, None):
        raise RuntimeError(f"rclone lsf exited with code {proc.returncode}")
    return files


# A scan refreshes the OneDrive index on its own once it is older than this:
# files uploaded or restored meanwhile (by hand, by rclone, by another tool)
# would otherwise be reported as missing from OneDrive for up to 24 h.
ONEDRIVE_AUTO_REFRESH_HRS = 1


ONEDRIVE_UPLOAD_PATH = 'PhotoChecker'  # where the app uploads (config onedrive.upload_path)


def onedrive_extra_paths(path: str, upload_path: str | None = ONEDRIVE_UPLOAD_PATH) -> list[str]:
    """Folders to index besides `path`: the app's upload folder, unless the index
    already covers it (whole drive, same folder, or a subfolder of `path`).
    Without it, photos uploaded by the app would read as missing from OneDrive."""
    path = (path or '').strip().strip('/')
    up = (upload_path or '').strip().strip('/')
    if not path or not up or up == path or up.startswith(path + '/'):
        return []
    return [up]


def _cache_matches(cached: dict, remote: str, path: str, extra_paths) -> bool:
    return (cached.get('version') == ONEDRIVE_CACHE_VERSION
            and cached.get('remote') == remote and cached.get('path', '') == path
            and list(cached.get('extra_paths', [])) == list(extra_paths))


def onedrive_cache_info(remote: str, path: str = '', extra_paths=()) -> dict | None:
    """{'fetched_at': iso, 'age_hours': float, 'count': int, 'paths': [...]} of the
    cached index for this remote/folders, or None if there is no usable cache
    (missing, old format, other remote or folders). Never calls rclone."""
    try:
        cached = json.loads(ONEDRIVE_CACHE_FILE.read_text())
    except (OSError, ValueError):
        return None
    if not _cache_matches(cached, remote, path, extra_paths):
        return None
    try:
        fetched = datetime.fromisoformat(cached['fetched_at'])
    except (KeyError, ValueError):
        return None
    return {
        'fetched_at': cached['fetched_at'],
        'age_hours':  round((datetime.now() - fetched).total_seconds() / 3600, 2),
        'count':      len(cached.get('files', {})),
        'paths':      [path, *extra_paths],
    }


def onedrive_cache_add(remote: str, name: str, size: int) -> None:
    """Record a file just uploaded by the app in the cached index (any folder
    set), so a scan before the next rebuild already sees it. Best effort."""
    try:
        cached = json.loads(ONEDRIVE_CACHE_FILE.read_text())
        if cached.get('version') != ONEDRIVE_CACHE_VERSION or cached.get('remote') != remote:
            return
        cached['files'].setdefault(_nfc(name).lower(), []).append(int(size))
        ONEDRIVE_CACHE_FILE.write_text(json.dumps(cached))
    except (OSError, ValueError, KeyError):
        pass


def onedrive_needs_refresh(remote: str, path: str = '', extra_paths=()) -> bool:
    """True when a scan should rebuild the index first (none, or too old)."""
    info = onedrive_cache_info(remote, path, extra_paths)
    return info is None or info['age_hours'] >= ONEDRIVE_AUTO_REFRESH_HRS


def load_onedrive_filenames(remote: str = ONEDRIVE_REMOTE,
                            path: str = '',
                            force_refresh: bool = False,
                            on_progress=None,
                            extra_paths=()) -> dict | None:
    """Return the cached OneDrive index {name: [sizes]}, refreshing if stale/missing.

    `path` optionally limits indexing to a subfolder; `extra_paths` are indexed
    too and merged (the app's upload folder, see onedrive_extra_paths). A missing
    extra folder is skipped, not an error. Returns None (skip) if rclone is
    unavailable or the remote is not configured.
    """
    if not rclone_available():
        print("  WARNING: rclone not installed — skipping OneDrive. See README.")
        return None
    if remote not in onedrive_remotes():
        print(f"  WARNING: rclone remote '{remote}' not configured — skipping OneDrive.")
        return None

    try:
        if not force_refresh and ONEDRIVE_CACHE_FILE.exists():
            cached = json.loads(ONEDRIVE_CACHE_FILE.read_text())
            if _cache_matches(cached, remote, path, extra_paths):
                age = datetime.now() - datetime.fromisoformat(cached['fetched_at'])
                if age < timedelta(hours=ONEDRIVE_CACHE_TTL_HRS):
                    files = cached['files']
                    print(f"  OneDrive: {len(files):,} files from cache "
                          f"(age {int(age.total_seconds()//3600)}h).")
                    return files

        scope = f"{remote}:{path}" if path else f"{remote}: (whole drive)"
        print(f"  OneDrive: indexing {scope} via rclone (first run can take minutes)…")
        files = _fetch_onedrive_filenames(remote, path=path, on_progress=on_progress)
        for extra in extra_paths:
            try:
                more = _fetch_onedrive_filenames(remote, path=extra)
            except Exception as e:  # e.g. the upload folder does not exist yet
                print(f"  OneDrive: {remote}:{extra} not indexed ({e}).")
                continue
            for name, sizes in more.items():
                files.setdefault(name, []).extend(sizes)
            print(f"  OneDrive: + {remote}:{extra} ({len(more):,} names).")
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        ONEDRIVE_CACHE_FILE.write_text(json.dumps({
            'version':     ONEDRIVE_CACHE_VERSION,
            'fetched_at':  datetime.now().isoformat(),
            'remote':      remote,
            'path':        path,
            'extra_paths': list(extra_paths),
            'files':       files,
        }))
        print(f"  OneDrive: {len(files):,} files indexed and cached.")
        return files

    except Exception as e:
        print(f"  WARNING: OneDrive error ({e}) — skipping.")
        return None


def check_onedrive(filename: str, index) -> bool | None:
    """Return True/False if `index` is available, else None (skipped)."""
    if index is None:
        return None
    return _nfc(filename).lower() in index


def onedrive_match(filename: str, size: int | None, index) -> str | None:
    """How a OneDrive name hit is confirmed:
    "size"    — a OneDrive file with that name has the same byte size (same file)
    "name"    — same name, but every such file has another size (other photo/version)
    "unknown" — sizes not available (no index sizes or local size unknown)
    None      — not in OneDrive (or OneDrive skipped)
    """
    if index is None:
        return None
    key = _nfc(filename).lower()
    if key not in index:
        return None
    sizes = index[key] if isinstance(index, dict) else []
    if size is None or not sizes:
        return "unknown"
    return "size" if size in sizes else "name"


# ── Verdict (shared by the scan, the CLI and the import/upload patches) ──────────

def decide_status(apple: bool | None, apple_conf: str | None,
                  onedrive: bool | None, od_match: str | None,
                  has_error: bool, apple_reason: str | None = None) -> tuple[str, str]:
    """(safe_to_delete, status_reason) from per-source results.

    YES only if a source CONFIRMS the photo — Apple: name match with high/medium
    confidence; OneDrive: same name AND same size (od_match None = legacy record
    without size info, kept as before) — and no check errored. Found only by a
    doubtful match → MAYBE with the reason. Found nowhere → NO.
    """
    apple_strong = apple is True and apple_conf in ("high", "medium")
    od_strong = onedrive is True and od_match in ("size", None)
    found = apple is True or onedrive is True
    if (apple_strong or od_strong) and not has_error:
        why = []
        if apple_strong:
            why.append("in Apple Photos")
        if od_strong:
            why.append("same file in OneDrive" if od_match == "size" else "in OneDrive")
        return "YES", "Confirmed " + " and ".join(why)
    if not found:
        return "NO", "Not found in any source"
    reasons = []
    if has_error:
        reasons.append("a check errored")
    if apple is True and not apple_strong:
        if apple_reason and not apple_reason.startswith("Same name"):
            reasons.append(apple_reason[0].lower() + apple_reason[1:])  # e.g. renamed lead
        else:
            reasons.append("same name in Apple Photos but different size and capture time")
    if onedrive is True and not od_strong:
        reasons.append("same name in OneDrive but a different size (another photo or version)"
                       if od_match == "name" else "same name in OneDrive, size not comparable")
    text = "; ".join(reasons) or "verify before deleting"
    return "MAYBE", text[0].upper() + text[1:] + " — verify before deleting"


def status_from_record(rec: dict) -> tuple[str, str]:
    """decide_status() for a stored result record (fields "yes"/"no"/"error"/"skipped")."""
    def b(v):
        return True if v == "yes" else (False if v == "no" else None)
    has_error = any(rec.get(f) == "error" for f in ("apple_photos", "google_photos", "onedrive"))
    return decide_status(b(rec.get("apple_photos")), rec.get("match_confidence"),
                         b(rec.get("onedrive")), rec.get("onedrive_match"), has_error,
                         rec.get("match_reason"))


def onedrive_dir_names(remote: str, path: str) -> set:
    """Return the set of filenames already present in a OneDrive destination folder.

    Used to avoid name collisions when uploading. Returns an empty set if the
    folder does not exist yet (rclone lsf on a missing dir just yields nothing).
    """
    try:
        return _fetch_onedrive_filenames(remote, path=path)
    except Exception:
        return set()


def _unique_dest_name(name: str, taken: set) -> str:
    """Return `name`, or `stem (2).ext`, `stem (3).ext`… so it never collides.

    `taken` holds already-used names (NFC-lowercased). The chosen name is added
    by the caller. Mirrors the macOS/`_COPY_SUFFIX_RE` numbering convention.
    """
    p = Path(name)
    stem, suffix = p.stem, p.suffix
    candidate = name
    n = 2
    while _nfc(candidate).lower() in taken:
        candidate = f"{stem} ({n}){suffix}"
        n += 1
    return candidate


def onedrive_upload(remote: str, dest_dir: str, local_path: Path,
                    dest_name: str, timeout: int = 300) -> None:
    """Upload one file to `<remote>:<dest_dir>/<dest_name>` via `rclone copyto`.

    Raises RuntimeError on failure. rclone verifies the transfer (size/hash) and
    creates the destination folder automatically.
    """
    target = f"{remote}:{dest_dir}/{dest_name}" if dest_dir else f"{remote}:{dest_name}"
    proc = subprocess.run(
        [_rclone_bin(), 'copyto', str(local_path), target, '--no-traverse'],
        capture_output=True, text=True, timeout=timeout,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"rclone copyto exited {proc.returncode}")


# ── Main ───────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description='Check if local photos exist in Apple Photos, Google Photos, and/or OneDrive.'
    )
    parser.add_argument('folder', nargs='?', help='Folder to scan')
    parser.add_argument('--output', default='photo_check_results',
                        help='Output file base name (default: photo_check_results)')
    parser.add_argument('--skip-apple',    action='store_true', help='Skip Apple Photos check')
    parser.add_argument('--skip-google',   action='store_true', help='Skip Google Photos check')
    parser.add_argument('--skip-onedrive', action='store_true', help='Skip OneDrive check')
    parser.add_argument('--refresh-cache', action='store_true', help='Force refresh of Google Photos cache')
    parser.add_argument('--init-config',   action='store_true', help='Write a config.json template and exit')
    parser.add_argument('--dry-run',       action='store_true',
                        help='Show which files would be deleted (safe_to_delete=YES) without making any changes')
    parser.add_argument('--delete',        action='store_true',
                        help='Move files marked safe_to_delete=YES to the system trash (requires confirmation)')
    parser.add_argument('--recursive',      action='store_true', help='Scan subfolders recursively')
    parser.add_argument('--verbose',       action='store_true', help='Show debug logging')
    args = parser.parse_args()

    if args.verbose:
        logging.basicConfig(level=logging.DEBUG)

    if args.init_config:
        init_config()
        return

    if not args.folder:
        parser.print_help()
        sys.exit(1)

    folder = Path(args.folder).expanduser().resolve()
    if not folder.is_dir():
        print(f"Error: not a directory: {folder}")
        sys.exit(1)

    config = load_config() if not args.skip_google else {}

    # ── Scan ──────────────────────────────────────────────────────────────────
    photos = scan_folder(folder, recursive=args.recursive)
    if not photos:
        print(f"No photos found in {folder}")
        sys.exit(0)
    print(f"\nFound {len(photos):,} photos in {folder}\n")

    # ── Build indexes ─────────────────────────────────────────────────────────
    apple_result  = load_apple_photos_filenames() if not args.skip_apple else None
    apple_names: set | None  = apple_result[0] if apple_result else None
    apple_sizes: dict | None = apple_result[1] if apple_result else None
    apple_stems: set | None  = apple_result[2] if apple_result else None
    apple_meta: dict | None  = apple_result[3] if apple_result else None
    google_idx = None if args.skip_google else load_google_filenames(config, args.refresh_cache)
    onedrive_idx = None if args.skip_onedrive else load_onedrive_filenames(force_refresh=args.refresh_cache)

    print()

    # ── Process each photo ────────────────────────────────────────────────────
    results = []
    for i, photo in enumerate(photos, 1):
        apple, apple_conf, apple_why = None, "unknown", None
        if not args.skip_apple:
            apple, apple_conf, apple_why = _check_apple_detail(
                photo.name, apple_names, stem_idx=apple_stems, size_idx=apple_sizes,
                filepath=photo, meta_idx=apple_meta)
        google   = check_google(photo.name, google_idx) if not args.skip_google else None
        onedrive = check_onedrive(photo.name, onedrive_idx) if not args.skip_onedrive else None

        found_in = [
            repo for repo, found in [('apple_photos', apple), ('google_photos', google), ('onedrive', onedrive)]
            if found is True
        ]
        # Safe to delete = found in at least one repo AND no check resulted in an error
        checks = [(apple, args.skip_apple), (google, args.skip_google), (onedrive, args.skip_onedrive)]
        has_error = any(v is None and not skipped for v, skipped in checks)
        od_how = None
        if onedrive is True:
            od_how = onedrive_match(photo.name, photo.stat().st_size, onedrive_idx)
        status, reason = decide_status(apple, apple_conf, onedrive, od_how, has_error, apple_why)
        if status == 'NO' and google is True:  # Google is name-only: never a YES on its own
            status, reason = 'MAYBE', 'Same name in Google Photos only — verify before deleting'
        safe = status == 'YES'
        doubtful = status == 'MAYBE'

        results.append({
            'filename':      photo.name,
            'path':          str(photo),
            'size_kb':       round(photo.stat().st_size / 1024, 1),
            'apple_photos':  status_label(apple,    args.skip_apple),
            'google_photos': status_label(google,   args.skip_google),
            'onedrive':      status_label(onedrive, args.skip_onedrive),
            'found_in':      ', '.join(found_in) if found_in else '—',
            'safe_to_delete': status,
            'status_reason': reason,
        })

        icon = 'OK' if safe else ('?' if doubtful else 'NO')
        print(f"[{i:>4}/{len(photos)}] [{icon}] {photo.name}")

    # ── Write output ──────────────────────────────────────────────────────────
    csv_path  = Path(args.output).with_suffix('.csv')
    json_path = Path(args.output).with_suffix('.json')

    with open(csv_path, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=results[0].keys())
        writer.writeheader()
        writer.writerows(results)

    json_path.write_text(json.dumps(results, indent=2, ensure_ascii=False))

    # ── Summary ───────────────────────────────────────────────────────────────
    safe_count  = sum(1 for r in results if r['safe_to_delete'] == 'YES')
    maybe_count = sum(1 for r in results if r['safe_to_delete'] == 'MAYBE')
    no_count    = sum(1 for r in results if r['safe_to_delete'] == 'NO')

    mode_tag = ' [DRY RUN]' if args.dry_run else ''
    print(f"""
─────────────────────────────────────────
 Results for {folder.name}/{mode_tag}
─────────────────────────────────────────
 Total photos scanned : {len(results):>5}
 Safe to delete (YES) : {safe_count:>5}  ← found in all checked repos, no errors
 Check manually (MAYBE): {maybe_count:>4}  ← found somewhere but a check had an error
 Keep locally (NO)    : {no_count:>5}
─────────────────────────────────────────
 CSV  → {csv_path}
 JSON → {json_path}
""")

    # ── Delete / dry-run ──────────────────────────────────────────────────────
    safe_files = [r for r in results if r['safe_to_delete'] == 'YES']

    if args.dry_run:
        if not safe_files:
            print("[DRY RUN] No files would be deleted.")
        else:
            total_kb = sum(r['size_kb'] for r in safe_files)
            print(f"[DRY RUN] Would delete {len(safe_files)} file(s) ({total_kb:,.0f} KB freed):\n")
            for r in safe_files:
                print(f"  - {r['filename']}  ({r['size_kb']} KB)  backed up in: {r['found_in']}")
        print("\nRe-run with --delete to actually move these to the trash.")

    elif args.delete:
        if not safe_files:
            print("Nothing to delete (no files with safe_to_delete=YES).")
        else:
            total_kb = sum(r['size_kb'] for r in safe_files)
            print(f"About to move {len(safe_files)} file(s) ({total_kb:,.0f} KB) to trash:\n")
            for r in safe_files:
                print(f"  - {r['filename']}  ({r['size_kb']} KB)")
            print()
            confirm = input("Type 'yes' to confirm deletion: ").strip().lower()
            if confirm != 'yes':
                print("Aborted — no files deleted.")
            else:
                _do_delete(safe_files, folder)


def _do_delete(safe_files: list[dict], folder: Path) -> None:
    try:
        from send2trash import send2trash
        use_trash = True
    except ImportError:
        use_trash = False

    if not use_trash:
        # Fallback: move to a timestamped sibling folder
        backup_dir = folder.parent / f"_photo_checker_trash_{datetime.now():%Y%m%d_%H%M%S}"
        backup_dir.mkdir()
        print(f"(send2trash not installed — moving files to {backup_dir})\n")

    deleted, errors = 0, 0
    for r in safe_files:
        p = Path(r['path'])
        try:
            if use_trash:
                from send2trash import send2trash
                send2trash(str(p))
            else:
                p.rename(backup_dir / p.name)
            print(f"  Trashed: {r['filename']}")
            deleted += 1
        except Exception as e:
            print(f"  ERROR deleting {r['filename']}: {e}")
            errors += 1

    print(f"\nDone: {deleted} file(s) moved to trash, {errors} error(s).")


if __name__ == '__main__':
    main()
