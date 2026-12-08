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
