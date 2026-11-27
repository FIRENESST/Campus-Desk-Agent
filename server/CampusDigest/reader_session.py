"""WeRead's hosted sign-in for the digest's own reader account."""

import json
import logging
import os
import tempfile
from datetime import datetime, timedelta, timezone
from http.cookiejar import Cookie, MozillaCookieJar
from pathlib import Path
from threading import Condition, Event, Thread
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPCookieProcessor, Request, build_opener

from .wechat_article import _NoRedirect
from .weread_admin import MAX_QR_BASE64, SHELF, valid_qr_png
from .weread_limits import frequency_hint, http_error_payload


HOME = "https://weread.qq.com/"
PREPARE_SECONDS = 30
SCAN_SECONDS = 120
_LOG = logging.getLogger(__name__)
_QR_SELECTORS = {
    "weread.qq.com": "img.wr_login_modal_qr_img",
    "open.weixin.qq.com": 'img[src*="/connect/qrcode/"]',
}
# WeRead can mount both login layouts, including transparent duplicate images.
# Read the displayed ticket at its native resolution before CSS scaling or animation.
_READ_QR = """(images, [previous, limit]) => {
    for (const img of images) {
        if (!img.complete || !img.clientWidth || !img.clientHeight ||
            img.naturalWidth < 80 || img.naturalWidth > 1024 ||
            img.naturalHeight < 80 || img.naturalHeight > 1024 ||
            !img.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) continue;
        const src = img.currentSrc;
        if (!src) continue;
        if (src === previous) return {src};
        const canvas = document.createElement('canvas');
        canvas.width = img.naturalWidth;
        canvas.height = img.naturalHeight;
        try {
            canvas.getContext('2d').drawImage(img, 0, 0);
            const png = canvas.toDataURL('image/png').split(',')[1];
            if (png && png.length <= limit) return {src, png};
        } catch (error) {
            if (error.name !== 'SecurityError') throw error;
        }
    }
    return null;
}"""


class ScanFailure(Exception):
    """A public error code. Browser exceptions may contain signed login URLs."""


def _login_frames(context):
    from playwright.sync_api import Error

    for page in reversed(context.pages):
        if urlsplit(page.url).hostname not in _QR_SELECTORS:
            continue
        for frame in page.frames:
            host = urlsplit(frame.url).hostname
            if host not in _QR_SELECTORS:
                continue
            try:
                if frame.parent_frame is not None:
                    owner = frame.frame_element()
                    try:
                        if not owner.evaluate("e => e.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})"):
                            continue
                    finally:
                        owner.dispose()
            except Error:
                continue  # Login frames may be replaced during a poll.
            yield frame, _QR_SELECTORS[host]


def _read_scan(frames, previous):
    from playwright.sync_api import Error

    for frame, selector in frames:
        try:
            image = frame.locator(selector).evaluate_all(_READ_QR, [previous, MAX_QR_BASE64])
            if image and (image["src"] == previous or valid_qr_png(image.get("png"))):
                return image
        except Error:
            continue
    return None


def read_json(jar_path, url):
    if urlsplit(url).scheme != "https" or urlsplit(url).netloc != "weread.qq.com":
        raise ValueError("无效的微信读书来源")
    jar = MozillaCookieJar(str(jar_path))
    jar.load(ignore_discard=True)
    request = Request(url, headers={"Accept": "application/json", "Referer": HOME})
    try:
        with build_opener(_NoRedirect(), HTTPCookieProcessor(jar)).open(request, timeout=10) as response:
            raw = response.read(4 * 1024 * 1024 + 1)
    except HTTPError as error:
        with error:
            if error.code in (401, 403, 429, 503):
                return json.dumps(http_error_payload(error))
        raise
    if len(raw) > 4 * 1024 * 1024:
        raise ValueError("微信读书响应过大")
    body = raw.decode("utf-8")
    if body.lstrip().startswith("<") and frequency_hint(body):
        return json.dumps({"message": "请求频繁"})
    return body


def jar_cookies(path):
    jar = MozillaCookieJar(str(path))
    jar.load(ignore_discard=True)
    return {cookie.name: cookie.value for cookie in jar if not cookie.is_expired()}


class ReaderSession:
    def __init__(self, directory):
        self.jar = Path(directory) / "reader.cookies"
        self._changed = Condition()
        self._scan = {"state": "idle"}
        self._stopping = Event()
        self._thread = None

    def accounts(self):
        return [("campus", self.jar)] if self.jar.is_file() else []

    def status(self):
        with self._changed:
            return self._scan.copy()

    def _set(self, phase, **fields):
        with self._changed:
            self._scan = {"state": phase, **fields}
            self._changed.notify_all()

    def start(self, _name=""):
        with self._changed:
            if self._stopping.is_set() or (self._thread and self._thread.is_alive()):
                return
            expires = datetime.now(timezone.utc) + timedelta(seconds=PREPARE_SECONDS)
            self._scan = {"state": "waiting_scan", "expires_at": expires.isoformat()}
            self._thread = Thread(target=self._scan_official, args=(monotonic() + PREPARE_SECONDS,),
                                  name="weread-sign-in", daemon=True)
            self._thread.start()
            # Usually the first HTTP response can carry the image. Slow loads continue via GET.
            self._changed.wait_for(lambda: self._scan.get("qr_png_base64") or
                                   self._scan["state"] != "waiting_scan" or self._stopping.is_set(), timeout=8)

    def close(self):
        with self._changed:
            self._stopping.set()
            self._changed.notify_all()
        if self._thread:
            self._thread.join(timeout=3)

    def _save_verified(self, cookies):
        self.jar.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.NamedTemporaryFile(dir=self.jar.parent, delete=False) as temp:
            path = Path(temp.name)
        try:
            jar = MozillaCookieJar(str(path))
            for c in cookies:
                if (c["domain"].lstrip(".") not in {"weread.qq.com", "qq.com"}
                        or not c["name"].startswith("wr_")):
                    continue
                expiry = int(c["expires"]) if c.get("expires", -1) > 0 else None
                jar.set_cookie(Cookie(0, c["name"], c["value"], None, False, "weread.qq.com", False,
                                      False, c["path"], True, True, expiry, expiry is None, None, None, {}))
            jar.save(ignore_discard=True)
            if "wr_skey" not in jar_cookies(path):
                return False
            shelf = json.loads(read_json(path, SHELF))
            if not isinstance(shelf, dict) or not isinstance(shelf.get("books"), list):
                return False
            os.replace(path, self.jar)
            return True
        finally:
            path.unlink(missing_ok=True)

    def _scan_official(self, deadline):
        reason = "browser_unavailable"
        try:
            from playwright.sync_api import sync_playwright

            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel="msedge", headless=True, timeout=12000)
                try:
                    reason = "page_unavailable"
                    self._scan_page(browser.new_context(), deadline)
                finally:
                    browser.close()
        except ScanFailure as exc:
            reason = str(exc)
        except Exception as exc:
            _LOG.warning("微信读书扫码页面不可用（%s）", type(exc).__name__)
        finally:
            if self.status()["state"] != "success":
                self._set("failed", reason=reason)
                if not self._stopping.is_set():
                    _LOG.warning("微信读书扫码结束（%s）", reason)

    def _scan_page(self, context, deadline):
        from playwright.sync_api import Error

        def remaining_ms(maximum):
            left = int((deadline - monotonic()) * 1000)
            if left <= 0:
                raise ScanFailure("qr_timeout")
            return min(maximum, left)

        context.set_default_timeout(1800)
        page = context.new_page()
        response = page.goto(HOME, wait_until="domcontentloaded", timeout=remaining_ms(15000))
        if response and response.status >= 400:
            raise ScanFailure("rate_limited" if response.status == 429 else "page_unavailable")
        login = page.get_by_text("登录", exact=True).and_(page.locator(":visible")).first
        try:
            login.click(timeout=remaining_ms(8000))
        except Error:
            raise ScanFailure("login_unavailable") from None
        retry_click_at = monotonic() + 3
        last_image = ""
        expires = None
        verify_after = 0
        confirming = False
        while monotonic() < deadline and not self._stopping.is_set():
            cookies = context.cookies(HOME)
            if monotonic() >= verify_after and any(c["name"] == "wr_skey" for c in cookies):
                verify_after = monotonic() + 10
                confirming = True
                try:
                    verified = self._save_verified(cookies)
                except (OSError, ValueError):
                    verified = False
                if verified:
                    self._set("success")
                    return
            frames = list(_login_frames(context))
            image = _read_scan(frames, last_image)
            if image and image.get("png"):
                if expires is None:
                    expires = (datetime.now(timezone.utc) + timedelta(seconds=SCAN_SECONDS)).isoformat()
                    deadline = monotonic() + SCAN_SECONDS
                last_image = image["src"]
                self._set("waiting_scan", qr_png_base64=image["png"], expires_at=expires)
            elif not last_image and retry_click_at is not None and monotonic() >= retry_click_at:
                # The homepage can render its login link before installing the click handler.
                retry_click_at = None
                panel = page.locator(".wr_login_modal_qr_wrapper_container:visible, .login_qrcode_container:visible")
                has_wechat_login = any(urlsplit(frame.url).hostname == "open.weixin.qq.com" for frame, _ in frames)
                if not has_wechat_login and not panel.count() and login.is_visible():
                    login.click(timeout=remaining_ms(1800))
            if last_image:
                for frame, _ in frames:
                    try:
                        if frame.get_by_text("已扫码", exact=False).evaluate_all(
                            "items => items.some(e => e.checkVisibility({checkOpacity: true, checkVisibilityCSS: true}))"
                        ):
                            self._set("scanned", expires_at=expires)
                            break
                    except Error:
                        continue
            self._stopping.wait(0.5 if not last_image else 1)
        if confirming:
            raise ScanFailure("verification_failed")
        raise ScanFailure("qr_expired" if last_image else "qr_timeout")
