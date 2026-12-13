# CAP 2027 — partie publique

Dépôt public de l'application **CAP 2027** (s'informer, comparer, choisir pour la
présidentielle 2027). Il contient :

- **la politique de confidentialité** de l'application (`index.html`, publiée via
  GitHub Pages) ;
- **les tâches de collecte de données** de l'application, exécutées par GitHub Actions :

| Workflow | Rôle | Fréquence |
|---|---|---|
| `external-rss.yml` | Récupère les flux RSS que nos serveurs ne peuvent pas lire directement (X via nitter, Le Figaro…) et les transmet à la base CAP 2027 | toutes les 30 min |
| `demos-kratos-check.yml` | Vérifie le dernier export de [demos-kratos.fr](https://demos-kratos.fr) (programmes des candidats, jeu « Le Match ») et l'importe dans la base s'il est nouveau | tous les jours |
| `keepalive.yml` | Garde les tâches planifiées actives (GitHub les suspend après 60 jours sans activité) | 2 fois par mois |

Aucun secret n'est stocké dans le dépôt : les jetons et identifiants sont dans les
secrets GitHub Actions. L'URL Supabase et la clé *publishable* présentes dans les
workflows sont publiques par nature (elles sont embarquées dans l'application).

## Flux RSS externes (`scripts/ingest_external_rss.py`)

- **Posts X** : lus via des instances nitter publiques (pas d'API X payante).
  À chaque run, l'instance de repli `nitter.mizuki.st` est complétée par les
  instances saines listées par `status.d420.de` ; une instance injoignable est
  écartée pour le reste du run, celle qui répond est essayée en premier pour
  les sources suivantes. Ces instances changent souvent : un run peut échouer
  sur les sources X sans que le script soit en cause.
- **Normalisation** des flux nitter avant envoi à `ingest-from-xml` : les liens
  pointent vers `nitter.net` (l'app les réécrit vers x.com), et le `<guid>`
  devient l'identifiant du post X. Le dédoublonnage se fait sur
  (source, guid) : sans cela, un même post serait réinséré à chaque changement
  d'instance ou de forme du guid.
- Pause entre sources, une nouvelle tentative après un HTTP 429 (dans un budget
  de temps par run).
- `DRY_RUN=1` (entrée `dry_run` du workflow) : lit tout, n'écrit rien.
- Tests sans réseau : `python -m unittest discover -s scripts -p 'test_*.py'`
  (exécutés par les workflows avant chaque run).

## Données Demos Kratos

`scripts/demos_kratos_check.py` accepte les formats d'export 1 et 2. L'entrée
`schema` du workflow (`--schema` en local) décrit la structure réelle des
derniers exports et la compare aux champs lus par `dk_import` : à lancer quand
un export est refusé pour une version inconnue.

Données : demos-kratos.fr — extraites des programmes officiels, de manière neutre, avec
des outils utilisant l'IA. Licence
[CC BY-NC 4.0](https://creativecommons.org/licenses/by-nc/4.0/deed.fr).
