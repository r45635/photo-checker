"""Native macOS shell for the bundled app.

A bare PyInstaller .app has no event loop: macOS cannot quit it cleanly, and since
LaunchServices runs one instance per app, a second double-click does nothing — so
closing the browser tab left no way back to the UI. This shell runs uvicorn in a
thread and an NSApplication on the main thread:

  launch           → start server, open the browser
  click Dock icon  → open the browser again (applicationShouldHandleReopen)
  Quit (⌘Q, Dock)  → stop the server, exit
  no Full Disk Access → explain once, with a button to the right Settings pane
  Photos access not yet decided → ask macOS for it now (since macOS 27 reading
    the library needs it even with Full Disk Access); denied → explain + Settings

Dev runs (`python api/main.py`) don't use it; see main.py's entry point.
"""
from __future__ import annotations

import threading
import time
import webbrowser

import uvicorn


FDA_SETTINGS_URL = "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles"
PHOTOS_SETTINGS_URL = "x-apple.systempreferences:com.apple.preference.security?Privacy_Photos"


def _alert(AppKit, title: str, text: str, settings_url: str) -> None:
    AppKit.NSApp.activateIgnoringOtherApps_(True)
    alert = AppKit.NSAlert.alloc().init()
    alert.setMessageText_(title)
    alert.setInformativeText_(text)
    alert.addButtonWithTitle_("Open Settings")
    alert.addButtonWithTitle_("Later")
    if alert.runModal() == AppKit.NSAlertFirstButtonReturn:
        AppKit.NSWorkspace.sharedWorkspace().openURL_(AppKit.NSURL.URLWithString_(settings_url))


def _ensure_photos_access(AppKit, status: str, log) -> None:
    """Ask for Photos access at launch, never in the middle of a scan."""
    if status == "not_determined":
        import Photos

        def _answered(new_status):
            log("INFO", f"app: Photos access answered (status {int(new_status)})")
        log("INFO", "app: asking macOS for Photos access")
        Photos.PHPhotoLibrary.requestAuthorizationForAccessLevel_handler_(
            Photos.PHAccessLevelReadWrite, _answered)
    elif status in ("denied", "limited"):
        log("WARN", f"app: Photos access is {status} — asking the user")
        _alert(AppKit, "Photo Checker needs full access to Photos",
               "To compare your folders with the Apple Photos library, set Photo Checker "
               "to “Full Access” in System Settings → Privacy & Security → Photos, "
               "then quit and reopen Photo Checker.", PHOTOS_SETTINGS_URL)


def _ask_for_full_disk_access(AppKit) -> None:
    AppKit.NSApp.activateIgnoringOtherApps_(True)
    alert = AppKit.NSAlert.alloc().init()
    alert.setMessageText_("Photo Checker needs Full Disk Access")
    alert.setInformativeText_(
        "To compare your folders with the Apple Photos library, macOS requires "
        "Full Disk Access.\n\n"
        "1. Click Open Settings.\n"
        "2. Turn on Photo Checker (use + to add it from Applications if it is missing).\n"
        "3. Quit Photo Checker and open it again.\n\n"
        "Until then you can still browse previous results."
    )
    alert.addButtonWithTitle_("Open Settings")
    alert.addButtonWithTitle_("Later")
    if alert.runModal() == AppKit.NSAlertFirstButtonReturn:
        AppKit.NSWorkspace.sharedWorkspace().openURL_(AppKit.NSURL.URLWithString_(FDA_SETTINGS_URL))


def run(app, port: int, log, has_fda=None, photos_status=None) -> None:
    import AppKit
    import objc
    from Foundation import NSObject

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="info")
    server = uvicorn.Server(config)
    url = f"http://localhost:{port}"

    def open_ui() -> None:
        webbrowser.open(url)

    def serve() -> None:
        server.run()
        # Server stopped on its own (e.g. bind error): don't leave a zombie Dock icon.
        AppKit.NSApp.performSelectorOnMainThread_withObject_waitUntilDone_("terminate:", None, False)

    class Delegate(NSObject):
        def applicationDidFinishLaunching_(self, _note):
            threading.Thread(target=serve, daemon=True).start()

            def _when_ready():
                for _ in range(100):  # up to 10 s
                    if server.started:
                        break
                    time.sleep(0.1)
                open_ui()
            threading.Thread(target=_when_ready, daemon=True).start()

            if has_fda is not None and has_fda() is False:
                log("WARN", "app: no Full Disk Access — asking the user")
                _ask_for_full_disk_access(AppKit)
            elif photos_status is not None:
                _ensure_photos_access(AppKit, photos_status(), log)

        @objc.typedSelector(b"Z@:@Z")
        def applicationShouldHandleReopen_hasVisibleWindows_(self, _app, _visible):
            log("INFO", "app: Dock icon clicked — reopening the UI")
            open_ui()
            return True

        def applicationShouldTerminate_(self, _app):
            log("INFO", "app: quit requested — stopping server")
            server.should_exit = True
            return AppKit.NSTerminateNow

    ns_app = AppKit.NSApplication.sharedApplication()
    delegate = Delegate.alloc().init()
    ns_app.setDelegate_(delegate)
    ns_app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyRegular)
    ns_app.run()
