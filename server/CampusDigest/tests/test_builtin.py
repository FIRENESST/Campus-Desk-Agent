import json
import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from server.CampusDigest.builtin import CampusSites, ReaderFeed
from server.CampusDigest.index import DigestIndex
from server.CampusDigest.polling import PollUnavailable, SourcePoll, run_polling
from server.CampusDigest.reader_session import ReaderSession
from server.CampusDigest.wechat_article import WeChatArticles
from server.CampusDigest.weread_admin import SHELF, WeReadAdmin
from server.CampusDigest.weread_limits import WeReadLimits, http_error_payload


class BuiltinDigestTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.directory / "digest.sqlite3"
        self.index = DigestIndex(None, self.path, None)
        self.session = ReaderSession(self.directory)

    def test_login_then_resume_uses_platform_dates_and_existing_checkpoints(self):
        shelf = {"books": [{"bookInfo": {"bookId": "MP_WXS_demo", "title": "测试公众号"}}]}
        push = {"reviewId": "group", "subReviews": [
            {"reviewId": "one", "review": {"mpInfo": {"title": "同一推送的头条", "time": 1794452060}}},
            {"reviewId": "two", "review": {"mpInfo": {"title": "同一推送的次条", "time": 1794452060}}},
        ]}
        requests = []

        def fetch(_jar, url):
            requests.append(url)
            return json.dumps(shelf if url == SHELF else {"reviews": [push], "hasMore": 0})

        with patch("server.CampusDigest.builtin.time", return_value=100):
            feed = ReaderFeed(self.index, self.session, fetch)
            self.assertEqual(feed.sources(), ())
            self.assertEqual(requests, [])
            self.session.jar.touch()
            source, = feed.sources()
            self.assertEqual(source.interval_seconds, 60)
            SourcePoll(self.index, source).collect()
            rows = self.index.read(query="", source="wechat", days=0)["items"]
            self.assertEqual({row["source_id"] for row in rows}, {"weread://MP_WXS_demo/one", "weread://MP_WXS_demo/two"})
            self.assertTrue(all(row["published_at"].startswith("2026-11-") for row in rows))
            self.assertFalse(self.index.read()["stale"])
            reopened = DigestIndex(None, self.path, None)
            resumed = ReaderFeed(reopened, self.session, fetch)
            resumed_source, = resumed.sources()
            self.assertEqual(reopened.poll_state(source.key), self.index.poll_state(source.key))
            self.assertTrue(SourcePoll(reopened, resumed_source).progress["anchors"])
            self.assertEqual(resumed.ready_at(), 105)
            self.assertEqual(resumed.ready_at(source.key), 160)
            with self.assertRaises(PollUnavailable):
                resumed_source.fetch(None)
        with patch("server.CampusDigest.builtin.time", return_value=160):
            SourcePoll(reopened, resumed_source).collect()
        self.assertEqual(reopened.read()["revision"]["item_count"], 2)

    def test_previous_checkpoint_and_unfinished_pair_survive_restart(self):
        self.index.commit_poll("weread:shared", {"next_at": 400})
        fetch = Mock(return_value='{"reviews":[],"hasMore":0}')
        with patch("server.CampusDigest.builtin.time", return_value=399):
            feed = ReaderFeed(self.index, self.session, fetch)
            self.assertEqual(feed.ready_at(), 400)
            with self.assertRaises(PollUnavailable):
                feed._page("MP_WXS_demo", "公众号", None)
            fetch.assert_not_called()
        with patch("server.CampusDigest.builtin.time", return_value=400):
            feed._page("MP_WXS_demo", "公众号", None)
            restarted = ReaderFeed(self.index, self.session, fetch)
            self.assertEqual(restarted.ready_at(), 405)
        with patch("server.CampusDigest.builtin.time", return_value=405):
            with self.assertRaises(PollUnavailable):
                restarted._page("MP_WXS_demo", "公众号", 10)
            fetch.assert_called_once()
            restarted._page("MP_WXS_other", "第二个公众号", None)
            self.assertEqual(ReaderFeed(self.index, self.session, fetch).ready_at(), 460)

    def test_poller_rotates_two_distinct_accounts_per_minute_five_seconds_apart(self):
        clock = [100]
        calls = []
        self.session.jar.touch()

        class Timer(Event):
            def wait(self, seconds):
                clock[0] += seconds
                if clock[0] > 240:
                    self.set()

        def run_until(count):
            stop = Timer()

            def fetch(_jar, url):
                if url == SHELF:
                    return json.dumps({"books": [{"bookId": "MP_WXS_" + name, "title": name} for name in "abc"]})
                calls.append((parse_qs(urlsplit(url).query)["bookId"][0], clock[0]))
                if len(calls) == count:
                    stop.set()
                return '{"reviews":[],"hasMore":0}'

            reader = ReaderFeed(self.index, self.session, fetch)
            with patch("server.CampusDigest.builtin.time", side_effect=lambda: clock[0]), \
                    patch("server.CampusDigest.polling.time", side_effect=lambda: clock[0]):
                run_polling(self.index, reader.sources, stop, workers=1, ready_at=reader.ready_at)
            self.assertEqual(len(calls), count)

        run_until(1)
        run_until(6)
        self.assertEqual(calls, [("MP_WXS_" + name, stamp) for name, stamp in
                                 zip("abcabc", (100, 105, 160, 165, 220, 225))])

    def test_official_list_title_and_source_date(self):
        page = '<a class="news" title="招生通知" href="/2026/1103/c1a2/page.htm">招生…</a>'
        row, = CampusSites.crawl_list(page, "https://campus.example.test/list.htm")
        self.assertEqual(row, {"title": "招生通知", "date": "2026-11-03", "url": "https://campus.example.test/2026/1103/c1a2/page.htm"})

    def test_article_limit_honors_retry_after_across_restart_and_recovers_on_article_read(self):
        self.session.jar.touch()
        shelf = json.dumps({"books": [{"bookId": "MP_WXS_demo", "title": "测试公众号"}]})
        fetch = Mock(side_effect=[shelf, '{"_http_status":429,"retryAfter":2700}', shelf, '{"reviews":[]}'])
        with patch("server.CampusDigest.builtin.time", return_value=100):
            feed = ReaderFeed(self.index, self.session, fetch)
            source, = feed.sources()
            with self.assertRaises(PollUnavailable):
                source.fetch(None)
            self.assertEqual(feed.limits.status(), {"state": "limited", "signal": "http_429",
                             "operation": "articles", "retry_at": 2800, "observed_at": 100})
        with patch("server.CampusDigest.builtin.time", return_value=900):
            resumed = ReaderFeed(self.index, self.session, fetch)
            self.assertEqual(resumed.sources(), ())
            self.assertEqual(resumed.ready_at(), 2800)
            self.assertEqual(fetch.call_count, 2)
            admin = WeReadAdmin(self.session.accounts, Mock(), Mock(), self.session.status, Mock(), limits=resumed.limits)
            with patch("server.CampusDigest.weread_admin.time", return_value=900):
                self.assertEqual(admin.status()["rate_limit"]["state"], "limited")
                admin.shelf.assert_not_called()
        with patch("server.CampusDigest.builtin.time", return_value=2800):
            source, = resumed.sources()
            self.assertEqual(resumed.limits.status()["state"], "limited")
            self.assertFalse(source.fetch(None).entries)
            self.assertEqual(resumed.limits.status()["state"], "normal")

    def test_suspicious_signals_distinguish_expiry_no_news_and_independent_origins(self):
        limits = WeReadLimits(self.index)
        self.assertEqual(limits.status()["state"], "unobserved")
        for now, payload in ((100, {"_http_status": 403}), (400, {"errCode": -2012}), (700, {"reviews": []}),
                             (1000, {"_http_status": 503}), (1300, {"_http_status": 403})):
            self.assertEqual(limits.observe("articles", payload, now=now), 0)
        self.assertEqual(limits.observe("articles", {"_http_status": 403}, now=1600), 1900)
        self.assertEqual(limits.status()["signal"], "repeated_403")
        self.assertEqual(limits.observe("articles", {"message": "访问过于频繁"}, now=1900), 2500)
        self.assertEqual(limits.status()["state"], "suspected")
        self.assertEqual(limits.observe("articles", {"reviews": []}, now=2500), 0)
        limits.observe("public_body", {"_http_status":503, "retryAfter":900}, now=3000)
        self.assertEqual((limits.retry_at(), limits.retry_at(public=True)), (0, 3900))
        self.assertEqual(limits.status()["signal"], "service_retry")
        limits.observe("public_body", {}, body_ok=True, now=3900)
        limits.observe("shelf", {"errCode":"-2041"}, now=4100)
        self.assertEqual(limits.status()["state"], "limited")

    def test_http_error_date_and_body_are_sanitized(self):
        headers = {"Retry-After": "Thu, 01 Jan 1970 00:20:00 GMT"}
        with HTTPError("https://example.invalid", 429, "", headers, BytesIO(b'{"cookie":"private"}')) as error:
            with patch("server.CampusDigest.weread_limits.time", return_value=299.5):
                self.assertEqual(http_error_payload(error), {"_http_status":429, "retryAfter":901})

    def test_public_article_respects_its_own_retry_time(self):
        limits = WeReadLimits(self.index)
        reader = WeChatArticles(self.index, self.session.accounts, limits=limits)
        valid = '<div id="js_content"><p>本周校园活动报名须知。</p></div>'
        url = "https://mp.weixin.qq.com/s/example"
        with patch("server.CampusDigest.wechat_article._download", side_effect=[
            ("upstream_error", '{"_http_status":429,"retryAfter":600}'), ("ok", valid)
        ]) as download, patch("server.CampusDigest.wechat_article.time", return_value=1000) as clock, \
                patch("server.CampusDigest.weread_limits.time", side_effect=clock):
            self.assertEqual(reader._fetch_body(url)[0], "temporarily_unavailable")
            clock.return_value = 1300
            self.assertEqual(reader._fetch_body(url)[0], "temporarily_unavailable")
            self.assertEqual(download.call_count, 1)
            self.assertEqual(limits.retry_at(), 0)
            clock.return_value = 1600
            self.assertIn("本周校园活动", reader._fetch_body(url)[1])
            self.assertEqual(limits.status()["state"], "normal")

    def test_unsuccessful_scan_preserves_previous_account(self):
        self.session.jar.write_text("previous session", encoding="utf-8")
        self.assertFalse(self.session._save_verified([]))
        self.assertEqual(self.session.jar.read_text(encoding="utf-8"), "previous session")
