"""Port selection: a busy default port must not stop the app."""
import socket

import pytest

from api import main


def _hold(port: int) -> socket.socket:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", port))
    s.listen(1)
    return s


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_falls_back_when_default_busy(monkeypatch):
    base = _free_port()
    monkeypatch.setattr(main, "DEFAULT_PORT", base)
    held = _hold(base)
    try:
        port = main.pick_port(env={})
        assert port != base
        assert base < port < base + 50
    finally:
        held.close()


def test_explicit_port_honoured():
    port = _free_port()
    assert main.pick_port(env={"PHOTO_CHECKER_PORT": str(port)}) == port


def test_explicit_port_busy_fails_loudly():
    port = _free_port()
    held = _hold(port)
    try:
        with pytest.raises(SystemExit):
            main.pick_port(env={"PHOTO_CHECKER_PORT": str(port)})
    finally:
        held.close()


def test_time_wait_port_counts_as_free():
    """Recent connections leave TIME_WAIT on the port; uvicorn (SO_REUSEADDR) can
    still bind it, so the picker must not skip it (it used to drift to 8002)."""
    srv = _hold(_free_port())
    port = srv.getsockname()[1]
    cli = socket.create_connection(("127.0.0.1", port))
    conn, _ = srv.accept()
    conn.close()          # server side closes first → TIME_WAIT on `port`
    cli.close()
    srv.close()
    assert main._port_free(port)


def test_scan_permission_denied_without_fda(monkeypatch):
    """No FDA must answer 'permission_denied' at once, never touch the library
    (that would raise a blocking macOS consent dialog and freeze the server)."""
    monkeypatch.setattr(main.sys, "platform", "darwin")
    monkeypatch.setattr(main, "has_full_disk_access", lambda: False)
    monkeypatch.setattr(main, "_photos_library_path", lambda: pytest.fail("library touched"))
    assert main._check_photos_permission() == "permission_denied"


# ── Photos access (macOS 27: PhotoKit permission needed even with FDA) ─────────

def _access(monkeypatch, fda, status, frozen):
    monkeypatch.setattr(main.sys, "platform", "darwin")
    monkeypatch.setattr(main, "has_full_disk_access", lambda: fda)
    monkeypatch.setattr(main, "photos_authorization", lambda: status)
    monkeypatch.setattr(main, "_FROZEN", frozen)
    return main.library_access_problem()


@pytest.mark.parametrize("fda,status,frozen,blocked", [
    (True, "authorized", True, False),
    (True, "not_determined", True, True),     # app asks at launch; never prompt mid-scan
    (True, "not_determined", False, False),   # dev run: the editor/terminal answers
    (True, "limited", True, True),
    (True, "denied", False, True),
    (False, "authorized", True, True),        # no Full Disk Access
    (None, "unknown", True, False),           # undeterminable: don't block
])
def test_library_access_problem(monkeypatch, fda, status, frozen, blocked):
    assert bool(_access(monkeypatch, fda, status, frozen)) is blocked


def test_loaders_never_touch_library_without_access(monkeypatch):
    monkeypatch.setattr(main, "library_access_problem", lambda: "no access")
    monkeypatch.setattr(main, "_apple_cache", None)
    monkeypatch.setattr(main, "_sqlite_apple_names", None)
    monkeypatch.setattr(main, "_sqlite_apple_stems", None)
    assert main._get_apple_cache() is None
    assert main._load_sqlite_apple_names() == (set(), set())
    assert main._sqlite_apple_names is None   # not cached: retried once granted
