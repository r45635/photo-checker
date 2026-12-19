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
  long scan finished → macOS notification; clicking it opens that result
    (permission asked at the first scan, when the user is there to answer)

Dev runs (`python api/main.py`) don't use it; see main.py's entry point.
"""
from __future__ import annotations

import threading
import time
import uuid
import webbrowser
from urllib.parse import quote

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


class Notifier:
    """macOS notifications through UNUserNotificationCenter (needs the signed .app:
    notifications are tied to its bundle id)."""

    def __init__(self, base_url: str, log):
        import UserNotifications as UN
        self.UN = UN
        self.base_url = base_url
        self.log = log
        self.center = UN.UNUserNotificationCenter.currentNotificationCenter()
        self._asked = False
        self.status: int | None = None  # last known UNAuthorizationStatus (None = unknown yet)
        self.refresh()

    def _allowed(self, status) -> bool:
        UN = self.UN
        return status in (UN.UNAuthorizationStatusAuthorized, UN.UNAuthorizationStatusProvisional,
                          getattr(UN, "UNAuthorizationStatusEphemeral", UN.UNAuthorizationStatusAuthorized))

    def refresh(self) -> None:
        """Read the current permission (never prompts) into self.status."""
        def _settings(settings):
            self.status = int(settings.authorizationStatus())
        self.center.getNotificationSettingsWithCompletionHandler_(_settings)

    def state(self) -> str:
        """'allowed' | 'denied' | 'not_determined' | 'unknown' for the UI."""
        if self.status is None:
            return "unknown"
        if self._allowed(self.status):
            return "allowed"
        return "not_determined" if self.status == self.UN.UNAuthorizationStatusNotDetermined else "denied"

    def prepare(self) -> None:
        """Ask for permission once per launch (no prompt once the user has answered)."""
        if self._asked:
            return
        self._asked = True

        def _done(granted, error):
            self.refresh()
            self.log("INFO" if granted else "WARN",
                     "app: notifications allowed" if granted
                     else f"app: notifications not allowed — {self.SETTINGS_HINT}")
        UN = self.UN
        self.center.requestAuthorizationWithOptions_completionHandler_(
            UN.UNAuthorizationOptionAlert | UN.UNAuthorizationOptionSound, _done)

    SETTINGS_HINT = "turn them on in System Settings → Notifications → Photo Checker"

    def notify(self, title: str, body: str, slug: str | None = None) -> None:
        """Send only if allowed: macOS accepts a request from a denied app without
        error and then drops it, which would read as a notification sent."""
        def _settings(settings):
            status = int(settings.authorizationStatus())
            self.status = status
            if self._allowed(status):
                self._send(title, body, slug)
            else:
                self.log("WARN", f"app: notification not shown, notifications are off for "
                                 f"Photo Checker (status {status}) — {self.SETTINGS_HINT}")
        self.center.getNotificationSettingsWithCompletionHandler_(_settings)

    def _send(self, title: str, body: str, slug: str | None) -> None:
        UN = self.UN
        content = UN.UNMutableNotificationContent.alloc().init()
        content.setTitle_(title)
        content.setBody_(body)
        content.setSound_(UN.UNNotificationSound.defaultSound())
        url = self.base_url + (f"/?result={quote(slug)}" if slug else "/")
        content.setUserInfo_({"url": url})
        request = UN.UNNotificationRequest.requestWithIdentifier_content_trigger_(
            str(uuid.uuid4()), content, None)

        def _added(error):
            if error:
                self.log("WARN", f"app: notification not shown ({error})")
            else:
                self.log("INFO", f"app: notification sent: {title}")
        self.center.addNotificationRequest_withCompletionHandler_(request, _added)


def run(app, port: int, log, has_fda=None, photos_status=None, set_notifier=None) -> None:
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

    notifier = None
    try:
        notifier = Notifier(url, log)
    except Exception as exc:  # binding missing: scans just end without a notification
        log("WARN", f"app: notifications unavailable ({exc!r})")
    if notifier is not None and set_notifier is not None:
        set_notifier(notifier)

    protocols = []
    try:
        protocols.append(objc.protocolNamed("UNUserNotificationCenterDelegate"))
    except Exception:
        pass

    class Delegate(NSObject, protocols=protocols):
        # Show the banner even when Photo Checker is the active app.
        def userNotificationCenter_willPresentNotification_withCompletionHandler_(self, _c, _n, handler):
            UN = notifier.UN
            handler(UN.UNNotificationPresentationOptionBanner | UN.UNNotificationPresentationOptionList
                    | UN.UNNotificationPresentationOptionSound)

        # Click on the notification: open that result in the browser.
        def userNotificationCenter_didReceiveNotificationResponse_withCompletionHandler_(self, _c, response, handler):
            try:
                target = response.notification().request().content().userInfo().get("url") or url
                log("INFO", "app: notification clicked — opening the result")
                webbrowser.open(target)
            finally:
                handler()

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
    if notifier is not None:
        notifier.center.setDelegate_(delegate)
    ns_app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyRegular)
    ns_app.run()
