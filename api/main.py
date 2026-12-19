#!/usr/bin/env python3
"""
FastAPI backend for the photo deduplication tool.
Wraps photo_checker.py logic and serves a Next.js frontend.
"""

from __future__ import annotations

import collections
import datetime
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
from pathlib import Path
from typing import Any


def _nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


_COPY_SUFFIX_RE = re.compile(
    r'(\s*-\s*copi[ey]|\s+copi[ey]|_copi[ey]|\s*-\s*copy|\s+copy|_copy|\s+\(\d+\))+$',
    re.IGNORECASE,
)

def _strip_copy_suffix(stem: str) -> str:
    return _COPY_SUFFIX_RE.sub('', stem)

_UUID_RE = re.compile(
    r'^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$'
)

import uvicorn
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# ── Paths (portable: works both in dev and when packaged with PyInstaller) ───────

_FROZEN = getattr(sys, "frozen", False)
# When frozen: sys._MEIPASS is the temp bundle dir; use home for writable data.
_BUNDLE_DIR = Path(sys._MEIPASS) if _FROZEN else Path(__file__).parent.parent  # type: ignore[attr-defined]
_DATA_DIR   = Path.home() / ".photo_checker" if _FROZEN else _BUNDLE_DIR

# photo_checker.py is imported directly (see _do_scan); these are dev-only fallbacks.
RESULTS_DIR = _DATA_DIR / "results"
STATIC_DIR  = _BUNDLE_DIR / "web" / "out"

# ── In-memory log buffer ────────────────────────────────────────────────────────

import threading as _threading

_LOG_LOCK = _threading.Lock()
_LOG_BUFFER: collections.deque = collections.deque(maxlen=500)


def _log(level: str, msg: str) -> None:
    ts = datetime.datetime.now().strftime("%H:%M:%S")
    line = f"[{ts}] {level:5s} {msg}"
    with _LOG_LOCK:
        _LOG_BUFFER.append(line)
    print(line, file=sys.stderr)


class _LogHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        _log(record.levelname[:5], self.format(record))


logging.getLogger().addHandler(_LogHandler())


# ── App ─────────────────────────────────────────────────────────────────────────

app = FastAPI(title="photo-checker API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    # Local app: allow localhost AND 127.0.0.1 on any port (dev :3000, bundled :8765).
    # A hardcoded host list breaks when the browser origin differs from the baked API
    # base (e.g. VS Code Simple Browser pins 127.0.0.1 while the bundle calls localhost).
    allow_origin_regex=r"http://(localhost|127\.0\.0\.1)(:\d+)?",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Range", "Accept-Ranges", "Content-Length"],
)

# ── Helpers ─────────────────────────────────────────────────────────────────────

def _slug_from_stem(stem: str) -> str:
    """Return a URL-safe slug from a file stem (already without extension)."""
    return stem


def _stem_from_slug(slug: str) -> str:
    return slug


def _meta_file(slug: str) -> Path:
    return RESULTS_DIR / f"{_stem_from_slug(slug)}-meta.json"


def _load_scan_meta(slug: str) -> dict[str, Any]:
    p = _meta_file(slug)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_scan_meta(slug: str, scan_folder: str, extra: dict[str, Any] | None = None) -> None:
    meta = {
        "scan_folder": scan_folder,
        "scan_date": datetime.datetime.now().isoformat(timespec="seconds"),
        **(extra or {}),
    }
    _meta_file(slug).write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")


def _vanished_since(previous: list[dict[str, Any]], current: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Records of the previous scan whose file is gone: not in the new scan and no
    longer on disk. Files trashed or moved through the app are already out of the
    previous records, so what is left disappeared outside the app — the case to
    flag when the photo was not backed up (NO / MAYBE)."""
    seen = {r.get("path") for r in current}
    gone = []
    for r in previous:
        p = r.get("path")
        if not p or p in seen or os.path.exists(p):
            continue
        gone.append({k: r.get(k) for k in
                     ("filename", "path", "size_kb", "safe_to_delete", "found_in", "datetime_original")})
    return gone


def _unbacked(records: list[dict[str, Any]]) -> int:
    return sum(1 for r in records if r.get("safe_to_delete") in ("NO", "MAYBE"))


# ── End-of-scan notification (bundled app only: mac_app installs the notifier) ──

NOTIFY_MIN_SECONDS = 15  # shorter scans: the user is still looking at the progress
_notifier = None


def _set_notifier(notifier) -> None:
    global _notifier
    _notifier = notifier


def scan_notification(name: str, results: list[dict[str, Any]], vanished: list[dict[str, Any]],
                      seconds: float, error: str | None = None) -> tuple[str, str] | None:
    """(title, body) for the end of a scan, or None when not worth a notification."""
    if seconds < NOTIFY_MIN_SECONDS:
        return None
    if error:
        return f"Scan échoué : {name}", error[:200]
    yes = sum(1 for r in results if r.get("safe_to_delete") == "YES")
    maybe = sum(1 for r in results if r.get("safe_to_delete") == "MAYBE")
    no = len(results) - yes - maybe
    body = f"{yes} YES · {maybe} MAYBE · {no} NO"
    if vanished:
        n, unb = len(vanished), _unbacked(vanished)
        body += f"\n⚠ {n} fichier{'s' if n > 1 else ''} disparu{'s' if n > 1 else ''}"
        if unb:
            body += f", dont {unb} sauvegardé{'s' if unb > 1 else ''} nulle part"
    return f"Scan terminé : {name}", body


@app.get("/api/notifications")
def notifications_state() -> dict[str, str]:
    """End-of-scan notifications: 'allowed' | 'denied' | 'not_determined' | 'unknown',
    or 'unavailable' outside the bundled app."""
    if _notifier is None:
        return {"state": "unavailable"}
    try:
        _notifier.refresh()
        return {"state": _notifier.state()}
    except Exception as exc:
        _log("WARN", f"notification state unavailable: {exc!r}")
        return {"state": "unknown"}


def _notify_scan(slug: str | None, *args, **kwargs) -> None:
    """Best effort: a notification failure never fails the scan."""
    if _notifier is None:
        return
    try:
        msg = scan_notification(*args, **kwargs)
        if msg:
            _notifier.notify(msg[0], msg[1], slug)
    except Exception as exc:
        _log("WARN", f"scan notification failed: {exc!r}")


def _slug_for_folder(folder: str) -> str | None:
    """Return the slug of any existing result that was scanned from `folder`, or None."""
    for p in RESULTS_DIR.glob("*-meta.json"):
        try:
            meta = json.loads(p.read_text(encoding="utf-8"))
            if meta.get("scan_folder") == folder:
                stem = p.name[: -len("-meta.json")]
                return _slug_from_stem(stem)
        except Exception:
            pass
    return None


def _load_result_file(slug: str) -> list[dict[str, Any]]:
    path = RESULTS_DIR / f"{_stem_from_slug(slug)}.json"
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"Result not found: {slug}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=500, detail=f"Malformed JSON: {exc}") from exc


def _save_result_file(slug: str, records: list[dict[str, Any]]) -> None:
    path = RESULTS_DIR / f"{_stem_from_slug(slug)}.json"
    path.write_text(json.dumps(records, indent=2, ensure_ascii=False), encoding="utf-8")


# ── OneDrive config (via rclone) ─────────────────────────────────────────────────

_CONFIG_FILE = Path.home() / ".photo_checker" / "config.json"


def _load_config() -> dict:
    if _CONFIG_FILE.exists():
        try:
            return json.loads(_CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def _save_config(cfg: dict) -> None:
    _CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    _CONFIG_FILE.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")


# ── Security ─────────────────────────────────────────────────────────────────────

_SENSITIVE_PREFIXES = (
    "/etc", "/private/etc", "/System", "/usr/", "/bin/", "/sbin/",
    str(Path.home() / ".ssh"),
    str(Path.home() / ".photo_checker" / "tokens"),
)

_ALLOWED_MEDIA_EXTS = {
    ".jpg", ".jpeg", ".png", ".heic", ".heif", ".gif", ".tiff", ".tif",
    ".bmp", ".webp", ".raw", ".arw", ".cr2", ".nef", ".dng", ".orf", ".rw2",
    ".mp4", ".mov", ".avi", ".mkv", ".m4v", ".webm",
}


def _validate_media_path(path: str) -> Path:
    """Guard thumbnail/video endpoints against path traversal."""
    p = Path(path).resolve()
    ps = str(p)
    for prefix in _SENSITIVE_PREFIXES:
        if ps.startswith(prefix):
            raise HTTPException(status_code=403, detail="Access denied")
    if p.suffix.lower() not in _ALLOWED_MEDIA_EXTS:
        raise HTTPException(status_code=400, detail="File type not allowed")
    return p


def _compute_subfolders(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Add _subfolder to every record: the portion of the file's parent path
    that is relative to the common root of all paths in the result set.
    """
    paths = [Path(r["path"]) for r in records if r.get("path")]
    if not paths:
        for r in records:
            r["_subfolder"] = ""
        return records

    # Common path of all file parents
    try:
        common = Path(os.path.commonpath([str(p.parent) for p in paths]))
    except ValueError:
        common = paths[0].parent

    out = []
    for r in records:
        p = Path(r["path"])
        try:
            rel = p.parent.relative_to(common)
            subfolder = str(rel) if str(rel) != "." else ""
        except ValueError:
            subfolder = str(p.parent)
        out.append({**r, "_subfolder": subfolder})
    return out


# ── Pydantic models ──────────────────────────────────────────────────────────────

class ScanBody(BaseModel):
    folder: str
    recursive: bool = False
    onedrive: bool = False
    # None = automatic: rebuild the OneDrive index first if it is older than
    # ONEDRIVE_AUTO_REFRESH_HRS. True/False force it on/off (scan dialog checkbox).
    refresh_onedrive: bool | None = None


class ImportBody(BaseModel):
    path: str


class PatchBody(BaseModel):
    slug: str
    filename: str


class DeleteBody(BaseModel):
    paths: list[str]
    slug: str
    force: bool = False  # required for any record that is not YES (UI: typed DELETE)


class MoveBody(BaseModel):
    paths: list[str]
    dest: str
    slug: str


class OpenFinderBody(BaseModel):
    path: str


class OpenPhotosBody(BaseModel):
    uuid: str


# ── GET /api/logs ────────────────────────────────────────────────────────────────

@app.get("/api/logs")
def get_logs(n: int = Query(default=200, ge=1, le=500)) -> list[str]:
    """Return the last n server log lines (newest last)."""
    with _LOG_LOCK:
        lines = list(_LOG_BUFFER)
    return lines[-n:]


# ── OneDrive endpoints (via rclone) ───────────────────────────────────────────────
#
# OneDrive is read through the `rclone` CLI — no Azure app registration or client_id
# is needed. The user installs rclone and runs `rclone config` once. See README.

class _OneDriveConfigBody(BaseModel):
    remote: str
    path: str = ""   # optional subfolder to limit indexing (e.g. "Images")


def _od_extra_paths(od_cfg: dict) -> list[str]:
    """OneDrive folders indexed besides `path`: the upload folder (see photo_checker)."""
    pc = _pc()
    return pc.onedrive_extra_paths(od_cfg.get("path", ""), od_cfg.get("upload_path") or pc.ONEDRIVE_UPLOAD_PATH)


def _pc():
    """Import photo_checker lazily (works in dev and when bundled)."""
    _pc_dir = str(_BUNDLE_DIR)
    if _pc_dir not in sys.path:
        sys.path.insert(0, _pc_dir)
    import photo_checker
    return photo_checker


@app.get("/api/onedrive/status")
def onedrive_status() -> dict:
    """Report rclone availability, configured onedrive remotes, and the selected one."""
    pc = _pc()
    installed = pc.rclone_available()
    remotes = pc.onedrive_remotes() if installed else []
    od_cfg = _load_config().get("onedrive", {})
    selected = od_cfg.get("remote")
    # Auto-select when exactly one remote exists and none is chosen yet.
    if not selected and len(remotes) == 1:
        selected = remotes[0]
    ok = bool(selected and selected in remotes)
    return {
        "rclone_installed": installed,
        "remotes":          remotes,
        "remote":           selected if selected in remotes else None,
        "path":             od_cfg.get("path", ""),
        "configured":       ok,
        # Cached index for this remote/folder: {fetched_at, age_hours, count} or None
        "index":            pc.onedrive_cache_info(selected, od_cfg.get("path", ""),
                                                   _od_extra_paths(od_cfg)) if ok else None,
        "auto_refresh_hours": pc.ONEDRIVE_AUTO_REFRESH_HRS,
    }


@app.post("/api/onedrive/config")
def onedrive_save_config(body: _OneDriveConfigBody) -> dict:
    """Persist which rclone remote to use for OneDrive."""
    remote = body.remote.strip()
    if not remote:
        raise HTTPException(status_code=400, detail="remote must not be empty")
    if remote not in _pc().onedrive_remotes():
        raise HTTPException(status_code=400, detail=f"rclone remote '{remote}' is not a configured onedrive remote")
    cfg = _load_config()
    od = cfg.setdefault("onedrive", {})
    od["remote"] = remote
    od["path"] = body.path.strip().strip("/")
    _save_config(cfg)
    return {"ok": True}


@app.post("/api/onedrive/refresh")
def onedrive_refresh() -> dict:
    """Force a rebuild of the OneDrive filename cache (returns the file count)."""
    od_cfg = _load_config().get("onedrive", {})
    remote = od_cfg.get("remote")
    remotes = _pc().onedrive_remotes()
    if not remote and len(remotes) == 1:
        remote = remotes[0]
    if not remote:
        raise HTTPException(status_code=400, detail="No OneDrive remote configured")
    names = _pc().load_onedrive_filenames(remote=remote, path=od_cfg.get("path", ""), force_refresh=True,
                                          extra_paths=_od_extra_paths(od_cfg))
    if names is None:
        raise HTTPException(status_code=400, detail="rclone unavailable or remote not configured")
    return {"ok": True, "count": len(names)}


@app.post("/api/onedrive/connect")
def onedrive_connect() -> dict:
    """Create an rclone 'onedrive' remote via a one-time browser login.

    Uses the bundled (or PATH) rclone — no Azure app, no Terminal needed. rclone
    handles the OAuth and opens the browser; we then fill drive_id/drive_type from
    Microsoft Graph (rclone leaves them unset in non-interactive `config create`).
    """
    import time as _t
    import configparser

    pc = _pc()
    if not pc.rclone_available():
        raise HTTPException(status_code=400, detail="rclone not available")
    rclone = pc._rclone_bin()

    if "onedrive" in pc.onedrive_remotes():
        return {"status": "already_connected"}

    # Resolve rclone's config file path.
    try:
        out = subprocess.run([rclone, "config", "file"], capture_output=True, text=True, timeout=15).stdout
        conf_path = Path(out.strip().splitlines()[-1].strip())
    except Exception:
        conf_path = Path.home() / ".config" / "rclone" / "rclone.conf"

    # Launch OAuth; rclone opens the browser and writes the token to the config.
    proc = subprocess.Popen(
        [rclone, "config", "create", "onedrive", "onedrive"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    token = None
    deadline = _t.time() + 120
    try:
        while _t.time() < deadline:
            if conf_path.exists():
                cp = configparser.ConfigParser()
                try:
                    cp.read(conf_path)
                    if cp.has_option("onedrive", "token"):
                        token = cp["onedrive"]["token"]
                        break
                except Exception:
                    pass
            if proc.poll() is not None and not token:
                # rclone exited without producing a token → auth aborted/failed
                if conf_path.exists():
                    cp = configparser.ConfigParser()
                    cp.read(conf_path)
                    if cp.has_option("onedrive", "token"):
                        token = cp["onedrive"]["token"]
                break
            _t.sleep(1.5)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()

    if not token:
        raise HTTPException(status_code=408, detail="OneDrive login was not completed")

    # Fill drive_id/drive_type via Graph, writing directly to the config
    # (rclone config update would re-trigger the OAuth flow).
    try:
        import json as _json
        import requests as _req
        access_token = _json.loads(token)["access_token"]
        drive = _req.get(
            "https://graph.microsoft.com/v1.0/me/drive",
            headers={"Authorization": f"Bearer {access_token}"}, timeout=20,
        ).json()
        cp = configparser.ConfigParser()
        cp.read(conf_path)
        cp["onedrive"]["drive_id"] = drive["id"]
        cp["onedrive"]["drive_type"] = drive.get("driveType", "personal")
        with open(conf_path, "w") as f:
            cp.write(f)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Could not finalize OneDrive drive: {exc}")

    return {"status": "connected"}


def _resolve_onedrive_remote() -> str:
    """Return the configured OneDrive remote (auto-selecting when there's only one)."""
    remotes = _pc().onedrive_remotes()
    remote = _load_config().get("onedrive", {}).get("remote")
    if not remote and len(remotes) == 1:
        remote = remotes[0]
    if not remote or remote not in remotes:
        raise HTTPException(status_code=400, detail="No OneDrive remote configured")
    return remote


class _OneDriveUploadBody(BaseModel):
    paths: list[str]
    slug: str


@app.post("/api/onedrive/upload")
async def onedrive_upload(body: _OneDriveUploadBody) -> StreamingResponse:
    """Upload files to a dedicated OneDrive folder via rclone, streaming SSE progress.

    Uploads into `config.onedrive.upload_path` (default 'PhotoChecker'); never
    overwrites — colliding names get a ' (2)' suffix. On success each record is
    patched to onedrive='yes' and safe_to_delete recomputed.
    """
    import asyncio
    import queue as _queue
    import threading

    pc = _pc()
    if not pc.rclone_available():
        raise HTTPException(status_code=400, detail="rclone not installed")
    remote = _resolve_onedrive_remote()
    dest_dir = (_load_config().get("onedrive", {}).get("upload_path") or pc.ONEDRIVE_UPLOAD_PATH).strip().strip("/")

    paths = [Path(p) for p in body.paths]
    q: _queue.Queue = _queue.Queue()

    def _run() -> None:
        try:
            taken = pc.onedrive_dir_names(remote, dest_dir)  # NFC-lowercased names already there
            succeeded: list[str] = []
            errors: list[dict] = []
            total = len(paths)
            for i, src in enumerate(paths, 1):
                q.put({"type": "progress", "current": i - 1, "total": total, "file": src.name})
                try:
                    _validate_media_path(str(src))
                    if not src.is_file():
                        raise RuntimeError("file not found")
                    dest_name = pc._unique_dest_name(src.name, taken)
                    taken.add(_nfc(dest_name).lower())
                    pc.onedrive_upload(remote, dest_dir, src, dest_name)
                    pc.onedrive_cache_add(remote, dest_name, src.stat().st_size)
                    succeeded.append(str(src))
                except HTTPException as exc:
                    errors.append({"path": str(src), "error": exc.detail})
                except Exception as exc:
                    errors.append({"path": str(src), "error": str(exc)})
                q.put({"type": "progress", "current": i, "total": total, "file": src.name})

            # Patch the result JSON for uploaded files (mirror patch_record logic)
            if succeeded:
                try:
                    records = _load_result_file(body.slug)
                    done = set(succeeded)
                    for rec in records:
                        if rec.get("path") in done:
                            rec["onedrive"] = "yes"
                            rec["onedrive_match"] = "size"  # we uploaded this exact file
                            _recompute_status(rec)
                    _save_result_file(body.slug, records)
                except Exception as exc:
                    _log("ERROR", f"onedrive upload patch failed: {exc}")

            q.put({"type": "done", "uploaded": succeeded, "errors": errors, "dest": dest_dir})
        except Exception as exc:
            _log("ERROR", f"onedrive upload failed: {exc}")
            q.put({"type": "error", "detail": str(exc)})

    threading.Thread(target=_run, daemon=True).start()

    async def _generate():
        loop = asyncio.get_event_loop()
        while True:
            try:
                item = await loop.run_in_executor(None, q.get, True, 1.0)
                yield f"data: {json.dumps(item)}\n\n"
                if item["type"] in ("done", "error"):
                    break
            except _queue.Empty:
                yield 'data: {"type":"ping"}\n\n'

    return StreamingResponse(
        _generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
    )


# ── GET /api/results ─────────────────────────────────────────────────────────────

@app.get("/api/results")
def list_results() -> list[dict[str, Any]]:
    """Return result metadata for every JSON file in the results directory."""
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    items = []
    for p in sorted(RESULTS_DIR.glob("*.json"), reverse=True):
        stem = p.stem
        if stem.endswith("-meta"):
            continue
        mtime = p.stat().st_mtime
        folder = ""
        scan_date = ""
        total = yes = no = maybe = 0
        size_yes_mb = 0.0
        meta: dict[str, Any] = {}
        try:
            meta = _load_scan_meta(stem)
            if meta.get("scan_folder"):
                folder = meta["scan_folder"]
                scan_date = meta.get("scan_date", "")
            records = json.loads(p.read_text(encoding="utf-8"))
            if not folder:
                paths = [r["path"] for r in records if r.get("path")]
                if paths:
                    try:
                        common = os.path.commonpath(paths)
                        folder = common if os.path.isdir(common) else str(Path(common).parent)
                    except (ValueError, OSError):
                        folder = str(Path(paths[0]).parent)
            total = len(records)
            for r in records:
                s = r.get("safe_to_delete", "NO")
                if s == "YES":
                    yes += 1
                    size_yes_mb += r.get("size_kb", 0) / 1024
                elif s == "MAYBE":
                    maybe += 1
                else:
                    no += 1
        except Exception:
            pass
        items.append({
            "slug": _slug_from_stem(stem),
            "name": stem,
            "mtime": mtime,
            "scan_date": scan_date,
            "folder": folder,
            "total": total,
            "yes": yes,
            "no": no,
            "maybe": maybe,
            "size_yes_mb": round(size_yes_mb, 1),
            "recursive": meta.get("recursive"),
            "onedrive": meta.get("onedrive"),
            "onedrive_index_at": meta.get("onedrive_index_at"),
            "vanished": len((meta.get("vanished") or {}).get("records", [])),
            "vanished_unbacked": _unbacked((meta.get("vanished") or {}).get("records", [])),
            "vanished_since": (meta.get("vanished") or {}).get("since", ""),
        })
    return items


# ── DELETE /api/results/{slug} ───────────────────────────────────────────────────

@app.delete("/api/results/{slug}")
def delete_result(slug: str) -> dict[str, str]:
    """Delete a result JSON file and its companion metadata file."""
    path = RESULTS_DIR / f"{_stem_from_slug(slug)}.json"
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"Result not found: {slug}")
    path.unlink()
    meta = _meta_file(slug)
    if meta.exists():
        meta.unlink()
    return {"status": "deleted", "slug": slug}


# ── GET /api/results/{slug} ──────────────────────────────────────────────────────

@app.get("/api/results/{slug}")
def get_result(slug: str) -> list[dict[str, Any]]:
    """Return the records from a result JSON file with _subfolder computed."""
    records = _load_result_file(slug)
    return _compute_subfolders(records)


@app.get("/api/results/{slug}/vanished")
def get_vanished(slug: str) -> dict[str, Any]:
    """Files of the previous scan that disappeared outside the app (see _vanished_since)."""
    _load_result_file(slug)  # 404 if unknown
    v = _load_scan_meta(slug).get("vanished") or {}
    return {"since": v.get("since", ""), "records": v.get("records", [])}


@app.post("/api/results/{slug}/vanished/dismiss")
def dismiss_vanished(slug: str) -> dict[str, str]:
    """The user has seen the vanished list: stop showing it (until the next scan)."""
    _load_result_file(slug)
    meta = _load_scan_meta(slug)
    if meta.pop("vanished", None) is not None:
        _meta_file(slug).write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return {"status": "dismissed"}


# ── GET /api/thumbnail ───────────────────────────────────────────────────────────

VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v"}


@app.get("/api/thumbnail")
def get_thumbnail(path: str = Query(...), size: int = Query(400)) -> Response:
    """
    Generate and return a JPEG thumbnail for the given file path.
    Uses Pillow (+pillow-heif) for images, qlmanage for videos.
    """
    file_path = _validate_media_path(path)
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found")

    ext = file_path.suffix.lower()

    if ext == ".gif":
        return Response(
            content=file_path.read_bytes(),
            media_type="image/gif",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    jpeg_bytes: bytes | None = None

    if ext in VIDEO_EXTENSIONS:
        jpeg_bytes = _video_thumbnail(file_path, size)
    else:
        jpeg_bytes = _image_thumbnail(file_path, size)

    if jpeg_bytes is None:
        raise HTTPException(status_code=500, detail="Failed to generate thumbnail")

    return Response(
        content=jpeg_bytes,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=86400"},
    )


def _image_thumbnail(file_path: Path, size: int) -> bytes | None:
    try:
        try:
            import pillow_heif
            pillow_heif.register_heif_opener()
        except ImportError:
            pass

        from PIL import Image, ImageOps

        with Image.open(file_path) as img:
            img = ImageOps.exif_transpose(img)  # honor EXIF orientation tag
            img = img.convert("RGB")
            img.thumbnail((size, size))
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=85, optimize=True)
            return buf.getvalue()
    except Exception as exc:
        _log("ERROR", f"thumbnail image error for {file_path.name}: {exc}")
        return None


def _video_thumbnail(file_path: Path, size: int) -> bytes | None:
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            result = subprocess.run(
                ["qlmanage", "-t", "-s", str(size), "-o", tmpdir, str(file_path)],
                capture_output=True,
                timeout=10,
            )
            # qlmanage writes <filename>.png into the output dir
            candidates = list(Path(tmpdir).glob("*.png")) + list(Path(tmpdir).glob("*.jpg"))
            if not candidates:
                print(
                    f"[thumbnail] qlmanage produced no output for {file_path}: "
                    f"{result.stderr.decode(errors='replace')}",
                    file=sys.stderr,
                )
                return None

            from PIL import Image

            with Image.open(candidates[0]) as img:
                img = img.convert("RGB")
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=85, optimize=True)
                return buf.getvalue()
    except Exception as exc:
        _log("ERROR", f"thumbnail video error for {file_path.name}: {exc}")
        return None


# ── GET /api/video ───────────────────────────────────────────────────────────────

VIDEO_MIME: dict[str, str] = {
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".m4v": "video/x-m4v",
}


@app.get("/api/video")
def stream_video(path: str = Query(...)) -> FileResponse:
    """Stream a video file directly so the browser can play it."""
    file_path = _validate_media_path(path)
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found")
    ext = file_path.suffix.lower()
    media_type = VIDEO_MIME.get(ext, "video/mp4")
    return FileResponse(
        path=str(file_path),
        media_type=media_type,
        headers={"Accept-Ranges": "bytes"},
    )


# ── GET /api/exif ────────────────────────────────────────────────────────────────

_VIDEO_EXTS_SET = {'.mp4', '.mov', '.avi', '.mkv', '.m4v', '.webm'}
_IMAGE_EXTS_SET = {'.jpg', '.jpeg', '.png', '.gif', '.webp', '.bmp', '.tiff', '.tif', '.heic', '.heif'}

_HEIF_REGISTERED = False


def _read_video_meta_into(path: Path, result: dict) -> None:
    """Populate width/height/duration_sec/codec from macOS mdls (Spotlight)."""
    try:
        cmd = ['mdls',
               '-name', 'kMDItemDurationSeconds',
               '-name', 'kMDItemPixelWidth',
               '-name', 'kMDItemPixelHeight',
               '-name', 'kMDItemCodecs',
               str(path)]
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout
        for line in out.splitlines():
            if '=' not in line:
                continue
            k, _, v = line.partition(' = ')
            k, v = k.strip(), v.strip()
            if v == '(null)':
                continue
            if k == 'kMDItemDurationSeconds':
                result['duration_sec'] = round(float(v), 1)
            elif k == 'kMDItemPixelWidth':
                result['width'] = int(v)
            elif k == 'kMDItemPixelHeight':
                result['height'] = int(v)
            elif k == 'kMDItemCodecs':
                codecs = re.findall(r'"([^"]+)"', v)
                if codecs:
                    result['codec'] = codecs[0]
    except Exception:
        pass


def _rational(v) -> float | None:
    try:
        if hasattr(v, "numerator") and hasattr(v, "denominator"):
            return v.numerator / v.denominator if v.denominator else None
        if isinstance(v, tuple) and len(v) == 2:
            return v[0] / v[1] if v[1] else None
        return float(v)
    except Exception:
        return None


def _fmt_exposure(v) -> str | None:
    r = _rational(v)
    if r is None or r == 0:
        return None
    if r >= 1:
        return str(int(round(r)))
    return f"1/{round(1 / r)}"


def _dms_to_decimal(dms: tuple, ref: str) -> float | None:
    try:
        d, m, s = (_rational(dms[i]) for i in range(3))
        if d is None or m is None or s is None:
            return None
        dec = d + m / 60 + s / 3600
        return -dec if ref in ("S", "W") else dec
    except Exception:
        return None


def _read_exif(path: Path) -> dict:
    global _HEIF_REGISTERED
    if not _HEIF_REGISTERED:
        try:
            import pillow_heif
            pillow_heif.register_heif_opener()
            _HEIF_REGISTERED = True
        except ImportError:
            pass

    result: dict = {
        "width": None, "height": None,
        "datetime_original": None,
        "make": None, "model": None,
        "lens_make": None, "lens_model": None,
        "f_number": None, "exposure_time": None,
        "iso": None, "focal_length": None, "focal_length_35mm": None,
        "flash": None,
        "gps_lat": None, "gps_lon": None, "gps_alt": None,
        "duration_sec": None, "codec": None,
    }

    if path.suffix.lower() in _VIDEO_EXTS_SET:
        _read_video_meta_into(path, result)
        return result

    try:
        from PIL import Image

        with Image.open(path) as img:
            result["width"], result["height"] = img.size
            raw = img.getexif()

        if not raw:
            return result

        def _s(v) -> str | None:
            if v is None:
                return None
            s = str(v).strip()
            return s or None

        result["make"] = _s(raw.get(271))
        result["model"] = _s(raw.get(272))

        exif_ifd = raw.get_ifd(0x8769)
        if exif_ifd:
            dt = exif_ifd.get(36867) or raw.get(306)
            if dt:
                s = str(dt).strip()
                if len(s) >= 19:
                    # "2024:03:15 14:32:08" → "2024-03-15T14:32:08"
                    result["datetime_original"] = (
                        s[:4] + "-" + s[5:7] + "-" + s[8:10] + "T" + s[11:19]
                    )

            fn = exif_ifd.get(33437)
            if fn is not None:
                v = _rational(fn)
                if v is not None:
                    result["f_number"] = round(v, 2)

            et = exif_ifd.get(33434)
            if et is not None:
                result["exposure_time"] = _fmt_exposure(et)

            iso = exif_ifd.get(34855)
            if iso is not None:
                result["iso"] = int(iso)

            fl = exif_ifd.get(37386)
            if fl is not None:
                v = _rational(fl)
                if v is not None:
                    result["focal_length"] = round(v, 2)

            fl35 = exif_ifd.get(41989)
            if fl35 is not None:
                result["focal_length_35mm"] = int(fl35)

            flash = exif_ifd.get(37385)
            if flash is not None:
                result["flash"] = bool(int(flash) & 1)

            result["lens_make"] = _s(exif_ifd.get(42035))
            result["lens_model"] = _s(exif_ifd.get(42036))

        gps_ifd = raw.get_ifd(0x8825)
        if gps_ifd:
            lat_ref = gps_ifd.get(1)
            lat = gps_ifd.get(2)
            lon_ref = gps_ifd.get(3)
            lon = gps_ifd.get(4)
            if lat and lon and lat_ref and lon_ref:
                result["gps_lat"] = _dms_to_decimal(lat, str(lat_ref))
                result["gps_lon"] = _dms_to_decimal(lon, str(lon_ref))

            alt_ref = gps_ifd.get(5)
            alt = gps_ifd.get(6)
            if alt is not None:
                v = _rational(alt)
                if v is not None:
                    if alt_ref is not None and int(alt_ref) == 1:
                        v = -v
                    result["gps_alt"] = round(v, 1)

    except Exception:
        pass

    return result


@app.get("/api/exif")
def get_exif(path: str = Query(...)) -> dict:
    """Return EXIF / image metadata for a local media file."""
    p = _validate_media_path(path)
    return _read_exif(p)


# ── GET /api/apple-thumbnail ─────────────────────────────────────────────────────

@app.get("/api/apple-thumbnail")
def get_apple_thumbnail(filename: str = Query(...), size: int = Query(400), path: str | None = Query(None)) -> Response:
    """Return a JPEG thumbnail sourced from the Apple Photos library."""
    photo = _find_apple_photo(filename, backup_path=path)
    if photo is None:
        # osxphotos does not see every asset (macOS 27): read Photos.sqlite instead
        asset = _sqlite_asset(filename, backup_path=path)
        src = _sqlite_asset_source(asset) if asset else None
        if src is None:
            raise HTTPException(status_code=404, detail="Photo not found in Apple Photos library"
                                if asset is None else "No local preview for this photo")
        jpeg_bytes = (_video_thumbnail if src[1] else _image_thumbnail)(src[0], size)
        if jpeg_bytes is None:
            raise HTTPException(status_code=500, detail="Failed to generate thumbnail")
        return Response(content=jpeg_bytes, media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=3600"})

    # Prefer derivative files (pre-cached JPEG previews, much smaller/faster than originals).
    # Fall back to the original only when no derivative is locally available.
    source_path: str | None = None
    is_video = False
    try:
        for deriv in photo.path_derivatives or []:
            if deriv and Path(deriv).exists():
                source_path = deriv
                break
    except Exception:
        pass

    if not source_path:
        try:
            orig = photo.path
            if orig and Path(orig).exists():
                source_path = orig
                is_video = Path(orig).suffix.lower() in VIDEO_EXTENSIONS
        except Exception:
            pass

    if not source_path:
        raise HTTPException(status_code=404, detail="No local copy available for this photo")

    if is_video:
        jpeg_bytes = _video_thumbnail(Path(source_path), size)
    else:
        jpeg_bytes = _image_thumbnail(Path(source_path), size)

    if jpeg_bytes is None:
        raise HTTPException(status_code=500, detail="Failed to generate thumbnail")

    return Response(
        content=jpeg_bytes,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=3600"},
    )


def _photos_library_path() -> Path | None:
    db = Path.home() / "Pictures" / "Photos Library.photoslibrary" / "database" / "Photos.sqlite"
    return db if db.exists() else None


def has_full_disk_access() -> bool | None:
    """True/False if this process has Full Disk Access, None if undeterminable.

    Probes the user TCC database: without FDA it fails with EPERM immediately.
    Touching the Photos library instead would make macOS show a consent dialog
    and BLOCK the calling thread until it is answered — which froze the server."""
    probe = Path.home() / "Library" / "Application Support" / "com.apple.TCC" / "TCC.db"
    try:
        with probe.open("rb") as f:
            f.read(1)
        return True
    except PermissionError:
        return False
    except OSError:
        return None


FDA_MESSAGE = (
    "Full Disk Access required. Open System Settings → Privacy & Security → "
    "Full Disk Access, turn on Photo Checker, then restart it."
)
PHOTOS_MESSAGE = (
    "Photos access required. Answer the macOS prompt with “Allow Full Access”, or open "
    "System Settings → Privacy & Security → Photos and set Photo Checker to Full Access."
)


def photos_authorization() -> str:
    """PhotoKit authorization of this process, read WITHOUT prompting:
    'authorized' | 'not_determined' | 'limited' | 'denied' | 'unknown'.

    Since macOS 27, reading the Photos library — even its SQLite file, even with
    Full Disk Access — needs this Photos permission; touching the library first
    raises a consent dialog that blocks the calling thread until answered."""
    if sys.platform != "darwin":
        return "authorized"
    try:
        import Photos
        st = int(Photos.PHPhotoLibrary.authorizationStatusForAccessLevel_(
            Photos.PHAccessLevelReadWrite))
    except Exception as exc:  # PyObjC Photos missing: cannot tell
        _log("WARN", f"photos authorization status unavailable: {exc!r}")
        return "unknown"
    return {0: "not_determined", 1: "denied", 2: "denied", 3: "authorized", 4: "limited"}.get(st, "unknown")


def library_access_problem() -> str | None:
    """None if the Photos library can be read without a blocking dialog, else the
    message telling the user what to grant. Never touches the library itself."""
    if sys.platform != "darwin":
        return None
    if has_full_disk_access() is False:
        return FDA_MESSAGE
    status = photos_authorization()
    if status in ("authorized", "unknown"):
        return None
    if status in ("denied", "limited"):
        return PHOTOS_MESSAGE
    # not_determined: the bundled app asks at launch (mac_app); until answered,
    # refuse rather than trigger a dialog that would hang the request.
    return PHOTOS_MESSAGE if _FROZEN else None


def _check_photos_permission() -> str:
    """Returns 'ok', 'no_library', or 'permission_denied'."""
    if library_access_problem():
        return "permission_denied"
    db = _photos_library_path()
    if db is None:
        return "no_library"
    try:
        import sqlite3
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        con.execute("SELECT 1")
        con.close()
        return "ok"
    except Exception:
        return "permission_denied"


_apple_cache: dict | None = None
_sqlite_apple_names: set | None = None
_sqlite_apple_stems: set | None = None


def _load_sqlite_apple_names() -> tuple[set, set]:
    """Direct SQLite name+stem sets — same source as the scan. Cached per server lifetime."""
    global _sqlite_apple_names, _sqlite_apple_stems
    if _sqlite_apple_names is not None and _sqlite_apple_stems is not None:
        return _sqlite_apple_names, _sqlite_apple_stems
    if library_access_problem():
        return set(), set()  # not cached: retried once access is granted
    _pc_dir = str(_BUNDLE_DIR)
    if _pc_dir not in sys.path:
        sys.path.insert(0, _pc_dir)
    try:
        from photo_checker import load_apple_photos_filenames as _load_afn
        result = _load_afn()
        _sqlite_apple_names = result[0] if result else set()
        _sqlite_apple_stems = result[2] if result else set()
    except Exception as exc:
        _log("ERROR", f"apple sqlite names load error: {exc}")
        _sqlite_apple_names = set()
        _sqlite_apple_stems = set()
    return _sqlite_apple_names, _sqlite_apple_stems


def _sqlite_name_found(filename: str) -> bool:
    """Check filename against the direct SQLite index (steps 1-4 of check_apple)."""
    names, stems = _load_sqlite_apple_names()
    if not names:
        return False
    p = Path(filename)
    if _nfc(filename).lower() in names:
        return True
    stem_stripped = _strip_copy_suffix(p.stem)
    if stem_stripped != p.stem and _nfc(stem_stripped + p.suffix).lower() in names:
        return True
    if _nfc(p.stem + " - Copy" + p.suffix).lower() in names:
        return True
    if _nfc(p.stem).lower() in stems:
        return True
    return False


_CORE_DATA_EPOCH = 978307200  # 2001-01-01 UTC, the epoch of Photos.sqlite timestamps
_IMAGE_DERIVATIVE_EXTS = {".jpeg", ".jpg", ".heic", ".png"}


def _sqlite_asset(filename: str, backup_path: str | None = None) -> dict[str, Any] | None:
    """The Photos asset for `filename`, read straight from Photos.sqlite.

    Used when osxphotos misses an asset (it does on macOS 27, e.g. for photos the
    app imported): same name rules as the scan (exact, copy suffix either way,
    then same stem). Among homonyms, prefers the one with the backup's byte size.
    Returns {uuid, filename, directory, date, favorite, kind, size} or None."""
    import sqlite3
    if library_access_problem():
        return None
    db = _photos_library_path()
    if db is None:
        return None
    p = Path(filename)
    keys = [_nfc(filename)]
    stripped = _strip_copy_suffix(p.stem)
    if stripped != p.stem:
        keys.append(_nfc(stripped + p.suffix))
    keys.append(_nfc(p.stem + " - Copy" + p.suffix))
    want_size = None
    if backup_path:
        try:
            want_size = Path(backup_path).stat().st_size
        except OSError:
            pass
    sql = """SELECT a.ZUUID, a.ZFILENAME, a.ZDIRECTORY, a.ZDATECREATED, a.ZFAVORITE,
                    a.ZKIND, aa.ZORIGINALFILESIZE, aa.ZEXIFTIMESTAMPSTRING, aa.ZTIMEZONEOFFSET
             FROM ZASSET a JOIN ZADDITIONALASSETATTRIBUTES aa ON aa.ZASSET = a.Z_PK
             WHERE a.ZTRASHEDSTATE = 0 AND {cond}"""
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            rows: list = []
            for k in keys:
                rows = con.execute(sql.format(cond="aa.ZORIGINALFILENAME = ? COLLATE NOCASE"), (k,)).fetchall()
                if rows:
                    break
            if not rows:  # cross-format: IMG_1495.JPG ↔ IMG_1495.HEIC
                pattern = _nfc(p.stem).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + ".%"
                rows = con.execute(sql.format(cond="aa.ZORIGINALFILENAME LIKE ? ESCAPE '\\'"),
                                   (pattern,)).fetchall()
        finally:
            con.close()
    except Exception as exc:
        _log("WARN", f"Photos.sqlite lookup failed for {filename}: {exc}")
        return None
    if not rows:
        return None
    row = next((r for r in rows if want_size and r[6] == want_size), rows[0])
    uuid, zfile, zdir, created, fav, kind, size, exif_ts, tz = row
    # Capture time as the camera saw it (photo's own local time), like the scan:
    # not converted to this Mac's timezone.
    local = _pc()._apple_local_time(exif_ts, created, tz)
    date = local.replace(":", "-", 2).replace(" ", "T") if local else None
    return {"uuid": uuid, "filename": zfile, "directory": zdir, "date": date,
            "favorite": bool(fav), "kind": kind, "size": size}


def _sqlite_asset_source(asset: dict[str, Any]) -> tuple[Path, bool] | None:
    """(file, is_video) to draw a preview of a Photos asset from, without osxphotos.

    Photos keeps its previews ("derivatives") on disk even with Optimize Mac
    Storage: resources/derivatives/<U>/<UUID>_1_*.jpeg and
    resources/derivatives/masters/<U>/<UUID>_4_*.jpeg, U = first UUID char.
    Takes the largest image derivative; else the original if it is local."""
    db = _photos_library_path()
    if db is None or not asset.get("uuid"):
        return None
    lib = db.parent.parent
    uuid = asset["uuid"]
    u = uuid[0]
    cands: list[Path] = []
    for d in (lib / "resources" / "derivatives" / u, lib / "resources" / "derivatives" / "masters" / u):
        try:
            cands += [c for c in d.glob(f"{uuid}_*") if c.suffix.lower() in _IMAGE_DERIVATIVE_EXTS]
        except OSError:
            pass
    if cands:
        return max(cands, key=lambda c: c.stat().st_size), False
    if asset.get("directory") and asset.get("filename"):
        orig = lib / "originals" / asset["directory"] / asset["filename"]
        if orig.exists():
            return orig, orig.suffix.lower() in VIDEO_EXTENSIONS
    return None


def _get_apple_cache() -> dict | None:
    """Lazy-load and cache the PhotosDB name+fingerprint+uuid indexes."""
    global _apple_cache
    if _apple_cache is not None:
        return _apple_cache
    if library_access_problem():
        return None  # not cached: retried once access is granted
    try:
        import osxphotos
        db = osxphotos.PhotosDB()
        photos = db.photos()
        names: dict = {}
        fingerprints: dict = {}
        uuids: dict = {}
        for p in photos:
            key = _nfc(p.original_filename).lower()
            if key not in names:
                names[key] = p
            if p.fingerprint:
                fingerprints[p.fingerprint] = p
            uuids[p.uuid] = p
        _apple_cache = {"names": names, "fingerprints": fingerprints, "uuids": uuids}
        return _apple_cache
    except Exception as exc:
        _log("ERROR", f"apple cache build error: {exc}")
        return None


def _file_sha1(path: Path) -> str:
    import hashlib
    h = hashlib.sha1()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _find_apple_photo(filename: str, backup_path: str | None = None):
    """Return an osxphotos PhotoInfo matching by filename, osxphotos fingerprint,
    or direct SHA1 comparison against the Apple Photos originals folder."""
    cache = _get_apple_cache()
    if cache is None:
        return None
    # 1. Exact name match
    photo = cache["names"].get(_nfc(filename).lower())
    if photo is not None:
        return photo
    # 2. Strip " - Copy" suffix
    p = Path(filename)
    stem_stripped = _strip_copy_suffix(p.stem)
    if stem_stripped != p.stem:
        photo = cache["names"].get(_nfc(stem_stripped + p.suffix).lower())
        if photo is not None:
            return photo
    # 3. Add " - Copy" suffix
    copy_alt = _nfc(p.stem + " - Copy" + p.suffix).lower()
    photo = cache["names"].get(copy_alt)
    if photo is not None:
        return photo
    if not backup_path:
        return None
    bp = Path(backup_path)
    if not bp.is_file():
        return None
    # 4. osxphotos fingerprint hash
    try:
        backup_sha1 = _file_sha1(bp)
        photo = cache["fingerprints"].get(backup_sha1)
        if photo is not None:
            return photo
    except Exception as exc:
        _log("WARN", f"apple fingerprint lookup error for {filename}: {exc}")
        return None
    # 5. Direct SHA1 against originals folder (same as check_apple step 4 in scan)
    try:
        import sqlite3
        db_path = _photos_library_path()
        if db_path is None:
            return None
        size = bp.stat().st_size
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        cur = con.cursor()
        cur.execute("""
            SELECT a.ZUUID, a.ZFILENAME
            FROM   ZASSET a
            JOIN   ZADDITIONALASSETATTRIBUTES aa ON aa.ZASSET = a.Z_PK
            WHERE  a.ZTRASHEDSTATE = 0
              AND  aa.ZORIGINALFILESIZE = ?
        """, (size,))
        rows = cur.fetchall()
        con.close()
        originals = db_path.parent.parent / "originals"
        for uuid, zfilename in rows:
            if not uuid or not zfilename:
                continue
            lib_file = originals / uuid[0] / f"{uuid}{Path(zfilename).suffix}"
            if lib_file.exists() and _file_sha1(lib_file) == backup_sha1:
                return cache["uuids"].get(uuid)
    except Exception as exc:
        _log("WARN", f"apple SHA1 lookup error for {filename}: {exc}")
    return None


# ── GET /api/apple-info ──────────────────────────────────────────────────────────

@app.get("/api/apple-info")
def get_apple_info(filename: str = Query(...), path: str | None = Query(None)) -> dict[str, Any] | None:
    """Return Apple Photos metadata for a filename, or null if not found."""
    photo = _find_apple_photo(filename, backup_path=path)
    if photo is None:
        # osxphotos missed it — read the asset straight from Photos.sqlite (gives the
        # UUID, so the UI can show its preview and open it in Photos)
        asset = _sqlite_asset(filename, backup_path=path)
        if asset is not None:
            src = _sqlite_asset_source(asset)
            return {
                "uuid": asset["uuid"], "date": asset["date"], "albums": [], "keywords": [],
                "favorite": asset["favorite"], "ismissing": False,
                "iscloudasset": False,
                "has_local_copy": bool(src and "originals" in src[0].parts),
            }
        if _sqlite_name_found(filename):
            return {
                "uuid": None, "date": None, "albums": [], "keywords": [],
                "favorite": False, "ismissing": False, "iscloudasset": False,
                "has_local_copy": False,
            }
        return None
    try:
        return {
            "uuid":            photo.uuid,
            "date":            photo.date.isoformat() if photo.date else None,
            "albums":          [a.title for a in (photo.album_info or [])],
            "keywords":        list(photo.keywords or []),
            "favorite":        bool(photo.favorite),
            "ismissing":       bool(photo.ismissing),
            "iscloudasset":    bool(photo.iscloudasset),
            "has_local_copy":  bool(photo.path and Path(photo.path).exists()),
        }
    except Exception as exc:
        _log("WARN", f"apple-info metadata error for {filename}: {exc}")
        raise HTTPException(status_code=500, detail=str(exc)) from exc


# ── POST /api/scan ───────────────────────────────────────────────────────────────

def _do_scan(folder: Path, recursive: bool, onedrive: bool = False, on_progress=None,
             refresh_onedrive: bool | None = None, scan_info: dict | None = None) -> tuple[str, list[dict]]:
    """Run the Apple-Photos check (and optionally OneDrive) in-process."""
    # Import photo_checker from sibling directory (works in dev and when bundled)
    _pc_dir = str(_BUNDLE_DIR)
    if _pc_dir not in sys.path:
        sys.path.insert(0, _pc_dir)

    import io as _io
    import contextlib
    from photo_checker import (
        scan_folder as _scan_folder,
        load_apple_photos_filenames,
        load_onedrive_filenames,
        check_apple,
        _check_apple_detail,
        file_capture_time,
        check_onedrive as _check_onedrive,
        onedrive_match as _onedrive_match,
        decide_status,
        status_label,
    )

    _od_cfg = _load_config().get("onedrive", {}) if onedrive else {}
    od_remote = _od_cfg.get("remote")
    od_path = _od_cfg.get("path", "")

    log = _io.StringIO()
    with contextlib.redirect_stdout(log):
        photos = _scan_folder(folder, recursive=recursive)
        if not photos:
            return f"No photos found in {folder}", []

        print(f"\nFound {len(photos):,} photos in {folder}\n")
        apple_result  = load_apple_photos_filenames()
        apple_names   = apple_result[0] if apple_result else None
        apple_sizes   = apple_result[1] if apple_result else None
        apple_stems   = apple_result[2] if apple_result else None
        apple_meta    = apple_result[3] if apple_result else None

        # Build the OneDrive filename index once (cached 24h). None = skipped.
        od_index = None
        if onedrive and od_remote:
            pc = _pc()
            od_extra = _od_extra_paths(_od_cfg)
            refresh = (pc.onedrive_needs_refresh(od_remote, od_path, od_extra)
                       if refresh_onedrive is None else refresh_onedrive)
            if on_progress:
                on_progress(0, len(photos), "Refreshing the OneDrive index (1–2 min)…" if refresh
                            else "Loading the OneDrive index…")
            od_index = load_onedrive_filenames(remote=od_remote, path=od_path, force_refresh=refresh,
                                               extra_paths=od_extra)
            if scan_info is not None:
                info = pc.onedrive_cache_info(od_remote, od_path, od_extra)
                scan_info["onedrive_index_at"] = info["fetched_at"] if info else None
        print()

        if on_progress:
            on_progress(0, len(photos), "Loading Apple Photos database…")

        # If OneDrive was requested but the index could not be built (rclone missing,
        # remote gone, listing failed), degrade to "skipped" rather than marking every
        # file MAYBE.
        od_active = onedrive and od_index is not None

        results = []
        for i, photo in enumerate(photos, 1):
            capture_time = file_capture_time(photo) if photo.suffix.lower() in _IMAGE_EXTS_SET else None
            apple_hit: dict = {}
            apple, apple_confidence, apple_reason = _check_apple_detail(
                photo.name, apple_names,
                stem_idx=apple_stems, size_idx=apple_sizes, filepath=photo,
                meta_idx=apple_meta, capture_time=capture_time, out=apple_hit,
            )
            apple_name = apple_hit.get("apple_name")  # set when Photos holds it renamed

            od_result = _check_onedrive(photo.name, od_index) if od_active else None
            try:
                local_size = photo.stat().st_size
            except OSError:
                local_size = None
            od_match = _onedrive_match(photo.name, local_size, od_index) if od_active else None

            found_in = []
            if apple is True:
                found_in.append("apple_photos")
            if od_result is True:
                found_in.append("onedrive")

            has_error = (apple is None) or (od_active and od_result is None)
            status, status_reason = decide_status(apple, apple_confidence, od_result, od_match,
                                                  has_error, apple_reason)
            safe = status == "YES"
            doubtful = status == "MAYBE"

            is_cloud_only = False
            if apple is True:
                apple_photo_obj = _find_apple_photo(apple_name or photo.name, backup_path=str(photo))
                if apple_photo_obj is not None:
                    is_cloud_only = bool(apple_photo_obj.iscloudasset) and not bool(
                        apple_photo_obj.path and Path(apple_photo_obj.path).exists()
                    )
            record = {
                "filename":          photo.name,
                "path":              str(photo),
                "size_kb":           round(photo.stat().st_size / 1024, 1),
                "apple_photos":      status_label(apple, False),
                "google_photos":     "skipped",
                "onedrive":          status_label(od_result, not od_active),
                "found_in":          ", ".join(found_in) if found_in else "—",
                "safe_to_delete":    status,
                "status_reason":     status_reason,
                "onedrive_match":    od_match,
                "match_confidence":  apple_confidence,
                "match_reason":      apple_reason,
                "apple_name":        apple_name,
                "is_cloud_only":     is_cloud_only,
                "datetime_original": capture_time[:10].replace(":", "-") if capture_time else None,
                "has_gps":           False,
                "has_camera":        False,
                "width":             None,
                "height":            None,
            }
            # Quick header-only dimension + EXIF read
            try:
                ext = photo.suffix.lower()
                if ext in _IMAGE_EXTS_SET:
                    from PIL import Image as _Img
                    with _Img.open(photo) as _im:
                        record["width"], record["height"] = _im.size
                        try:
                            exif = _im.getexif()  # public API, works for JPEG + HEIC + TIFF
                            try:
                                gps_ifd = exif.get_ifd(34853)
                                record["has_gps"] = bool(gps_ifd.get(2) and gps_ifd.get(4))
                            except Exception:
                                pass
                            record["has_camera"] = bool(exif.get(271) or exif.get(272))
                        except Exception:
                            pass
            except Exception:
                pass
            results.append(record)
            icon = "OK" if safe else ("?" if doubtful else "NO")
            print(f"[{i:>4}/{len(photos)}] [{icon}] {photo.name}")
            if on_progress:
                on_progress(i, len(photos), photo.name)

    return log.getvalue(), results


@app.post("/api/scan")
async def scan(body: ScanBody) -> StreamingResponse:
    """Scan a folder, streaming SSE progress events then a done/error event."""
    import asyncio
    import queue as _queue
    import threading

    folder = Path(body.folder).expanduser().resolve()
    if not folder.is_dir():
        raise HTTPException(status_code=400, detail=f"Not a directory: {folder}")

    # Off the event loop: should anything here block (a macOS consent dialog),
    # only this request waits — the server keeps answering.
    problem = await asyncio.to_thread(library_access_problem)
    if problem:
        raise HTTPException(status_code=403, detail=problem)
    perm = await asyncio.to_thread(_check_photos_permission)
    if perm == "permission_denied":
        raise HTTPException(status_code=403, detail=FDA_MESSAGE)

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    folder_str = str(folder)
    existing_slug = _slug_for_folder(folder_str)
    slug = existing_slug if existing_slug else folder.name
    q: _queue.Queue = _queue.Queue()
    if _notifier is not None:
        try:
            _notifier.prepare()  # first scan: ask now, answered before the scan ends
        except Exception as exc:
            _log("WARN", f"notification permission request failed: {exc!r}")

    def _run() -> None:
        import time as _time
        t0 = _time.monotonic()
        try:
            def _progress(current: int, total: int, filename: str) -> None:
                q.put({"type": "progress", "current": current, "total": total, "file": filename})

            info: dict[str, Any] = {}
            log, results = _do_scan(folder, body.recursive, body.onedrive, on_progress=_progress,
                                    refresh_onedrive=body.refresh_onedrive, scan_info=info)
            json_path = RESULTS_DIR / f"{slug}.json"
            # An emptied folder that was scanned before is the worst case of files
            # vanishing: record it (empty result + vanished list) instead of erroring.
            if not results and not json_path.exists():
                q.put({"type": "error", "detail": f"No photos found in {folder}"})
                return
            extra: dict[str, Any] = {"recursive": body.recursive, "onedrive": body.onedrive, **info}
            if json_path.exists():
                try:
                    previous = json.loads(json_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    previous = []
                prev_meta = _load_scan_meta(slug)
                # An undismissed list carries over (still-missing entries only), so a
                # second rescan does not silently erase the warning.
                old_v = prev_meta.get("vanished") or {}
                gone = _vanished_since(old_v.get("records", []) + previous, results)
                gone = list({r["path"]: r for r in gone}.values())
                if gone:
                    extra["vanished"] = {"since": old_v.get("since") or prev_meta.get("scan_date", ""),
                                         "records": gone}
                    _log("WARN", f"{len(gone)} file(s) vanished since the last scan of {folder_str}, "
                                 f"{_unbacked(gone)} of them not confirmed backed up")
            json_path.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
            _save_scan_meta(slug, folder_str, extra)
            q.put({"type": "done", "slug": _slug_from_stem(slug), "output": log})
            _notify_scan(_slug_from_stem(slug), folder.name, results,
                         (extra.get("vanished") or {}).get("records", []), _time.monotonic() - t0)
        except Exception as exc:
            _log("ERROR", f"scan failed: {exc}")
            q.put({"type": "error", "detail": str(exc)})
            _notify_scan(None, folder.name, [], [], _time.monotonic() - t0, error=str(exc))

    threading.Thread(target=_run, daemon=True).start()

    async def _generate():
        loop = asyncio.get_event_loop()
        while True:
            try:
                item = await loop.run_in_executor(None, q.get, True, 1.0)
                yield f"data: {json.dumps(item)}\n\n"
                if item["type"] in ("done", "error"):
                    break
            except _queue.Empty:
                yield 'data: {"type":"ping"}\n\n'

    return StreamingResponse(
        _generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
    )


# ── POST /api/import ─────────────────────────────────────────────────────────────

@app.post("/api/import")
async def import_to_photos(body: ImportBody) -> dict[str, str]:
    """Import a file into Apple Photos via osascript.

    Uses 'skip check duplicates true' so Photos never shows a blocking
    dialog when the image is already in the library.
    """
    import asyncio

    file_path = Path(body.path)
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found")

    # Pass the path as an osascript argv argument so no path characters
    # (quotes, backslashes, dollar signs, etc.) can affect the script.
    script = """\
on run argv
    set thePath to item 1 of argv
    tell application "Photos"
        import {POSIX file thePath} skip check duplicates true
    end tell
end run"""
    try:
        proc = await asyncio.create_subprocess_exec(
            "osascript", "-e", script, "--", str(file_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=60)
        except asyncio.TimeoutError:
            proc.kill()
            raise HTTPException(
                status_code=504,
                detail="Photos did not respond within 60 s — make sure Photos.app is running.",
            )
        if proc.returncode != 0:
            err = stderr.decode().strip()
            raise HTTPException(status_code=500, detail=f"Photos import failed: {err}")
        result = stdout.decode().strip()
        global _apple_cache, _sqlite_apple_names, _sqlite_apple_stems
        _apple_cache = None
        _sqlite_apple_names = None
        _sqlite_apple_stems = None
        if not result:
            # Empty stdout = Photos recognised this as a duplicate and silently
            # skipped it (skip check duplicates true).  The file IS already in
            # the library — treat this as a successful import.
            _log("INFO", f"import already_in_photos (duplicate detected by Photos): {file_path.name}")
            return {"status": "already_in_photos", "path": str(file_path), "result": ""}
        _log("INFO", f"import ok: {file_path.name}")
        return {"status": "imported", "path": str(file_path), "result": result}
    except HTTPException:
        raise
    except Exception as exc:
        _log("ERROR", f"import failed for {file_path.name}: {exc}")
        raise HTTPException(status_code=500, detail="Import failed — check server logs.") from exc


# ── POST /api/patch ──────────────────────────────────────────────────────────────

@app.post("/api/patch")
def patch_record(body: PatchBody) -> dict[str, str]:
    """
    Update a record in a result JSON so apple_photos='yes' and
    safe_to_delete='YES', then persist the file.
    """
    records = _load_result_file(body.slug)
    matched = False
    for rec in records:
        if rec.get("filename") == body.filename:
            rec["apple_photos"] = "yes"
            rec["match_confidence"] = "high"
            rec["match_reason"] = "Explicitly imported to Apple Photos"
            rec["apple_name"] = None  # now in Photos under its own name
            _recompute_status(rec)
            matched = True
            break

    if not matched:
        raise HTTPException(status_code=404, detail=f"Filename not found: {body.filename}")

    _save_result_file(body.slug, records)
    return {"status": "patched", "filename": body.filename}


def _recompute_status(rec: dict) -> None:
    """Refresh found_in / safe_to_delete / status_reason after a record changed."""
    repos = [f for f in ("apple_photos", "google_photos", "onedrive") if rec.get(f) == "yes"]
    rec["found_in"] = ", ".join(repos) if repos else "—"
    rec["safe_to_delete"], rec["status_reason"] = _pc().status_from_record(rec)


class _PatchImportedBody(BaseModel):
    slug: str
    paths: list[str]


@app.post("/api/patch-imported")
def patch_imported(body: _PatchImportedBody) -> dict[str, int]:
    """Persist an Apple-Photos import for a batch of files, matched by PATH.

    Path-based (not filename) so files sharing a name in different subfolders are
    patched correctly. Loads/saves the result file once.
    """
    records = _load_result_file(body.slug)
    done = set(body.paths)
    patched = 0
    for rec in records:
        if rec.get("path") in done:
            rec["apple_photos"] = "yes"
            rec["match_confidence"] = "high"
            rec["match_reason"] = "Explicitly imported to Apple Photos"
            rec["apple_name"] = None  # now in Photos under its own name
            _recompute_status(rec)
            patched += 1
    _save_result_file(body.slug, records)
    return {"patched": patched}


def _guard_paths(records: list[dict[str, Any]], paths: list[str], *, require_yes: bool) -> None:
    """Refuse the whole request (403, nothing touched) unless every path belongs to
    this scan's records and, when require_yes, every record is safe_to_delete=YES.

    The server is the last line of defence: any local process can POST here, so it
    must not trash a file the scan never saw, nor a NO/MAYBE photo without the
    explicit force the UI sends only after the user typed DELETE."""
    by_path = {r.get("path"): r for r in records}
    outside = [p for p in paths if p not in by_path]
    if outside:
        raise HTTPException(status_code=403,
                            detail=f"Not part of this scan, refused: {', '.join(outside)}")
    if require_yes:
        unsafe = [p for p in paths if by_path[p].get("safe_to_delete") != "YES"]
        if unsafe:
            raise HTTPException(status_code=403, detail=(
                "Not confirmed as backed up (not YES), refused without force: "
                + ", ".join(unsafe)))


# ── POST /api/delete ─────────────────────────────────────────────────────────────

@app.post("/api/delete")
def delete_files(body: DeleteBody) -> dict[str, Any]:
    """Move each path to the system trash and remove records from the JSON."""
    try:
        from send2trash import send2trash
        use_trash = True
    except ImportError:
        use_trash = False

    records = _load_result_file(body.slug)
    _guard_paths(records, body.paths, require_yes=not body.force)
    deleted: list[str] = []
    errors: list[dict[str, str]] = []

    for p_str in body.paths:
        p = Path(p_str)
        if not p.exists():
            errors.append({"path": p_str, "error": "File not found"})
            continue
        try:
            if use_trash:
                send2trash(str(p))
            else:
                # Fallback: move to a sibling trash folder
                from datetime import datetime
                backup_dir = p.parent.parent / f"_photo_checker_trash_{datetime.now():%Y%m%d_%H%M%S}"
                backup_dir.mkdir(parents=True, exist_ok=True)
                shutil.move(str(p), backup_dir / p.name)
            deleted.append(p_str)
        except Exception as exc:
            _log("ERROR", f"trash failed for {p.name}: {exc}")
            errors.append({"path": p_str, "error": str(exc)})

    # Remove successfully deleted records from JSON
    remaining = [r for r in records if r.get("path") not in set(deleted)]
    _save_result_file(body.slug, remaining)

    return {"deleted": deleted, "errors": errors}


# ── POST /api/move ───────────────────────────────────────────────────────────────

@app.post("/api/move")
def move_files(body: MoveBody) -> dict[str, Any]:
    """Move each path to dest folder and remove records from the JSON."""
    records = _load_result_file(body.slug)
    _guard_paths(records, body.paths, require_yes=False)
    dest = Path(body.dest).expanduser()
    dest.mkdir(parents=True, exist_ok=True)

    moved: list[str] = []
    errors: list[dict[str, str]] = []

    for p_str in body.paths:
        p = Path(p_str)
        if not p.exists():
            errors.append({"path": p_str, "error": "File not found"})
            continue
        try:
            shutil.move(str(p), dest / p.name)
            moved.append(p_str)
        except Exception as exc:
            _log("ERROR", f"move failed for {p.name}: {exc}")
            errors.append({"path": p_str, "error": str(exc)})

    remaining = [r for r in records if r.get("path") not in set(moved)]
    _save_result_file(body.slug, remaining)

    return {"moved": moved, "errors": errors, "dest": str(dest)}


# ── POST /api/open-finder ─────────────────────────────────────────────────────────

@app.post("/api/open-finder")
def open_finder(body: OpenFinderBody) -> dict[str, str]:
    """Open the file's containing folder in Finder and select the file."""
    p = Path(body.path)
    if not p.exists():
        raise HTTPException(status_code=404, detail="File not found")
    try:
        # -R reveals and selects the file in Finder
        subprocess.run(["open", "-R", str(p)], check=True, timeout=10)
        return {"status": "opened", "path": str(p)}
    except subprocess.CalledProcessError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


# ── POST /api/open-photos ─────────────────────────────────────────────────────────

@app.post("/api/open-photos")
def open_photos(body: OpenPhotosBody) -> dict[str, str]:
    """Spotlight a photo in Apple Photos by UUID via osascript."""
    if not _UUID_RE.match(body.uuid):
        raise HTTPException(status_code=400, detail="Invalid UUID format")
    script = (
        f'tell application "Photos"\n'
        f'    activate\n'
        f'    spotlight media item id "{body.uuid}"\n'
        f'end tell'
    )
    try:
        result = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if result.returncode != 0:
            raise HTTPException(
                status_code=500,
                detail=f"osascript error: {result.stderr.strip()}",
            )
        return {"status": "opened", "uuid": body.uuid}
    except HTTPException:
        raise
    except Exception as exc:
        _log("WARN", f"open-photos error: {exc}")
        raise HTTPException(status_code=500, detail=str(exc)) from exc


# ── GET /api/pick-folder ─────────────────────────────────────────────────────────

@app.get("/api/pick-folder")
def pick_folder() -> dict[str, str]:
    """Open native macOS folder chooser via osascript. Returns {path}.

    The server process is not a foreground GUI app, so the dialog would open
    *behind* the browser. We bring System Events to the front first so the
    chooser is frontmost and focused.
    """
    try:
        result = subprocess.run(
            ["osascript",
             "-e", 'tell application "System Events" to activate',
             "-e", 'POSIX path of (choose folder with prompt "Select folder to scan")'],
            capture_output=True, text=True, timeout=300,
        )
        path = result.stdout.strip().rstrip("/")
        _log("INFO", f"pick-folder: rc={result.returncode} path={path!r} err={result.stderr.strip()!r}")
        if result.returncode != 0:
            return {"path": ""}
        return {"path": path}
    except Exception as e:
        _log("ERROR", f"pick-folder: exception {e!r}")
        return {"path": ""}


# ── GET /api/ping — identifies a running Photo Checker (single-instance check) ──

@app.get("/api/ping")
def ping() -> dict[str, str]:
    return {"app": "photo-checker"}


# ── Static frontend (served when web/out/ exists — production bundle) ────────────

if STATIC_DIR.exists():
    app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")

# ── Entry point ──────────────────────────────────────────────────────────────────

# Not 8000: that common dev port belongs to other local services (on the Mac Studio,
# workspace-mcp-perso). Taking it first at login silently stole their port.
DEFAULT_PORT = 8765


def _port_free(port: int, host: str = "127.0.0.1") -> bool:
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        # Same option uvicorn sets: a port left in TIME_WAIT by recent connections
        # is reusable; a port with a live listener still fails (EADDRINUSE).
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
        except OSError:
            return False
    return True


def pick_port(env: dict[str, str] | None = None, span: int = 50) -> int:
    """Port to serve on. PHOTO_CHECKER_PORT is honoured strictly (fail loudly if
    taken); otherwise the first free port from DEFAULT_PORT up, so a busy default
    (another local service) doesn't stop the app. The UI uses relative API URLs, so any
    port works."""
    env = os.environ if env is None else env
    wanted = env.get("PHOTO_CHECKER_PORT", "").strip()
    if wanted:
        port = int(wanted)
        if not _port_free(port):
            raise SystemExit(f"PHOTO_CHECKER_PORT={port} is already in use")
        return port
    for port in range(DEFAULT_PORT, DEFAULT_PORT + span):
        if _port_free(port):
            return port
    raise SystemExit(f"No free port in {DEFAULT_PORT}-{DEFAULT_PORT + span - 1}")


def running_instance(span: int = 50) -> int | None:
    """Port of a Photo Checker already serving on this Mac, if any."""
    import urllib.request
    for port in range(DEFAULT_PORT, DEFAULT_PORT + span):
        if _port_free(port):
            continue
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=0.5) as r:
                if json.loads(r.read()).get("app") == "photo-checker":
                    return port
        except Exception:
            continue
    return None


if __name__ == "__main__":
    import threading, webbrowser, time as _time

    existing = None if os.environ.get("PHOTO_CHECKER_PORT") else running_instance()
    if existing:
        # Already running (e.g. started twice): just bring the UI back.
        print(f"Photo Checker already running → http://localhost:{existing}", flush=True)
        if os.environ.get("PHOTO_CHECKER_NO_BROWSER") != "1":
            webbrowser.open(f"http://localhost:{existing}")
        raise SystemExit(0)

    port = pick_port()
    url = f"http://localhost:{port}"
    if port != DEFAULT_PORT:
        _log("INFO", f"port {DEFAULT_PORT} busy — serving on {port}")

    def _open_browser():
        _time.sleep(1.5)
        webbrowser.open(url)

    print(f"Photo Checker → {url}", flush=True)
    if _FROZEN and sys.platform == "darwin":
        # Bundled .app: native shell (Dock click reopens the UI, ⌘Q stops the server).
        try:
            import mac_app
        except Exception as exc:  # PyObjC missing: fall back to a plain server
            _log("WARN", f"native app shell unavailable ({exc!r}) — running headless")
        else:
            mac_app.run(app, port, _log, has_full_disk_access, photos_authorization,
                        set_notifier=_set_notifier)
            raise SystemExit(0)
    if STATIC_DIR.exists() and os.environ.get("PHOTO_CHECKER_NO_BROWSER") != "1":
        # Production mode: serve UI + API on one port, open the browser on it
        threading.Thread(target=_open_browser, daemon=True).start()
    uvicorn.run(app, host="127.0.0.1", port=port)
