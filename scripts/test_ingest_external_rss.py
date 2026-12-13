"""Tests sans réseau du script d'ingestion RSS externe.

Exécution : python -m unittest discover -s scripts -p 'test_ingest_external_rss.py'
"""
import contextlib
import email.message
import io
import json
import socket
import unittest
import urllib.error
from unittest.mock import patch

import ingest_external_rss as rss

FEED = (b'<rss><channel><atom:link href="http://nitter.mizuki.st/MLP_officiel/rss" rel="self"/>'
        b"<item><title>Post</title><link>http://nitter.mizuki.st/MLP_officiel/status/21#m</link>"
        b'<guid isPermaLink="false">21</guid>'
        b'<description>&lt;img src="https://ruf.st/pic/media%2Fabc.jpg"/&gt; '
        b"lien https://www.lemonde.fr/article</description></item></channel></rss>")


def http_error(code, retry_after=None, url="https://nitter.mizuki.st/a/rss"):
    headers = email.message.Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return urllib.error.HTTPError(url, code, "x", headers, None)


def unreachable(url):
    return urllib.error.URLError(socket.gaierror(-2, "Name or service not known"))


def twitter(handle="MLP_officiel", host="nitter.meowing.monster"):
    return {"slug": handle.lower(), "name": handle, "kind": "twitter", "rss_url": f"https://{host}/{handle}/rss"}


@contextlib.contextmanager
def quiet():
    with contextlib.redirect_stdout(io.StringIO()):
        yield


class FeedUrlsTests(unittest.TestCase):
    def test_press_source_uses_its_url_only(self):
        src = {"kind": "press", "rss_url": "https://www.lefigaro.fr/rss/figaro_politique.xml"}
        self.assertEqual(rss.feed_urls(src), [src["rss_url"]])

    def test_twitter_source_falls_back_to_each_mirror(self):
        src = twitter()
        self.assertEqual(rss.feed_urls(src), [src["rss_url"]] + [
            f"https://{host}/MLP_officiel/rss" for host in rss.NITTER_MIRRORS])

    def test_mirror_already_in_rss_url_is_not_repeated(self):
        src = twitter("JLMelenchon", rss.NITTER_MIRRORS[0])
        urls = rss.feed_urls(src)
        self.assertEqual(urls[0], src["rss_url"])
        self.assertEqual(len(urls), len(set(urls)))
        self.assertEqual(len(urls), len(rss.NITTER_MIRRORS))

    def test_pool_order_and_dead_hosts(self):
        pool = rss.NitterPool(["a.example", "b.example", "c.example"])
        pool.failed("a.example", unreachable=True)
        pool.succeeded("c.example")
        self.assertEqual(rss.feed_urls(twitter(host="a.example"), pool),
                         ["https://c.example/MLP_officiel/rss", "https://b.example/MLP_officiel/rss"])
        pool.failed("c.example", unreachable=False)  # erreur HTTP : rétrogradée, pas écartée
        self.assertEqual(pool.hosts_for("x.example"), ["x.example", "b.example", "c.example"])

    def test_non_nitter_twitter_url_is_left_alone(self):
        src = {"kind": "twitter", "rss_url": "https://bsky.app/profile/example.org/rss"}
        self.assertEqual(rss.feed_urls(src), [src["rss_url"]])

    def test_is_nitter_feed_needs_account_path(self):
        self.assertTrue(rss.is_nitter_feed(twitter(host="shitter.example.st")))
        self.assertFalse(rss.is_nitter_feed({"kind": "twitter", "rss_url": "https://nitter.net/a/b/rss"}))
        self.assertFalse(rss.is_nitter_feed({"kind": "press", "rss_url": "https://nitter.net/a/rss"}))

    def test_has_items(self):
        self.assertTrue(rss.has_items(b"<rss><channel><item><title>x</title></item></channel></rss>"))
        self.assertTrue(rss.has_items(b"<feed><entry></entry></feed>"))
        self.assertFalse(rss.has_items(b"<html><body>Verifying your browser</body></html>"))

    def test_rejects_unsafe_urls(self):
        for url in ("http://nitter.mizuki.st/a/rss", "https://127.0.0.1/a", "https://10.0.0.1/a", "https://192.168.1.2/a"):
            with self.assertRaises(ValueError, msg=url):
                rss._validate_rss_url(url)


class CanonicalizeTests(unittest.TestCase):
    def test_instance_links_point_to_canonical_host(self):
        out = rss.canonicalize_nitter_links(FEED, "nitter.mizuki.st", "ruf.st")
        self.assertNotIn(b"mizuki", out)
        self.assertNotIn(b"ruf.st", out)
        self.assertIn(b"<link>https://nitter.net/MLP_officiel/status/21#m</link>", out)
        self.assertIn(b"https://nitter.net/pic/media%2Fabc.jpg", out)
        # Le reste (guid, liens externes) est intact.
        self.assertIn(b'<guid isPermaLink="false">21</guid>', out)
        self.assertIn(b"https://www.lemonde.fr/article", out)

    def test_canonical_links_match_app_rewrite_rule(self):
        # Même motif que NITTER_HOST_RE de l'app (src/lib/twitter.ts).
        import re
        app_re = re.compile(r"^https?://(?:[\w-]+\.)?nitter\.[\w.-]+/", re.I)
        self.assertTrue(app_re.match(f"https://{rss.CANONICAL_NITTER_HOST}/MLP_officiel/status/21#m"))

    def test_unrelated_hosts_untouched(self):
        self.assertEqual(rss.canonicalize_nitter_links(FEED, "", "autre.example"), FEED)


class NormalizeGuidTests(unittest.TestCase):
    def item(self, guid):
        return b"<item><title>t</title><link>https://nitter.net/a/status/9#m</link>" + guid + b"</item>"

    def test_url_guids_of_every_shape_become_the_post_id(self):
        # Formes réellement stockées : hôtes divers, avec ou sans « #m ».
        for raw in (b"https://nitter.net/ClaraEgger1/status/1863996314045878318#m",
                    b"http://nitter.mizuki.st/ClaraEgger1/status/1863996314045878318#m",
                    b"http://nitter.meowing.monster/ClaraEgger1/status/1863996314045878318",
                    b"<![CDATA[https://nitter.net/ClaraEgger1/status/1863996314045878318#m]]>",
                    b"  https://nitter.net/ClaraEgger1/status/1863996314045878318#m\n"):
            out = rss.normalize_nitter_guids(self.item(b"<guid>" + raw + b"</guid>"))
            self.assertIn(b"<guid>1863996314045878318</guid>", out, raw)

    def test_permalink_flag_switches_to_false(self):
        out = rss.normalize_nitter_guids(self.item(b'<guid isPermaLink="true">https://nitter.net/a/status/7#m</guid>'))
        self.assertIn(b'<guid isPermaLink="false">7</guid>', out)
        out = rss.normalize_nitter_guids(self.item(b"<guid isPermaLink='true'>https://nitter.net/a/status/7</guid>"))
        self.assertIn(b'<guid isPermaLink="false">7</guid>', out)

    def test_bare_ids_links_and_other_guids_are_untouched(self):
        self.assertEqual(rss.normalize_nitter_guids(FEED), FEED)
        for guid in (b"<guid>https://nitter.net/a/status/12/photo/1</guid>",
                     b"<guid>https://nitter.net/a/b/status/12</guid>",  # pas une URL de post
                     b"<guid>tag:example.org,2026:1</guid>"):
            xml = self.item(guid)
            self.assertEqual(rss.normalize_nitter_guids(xml), xml, guid)

    def test_every_item_is_normalized(self):
        xml = self.item(b"<guid>https://nitter.net/a/status/1#m</guid>") + self.item(b"<guid>http://x.st/a/status/2</guid>")
        out = rss.normalize_nitter_guids(xml)
        self.assertEqual(out.count(b"<guid>1</guid>") + out.count(b"<guid>2</guid>"), 2)


class DiscoverTests(unittest.TestCase):
    def discover(self, payload):
        class Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        with patch.object(rss.urllib.request, "urlopen", return_value=Resp(body)), quiet():
            return rss.discover_instances()

    def test_keeps_healthy_rss_hosts_best_first(self):
        hosts = [
            {"domain": "low.example", "healthy": True, "rss": True, "points": 10},
            {"domain": "norss.example", "healthy": True, "rss": False, "points": 99},
            {"domain": "down.example", "healthy": False, "rss": True, "points": 99},
            {"domain": "bad.example", "healthy": True, "rss": True, "is_bad_host": True, "points": 99},
            {"domain": "High.Example", "healthy": True, "rss": True, "points": 80},
            {"domain": "evil.example/x?y", "healthy": True, "rss": True, "points": 90},
            {"domain": "10.0.0.1", "healthy": True, "rss": True, "points": 90},
            {"domain": "nopoints.example", "healthy": True, "rss": True},
            "pas un objet",
        ]
        self.assertEqual(self.discover({"hosts": hosts}), ["high.example", "low.example", "nopoints.example"])

    def test_unavailable_service_gives_empty_list(self):
        with patch.object(rss.urllib.request, "urlopen", side_effect=unreachable("x")), quiet():
            self.assertEqual(rss.discover_instances(), [])
        self.assertEqual(self.discover(b"<html>"), [])
        self.assertEqual(self.discover({"hosts": "x"}), [])
        self.assertEqual(self.discover({}), [])


class FetchSourceTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(rss, "_retry_budget_left", rss.RETRY_BUDGET_S)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.sleeps = []
        patcher = patch.object(rss.time, "sleep", side_effect=self.sleeps.append)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_source(self, src, pool, responses):
        """responses : hôte → liste de réponses successives (Exception, ou
        (corps, url finale))."""
        calls = []

        def fake_fetch(url):
            host = rss.urllib.parse.urlparse(url).hostname
            calls.append(host)
            result = responses[host].pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        with patch.object(rss, "fetch_rss", side_effect=fake_fetch), quiet():
            xml, errors = rss.fetch_source(src, pool)
        return xml, errors, calls

    def test_falls_through_dead_instances_and_canonicalizes(self):
        pool = rss.NitterPool(["nitter.mizuki.st", "other.example"])
        xml, errors, calls = self.run_source(twitter(), pool, {
            "nitter.meowing.monster": [unreachable("x")],
            "nitter.mizuki.st": [(FEED, "https://ruf.st/MLP_officiel/rss")],
        })
        self.assertEqual(calls, ["nitter.meowing.monster", "nitter.mizuki.st"])
        self.assertIn(b"https://nitter.net/MLP_officiel/status/21#m", xml)
        self.assertNotIn(b"ruf.st", xml)
        self.assertEqual(len(errors), 1)
        self.assertIn("nitter.meowing.monster", pool.dead)
        self.assertEqual(pool.order[0], "nitter.mizuki.st")

    def test_nitter_guids_are_normalized_but_press_feeds_untouched(self):
        url_guid_feed = FEED.replace(b'<guid isPermaLink="false">21</guid>',
                                     b"<guid>http://nitter.mizuki.st/MLP_officiel/status/21#m</guid>")
        xml, _, _ = self.run_source(twitter(host="nitter.mizuki.st"), rss.NitterPool(["nitter.mizuki.st"]), {
            "nitter.mizuki.st": [(url_guid_feed, "https://nitter.mizuki.st/MLP_officiel/rss")]})
        self.assertIn(b"<guid>21</guid>", xml)
        press = {"kind": "press", "slug": "p", "rss_url": "https://www.example.org/rss"}
        press_feed = b"<rss><item><guid>https://x.example/a/status/5</guid></item></rss>"
        xml, _, _ = self.run_source(press, rss.NitterPool([]), {
            "www.example.org": [(press_feed, "https://www.example.org/rss")]})
        self.assertEqual(xml, press_feed)

    def test_next_source_starts_with_working_instance(self):
        pool = rss.NitterPool(["a.example", "b.example"])
        self.run_source(twitter("Un"), pool, {
            "nitter.meowing.monster": [unreachable("x")],
            "a.example": [http_error(403)],
            "b.example": [(FEED, "https://b.example/Un/rss")],
        })
        _, _, calls = self.run_source(twitter("Deux"), pool, {"b.example": [(FEED, "https://b.example/Deux/rss")]})
        self.assertEqual(calls, ["b.example"])  # meowing écartée, b en tête

    def test_working_rss_url_host_is_shared_with_other_sources(self):
        # L'instance du rss_url d'une source, absente du pool, répond : elle
        # devient la première essayée pour les sources suivantes.
        pool = rss.NitterPool(["a.example"])
        self.run_source(twitter("Un", host="z.example"), pool, {"z.example": [(FEED, "https://z.example/Un/rss")]})
        _, _, calls = self.run_source(twitter("Deux", host="nitter.meowing.monster"), pool, {
            "nitter.meowing.monster": [http_error(404)],
            "z.example": [(FEED, "https://z.example/Deux/rss")],
        })
        self.assertEqual(calls, ["nitter.meowing.monster", "z.example"])

    def test_html_page_is_not_a_feed(self):
        pool = rss.NitterPool(["a.example"])
        xml, errors, _ = self.run_source(twitter(host="a.example"), pool, {
            "a.example": [(b"<html>Verifying your browser</html>", "https://a.example/MLP_officiel/rss")]})
        self.assertIsNone(xml)
        self.assertIn("no <item>/<entry>", errors[0])

    def test_rate_limited_instance_retried_last(self):
        pool = rss.NitterPool(["a.example", "b.example"])
        xml, errors, calls = self.run_source(twitter(host="a.example"), pool, {
            "a.example": [http_error(429, "5"), http_error(429, "5"), (FEED, "https://a.example/x/rss")],
            "b.example": [http_error(403)],
        })
        # a (429) → b (403) → a de nouveau (429, attente 5 s) → a (succès)
        self.assertEqual(calls, ["a.example", "b.example", "a.example", "a.example"])
        self.assertEqual(self.sleeps, [5.0])
        self.assertIsNotNone(xml)

    def test_press_source_also_retried_on_429(self):
        src = {"slug": "figaro", "kind": "press", "rss_url": "https://www.lefigaro.fr/rss/x.xml"}
        xml, _, calls = self.run_source(src, rss.NitterPool([]), {
            "www.lefigaro.fr": [http_error(429, "2"), http_error(429, "2"), (b"<rss><item/></rss>", src["rss_url"])]})
        self.assertEqual(xml, b"<rss><item/></rss>")  # pas de réécriture hors nitter
        self.assertEqual(self.sleeps, [2.0])

    def test_all_instances_dead(self):
        pool = rss.NitterPool(["a.example"])
        pool.failed("a.example", unreachable=True)
        pool.failed("nitter.meowing.monster", unreachable=True)
        xml, errors, calls = self.run_source(twitter(), pool, {})
        self.assertEqual((xml, calls), (None, []))
        self.assertEqual(errors, ["aucune instance nitter joignable pendant ce run"])

    def test_unreachable_classification(self):
        self.assertTrue(rss.is_unreachable(unreachable("x")))
        self.assertTrue(rss.is_unreachable(TimeoutError()))
        self.assertTrue(rss.is_unreachable(ConnectionRefusedError()))
        self.assertFalse(rss.is_unreachable(http_error(403)))
        self.assertFalse(rss.is_unreachable(ValueError("RSS body exceeds")))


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
             patch.object(rss.time, "sleep", side_effect=sleeps.append), quiet():
            try:
                return rss.fetch_with_retry("https://nitter.mizuki.st/a/rss"), calls, sleeps
            except urllib.error.HTTPError as e:
                return e, calls, sleeps

    OK = (b"<rss><item/></rss>", "https://nitter.mizuki.st/a/rss")

    def test_429_then_success(self):
        result, calls, sleeps = self.run_fetch([http_error(429, "7"), self.OK])
        self.assertEqual(result, self.OK)
        self.assertEqual((len(calls), sleeps), (2, [7.0]))

    def test_429_twice_gives_up(self):
        result, calls, sleeps = self.run_fetch([http_error(429), http_error(429)])
        self.assertIsInstance(result, urllib.error.HTTPError)
        self.assertEqual((len(calls), sleeps), (2, [rss.RETRY_AFTER_DEFAULT_S]))

    def test_budget_limits_total_wait(self):
        # 180 s de budget : trois attentes de 60 s, puis plus de nouvelle tentative.
        for _ in range(3):
            result, calls, sleeps = self.run_fetch([http_error(429, "60"), self.OK])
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
    ENV = {"SUPABASE_URL": "https://x.supabase.co", "SUPABASE_PUBLISHABLE_KEY": "k",
           "INGEST_FROM_XML_TOKEN": "t", "DRY_RUN": "1"}

    def test_pauses_between_every_source_even_on_failure(self):
        sources = [{"slug": f"s{i}", "name": "", "kind": "press", "rss_url": f"https://ex.org/{i}.xml"} for i in range(3)]
        sleeps = []
        with patch.dict(rss.os.environ, self.ENV), \
             patch.object(rss, "check_token", return_value=True), \
             patch.object(rss, "list_sources", return_value=sources), \
             patch.object(rss, "discover_instances", side_effect=AssertionError("pas de source nitter")), \
             patch.object(rss, "fetch_rss", side_effect=http_error(403)), \
             patch.object(rss, "post_xml", side_effect=AssertionError("POST interdit à blanc")), \
             patch.object(rss.time, "sleep", side_effect=sleeps.append), quiet():
            status = rss.main()
        self.assertEqual(status, 1)
        self.assertEqual(sleeps, [rss.PER_SOURCE_DELAY_S] * 2)

    def test_discovered_instances_used_and_link_canonical_on_post(self):
        sources = [twitter()]
        posted = []
        env = dict(self.ENV, DRY_RUN="0")

        def fake_fetch(url):
            host = rss.urllib.parse.urlparse(url).hostname
            if host == "found.example":
                return FEED.replace(b"nitter.mizuki.st", b"found.example"), url
            raise unreachable(url)

        with patch.dict(rss.os.environ, env), \
             patch.object(rss, "list_sources", return_value=sources), \
             patch.object(rss, "discover_instances", return_value=["found.example"]), \
             patch.object(rss, "fetch_rss", side_effect=fake_fetch), \
             patch.object(rss, "post_xml", side_effect=lambda u, s, t, xml: posted.append(xml) or (200, {"inserted": 1})), \
             patch.object(rss.time, "sleep"), quiet():
            status = rss.main()
        self.assertEqual(status, 0)
        self.assertIn(b"https://nitter.net/MLP_officiel/status/21#m", posted[0])
        self.assertNotIn(b"found.example", posted[0])


if __name__ == "__main__":
    unittest.main()
