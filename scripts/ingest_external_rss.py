#!/usr/bin/env python3
"""
Fetch RSS/Atom feeds for any news_sources flagged fetch_via_github=true,
then POST the raw XML to the ingest-from-xml edge function so it
parses + dedups + tags + inserts via the existing pipeline.

Used by .github/workflows/external-rss.yml. Runs from the GitHub
Actions IP pool, so it can reach endpoints that block the Supabase
egress IP (Le Figaro, X mirrors via nitter, etc.).

Required env:
    SUPABASE_URL              public, ok in workflow file
    SUPABASE_PUBLISHABLE_KEY  public anon key, ok in workflow file
    INGEST_FROM_XML_TOKEN     shared secret, MUST be a GitHub secret

Optional env:
    DRY_RUN=1                 fetch every feed and check the token, but
                              POST nothing: no write to the database.
"""

from __future__ import annotations

import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
RSS_TIMEOUT_S = 30
POST_TIMEOUT_S = 120
PER_SOURCE_DELAY_S = 1.0  # be nice to upstream + edge function
# HTTP 429 (instance nitter saturée) : une seule nouvelle tentative, après le
# Retry-After annoncé, borné pour ne pas bloquer le run (30 min entre runs).
RETRY_AFTER_DEFAULT_S = 15.0
RETRY_AFTER_MAX_S = 60.0
# Attente cumulée maximale sur un run (timeout du job : 15 min) ; au-delà, un
# 429 est un échec immédiat.
RETRY_BUDGET_S = 180.0
_retry_budget_left = RETRY_BUDGET_S
RSS_MAX_BYTES = 10 * 1024 * 1024  # 10 MB hard cap — reject unexpectedly large bodies

_PRIVATE_IP_PREFIXES = ("127.", "10.", "169.254.", "192.168.", "::1", "fc", "fd")

# Sources X (kind=twitter) : lues sur des instances nitter, bénévoles et
# fragiles (nitter.net : HTTP 410 depuis le 21/08/2026 ; meowing.monster,
# poast.org, privacydev.net mortes en décembre 2026). Pour ne dépendre
# d'aucune, chaque run essaie dans l'ordre :
#   1. l'instance de rss_url ;
#   2. les instances fixes ci-dessous ;
#   3. les instances saines avec RSS publiées par status.d420.de.
# L'instance qui répond passe en tête pour les sources suivantes ; une
# instance injoignable (DNS, refus, délai) est écartée jusqu'à la fin du run.
NITTER_MIRRORS = (
    "nitter.mizuki.st",  # répond au 13/12/2026 (redirige vers ruf.st)
)
STATUS_URL = "https://status.d420.de/api/v1/instances"
STATUS_TIMEOUT_S = 15
STATUS_MAX_BYTES = 1024 * 1024
# Les liens d'un flux pointent vers l'instance qui l'a servi : ils sont
# réécrits vers cet hôte avant l'envoi. L'app réécrit tout hôte « nitter. »
# vers x.com / pbs.twimg.com (src/lib/twitter.ts, déjà dans les APK publiés),
# et les URL stockées ne dépendent ainsi d'aucune instance, même morte.
CANONICAL_NITTER_HOST = "nitter.net"
# Chemin d'un flux de compte X sur nitter : /<identifiant>/rss.
_NITTER_FEED_PATH_RE = re.compile(r"^/[A-Za-z0-9_]{1,15}/rss$")
_HOSTNAME_RE = re.compile(r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")


def _validate_rss_url(url: str) -> None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        raise ValueError(f"RSS URL must use https, got: {parsed.scheme!r}")
    host = parsed.hostname or ""
    if any(host.startswith(p) for p in _PRIVATE_IP_PREFIXES):
        raise ValueError(f"RSS URL targets a private/loopback address: {host!r}")
    if all(c.isdigit() or c == "." for c in host):
        raise ValueError(f"RSS URL must use a hostname, not a bare IP: {host!r}")


def env(name: str) -> str:
    v = os.environ.get(name)
    if not v:
        sys.stderr.write(f"missing env var: {name}\n")
        sys.exit(2)
    return v


def list_sources(supabase_url: str, key: str) -> list[dict[str, Any]]:
    url = (
        f"{supabase_url}/rest/v1/news_sources"
        "?fetch_via_github=eq.true&is_active=eq.true"
        "&select=slug,name,rss_url,kind"
    )
    req = urllib.request.Request(
        url,
        headers={"apikey": key, "Authorization": f"Bearer {key}"},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def fetch_rss(rss_url: str) -> tuple[bytes, str]:
    """(corps, URL finale après redirections)."""
    _validate_rss_url(rss_url)
    req = urllib.request.Request(
        rss_url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/rss+xml, application/xml;q=0.9, text/xml;q=0.8, */*;q=0.5",
            "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=RSS_TIMEOUT_S) as r:
        data = r.read(RSS_MAX_BYTES + 1)
        final_url = r.geturl() or rss_url
    if len(data) > RSS_MAX_BYTES:
        raise ValueError(f"RSS body exceeds {RSS_MAX_BYTES // 1024 // 1024} MB limit")
    return data, final_url


def retry_after_seconds(e: urllib.error.HTTPError) -> float:
    """Délai demandé par un 429 (Retry-After en secondes), borné."""
    raw = (e.headers.get("Retry-After") if e.headers else None) or ""
    try:
        delay = float(raw)
    except ValueError:
        delay = RETRY_AFTER_DEFAULT_S  # absent ou date HTTP : délai par défaut
    return min(max(delay, 0.0), RETRY_AFTER_MAX_S)


def fetch_with_retry(rss_url: str) -> tuple[bytes, str]:
    """fetch_rss, avec une nouvelle tentative après un HTTP 429, dans la
    limite de RETRY_BUDGET_S d'attente cumulée sur le run."""
    global _retry_budget_left
    try:
        return fetch_rss(rss_url)
    except urllib.error.HTTPError as e:
        if e.code != 429:
            raise
        delay = retry_after_seconds(e)
        if delay > _retry_budget_left:
            print("    HTTP 429 — budget d'attente épuisé, pas de nouvelle tentative")
            raise
        _retry_budget_left -= delay
        print(f"    HTTP 429 — nouvelle tentative dans {delay:.0f} s")
        time.sleep(delay)
        return fetch_rss(rss_url)


def discover_instances() -> list[str]:
    """Instances nitter saines et servant le RSS selon status.d420.de, les
    mieux notées d'abord. Liste vide si le service ne répond pas : les
    instances fixes restent essayées."""
    try:
        req = urllib.request.Request(STATUS_URL, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=STATUS_TIMEOUT_S) as r:
            raw = r.read(STATUS_MAX_BYTES + 1)
        if len(raw) > STATUS_MAX_BYTES:
            raise ValueError("réponse trop grande")
        hosts = json.loads(raw)["hosts"]
        if not isinstance(hosts, list):
            raise ValueError("format inattendu")
    except Exception as e:
        print(f"Liste des instances nitter indisponible ({e}) : instances fixes seulement.")
        return []
    good = [h for h in hosts if isinstance(h, dict) and h.get("healthy") is True
            and h.get("rss") is True and h.get("is_bad_host") is not True]

    def points(h: dict[str, Any]) -> float:
        p = h.get("points")
        return float(p) if isinstance(p, (int, float)) and not isinstance(p, bool) else 0.0

    out: list[str] = []
    for h in sorted(good, key=points, reverse=True):
        # Donnée d'un tiers : on n'en garde qu'un nom d'hôte valide.
        domain = str(h.get("domain", "")).strip().lower()
        if _HOSTNAME_RE.match(domain) and domain not in out:
            out.append(domain)
    return out


def is_nitter_feed(src: dict[str, Any]) -> bool:
    """Source X lue sur une instance nitter (rss_url en https://<hôte>/<compte>/rss)."""
    if src.get("kind") != "twitter":
        return False
    return bool(_NITTER_FEED_PATH_RE.match(urllib.parse.urlparse(src["rss_url"]).path))


class NitterPool:
    """Ordre des instances pour un run : celle qui répond passe en tête,
    une instance injoignable est écartée jusqu'à la fin du run."""

    def __init__(self, hosts: list[str] | tuple[str, ...]):
        self.order: list[str] = list(dict.fromkeys(hosts))
        self.dead: set[str] = set()

    def hosts_for(self, first: str) -> list[str]:
        return [h for h in dict.fromkeys([first, *self.order]) if h not in self.dead]

    def succeeded(self, host: str) -> None:
        self.order = [host] + [h for h in self.order if h != host]

    def failed(self, host: str, unreachable: bool) -> None:
        if unreachable:
            self.dead.add(host)
        elif host in self.order:
            self.order = [h for h in self.order if h != host] + [host]


def feed_urls(src: dict[str, Any], pool: NitterPool | None = None) -> list[str]:
    """rss_url, puis pour une source nitter la même URL sur chaque instance
    du pool (instances fixes si aucun pool n'est donné)."""
    url = src["rss_url"]
    if not is_nitter_feed(src):
        return [url]
    parsed = urllib.parse.urlparse(url)
    pool = pool or NitterPool(NITTER_MIRRORS)
    return [parsed._replace(scheme="https", netloc=host).geturl()
            for host in pool.hosts_for(parsed.hostname or "")]


def is_unreachable(e: BaseException) -> bool:
    """Échec propre à l'hôte (DNS, refus, délai, TLS), et non au compte."""
    if isinstance(e, urllib.error.HTTPError):
        return False
    return isinstance(e, (urllib.error.URLError, TimeoutError, ConnectionError, ssl.SSLError))


def canonicalize_nitter_links(xml: bytes, *hosts: str) -> bytes:
    """Réécrit vers CANONICAL_NITTER_HOST les liens vers les instances qui ont
    servi le flux (hôte demandé et hôte final après redirection)."""
    for host in {h for h in hosts if h and h != CANONICAL_NITTER_HOST}:
        for scheme in (b"https://", b"http://"):
            xml = xml.replace(scheme + host.encode() + b"/", b"https://" + CANONICAL_NITTER_HOST.encode() + b"/")
    return xml


# <guid> d'un item nitter dont le contenu est l'URL d'un post. Selon l'instance
# et l'ancienneté du post, nitter émet l'identifiant nu (« 21 ») ou une URL
# dont l'hôte et le suffixe « #m » varient : sans normalisation, un même post
# serait réinséré à chaque changement de forme (le dédoublonnage de
# ingest-from-xml se fait sur (source, guid)).
_NITTER_GUID_RE = re.compile(
    rb"(<guid\b[^>]*>)\s*(?:<!\[CDATA\[)?\s*"
    rb"https?://[^/<\s]+/[A-Za-z0-9_]{1,15}/status/(\d{1,25})(?:#m)?"
    rb"\s*(?:\]\]>)?\s*(</guid>)")
_PERMALINK_TRUE_RE = re.compile(rb"""isPermaLink\s*=\s*(["'])true\1""")


def normalize_nitter_guids(xml: bytes) -> bytes:
    """Ramène chaque <guid> d'URL de post à l'identifiant du post X, forme que
    nitter émet déjà pour les posts récents. L'identifiant n'est plus un
    lien : isPermaLink passe à false."""
    def repl(m: re.Match[bytes]) -> bytes:
        return _PERMALINK_TRUE_RE.sub(b'isPermaLink="false"', m.group(1)) + m.group(2) + m.group(3)
    return _NITTER_GUID_RE.sub(repl, xml)


def fetch_source(src: dict[str, Any], pool: NitterPool) -> tuple[bytes | None, list[str]]:
    """Flux d'une source : (XML, erreurs). Pour une source nitter, essaie
    chaque instance. Les URL qui ont répondu 429 sont retentées à la fin
    (fetch_with_retry : attente du Retry-After dans le budget du run), si
    aucune autre n'a répondu."""
    nitter = is_nitter_feed(src)
    errors: list[str] = []
    rate_limited: list[str] = []
    urls = feed_urls(src, pool)
    if not urls:
        return None, ["aucune instance nitter joignable pendant ce run"]
    for attempt in (1, 2):
        for rss_url in urls if attempt == 1 else rate_limited:
            host = urllib.parse.urlparse(rss_url).hostname or ""
            print(f"  GET {rss_url}{' (nouvelle tentative)' if attempt == 2 else ''}")
            try:
                data, final_url = fetch_rss(rss_url) if attempt == 1 else fetch_with_retry(rss_url)
            except urllib.error.HTTPError as e:
                errors.append(f"{rss_url}: HTTP {e.code}")
                print(f"    FETCH FAIL: HTTP {e.code}")
                if e.code == 429 and attempt == 1:
                    rate_limited.append(rss_url)
                if nitter:
                    pool.failed(host, unreachable=False)
                continue
            except Exception as e:
                errors.append(f"{rss_url}: {e}")
                print(f"    FETCH FAIL: {e}")
                if nitter:
                    pool.failed(host, unreachable=is_unreachable(e))
                continue
            if not has_items(data):
                errors.append(f"{rss_url}: no <item>/<entry>")
                print(f"    FETCH FAIL: {len(data):,} bytes, no <item>/<entry>")
                if nitter:
                    pool.failed(host, unreachable=False)
                continue
            if nitter:
                pool.succeeded(host)
                data = canonicalize_nitter_links(data, host, urllib.parse.urlparse(final_url).hostname or "")
                data = normalize_nitter_guids(data)
            print(f"  fetched {len(data):,} bytes")
            return data, errors
    return None, errors


def has_items(xml: bytes) -> bool:
    # Une instance morte ou bloquée répond souvent 200 avec une page HTML
    # (anti-bot, suspension) : sans <item>/<entry>, on passe à la suivante.
    return b"<item" in xml or b"<entry" in xml


def post_xml(supabase_url: str, slug: str, token: str, xml: bytes) -> tuple[int, dict[str, Any]]:
    url = f"{supabase_url}/functions/v1/ingest-from-xml?source={urllib.parse.quote(slug)}"
    req = urllib.request.Request(
        url,
        data=xml,
        method="POST",
        headers={
            "X-Ingest-Token": token,
            "Content-Type": "application/xml",
        },
    )
    with urllib.request.urlopen(req, timeout=POST_TIMEOUT_S) as r:
        body = r.read()
        try:
            return r.status, json.loads(body)
        except json.JSONDecodeError:
            return r.status, {"raw": body.decode("utf-8", errors="replace")[:500]}


def check_token(supabase_url: str, token: str) -> bool:
    """Vérifie le jeton sans rien écrire : sur un slug inexistant, la fonction
    répond 404 « source not found » si le jeton est bon, 401 sinon (le contrôle
    du jeton passe avant toute lecture ou écriture)."""
    try:
        post_xml(supabase_url, "__dry_run_token_check__", token, b"<rss/>")
    except urllib.error.HTTPError as e:
        return e.code == 404
    return False


def main() -> int:
    supabase_url = env("SUPABASE_URL").rstrip("/")
    publishable_key = env("SUPABASE_PUBLISHABLE_KEY")
    ingest_token = env("INGEST_FROM_XML_TOKEN")
    dry_run = os.environ.get("DRY_RUN") == "1"

    if dry_run:
        ok = check_token(supabase_url, ingest_token)
        print(f"DRY RUN — no POST. Ingest token {'accepted' if ok else 'REJECTED'} by ingest-from-xml.")
        if not ok:
            return 1

    try:
        sources = list_sources(supabase_url, publishable_key)
    except Exception as e:
        print(f"ERR listing sources: {e}", flush=True)
        return 2
    if not sources:
        print("No sources flagged fetch_via_github=true. Nothing to do.")
        return 0

    print(f"Sources to fetch: {len(sources)}")
    pool = NitterPool(NITTER_MIRRORS)
    if any(is_nitter_feed(src) for src in sources):
        discovered = discover_instances()
        pool = NitterPool([*NITTER_MIRRORS, *discovered])
        print(f"Instances nitter : {', '.join(pool.order)}")
    summary: list[dict[str, Any]] = []
    for index, src in enumerate(sources):
        # Pause entre sources quel que soit le résultat (à blanc, échec…) :
        # enchaîner les requêtes vaut des 429 à l'instance nitter.
        if index:
            time.sleep(PER_SOURCE_DELAY_S)
        slug = src["slug"]
        print(f"\n=== {slug} ({src.get('name')}) ===")
        xml, errors = fetch_source(src, pool)
        if xml is None:
            summary.append({"slug": slug, "fetch_error": " | ".join(errors)})
            continue
        if dry_run:
            summary.append({"slug": slug, "dry_run": True, "bytes": len(xml), "items": xml.count(b"<item") + xml.count(b"<entry")})
            continue

        try:
            status, body = post_xml(supabase_url, slug, ingest_token, xml)
            print(f"  POST → HTTP {status}: {json.dumps(body, ensure_ascii=False)[:300]}")
            summary.append({"slug": slug, "status": status, **{k: v for k, v in body.items() if k != "error"}})
        except urllib.error.HTTPError as e:
            body_text = e.read().decode("utf-8", errors="replace")[:500]
            print(f"  POST FAIL: HTTP {e.code}: {body_text}")
            summary.append({"slug": slug, "post_error": f"HTTP {e.code}: {body_text}"})
        except Exception as e:
            print(f"  POST FAIL: {e}")
            summary.append({"slug": slug, "post_error": str(e)})

    print("\n=== Summary ===")
    print(json.dumps(summary, indent=2, ensure_ascii=False))

    # Les sources qui marchent sont ingérées quoi qu'il arrive, mais le run
    # passe en échec dès qu'une source échoue : l'ancienne règle (échec
    # seulement si TOUT échoue) a masqué la mort de nitter.net pendant deux
    # mois parce que Le Figaro, lui, répondait.
    failures = [s for s in summary if "fetch_error" in s or "post_error" in s]
    if failures:
        print(f"{len(failures)}/{len(summary)} sources failed — exit 1")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
