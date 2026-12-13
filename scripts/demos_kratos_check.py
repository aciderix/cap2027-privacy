#!/usr/bin/env python3
"""
Contrôle (et import sur demande) de l'export Demos Kratos (FTPS).

Liste le dossier, prend le dernier `demos-kratos-programmes-*.json` et le
dernier `demos-kratos-match-*.json` (les `.part` sont des envois en cours,
ignorés), les télécharge en mémoire et vérifie leur cohérence : format,
version, compteurs `meta.counts`, identifiants uniques et références entre
tableaux. Compare ensuite leur `meta.contentHash` au dernier import en base
(table publique dk_imports) : « à jour » ou « à importer ».

Par défaut, rien n'est écrit. Avec DK_IMPORT=1, chaque export valide et
différent du dernier import est envoyé à la fonction ingest-demos-kratos, qui
l'importe en une transaction (RPC dk_import).

Format décrit dans le README.md déposé par Demos Kratos à côté des exports.

Env :
    DK_FTP_HOST, DK_FTP_USER, DK_FTP_PASSWORD   secrets, obligatoires (sauf --local-dir)
    DK_FTP_DIR                                  optionnel (défaut : dossier de connexion)
    SUPABASE_URL, SUPABASE_PUBLISHABLE_KEY      publics ; sans eux, pas de comparaison
    INGEST_FROM_XML_TOKEN                       secret, requis seulement avec DK_IMPORT=1
    DK_IMPORT=1                                 importer (sinon : à blanc)
    DK_IMPORT_URL                               optionnel (tests locaux)

Test sans FTP :  python3 demos_kratos_check.py --local-dir <dossier des JSON>

Changement de format : `--schema` (ou DK_SCHEMA=1) décrit la structure du
dernier export de chaque type et du plus récent de chaque version antérieure
(chemins, types, taux de présence, valeurs des seules énumérations courtes)
et la compare aux champs lus par dk_import. Rien n'est importé.

Les logs du dépôt étant publics, on n'affiche que noms de fichiers, tailles,
dates, empreintes et compteurs (en mode structure, en plus, les valeurs des
seules énumérations courtes : stance, scope…), jamais le texte des exports ni
les identifiants FTP.

Code retour : 0 export valide, 1 export absent ou invalide, 2 configuration.
"""

from __future__ import annotations

import argparse
import ftplib
import io
import json
import os
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any

KINDS = {
    "programmes": ("demos-kratos-programmes-", "demos-kratos/programmes"),
    "match": ("demos-kratos-match-", "demos-kratos/match"),
}
# Versions du format acceptées, ici comme dans la RPC dk_import. v2 (exports
# depuis le 02/12/2026) : candidates[].photoUrl retiré, statements[].explanation
# ajouté au fichier match. Une autre version fait échouer le run : lancer le
# mode structure (--schema) pour voir ce qui a changé.
SUPPORTED_VERSIONS = (1, 2)
MAX_BYTES = 100 * 1024 * 1024  # garde-fou : l'export programmes fait ~5 Mo


class ReusedSessionFTP_TLS(ftplib.FTP_TLS):
    """FTPS explicite qui réutilise la session TLS du canal de contrôle sur le
    canal de données : beaucoup de serveurs l'exigent (« 522 … session reuse
    required ») et ftplib ne le fait pas tout seul."""

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(conn, server_hostname=self.host, session=self.sock.session)
        return conn, size


def latest(names: list[str], prefix: str) -> str | None:
    # Horodatage UTC dans le nom : l'ordre alphabétique est chronologique.
    candidates = sorted(n for n in names if n.startswith(prefix) and n.endswith(".json"))
    return candidates[-1] if candidates else None



def ftp_tls_context() -> ssl.SSLContext:
    """Complète la chaîne FTPS sans remplacer les autorités système.

    Le serveur omet actuellement la chaîne Let's Encrypt YR1 / Root YR.
    On conserve CERT_REQUIRED et la vérification du nom du serveur ;
    aucune confiance partielle ni désactivation de TLS n'est autorisée.
    Le certificat public est versionné pour éviter un téléchargement au run.
    """
    context = ssl.create_default_context()
    intermediate = Path(__file__).resolve().parent / "certs" / "lets-encrypt-yr1-chain.pem"
    context.load_verify_locations(cafile=str(intermediate))
    # Ne pas accepter l'intermédiaire comme ancre à lui seul : il doit
    # toujours être relié à une racine de confiance du système.
    context.verify_flags &= ~ssl.VERIFY_X509_PARTIAL_CHAIN
    return context

def ftp_connect(directory: str | None) -> ftplib.FTP_TLS:
    # strip() : un espace ou un retour à la ligne collé avec le secret suffit à
    # faire refuser la connexion.
    host, user, password = ((os.environ.get(k) or "").strip() for k in ("DK_FTP_HOST", "DK_FTP_USER", "DK_FTP_PASSWORD"))
    if not (host and user and password):
        print("Secrets DK_FTP_HOST / DK_FTP_USER / DK_FTP_PASSWORD manquants.")
        raise SystemExit(2)
    ftp = ReusedSessionFTP_TLS(context=ftp_tls_context(), timeout=60)
    ftp.connect(host, 21)
    try:
        ftp.login(user, password)
    except ftplib.error_perm as e:
        # TLS déjà établi à ce stade : seul le couple identifiant / mot de passe est en cause.
        print(f"Connexion FTPS établie, mais identifiants refusés par le serveur : {e}")
        print("Vérifier DK_FTP_USER et DK_FTP_PASSWORD (valeur exacte, sans espace ni guillemets).")
        raise SystemExit(2)
    ftp.prot_p()
    if directory:
        ftp.cwd(directory)
    return ftp


def ftp_list(ftp: ftplib.FTP_TLS) -> list[str]:
    return [n.rsplit("/", 1)[-1] for n in ftp.nlst()]


def ftp_download(ftp: ftplib.FTP_TLS, name: str) -> bytes:
    buf = io.BytesIO()

    def sink(chunk: bytes) -> None:
        if buf.tell() + len(chunk) > MAX_BYTES:
            raise ValueError(f"{name} dépasse {MAX_BYTES // 1024 // 1024} Mo")
        buf.write(chunk)

    ftp.retrbinary(f"RETR {name}", sink)
    return buf.getvalue()


def fetch_ftp(directory: str | None) -> tuple[list[str], dict[str, bytes]]:
    ftp = ftp_connect(directory)
    names = ftp_list(ftp)
    files: dict[str, bytes] = {}
    for prefix, _ in KINDS.values():
        name = latest(names, prefix)
        if name:
            files[name] = ftp_download(ftp, name)
    ftp.quit()
    return names, files


def read_local(directory: str) -> tuple[list[str], dict[str, bytes]]:
    names = sorted(os.listdir(directory))
    files = {}
    for prefix, _ in KINDS.values():
        name = latest(names, prefix)
        if name:
            with open(os.path.join(directory, name), "rb") as f:
                files[name] = f.read()
    return names, files


def dup_ids(rows: list[dict[str, Any]]) -> int:
    return sum(n - 1 for n in Counter(r.get("id") for r in rows).values() if n > 1)


def is_supported_version(version: Any) -> bool:
    # bool exclu : en Python, True == 1.
    return isinstance(version, int) and not isinstance(version, bool) and version in SUPPORTED_VERSIONS


def check(kind: str, doc: dict[str, Any]) -> list[str]:
    """Liste des problèmes trouvés (vide = export cohérent)."""
    errors: list[str] = []
    meta = doc.get("meta") or {}
    if meta.get("format") != KINDS[kind][1]:
        errors.append(f"format inattendu : {meta.get('format')!r}")
    if not is_supported_version(meta.get("version")):
        errors.append(f"version {meta.get('version')!r} non supportée (attendu "
                      f"{' ou '.join(map(str, SUPPORTED_VERSIONS))})")
    if not meta.get("contentHash"):
        errors.append("meta.contentHash absent")
    for key, n in (meta.get("counts") or {}).items():
        if len(doc.get(key) or []) != n:
            errors.append(f"meta.counts.{key} = {n} mais {len(doc.get(key) or [])} éléments")

    if kind == "programmes":
        themes = {t["id"] for t in doc.get("themes", [])}
        cands = {c["id"] for c in doc.get("candidates", [])}
        measures = {m["id"] for m in doc.get("measures", [])}
        for key in ("themes", "candidates", "measures"):
            if dup_ids(doc.get(key, [])):
                errors.append(f"{key} : identifiants en double")
        bad = sum(1 for m in doc.get("measures", [])
                  if m.get("candidateId") not in cands or not m.get("themeIds")
                  or any(t not in themes for t in m["themeIds"]))
        if bad:
            errors.append(f"{bad} mesures avec candidat ou thème inconnu")
        bad = sum(1 for s in doc.get("syntheses", [])
                  if s.get("candidateId") not in cands
                  or (s.get("themeId") is not None and s["themeId"] not in themes)
                  or any(k not in measures for k in s.get("keyMeasureIds", [])))
        if bad:
            errors.append(f"{bad} synthèses avec référence inconnue")
        bad = sum(1 for a in doc.get("affinities", [])
                  if a.get("candidateAId") not in cands or a.get("candidateBId") not in cands
                  or (a.get("themeId") is not None and a["themeId"] not in themes))
        if bad:
            errors.append(f"{bad} affinités avec référence inconnue")
    else:
        stmts = {s["id"] for s in doc.get("statements", [])}
        cands = {c["id"] for c in doc.get("candidates", [])}
        if dup_ids(doc.get("statements", [])):
            errors.append("statements : identifiants en double")
        bad = sum(1 for s in doc.get("stances", [])
                  if s.get("statementId") not in stmts or s.get("candidateId") not in cands
                  or s.get("stance") not in ("FOR", "RATHER_FOR", "RATHER_AGAINST", "AGAINST"))
        if bad:
            errors.append(f"{bad} positions avec référence ou valeur inconnue")
        bad = sum(1 for s in doc.get("statements", [])
                  if not (s.get("explanation") is None or isinstance(s["explanation"], dict)))
        if bad:
            errors.append(f"{bad} affirmations avec explanation qui n'est ni objet ni null")
    return errors


# --- Mode structure (--schema) ------------------------------------------------
#
# Sert à adapter l'import quand Demos Kratos change de format : décrit la forme
# des exports (chemins, types, taux de présence) sans en afficher le contenu,
# et la confronte aux champs que lit la RPC dk_import.

# Champs de chaque élément lus par dk_import. À tenir à jour avec la RPC
# (migrations du dépôt aciderix/CAP2027) : c'est la référence de la comparaison.
IMPORT_FIELDS: dict[str, dict[str, tuple[str, ...]]] = {
    "programmes": {
        "themes[]": ("id", "slug", "label", "order", "url"),
        "candidates[]": ("id", "slug", "fullName", "party", "shortBio", "officialSiteUrl",
                         "photoUrl", "measureCount", "themeCounts", "url"),
        "measures[]": ("id", "candidateId", "title", "description", "exactQuote", "sourceUrl",
                       "url", "themeIds"),
        "syntheses[]": ("candidateId", "scope", "themeId", "summary", "keyMeasureIds",
                        "keyFigures", "url"),
        "affinities[]": ("candidateAId", "candidateBId", "themeId", "distribution", "points",
                         "commentary", "url"),
    },
    "match": {
        "statements[]": ("id", "text", "theme", "order", "explanation"),
        "statements[].theme": ("id", "slug", "label"),
        "candidates[]": ("id", "slug", "fullName", "party", "photoUrl", "url"),
        "stances[]": ("statementId", "candidateId", "stance"),
    },
}
# Lus s'ils sont là, mais leur absence est normale : photoUrl n'existe plus
# en v2, explanation n'existait pas en v1.
OPTIONAL_FIELDS: dict[str, tuple[str, ...]] = {
    "candidates[]": ("photoUrl",),
    "statements[]": ("explanation",),
}
META_FIELDS = ("format", "version", "generatedAt", "contentHash", "counts")

# Valeurs affichées seulement pour les champs d'énumération : chaînes courtes,
# peu de valeurs distinctes et répétées (stance, scope…). Le texte libre ne
# remplit pas ces conditions ; les identifiants et URL sont exclus par leur nom
# (id, …Id(s), …Url(s), url), car une référence peut avoir peu de valeurs.
ENUM_MAX_DISTINCT = 8
ENUM_MAX_LEN = 32
# Nombre maximal de fichiers téléchargés par type pour retrouver une version
# antérieure (≈ 6 Mo chacun pour programmes).
SCHEMA_MAX_FILES = 8


def _type_name(v: Any) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, int):
        return "int"
    if isinstance(v, float):
        return "float"
    if isinstance(v, str):
        return "str"
    if isinstance(v, list):
        return "list"
    return "object"


class _Field:
    __slots__ = ("types", "present", "parents", "max_len", "values", "min", "max", "list_len")

    def __init__(self) -> None:
        self.types: Counter[str] = Counter()
        self.present = 0   # occurrences du champ
        self.parents = 0   # occurrences de l'objet qui le porte (pour le taux)
        self.max_len = 0
        self.values: Counter[str] = Counter()
        self.min: float | None = None
        self.max: float | None = None
        self.list_len: tuple[int, int] | None = None


def collect_schema(doc: Any) -> dict[str, _Field]:
    """Chemin → statistiques. Un tableau donne le chemin `x[]` ; les champs
    d'un objet ont pour taux de présence (présent / occurrences de l'objet)."""
    fields: dict[str, _Field] = {}

    def field(path: str) -> _Field:
        f = fields.get(path)
        if f is None:
            f = fields[path] = _Field()
        return f

    def walk(v: Any, path: str) -> None:
        f = field(path)
        t = _type_name(v)
        f.types[t] += 1
        f.present += 1
        if t == "object":
            for k, child in v.items():
                walk(child, f"{path}.{k}" if path else k)
        elif t == "list":
            n = len(v)
            f.list_len = (n, n) if f.list_len is None else (min(f.list_len[0], n), max(f.list_len[1], n))
            for child in v:
                walk(child, f"{path}[]")
        elif t == "str":
            f.max_len = max(f.max_len, len(v))
            if "\0" in f.values:
                pass  # déjà écarté : pas une énumération
            elif len(v) <= ENUM_MAX_LEN and (v in f.values or len(f.values) < ENUM_MAX_DISTINCT):
                f.values[v] += 1
            else:
                f.values.clear()
                f.values["\0"] = 1  # marqueur : pas une énumération
        elif t in ("int", "float"):
            f.min = v if f.min is None else min(f.min, v)
            f.max = v if f.max is None else max(f.max, v)

    walk(doc, "")
    # Occurrences de l'objet parent, pour le taux de présence de chaque champ.
    # Une clé contenant « . » brouille le chemin : son parent reste à 0.
    for path, f in fields.items():
        if not path or path.endswith("[]"):
            continue
        parent = fields.get(path.rsplit(".", 1)[0] if "." in path else "")
        f.parents = parent.types["object"] if parent else 0
    return fields


def _is_reference(path: str) -> bool:
    key = path.rsplit(".", 1)[-1].rstrip("[]")
    return key in ("id", "ids", "url", "urls") or key.endswith(("Id", "Ids", "Url", "Urls"))


def _is_enum(f: _Field) -> bool:
    if "\0" in f.values or not f.values:
        return False
    total = sum(f.values.values())
    return total > len(f.values)  # valeurs répétées : pas des identifiants


def describe_schema(fields: dict[str, _Field]) -> list[str]:
    lines = []
    for path in sorted(p for p in fields if p):
        f = fields[path]
        types = "|".join(f"{t}" if n == f.present else f"{t}×{n}" for t, n in f.types.most_common())
        rate = "" if path.endswith("[]") else f"  {f.present}/{f.parents}"
        extra = ""
        if f.list_len is not None:
            extra += f"  taille {f.list_len[0]}–{f.list_len[1]}"
        if f.min is not None:
            extra += f"  {f.min}–{f.max}"
        if "str" in f.types:
            extra += f"  long. ≤ {f.max_len}"
            if _is_enum(f) and not _is_reference(path):
                extra += "  valeurs " + ", ".join(f"{v!r}×{n}" for v, n in sorted(f.values.items()))
        lines.append(f"  {path:<40} {types}{rate}{extra}")
    return lines


def compare_to_import(kind: str, fields: dict[str, _Field]) -> list[str]:
    """Écarts entre l'export et les champs lus par dk_import."""
    out: list[str] = []
    meta = {p.split(".", 1)[1] for p in fields if p.startswith("meta.") and p.count(".") == 1}
    missing = [k for k in META_FIELDS if k not in meta]
    if missing:
        out.append(f"  meta : absents {', '.join(missing)}")
    if meta - set(META_FIELDS):
        out.append(f"  meta : nouveaux {', '.join(sorted(meta - set(META_FIELDS)))}")
    for obj, used in IMPORT_FIELDS[kind].items():
        if obj not in fields:
            out.append(f"  {obj} : ABSENT")
            continue
        n = fields[obj].types["object"]
        present = {p[len(obj) + 1:] for p in fields if p.startswith(obj + ".") and "." not in p[len(obj) + 1:]
                   and "[" not in p[len(obj) + 1:]}
        partial = [f"{k} ({fields[f'{obj}.{k}'].present}/{n})" for k in used
                   if k in present and fields[f"{obj}.{k}"].present < n]
        gone = [k for k in used if k not in present and k not in OPTIONAL_FIELDS.get(obj, ())]
        new = sorted(present - set(used))
        if gone:
            out.append(f"  {obj} : absents {', '.join(gone)}")
        if partial:
            out.append(f"  {obj} : partiels {', '.join(partial)}")
        if new:
            out.append(f"  {obj} : nouveaux {', '.join(new)}")
    top = {p.split(".")[0].split("[")[0] for p in fields if p}
    known = {o.split("[")[0] for o in IMPORT_FIELDS[kind]} | {"meta"}
    if top - known:
        out.append(f"  racine : nouveaux {', '.join(sorted(top - known))}")
    return out or ["  aucun écart avec les champs lus par dk_import"]


def schema_report(kind: str, name: str, raw: bytes) -> tuple[Any, list[str]]:
    """(version, lignes du rapport) pour un fichier."""
    try:
        doc = json.loads(raw)
    except json.JSONDecodeError as e:
        return None, [f"\n[{kind}] {name} — JSON illisible : {e}"]
    meta = doc.get("meta") if isinstance(doc, dict) else None
    version = meta.get("version") if isinstance(meta, dict) else None
    fields = collect_schema(doc)
    lines = [f"\n[{kind}] {name} — {len(raw):,} octets — version {version!r}", "  Structure :"]
    lines += describe_schema(fields)
    lines.append("  Comparaison avec les champs lus par dk_import :")
    lines += compare_to_import(kind, fields)
    return version, lines


def run_schema(names: list[str], download) -> int:
    """Décrit, pour chaque type, le dernier fichier et le plus récent de chaque
    version antérieure (en remontant jusqu'à une version supportée)."""
    status = 0
    for kind, (prefix, _) in KINDS.items():
        candidates = sorted((n for n in names if n.startswith(prefix) and n.endswith(".json")), reverse=True)
        if not candidates:
            print(f"\n[{kind}] aucun fichier {prefix}*.json")
            status = 1
            continue
        seen: dict[str, Any] = {}  # repr → version (une version peut ne pas être hachable)
        for name in candidates[:SCHEMA_MAX_FILES]:
            version, lines = schema_report(kind, name, download(name))
            if repr(version) in seen:
                continue
            seen[repr(version)] = version
            print("\n".join(lines))
            if is_supported_version(version):
                break
        else:
            if not any(is_supported_version(v) for v in seen.values()):
                print(f"\n[{kind}] aucun fichier en version supportée parmi les "
                      f"{min(len(candidates), SCHEMA_MAX_FILES)} plus récents")
    return status


def latest_import(kind: str) -> tuple[str, str | None]:
    """État du dernier import de ce type en base : ("ok", hash), ("none", None)
    si jamais importé, ("absent", None) si la table n'existe pas encore,
    ("skip", None) sans configuration Supabase."""
    url, key = os.environ.get("SUPABASE_URL", "").rstrip("/"), os.environ.get("SUPABASE_PUBLISHABLE_KEY")
    if not (url and key):
        return "skip", None
    q = urllib.parse.urlencode({"select": "content_hash", "kind": f"eq.{kind}",
                                "order": "imported_at.desc,id.desc", "limit": "1"})
    req = urllib.request.Request(f"{url}/rest/v1/dk_imports?{q}", headers={"apikey": key, "Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            rows = json.loads(r.read())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return "absent", None
        raise
    return ("ok", rows[0]["content_hash"]) if rows else ("none", None)


def push_import(name: str, raw: bytes) -> dict[str, Any]:
    url = os.environ.get("DK_IMPORT_URL") or (os.environ.get("SUPABASE_URL", "").rstrip("/") + "/functions/v1/ingest-demos-kratos")
    token = (os.environ.get("INGEST_FROM_XML_TOKEN") or "").strip()
    if not token:
        raise SystemExit("INGEST_FROM_XML_TOKEN manquant pour l'import.")

    def post(file: str, body: bytes, timeout: int) -> dict[str, Any]:
        req = urllib.request.Request(f"{url}?file={urllib.parse.quote(file)}", data=body, method="POST",
                                     headers={"X-Ingest-Token": token, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            return {"error": f"HTTP {e.code}: {e.read().decode('utf-8', errors='replace')[:300]}", "code": e.code}
        except (urllib.error.URLError, OSError) as e:
            return {"error": f"connexion interrompue : {e}"}

    # Jeton vérifié d'abord avec un corps vide : la fonction répond 401 avant
    # de lire le corps, et couperait sinon la connexion pendant l'envoi des 5 Mo.
    probe = post("verification-jeton", b"", 30)
    if probe.get("code") != 400:
        return {"error": "jeton refusé (401)" if probe.get("code") == 401 else probe.get("error", "réponse inattendue")}
    return post(name, raw, 180)


def main() -> int:
    ap = argparse.ArgumentParser(description="Contrôle (et import sur demande) de l'export Demos Kratos")
    ap.add_argument("--local-dir", help="lire les JSON dans ce dossier au lieu du FTP")
    ap.add_argument("--schema", action="store_true",
                    help="décrire seulement la structure des exports, sans contrôle ni import (aussi : DK_SCHEMA=1)")
    args = ap.parse_args()

    if args.schema or os.environ.get("DK_SCHEMA") == "1":
        print("Mode : STRUCTURE (aucune écriture, aucun contenu affiché)")
        if args.local_dir:
            def read(name: str) -> bytes:
                with open(os.path.join(args.local_dir, name), "rb") as f:
                    return f.read()
            return run_schema(sorted(os.listdir(args.local_dir)), read)
        ftp = ftp_connect(os.environ.get("DK_FTP_DIR"))
        try:
            return run_schema(ftp_list(ftp), lambda name: ftp_download(ftp, name))
        finally:
            ftp.quit()

    names, files = read_local(args.local_dir) if args.local_dir else fetch_ftp(os.environ.get("DK_FTP_DIR"))
    partial = [n for n in names if n.endswith(".part")]
    print(f"Dossier : {len(names)} fichiers ({len(partial)} envoi(s) en cours ignoré(s))")

    do_import = os.environ.get("DK_IMPORT") == "1"
    print("Mode : IMPORT" if do_import else "Mode : à blanc (aucune écriture)")
    lines = ["| Export | Fichier | Taille | Généré le | contentHash | Contenu | État | Base CAP 2027 |",
             "|---|---|---|---|---|---|---|---|"]
    status = 0
    for kind, (prefix, _) in KINDS.items():
        name = next((n for n in files if n.startswith(prefix)), None)
        if not name:
            print(f"\n[{kind}] aucun fichier {prefix}*.json")
            lines.append(f"| {kind} | — | — | — | — | — | ❌ absent | — |")
            status = 1
            continue
        raw = files[name]
        try:
            doc = json.loads(raw)
            errors = check(kind, doc)
        except (json.JSONDecodeError, KeyError, TypeError) as e:
            doc, errors = {}, [f"JSON illisible : {e}"]
        meta = doc.get("meta") or {}
        counts = ", ".join(f"{k} {v}" for k, v in (meta.get("counts") or {}).items())
        print(f"\n[{kind}] {name} — {len(raw):,} octets")
        print(f"  generatedAt  {meta.get('generatedAt')}")
        print(f"  contentHash  {meta.get('contentHash')}")
        print(f"  counts       {counts}")
        for e in errors:
            print(f"  ERREUR       {e}")
        print(f"  => {'VALIDE' if not errors else 'INVALIDE'}")
        db = "—"
        if errors:
            status = 1
        else:
            state, last_hash = latest_import(kind)
            if state == "skip":
                db = "non comparé"
            elif state == "absent":
                db = "tables Demos Kratos absentes"
            elif last_hash == meta.get("contentHash"):
                db = "✅ à jour"
            else:
                db = "à importer"
                if do_import and state != "absent":
                    res = push_import(name, raw)
                    if res.get("error"):
                        db, status = f"❌ import refusé : {res['error']}", 1
                    else:
                        db = "✅ importé" if not res.get("skipped") else "✅ à jour"
                        print(f"  import       {json.dumps(res, ensure_ascii=False)}")
            print(f"  base         {db}")
        lines.append(f"| {kind} | `{name}` | {len(raw) / 1024:,.0f} Ko | {meta.get('generatedAt')} | "
                     f"`{str(meta.get('contentHash'))[:12]}…` | {counts} | "
                     f"{'✅ valide' if not errors else '❌ ' + '; '.join(errors)} | {db} |")

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(f"## Export Demos Kratos ({'import' if do_import else 'à blanc'})\n\n" + "\n".join(lines) + "\n")
    return status


if __name__ == "__main__":
    sys.exit(main())
