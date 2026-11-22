"""Incremental collection without the external Windows report package."""

import json
import logging
import re
from datetime import date
from functools import partial
from html import unescape
from pathlib import Path
from time import time
from urllib.parse import urlencode, urljoin, urlsplit

from .collection import ListLinks
from .polling import PollUnavailable, Source, source_key
from .reader_session import HOME, read_json
from .weread_admin import SHELF
from .weread_limits import WEREAD_MAINTENANCE_SECONDS, WEREAD_ROUND_SECONDS, WeReadLimits, next_article_poll, record_article_request
from .weread_poll import review_page


class CampusSites:
    CONFIG = Path(__file__).parent / "config"
    UA = UA_MOBILE_WX = "CampusDesk-Digest/1.0"
    unescape = staticmethod(unescape)

    @staticmethod
    def strip_tags(text):
        return re.sub(r"<[^>]*>", " ", text).strip()

    @staticmethod
    def crawl_list(html, page_url):
        links = ListLinks(titles=True)
        links.feed(html)
        for href, title in links.links:
            url = urljoin(page_url, href)
            parts = urlsplit(url)
            if parts.scheme not in {"https", "http"} or not parts.hostname or parts.hostname != urlsplit(page_url).hostname:
                continue
            dated = re.search(r"/(20\d{2})/(\d{2})(\d{2})/[^?#]*page\.[a-z]+$", parts.path, re.I)
            if not dated or not title.strip():
                continue
            try:
                published = date(*map(int, dated.groups()))
            except ValueError:
                continue
            yield {"title": " ".join(title.split()), "date": published.isoformat(), "url": url}


def _articles(group):
    if not isinstance(group, dict):
        return
    for entry in [group, *(group.get("subReviews") or [])]:
        if not isinstance(entry, dict):
            continue
        review = entry.get("review") or entry
        info = review.get("mpInfo") or {}
        if isinstance(info, dict) and info.get("title"):
            yield {"reviewId": entry.get("reviewId") or review.get("reviewId") or group.get("reviewId"),
                   "title": info["title"], "ts": info.get("time") or review.get("createTime") or group.get("createTime"),
                   "url": info.get("url") or info.get("mpUrl"), "digest": info.get("digest") or info.get("summary")}


class ReaderFeed:
    """Share one request window across the operator's subscribed publications."""

    def __init__(self, index, session, fetch=read_json):
        self.index, self.session, self.fetch = index, session, fetch
        self._stamp, self._shelf_due, self._sources = None, 0, ()
        self._shared = index.poll_state("weread:shared")
        self.limits = WeReadLimits(index)

    def ready_at(self, source=None):
        state = self._shared
        cooldowns = [s.get("until", 0) for s in (state.get("pool") or {}).values() if isinstance(s, dict)]
        return max(next_article_poll(state, source), self.limits.retry_at(), *cooldowns)

    def sources(self):
        try:
            stamp = self.session.jar.stat().st_mtime_ns
        except FileNotFoundError:
            self._stamp, self._sources = None, ()
            return self._sources
        if time() < self.limits.retry_at() or (self._stamp == stamp and time() < self._shelf_due):
            return self._sources
        self._stamp, self._shelf_due = stamp, time() + WEREAD_MAINTENANCE_SECONDS
        try:
            shelf = json.loads(self.fetch(self.session.jar, SHELF))
            if self.limits.observe("shelf", shelf, now=time()) > time():
                return self._sources
            if str(shelf.get("errCode")) in ("-2010", "-2012"):
                self._sources = ()
            if not isinstance(shelf.get("books"), list):
                return self._sources
            books = {}
            for row in shelf["books"]:
                info = (row.get("bookInfo") or row) if isinstance(row, dict) else {}
                book_id, name = info.get("bookId"), info.get("title")
                if isinstance(book_id, str) and re.fullmatch(r"MP_WXS_[\w-]{1,100}", book_id, re.ASCII) and name:
                    books[book_id] = str(name)
            self.index.add_wechat_accounts(books.values())
            self._sources = tuple(Source(source_key("weread", bid), partial(self._page, bid, name),
                                         interval_seconds=WEREAD_ROUND_SECONDS) for bid, name in books.items())
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            logging.getLogger(__name__).warning("微信读书书架暂不可用（%s）", type(exc).__name__)
        return self._sources

    def _page(self, book_id, name, cursor):
        now = time()
        key = source_key("weread", book_id)
        ready = self.ready_at(key)
        if ready > now:
            raise PollUnavailable(ready - now, entire_source=True)
        offset = cursor or 0
        record_article_request(self._shared, key, now)
        self.index.commit_poll("weread:shared", self._shared)
        url = HOME + "web/mp/articles?" + urlencode({"bookId": book_id, "offset": offset})
        data = json.loads(self.fetch(self.session.jar, url))
        received = time()
        retry_at = self.limits.observe("articles", data, now=received)
        if retry_at > received:
            raise PollUnavailable(retry_at - received, entire_source=True)
        if data.get("errCode") or not isinstance(data.get("reviews"), list):
            raise PollUnavailable(WEREAD_MAINTENANCE_SECONDS, entire_source=True)
        more = data.get("hasMore")
        page = review_page(book_id, name, "", offset, data["reviews"],
                           None if more is None else bool(more), _articles)
        if data["reviews"] and not page.entries:
            raise ValueError("公众号返回的文章格式暂不可识别")
        return page
