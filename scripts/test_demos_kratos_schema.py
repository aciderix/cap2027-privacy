"""Tests du contrôle Demos Kratos et du mode structure, sans réseau.

Exécution : python -m unittest discover -s scripts -p 'test_demos_kratos_*.py'
"""
import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import demos_kratos_check as checker

SECRET_TEXT = "Texte libre d'une mesure qui ne doit jamais apparaître dans les logs"


def programmes_v1():
    themes = [{"id": f"t{i}", "slug": f"theme-{i}", "label": f"Thème {i}", "order": i, "url": f"https://x/t{i}"}
              for i in range(3)]
    candidates = [{"id": f"c{i}", "slug": f"cand-{i}", "fullName": f"Candidat {i}", "party": "P",
                   "shortBio": "", "officialSiteUrl": "https://x", "photoUrl": "https://x/p.jpg",
                   "measureCount": 2, "themeCounts": {"t0": 1}, "url": f"https://x/c{i}"} for i in range(2)]
    measures = [{"id": f"m{i}", "candidateId": f"c{i % 2}", "title": f"Mesure {i}", "description": SECRET_TEXT,
                 "exactQuote": SECRET_TEXT, "sourceUrl": "https://x/s", "url": f"https://x/m{i}",
                 "themeIds": ["t0", "t1"][: 1 + i % 2]} for i in range(4)]
    syntheses = [{"candidateId": "c0", "scope": s, "themeId": t, "summary": SECRET_TEXT,
                  "keyMeasureIds": ["m0"], "keyFigures": [], "url": "https://x/s"}
                 for s, t in (("global", None), ("theme", "t0"), ("theme", "t1"))]
    affinities = [{"candidateAId": "c0", "candidateBId": "c1", "themeId": None,
                   "distribution": {"agree": 1}, "points": [], "commentary": SECRET_TEXT, "url": "https://x/a"}]
    doc = {"themes": themes, "candidates": candidates, "measures": measures,
           "syntheses": syntheses, "affinities": affinities}
    doc["meta"] = {"format": "demos-kratos/programmes", "version": 1, "generatedAt": "2026-11-11T14:14:21.895Z",
                   "contentHash": "abc", "counts": {k: len(v) for k, v in doc.items()}}
    return doc


def match_v1():
    statements = [{"id": f"s{i}", "text": SECRET_TEXT, "order": i,
                   "theme": {"id": "t0", "slug": "theme-0", "label": "Thème 0"}} for i in range(3)]
    candidates = [{"id": f"c{i}", "slug": f"cand-{i}", "fullName": f"Candidat {i}", "party": "P",
                   "photoUrl": "https://x/p.jpg", "url": f"https://x/c{i}"} for i in range(2)]
    stances = [{"statementId": s["id"], "candidateId": c["id"], "stance": st}
               for s, st in zip(statements, ("FOR", "AGAINST", "FOR")) for c in candidates]
    doc = {"statements": statements, "candidates": candidates, "stances": stances}
    doc["meta"] = {"format": "demos-kratos/match", "version": 1, "generatedAt": "2026-11-11T14:14:21.895Z",
                   "contentHash": "def", "counts": {k: len(v) for k, v in doc.items()}}
    return doc


def programmes_v2():
    doc = programmes_v1()
    doc["meta"]["version"] = 2
    for c in doc["candidates"]:
        del c["photoUrl"]
    return doc


def match_v2():
    doc = match_v1()
    doc["meta"]["version"] = 2
    for c in doc["candidates"]:
        del c["photoUrl"]
    doc["statements"][0]["explanation"] = {"agree": SECRET_TEXT, "disagree": SECRET_TEXT}
    # Comme dans l'export réel : clé présente partout, objet ou null.
    for st in doc["statements"][1:]:
        st["explanation"] = None
    return doc


class CheckTests(unittest.TestCase):
    def test_v1_fixtures_are_valid(self):
        # Les fixtures doivent passer le contrôle existant : sinon les tests
        # du mode structure ne compareraient pas à un vrai export v1.
        self.assertEqual(checker.check("programmes", programmes_v1()), [])
        self.assertEqual(checker.check("match", match_v1()), [])

    def test_v2_accepted(self):
        # Format v2 (exports depuis le 02/12/2026) : photoUrl retiré,
        # explanation ajouté (objet ou null) au fichier match.
        prog, match = programmes_v2(), match_v2()
        self.assertEqual(checker.check("programmes", prog), [])
        self.assertEqual(checker.check("match", match), [])

    def test_other_versions_rejected(self):
        for version in (3, 0, None, "1", True, 2.0, [1]):
            doc = programmes_v1()
            doc["meta"]["version"] = version
            self.assertEqual(checker.check("programmes", doc),
                             [f"version {version!r} non supportée (attendu 1 ou 2)"], version)

    def test_explanation_must_be_object_or_null(self):
        doc = match_v2()
        doc["statements"][0]["explanation"] = "texte"
        self.assertEqual(checker.check("match", doc), ["1 affirmations avec explanation qui n'est ni objet ni null"])


class SchemaTests(unittest.TestCase):
    def test_types_presence_and_list_sizes(self):
        fields = checker.collect_schema(programmes_v1())
        self.assertEqual(fields["measures[]"].types["object"], 4)
        self.assertEqual((fields["measures[].id"].present, fields["measures[].id"].parents), (4, 4))
        self.assertEqual(fields["measures[].themeIds"].list_len, (1, 2))
        self.assertEqual(dict(fields["syntheses[].themeId"].types), {"null": 1, "str": 2})
        self.assertEqual(fields["meta.version"].min, 1)

    def test_v1_and_v2_have_no_gap(self):
        # photoUrl (v1) et explanation (v2) sont facultatifs : leur absence
        # n'est pas un écart.
        for kind, doc in (("programmes", programmes_v1()), ("match", match_v1()),
                          ("programmes", programmes_v2()), ("match", match_v2())):
            self.assertEqual(checker.compare_to_import(kind, checker.collect_schema(doc)),
                             ["  aucun écart avec les champs lus par dk_import"])

    def test_gaps_are_reported(self):
        doc = programmes_v1()
        for m in doc["measures"]:
            m["candidateIds"] = [m.pop("candidateId")]
        del doc["measures"][0]["exactQuote"]
        doc["sources"] = []
        doc["meta"]["schemaUrl"] = "https://x"
        del doc["affinities"]
        out = "\n".join(checker.compare_to_import("programmes", checker.collect_schema(doc)))
        self.assertIn("measures[] : absents candidateId", out)
        self.assertIn("measures[] : partiels exactQuote (3/4)", out)
        self.assertIn("measures[] : nouveaux candidateIds", out)
        self.assertIn("affinities[] : ABSENT", out)
        self.assertIn("racine : nouveaux sources", out)
        self.assertIn("meta : nouveaux schemaUrl", out)

    def test_nested_object_compared(self):
        doc = match_v1()
        for s in doc["statements"]:
            s["theme"] = {"id": "t0"}
        out = "\n".join(checker.compare_to_import("match", checker.collect_schema(doc)))
        self.assertIn("statements[].theme : absents slug, label", out)

    def test_only_short_repeated_values_are_shown(self):
        text = "\n".join(checker.describe_schema(checker.collect_schema(match_v1())))
        self.assertIn("'AGAINST'×2, 'FOR'×4", text)
        self.assertNotIn(SECRET_TEXT, text)
        # Identifiants : courts mais tous distincts, jamais listés.
        self.assertNotIn("'s0'", text)
        self.assertNotIn("'c0'", text)
        self.assertNotIn("p.jpg", text)  # URL répétée : pas une énumération

    def test_reference_lists_are_not_enums(self):
        text = "\n".join(checker.describe_schema(checker.collect_schema(programmes_v1())))
        self.assertIn("valeurs 'global'×1, 'theme'×2", text)  # scope : vraie énumération
        self.assertNotIn("'t0'", text)  # themeIds[], themeId : références
        self.assertNotIn("'m0'", text)  # keyMeasureIds[]

    def test_enum_marker_survives_later_short_values(self):
        fields = checker.collect_schema({"a": [{"v": "x" * 100}, {"v": "y"}, {"v": "y"}]})
        self.assertFalse(checker._is_enum(fields["a[].v"]))

    def test_too_many_distinct_values_is_not_enum(self):
        rows = [{"v": f"v{i % (checker.ENUM_MAX_DISTINCT + 1)}"} for i in range(40)]
        self.assertFalse(checker._is_enum(checker.collect_schema({"a": rows})["a[].v"]))

    def test_dotted_key_does_not_crash(self):
        fields = checker.collect_schema({"meta": {"a.b": 1}})
        self.assertIn("meta.a.b", fields)
        checker.describe_schema(fields)


class RunSchemaTests(unittest.TestCase):
    def write(self, directory, name, doc):
        with open(os.path.join(directory, name), "w") as f:
            json.dump(doc, f)

    def run_main(self, directory):
        out = io.StringIO()
        with patch.object(checker, "push_import", side_effect=AssertionError("import interdit")), \
             patch.object(checker, "latest_import", side_effect=AssertionError("base interdite")), \
             patch("sys.argv", ["demos_kratos_check.py", "--schema", "--local-dir", directory]), \
             contextlib.redirect_stdout(out):
            status = checker.main()
        return status, out.getvalue()

    def test_walks_back_to_supported_version_without_import(self):
        with tempfile.TemporaryDirectory() as d:
            v3 = programmes_v2()
            v3["meta"]["version"] = 3
            self.write(d, "demos-kratos-programmes-2026-11-11T14-14-21Z.json", programmes_v1())
            self.write(d, "demos-kratos-programmes-2026-12-01T00-00-00Z.json", programmes_v2())
            self.write(d, "demos-kratos-programmes-2026-12-02T10-28-14Z.json", v3)
            self.write(d, "demos-kratos-programmes-2026-12-10T14-11-00Z.json", v3)
            self.write(d, "demos-kratos-match-2026-12-10T14-11-00Z.json", match_v2())
            status, out = self.run_main(d)
        self.assertEqual(status, 0)
        self.assertIn("demos-kratos-programmes-2026-12-10T14-11-00Z.json", out)
        # Même version que le plus récent : pas répété.
        self.assertNotIn("demos-kratos-programmes-2026-12-02T10-28-14Z.json", out)
        # On remonte jusqu'à la première version supportée (v2), pas au-delà.
        self.assertIn("demos-kratos-programmes-2026-12-01T00-00-00Z.json", out)
        self.assertNotIn("demos-kratos-programmes-2026-11-11T14-14-21Z.json", out)
        # Le dernier match est déjà supporté : un seul fichier décrit.
        self.assertEqual(out.count("[match]"), 1)
        self.assertNotIn(SECRET_TEXT, out)

    def test_missing_kind_fails(self):
        with tempfile.TemporaryDirectory() as d:
            self.write(d, "demos-kratos-match-2026-12-10T14-11-00Z.json", match_v1())
            status, out = self.run_main(d)
        self.assertEqual(status, 1)
        self.assertIn("aucun fichier demos-kratos-programmes-*.json", out)

    def test_reports_when_supported_version_not_found(self):
        with tempfile.TemporaryDirectory() as d:
            doc = match_v1()
            doc["meta"]["version"] = [3]  # non hachable : ne doit pas planter
            self.write(d, "demos-kratos-match-2026-12-10T14-11-00Z.json", doc)
            self.write(d, "demos-kratos-programmes-2026-11-11T14-14-21Z.json", programmes_v1())
            _, out = self.run_main(d)
        self.assertIn("[match] aucun fichier en version supportée", out)


class FtpDownloadTests(unittest.TestCase):
    def test_size_limit(self):
        class FakeFTP:
            def retrbinary(self, cmd, callback):
                callback(b"x" * 10)
                callback(b"x" * 10)

        with patch.object(checker, "MAX_BYTES", 15):
            with self.assertRaises(ValueError):
                checker.ftp_download(FakeFTP(), "f.json")
        with patch.object(checker, "MAX_BYTES", 20):
            self.assertEqual(checker.ftp_download(FakeFTP(), "f.json"), b"x" * 20)


if __name__ == "__main__":
    unittest.main()
