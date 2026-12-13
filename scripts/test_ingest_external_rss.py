"""Tests sans réseau du script d'ingestion RSS externe.

Exécution : python -m unittest discover -s scripts -p 'test_*.py'
"""
import unittest

import ingest_external_rss as rss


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


if __name__ == "__main__":
    unittest.main()
