#!/usr/bin/env python3
"""Carica l'archivio .md di ../galileo-mvp/src/content/archivio su Turso (HTTP /v2/pipeline).

  --dry-run          parsing di tutti i .md, controllo frontmatter/slug duplicati (nessuna scrittura)
  --execute --reset  ricrea tabelle e indici su Turso e carica tutto in batch
  --verify           query di controllo su Turso con tempi di risposta
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections import Counter
from pathlib import Path

import requests
import yaml
from dotenv import load_dotenv

try:
    from yaml import CSafeLoader as Loader
except ImportError:  # pragma: no cover
    from yaml import SafeLoader as Loader

BASE = Path(__file__).resolve().parent
ARCHIVE = (BASE / ".." / "galileo-mvp" / "src" / "content" / "archivio").resolve()
BATCH = 100
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

SCHEMA = [
    """CREATE TABLE articles (
        slug TEXT PRIMARY KEY,
        title TEXT NOT NULL,
        date TEXT NOT NULL,
        category_id TEXT NOT NULL,
        author_ids_json TEXT NOT NULL,
        tag_ids_json TEXT NOT NULL,
        abstract TEXT,
        legacy_cover_url TEXT,
        image_caption TEXT,
        image_credit_text TEXT,
        image_credit_url TEXT,
        is_review INTEGER NOT NULL DEFAULT 0,
        book_details_json TEXT,
        hide_newsletter_box INTEGER NOT NULL DEFAULT 0,
        body_html TEXT NOT NULL
    )""",
    "CREATE INDEX idx_articles_date ON articles(date DESC, slug)",
    "CREATE INDEX idx_articles_cat_date ON articles(category_id, date DESC, slug)",
    "CREATE INDEX idx_articles_review_date ON articles(is_review, date DESC)",
    """CREATE TABLE article_authors (
        slug TEXT NOT NULL,
        author_id TEXT NOT NULL,
        date TEXT NOT NULL,
        position INTEGER NOT NULL,
        PRIMARY KEY (slug, author_id)
    )""",
    "CREATE INDEX idx_aa_author_date ON article_authors(author_id, date DESC, slug)",
    """CREATE TABLE article_tags (
        slug TEXT NOT NULL,
        tag_id TEXT NOT NULL,
        date TEXT NOT NULL,
        PRIMARY KEY (slug, tag_id)
    )""",
    "CREATE INDEX idx_at_tag_date ON article_tags(tag_id, date DESC, slug)",
    "CREATE VIRTUAL TABLE articles_fts USING fts5(slug UNINDEXED, title, abstract, "
    "tokenize='unicode61 remove_diacritics 2')",
]
DROPS = ["DROP TABLE IF EXISTS articles_fts", "DROP TABLE IF EXISTS article_tags",
         "DROP TABLE IF EXISTS article_authors", "DROP TABLE IF EXISTS articles"]


# ----------------------------------------------------------------------------- parsing
C1_RE = re.compile("[\x80-\x9f]")


def _c1_fix(m: re.Match) -> str:
    try:
        return m.group(0).encode("latin-1").decode("cp1252")
    except UnicodeDecodeError:
        return ""


def parse_file(path: Path) -> dict:
    raw = path.read_text(encoding="utf-8")
    if raw.startswith("\ufeff"):
        raw = raw[1:]
    raw = C1_RE.sub(_c1_fix, raw)  # byte cp1252 finiti come controlli C1 (es. \x92 -> ’)
    m = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n?(.*)$", raw, re.S)
    if not m:
        raise ValueError("frontmatter mancante")
    fm = yaml.load(m.group(1), Loader=Loader)
    if not isinstance(fm, dict):
        raise ValueError("frontmatter non è un mapping")
    body = m.group(2).strip()

    def req_str(k):
        v = fm.get(k)
        if v is None or not str(v).strip():
            raise ValueError(f"campo obbligatorio mancante: {k}")
        return str(v).strip()

    date = str(fm.get("date") or "").strip()[:10]
    if not DATE_RE.match(date):
        raise ValueError(f"date non valida: {fm.get('date')!r}")
    authors = list(fm.get("authorIds") or [])
    if not authors and fm.get("authorId"):
        authors = [fm["authorId"]]
    authors = [str(a) for a in authors if a]
    if not authors:
        raise ValueError("nessun autore")
    seen: set[str] = set()
    authors = [a for a in authors if not (a in seen or seen.add(a))]
    tags: list[str] = []
    for t in fm.get("tagIds") or []:
        if t and str(t) not in tags:
            tags.append(str(t))

    def opt(k):
        v = fm.get(k)
        return str(v) if v not in (None, "") else None

    bd = fm.get("bookDetails")
    return {
        "slug": path.stem, "title": req_str("title"), "date": date, "category_id": req_str("categoryId"),
        "authors": authors, "tags": tags, "abstract": opt("abstract"),
        "legacy_cover_url": opt("legacyCoverUrl"), "image_caption": opt("imageCaption"),
        "image_credit_text": opt("imageCreditText"), "image_credit_url": opt("imageCreditUrl"),
        "is_review": 1 if fm.get("isReview") else 0,
        "book_details_json": json.dumps(bd, ensure_ascii=False) if bd else None,
        "hide_newsletter_box": 1 if fm.get("hideNewsletterBox") else 0,
        "body_html": body,
    }


def _parse_safe(path: Path):
    try:
        return parse_file(path), None
    except Exception as e:  # noqa: BLE001
        return None, (str(path.relative_to(ARCHIVE)), str(e))


def load_all() -> tuple[list[dict], list[tuple[str, str]], list[tuple[str, list[str]]]]:
    from concurrent.futures import ProcessPoolExecutor
    files = sorted(ARCHIVE.rglob("*.md"))
    print(f"File .md trovati: {len(files)}", flush=True)
    arts, errors, by_slug = [], [], {}
    with ProcessPoolExecutor() as ex:
        for n, (a, err) in enumerate(ex.map(_parse_safe, files, chunksize=100), 1):
            if err:
                errors.append(err)
            else:
                arts.append(a)
                by_slug.setdefault(a["slug"], []).append(a["slug"])
            if n % 5000 == 0:
                print(f"   parsati {n}/{len(files)}", flush=True)
    dups = []
    seen = Counter(a["slug"] for a in arts)
    dups = [(s, [str(p.relative_to(ARCHIVE)) for p in files if p.stem == s]) for s, c in seen.items() if c > 1]
    return arts, errors, dups


# ----------------------------------------------------------------------------- Turso HTTP
class Turso:
    def __init__(self) -> None:
        load_dotenv(BASE / ".env")
        url = os.getenv("TURSO_DATABASE_URL", "").strip()
        self.token = os.getenv("TURSO_AUTH_TOKEN", "").strip()
        if not url or not self.token:
            raise SystemExit("TURSO_DATABASE_URL / TURSO_AUTH_TOKEN mancanti in .env")
        self.url = re.sub(r"^libsql://", "https://", url).rstrip("/") + "/v2/pipeline"
        self.http = requests.Session()
        self.http.headers.update({"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})

    @staticmethod
    def arg(v):
        if v is None:
            return {"type": "null"}
        if isinstance(v, bool):
            return {"type": "integer", "value": str(int(v))}
        if isinstance(v, int):
            return {"type": "integer", "value": str(v)}
        return {"type": "text", "value": str(v)}

    def run(self, stmts: list[tuple[str, list]], retries: int = 6) -> list[dict]:
        reqs = [{"type": "execute", "stmt": {"sql": sql, "args": [self.arg(a) for a in args]}}
                for sql, args in stmts]
        reqs.append({"type": "close"})
        payload = json.dumps({"requests": reqs}, ensure_ascii=False).encode("utf-8")
        last = None
        for attempt in range(1, retries + 1):
            try:
                r = self.http.post(self.url, data=payload, timeout=120)
                if r.status_code in (429, 500, 502, 503, 504):
                    raise requests.HTTPError(f"HTTP {r.status_code}")
                if r.status_code >= 400:
                    raise SystemExit(f"Turso HTTP {r.status_code}: {r.text[:300]}")
                results = r.json()["results"]
                for i, res in enumerate(results[:-1]):
                    if res["type"] == "error":
                        raise SystemExit(f"Errore SQL su statement {i} ({stmts[i][0][:60]}): {res['error']}")
                return [res["response"]["result"] for res in results[:-1]]
            except (requests.RequestException, json.JSONDecodeError) as e:
                last = e
                wait = min(2 ** attempt, 30)
                print(f"   ! errore di rete/temporaneo ({e}); retry {attempt}/{retries} fra {wait}s")
                time.sleep(wait)
        raise SystemExit(f"Batch fallito dopo {retries} tentativi: {last}")

    def one(self, sql: str, args: list | None = None) -> dict:
        return self.run([(sql, args or [])])[0]


def cell(res: dict, r: int = 0, c: int = 0):
    v = res["rows"][r][c]
    return v.get("value") if isinstance(v, dict) else v


# ----------------------------------------------------------------------------- upload
INS_ART = ("INSERT OR REPLACE INTO articles (slug,title,date,category_id,author_ids_json,tag_ids_json,"
           "abstract,legacy_cover_url,image_caption,image_credit_text,image_credit_url,is_review,"
           "book_details_json,hide_newsletter_box,body_html) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)")


def article_stmts(a: dict, rowid: int) -> list[tuple[str, list]]:
    st = [(INS_ART, [a["slug"], a["title"], a["date"], a["category_id"],
                     json.dumps(a["authors"], ensure_ascii=False), json.dumps(a["tags"], ensure_ascii=False),
                     a["abstract"], a["legacy_cover_url"], a["image_caption"], a["image_credit_text"],
                     a["image_credit_url"], a["is_review"], a["book_details_json"],
                     a["hide_newsletter_box"], a["body_html"]])]
    for pos, au in enumerate(a["authors"]):
        st.append(("INSERT OR REPLACE INTO article_authors (slug,author_id,date,position) VALUES (?,?,?,?)",
                   [a["slug"], au, a["date"], pos]))
    for t in a["tags"]:
        st.append(("INSERT OR REPLACE INTO article_tags (slug,tag_id,date) VALUES (?,?,?)",
                   [a["slug"], t, a["date"]]))
    # rowid deterministico: i retry sostituiscono invece di duplicare
    st.append(("INSERT OR REPLACE INTO articles_fts (rowid,slug,title,abstract) VALUES (?,?,?,?)",
               [rowid, a["slug"], a["title"], a["abstract"] or ""]))
    return st


def execute(arts: list[dict], reset: bool) -> None:
    db = Turso()
    if reset:
        print("Reset: ricreo tabelle e indici...")
        db.run([(s, []) for s in DROPS] + [(s, []) for s in SCHEMA])
    else:
        print("Senza --reset: schema non toccato (INSERT OR REPLACE).")
    arts = sorted(arts, key=lambda a: (a["date"], a["slug"]))
    total, t0 = len(arts), time.time()
    for i in range(0, total, BATCH):
        chunk = arts[i:i + BATCH]
        stmts: list[tuple[str, list]] = [("BEGIN", [])]
        for j, a in enumerate(chunk):
            stmts += article_stmts(a, i + j + 1)
        stmts.append(("COMMIT", []))
        db.run(stmts)
        done = i + len(chunk)
        el = time.time() - t0
        eta = el / done * (total - done)
        print(f"   {done:>6}/{total} ({done/total:5.1%})  {el:6.0f}s trascorsi  ETA {eta:5.0f}s", flush=True)
    print(f"Upload completato in {time.time()-t0:.0f}s")


def verify() -> None:
    db = Turso()
    print("VERIFICA SU TURSO")

    def timed(label, sql, args=None):
        t = time.perf_counter()
        res = db.one(sql, args)
        ms = (time.perf_counter() - t) * 1000
        return label, res, ms

    for label, tbl in (("articles", "articles"), ("article_authors", "article_authors"),
                       ("article_tags", "article_tags"), ("articles_fts", "articles_fts")):
        l, res, ms = timed(label, f"SELECT COUNT(*) FROM {tbl}")
        print(f"  COUNT {l:16s} = {cell(res):>8}   ({ms:6.0f} ms)")

    l, res, ms = timed("slug", "SELECT slug,title,date,category_id,author_ids_json,tag_ids_json,"
                       "length(body_html) FROM articles WHERE slug = ?", ["musica-cervello-libro"])
    if res["rows"]:
        row = [c.get("value") if isinstance(c, dict) else c for c in res["rows"][0]]
        print(f"  slug musica-cervello-libro ({ms:.0f} ms): {row}")
    else:
        print(f"  slug musica-cervello-libro: NON TROVATO ({ms:.0f} ms)")

    for q in ("terremoto", "covid", "perche"):
        l, res, ms = timed("fts", "SELECT slug,title FROM articles_fts WHERE articles_fts MATCH ? "
                           "ORDER BY rank LIMIT 5", [q])
        rows = [[c.get("value") for c in r] for r in res["rows"]]
        print(f"  FTS '{q}' top5 ({ms:.0f} ms):")
        for r in rows:
            print(f"      {r[0]}  |  {r[1][:70]}")
        l, res, ms2 = timed("fts-count", "SELECT COUNT(*) FROM articles_fts WHERE articles_fts MATCH ?", [q])
        print(f"      totale match: {cell(res)} ({ms2:.0f} ms)")

    l, res, ms = timed("pag", "SELECT slug,date FROM articles WHERE category_id = (SELECT category_id FROM "
                       "articles WHERE slug = ?) ORDER BY date DESC, slug LIMIT 10", ["musica-cervello-libro"])
    print(f"  pagina categoria (10 più recenti, indice cat+date): {len(res['rows'])} righe ({ms:.0f} ms)")
    first_author = None
    l, res0, _ = timed("a", "SELECT author_id FROM article_authors WHERE slug = ? LIMIT 1", ["musica-cervello-libro"])
    if res0["rows"]:
        first_author = cell(res0)
        l, res, ms = timed("auth", "SELECT slug,date FROM article_authors WHERE author_id = ? "
                           "ORDER BY date DESC, slug LIMIT 10", [first_author])
        print(f"  pagina autore {first_author}: {len(res['rows'])} righe ({ms:.0f} ms)")


# ----------------------------------------------------------------------------- main
def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--execute", action="store_true")
    ap.add_argument("--reset", action="store_true")
    ap.add_argument("--verify", action="store_true")
    args = ap.parse_args()
    if not (args.dry_run or args.execute or args.verify):
        args.dry_run = True

    if args.dry_run or args.execute:
        arts, errors, dups = load_all()
        print(f"Parsati correttamente: {len(arts)} | errori: {len(errors)} | slug duplicati: {len(dups)}")
        for p, e in errors[:30]:
            print(f"   ERRORE {p}: {e}")
        for s, f in dups[:30]:
            print(f"   DUPLICATO {s}: {f}")
        print(f"   autori totali (righe ponte): {sum(len(a['authors']) for a in arts)} | "
              f"tag (righe ponte): {sum(len(a['tags']) for a in arts)} | "
              f"abstract vuoti: {sum(1 for a in arts if not a['abstract'])} | body vuoti: {[a['slug'] for a in arts if not a['body_html']]} | "
              f"recensioni: {sum(a['is_review'] for a in arts)}")
        yrs = Counter(a["date"][:4] for a in arts)
        print(f"   range date: {min(a['date'] for a in arts)} .. {max(a['date'] for a in arts)} | anni: {len(yrs)}")
        if errors or dups:
            raise SystemExit("Interrotto: correggere errori/duplicati prima dell'upload.")
        if args.execute:
            if not args.reset:
                print("NB: usa --reset per la prima carica.")
            execute(arts, args.reset)
    if args.verify:
        verify()


if __name__ == "__main__":
    main()
