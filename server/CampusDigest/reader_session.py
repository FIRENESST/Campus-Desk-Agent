"""WeRead's hosted sign-in for the digest's own reader account."""

import base64
import json
import logging
import os
import tempfile
from datetime import datetime, timedelta, timezone
from http.cookiejar import Cookie, MozillaCookieJar
from pathlib import Path
from threading import Event, Lock, Thread
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPCookieProcessor, Request, build_opener

from .wechat_article import _NoRedirect
from .weread_admin import SHELF
from .weread_limits import frequency_hint, http_error_payload


HOME = "https://weread.qq.com/"
SCAN_SECONDS = 120
_LOG = logging.getLogger(__name__)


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
        self._lock = Lock()
        self._scan = {"state": "idle"}
        self._stopping = Event()
        self._thread = None

    def accounts(self):
        return [("campus", self.jar)] if self.jar.is_file() else []

    def status(self):
        with self._lock:
            return self._scan.copy()

    def _set(self, phase, **fields):
        with self._lock:
            self._scan = {"state": phase, **fields}

    def start(self, _name=""):
        with self._lock:
            if self._stopping.is_set() or (self._thread and self._thread.is_alive()):
                return
            self._scan = {"state": "waiting_scan"}
            self._thread = Thread(target=self._scan_official, name="weread-sign-in", daemon=True)
            self._thread.start()

    def close(self):
        self._stopping.set()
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
            if "wr_skey" not in jar_cookies(path) or not isinstance(json.loads(read_json(path, SHELF)).get("books"), list):
                return False
            os.replace(path, self.jar)
            return True
        finally:
            path.unlink(missing_ok=True)

    def _scan_official(self):
        try:
            from playwright.sync_api import sync_playwright

            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel="msedge", headless=True)
                try:
                    self._scan_page(browser.new_context())
                finally:
                    browser.close()
        except Exception as exc:
            # Some browser errors contain a signed login URL. Only log the error class.
            _LOG.warning("微信读书扫码页面不可用（%s）", type(exc).__name__)
        finally:
            if self.status()["state"] != "success":
                self._set("failed")

    def _scan_page(self, context):
        page = context.new_page()
        page.goto(HOME, wait_until="load", timeout=30000)
        page.get_by_text("登录", exact=True).first.click(timeout=10000)
        qr = page.locator("img.wr_login_modal_qr_img")
        expires = datetime.now(timezone.utc) + timedelta(seconds=SCAN_SECONDS)
        deadline = monotonic() + SCAN_SECONDS
        last_image = ""
        verify_after = 0
        while monotonic() < deadline and not self._stopping.is_set():
            if monotonic() >= verify_after and any(c["name"] == "wr_skey" for c in context.cookies(HOME)):
                verify_after = monotonic() + 10
                if self._save_verified(context.cookies(HOME)):
                    self._set("success")
                    return
            for frame in page.frames:
                if urlsplit(frame.url).hostname == "open.weixin.qq.com":
                    candidate = frame.locator('img[src*="/connect/qrcode/"]').first
                    if candidate.is_visible():
                        qr = candidate
                        break
            if qr.count() and qr.is_visible():
                src = qr.evaluate("e => e.complete && e.naturalWidth >= 80 ? e.currentSrc : ''")
                if src and src != last_image:
                    png = qr.screenshot(type="png", timeout=3500)
                    self._set("waiting_scan", qr_png_base64=base64.b64encode(png).decode("ascii"),
                              expires_at=expires.isoformat())
                    last_image = src
            if any(frame.get_by_text("已扫码", exact=False).first.is_visible() for frame in page.frames):
                self._set("scanned", expires_at=expires.isoformat())
            self._stopping.wait(1)
