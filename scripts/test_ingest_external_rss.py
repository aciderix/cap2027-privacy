"""Tests sans réseau du script d'ingestion RSS externe.

Exécution : python -m unittest discover -s scripts -p 'test_*.py'
"""
import contextlib
import email.message
import io
import unittest
import urllib.error
from unittest.mock import patch

import ingest_external_rss as rss


def http_error(code, retry_after=None):
    headers = email.message.Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return urllib.error.HTTPError("https://nitter.mizuki.st/a/rss", code, "x", headers, None)


class FeedUrlsTests(unittest.TestCase):
    def test_press_source_uses_its_url_only(self):
        src = {"kind": "press", "rss_url": "https://www.lefigaro.fr/rss/figaro_politique.xml"}
        self.assertEqual(rss.feed_urls(src), [src["rss_url"]])

    def test_twitter_source_falls_back_to_each_mirror(self):
        src = {"kind": "twitter", "rss_url": "https://nitter.meowing.monster/MLP_officiel/rss"}
        self.assertEqual(rss.feed_urls(src), [src["rss_url"]] + [
            f"https://{host}/MLP_officiel/rss" for host in rss.NITTER_MIRRORS])

    def test_mirror_already_in_rss_url_is_not_repeated(self):
        host = rss.NITTER_MIRRORS[0]
        src = {"kind": "twitter", "rss_url": f"https://{host}/JLMelenchon/rss"}
        urls = rss.feed_urls(src)
        self.assertEqual(urls[0], src["rss_url"])
        self.assertEqual(len(urls), len(set(urls)))
        self.assertEqual(len(urls), len(rss.NITTER_MIRRORS))

    def test_mirrors_keep_nitter_in_hostname(self):
        # L'app réécrit les liens vers x.com par une regex sur « nitter. ».
        for host in rss.NITTER_MIRRORS:
            self.assertTrue(host.startswith("nitter."), host)

    def test_non_nitter_twitter_url_is_left_alone(self):
        src = {"kind": "twitter", "rss_url": "https://bsky.app/profile/example.org/rss"}
        self.assertEqual(rss.feed_urls(src), [src["rss_url"]])

    def test_has_items(self):
        self.assertTrue(rss.has_items(b"<rss><channel><item><title>x</title></item></channel></rss>"))
        self.assertTrue(rss.has_items(b"<feed><entry></entry></feed>"))
        self.assertFalse(rss.has_items(b"<html><body>Verifying your browser</body></html>"))

    def test_rejects_unsafe_urls(self):
        for url in ("http://nitter.mizuki.st/a/rss", "https://127.0.0.1/a", "https://10.0.0.1/a", "https://192.168.1.2/a"):
            with self.assertRaises(ValueError, msg=url):
                rss._validate_rss_url(url)


class RetryTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(rss, "_retry_budget_left", rss.RETRY_BUDGET_S)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_fetch(self, outcomes):
        calls, sleeps = [], []

        def fake_fetch(url):
            calls.append(url)
            result = outcomes[len(calls) - 1]
            if isinstance(result, Exception):
                raise result
            return result

        with patch.object(rss, "fetch_rss", side_effect=fake_fetch), \
             patch.object(rss.time, "sleep", side_effect=sleeps.append), \
             contextlib.redirect_stdout(io.StringIO()):
            try:
                return rss.fetch_with_retry("https://nitter.mizuki.st/a/rss"), calls, sleeps
            except urllib.error.HTTPError as e:
                return e, calls, sleeps

    def test_429_then_success(self):
        result, calls, sleeps = self.run_fetch([http_error(429, "7"), b"<rss><item/></rss>"])
        self.assertEqual(result, b"<rss><item/></rss>")
        self.assertEqual((len(calls), sleeps), (2, [7.0]))

    def test_429_twice_gives_up(self):
        result, calls, sleeps = self.run_fetch([http_error(429), http_error(429)])
        self.assertIsInstance(result, urllib.error.HTTPError)
        self.assertEqual((len(calls), sleeps), (2, [rss.RETRY_AFTER_DEFAULT_S]))

    def test_budget_limits_total_wait(self):
        # 180 s de budget : trois attentes de 60 s, puis plus de nouvelle tentative.
        for _ in range(3):
            result, calls, sleeps = self.run_fetch([http_error(429, "60"), b"<rss><item/></rss>"])
            self.assertEqual(sleeps, [60.0])
        result, calls, sleeps = self.run_fetch([http_error(429, "60")])
        self.assertIsInstance(result, urllib.error.HTTPError)
        self.assertEqual((len(calls), sleeps), (1, []))

    def test_other_errors_not_retried(self):
        result, calls, sleeps = self.run_fetch([http_error(410)])
        self.assertEqual((result.code, len(calls), sleeps), (410, 1, []))

    def test_retry_after_bounds(self):
        self.assertEqual(rss.retry_after_seconds(http_error(429, "3600")), rss.RETRY_AFTER_MAX_S)
        self.assertEqual(rss.retry_after_seconds(http_error(429, "-5")), 0.0)
        self.assertEqual(rss.retry_after_seconds(http_error(429, "Wed, 21 Oct 2026 07:28:00 GMT")),
                         rss.RETRY_AFTER_DEFAULT_S)
        self.assertEqual(rss.retry_after_seconds(http_error(429)), rss.RETRY_AFTER_DEFAULT_S)


class MainLoopTests(unittest.TestCase):
    def test_pauses_between_every_source_even_on_failure(self):
        sources = [{"slug": f"s{i}", "name": "", "kind": "press", "rss_url": f"https://ex.org/{i}.xml"} for i in range(3)]
        sleeps = []
        env = {"SUPABASE_URL": "https://x.supabase.co", "SUPABASE_PUBLISHABLE_KEY": "k",
               "INGEST_FROM_XML_TOKEN": "t", "DRY_RUN": "1"}
        with patch.dict(rss.os.environ, env), \
             patch.object(rss, "check_token", return_value=True), \
             patch.object(rss, "list_sources", return_value=sources), \
             patch.object(rss, "fetch_rss", side_effect=http_error(403)), \
             patch.object(rss, "post_xml", side_effect=AssertionError("POST interdit à blanc")), \
             patch.object(rss.time, "sleep", side_effect=sleeps.append), \
             contextlib.redirect_stdout(io.StringIO()):
            status = rss.main()
        self.assertEqual(status, 1)
        self.assertEqual(sleeps, [rss.PER_SOURCE_DELAY_S] * 2)


if __name__ == "__main__":
    unittest.main()
