#!/usr/bin/env python3
"""Allinea Categorie, Tag e Autori tra galileo_archive.db (sola lettura) e Sanity.

  --dry-run  (default)  legge da Sanity, calcola le differenze e stampa il report.
                        Nessuna mutation, nessun file scritto.
  --execute             invia createIfNotExists a blocchi, rilegge gli _id finali da
                        Sanity e salva sanity_entities_map.json.

Regole: mai sovrascrivere documenti esistenti (solo createIfNotExists), mai creare
o modificare categorie, il token non viene mai stampato.
"""

import argparse
import difflib
import json
import os
import re
import sqlite3
import sys
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv

BASE = Path(__file__).resolve().parent
DB_FILE = BASE / "galileo_archive.db"
OUT_FILE = BASE / "sanity_entities_map.json"
API_VERSION = "v2024-01-01"
BATCH_SIZE = 100
EXPECTED_TAGS = 182
TIMEOUT = 60


# --------------------------------------------------------------------------- util
def norm_key(text: str) -> str:
    """Chiave di confronto: NFKC, spazi collassati, trim, case-insensitive."""
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text or "")).strip().casefold()


def clean_spaces(text: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text or "")).strip()


def slugify(text: str) -> str:
    text = text.replace("’", "'").replace("‘", "'")  # apostrofi tipografici -> separatore
    ascii_text = (
        unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    )
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", ascii_text.lower())).strip("-")


def section(title: str) -> None:
    print(f"\n{'=' * 78}\n{title}\n{'=' * 78}")


# ------------------------------------------------------------------------- Sanity
class Sanity:
    def __init__(self, project_id: str, dataset: str, token: str):
        self.project_id, self.dataset = project_id, dataset
        self._headers = {"Authorization": f"Bearer {token}"}
        host = f"https://{project_id}.api.sanity.io/{API_VERSION}/data"
        self._query_url = f"{host}/query/{dataset}"
        self._mutate_url = f"{host}/mutate/{dataset}"

    @staticmethod
    def _check(resp: requests.Response) -> dict:
        if resp.status_code >= 400:
            raise SystemExit(f"Errore Sanity HTTP {resp.status_code}: {resp.text[:500]}")
        return resp.json()

    def query(self, groq: str):
        resp = requests.get(
            self._query_url, params={"query": groq}, headers=self._headers, timeout=TIMEOUT
        )
        return self._check(resp)["result"]

    def mutate(self, mutations: list[dict]) -> dict:
        resp = requests.post(
            self._mutate_url,
            params={"returnIds": "true", "visibility": "sync"},
            headers={**self._headers, "Content-Type": "application/json"},
            data=json.dumps({"mutations": mutations}, ensure_ascii=False).encode("utf-8"),
            timeout=TIMEOUT,
        )
        return self._check(resp)

    def fetch_docs(self, doc_type: str, label_field: str) -> list[dict]:
        return self.query(
            f'*[_type == "{doc_type}"]{{_id, "label": {label_field}, "slug": slug.current}}'
            " | order(_id asc)"
        )


def load_config() -> tuple[str, str, str]:
    load_dotenv(BASE / ".env")
    project = os.getenv("SANITY_PROJECT_ID") or os.getenv("PUBLIC_SANITY_PROJECT_ID")
    dataset = os.getenv("SANITY_DATASET") or os.getenv("PUBLIC_SANITY_DATASET")
    token = os.getenv("SANITY_API_TOKEN")
    missing = [
        n for n, v in (("SANITY_PROJECT_ID", project), ("SANITY_DATASET", dataset),
                       ("SANITY_API_TOKEN", token)) if not v
    ]
    if missing:
        raise SystemExit(f"Variabili mancanti nel .env: {', '.join(missing)}")
    return project.strip().strip('"'), dataset.strip().strip('"'), token.strip().strip('"')


# ----------------------------------------------------------------------- database
def open_db_readonly() -> sqlite3.Connection:
    return sqlite3.connect(f"{DB_FILE.as_uri()}?mode=ro", uri=True)


def db_categories(conn: sqlite3.Connection) -> Counter:
    """Categoria effettiva degli articoli attivi: override (non cestinato), altrimenti category_map."""
    overrides = {
        w: t for w, t in conn.execute(
            "SELECT wp_id, target_category FROM article_overrides WHERE is_deleted = 0"
        )
    }
    cat_map = dict(conn.execute("SELECT old_cat, new_cat FROM category_map"))
    counts: Counter = Counter()
    for wp_id, cats in conn.execute("SELECT wp_id, categories FROM articles WHERE is_deleted = 0"):
        if wp_id in overrides:
            counts[clean_spaces(overrides[wp_id])] += 1
            continue
        for old in (c.strip() for c in (cats or "").split(",")):
            new = cat_map.get(old)
            if new and new != "🗑️ CESTINA":
                counts[clean_spaces(new)] += 1
    return counts


def db_tags(conn: sqlite3.Connection) -> list[str]:
    """Tag canonici unici (esclusi DROP), minuscoli, dedup case-insensitive."""
    seen: dict[str, str] = {}
    for (new_tag,) in conn.execute("SELECT DISTINCT new_tag FROM tag_map WHERE new_tag != 'DROP'"):
        title = clean_spaces(new_tag).lower()
        if title:
            seen.setdefault(norm_key(title), title)
    return sorted(seen.values())


def db_authors(conn: sqlite3.Connection) -> tuple[dict[str, str], dict[str, int], list[tuple], int]:
    """Ritorna (key->nome display, key->n.articoli, elenco new_author grezzi, articoli senza mappa)."""
    amap = dict(conn.execute("SELECT old_author, new_author FROM author_map"))
    raw: Counter = Counter()
    unmapped = 0
    for (author,) in conn.execute("SELECT author FROM articles WHERE is_deleted = 0"):
        new = amap.get(author)
        if new is None or not new.strip():
            unmapped += 1
        else:
            raw[new] += 1

    forms: dict[str, Counter] = defaultdict(Counter)
    articles_per: Counter = Counter()
    for new, n in raw.items():
        for part in new.split(","):
            name = clean_spaces(part)
            if name:
                forms[norm_key(name)][name] += n
                articles_per[norm_key(name)] += n
    display = {k: f.most_common(1)[0][0] for k, f in forms.items()}
    return display, dict(articles_per), sorted(raw.items()), unmapped


# -------------------------------------------------------------- matching / planning
def split_docs(docs: list[dict]) -> tuple[list[dict], list[dict]]:
    published = [d for d in docs if not d["_id"].startswith("drafts.")]
    drafts = [d for d in docs if d["_id"].startswith("drafts.")]
    return published, drafts


def index_by_label(docs: list[dict]) -> dict[str, list[dict]]:
    idx: dict[str, list[dict]] = defaultdict(list)
    for d in docs:
        if d.get("label"):
            idx[norm_key(d["label"])].append(d)
    return idx


def plan_creations(
    wanted: dict[str, str],  # key -> display
    existing_idx: dict[str, list[dict]],
    prefix: str,
    taken_ids: set[str],
    taken_slugs: set[str],
) -> tuple[dict[str, str], list[dict], list[str], list[str]]:
    """Ritorna (key->_id, documenti da creare, avvisi duplicati, avvisi collisioni)."""
    ids: dict[str, str] = {}
    to_create: list[dict] = []
    dup_warn: list[str] = []
    coll_warn: list[str] = []
    for key in sorted(wanted, key=lambda k: wanted[k].casefold()):
        display = wanted[key]
        found = existing_idx.get(key)
        if found:
            ids[key] = found[0]["_id"]
            if len(found) > 1:
                dup_warn.append(
                    f"'{display}' presente {len(found)} volte su Sanity: "
                    + ", ".join(d["_id"] for d in found) + f" (uso {found[0]['_id']})"
                )
            continue
        base = slugify(display)
        if not base:
            raise SystemExit(f"Slug vuoto per '{display}': impossibile generare l'_id.")
        slug, n = base, 1
        while f"{prefix}-{slug}" in taken_ids or slug in taken_slugs:
            n += 1
            slug = f"{base}-{n}"
        if slug != base:
            coll_warn.append(f"'{display}': slug '{base}' già occupato -> uso '{slug}'")
        doc_id = f"{prefix}-{slug}"
        taken_ids.add(doc_id)
        taken_slugs.add(slug)
        ids[key] = doc_id
        to_create.append({"_id": doc_id, "display": display, "slug": slug})
    return ids, to_create, dup_warn, coll_warn


def author_anomalies(name: str) -> list[str]:
    issues = []
    letters = [c for c in name if c.isalpha()]
    if len(name) < 4:
        issues.append("troppo corto")
    if any(c.isdigit() for c in name):
        issues.append("contiene cifre")
    if re.search(r"[()<>@/\\&;:|]", name):
        issues.append("caratteri insoliti")
    if letters and name.upper() == name and len(letters) > 4:
        issues.append("tutto maiuscolo/sigla")
    if len(name.split()) == 1:
        issues.append("parola singola")
    if len(name.split()) > 5:
        issues.append("più di 5 parole (ente/descrizione?)")
    if re.search(r"\b(università|istituto|dipartimento|centro|associazione|redazione|"
                 r"fondazione|laboratorio|professor|ricercatore)\b", name, re.I):
        issues.append("sembra un ente/ruolo")
    return issues


# ------------------------------------------------------------------------- report
def run(execute: bool) -> None:
    project, dataset, token = load_config()
    sanity = Sanity(project, dataset, token)
    mode = "EXECUTE" if execute else "DRY-RUN (nessuna scrittura)"

    section(f"CONNESSIONE SANITY — modalità {mode}")
    total_docs = sanity.query("count(*)")
    print(f"Project ID : {project}")
    print(f"Dataset    : {dataset}")
    print(f"Token      : <presente, non mostrato>  | API {API_VERSION}")
    print(f"Documenti totali nel dataset: {total_docs}")

    conn = open_db_readonly()
    try:
        cat_counts = db_categories(conn)
        tags = db_tags(conn)
        author_display, author_articles, raw_authors, unmapped_authors = db_authors(conn)
    finally:
        conn.close()

    all_ids = set(sanity.query("*[]._id"))
    blocking: list[str] = []

    # ------------------------------------------------------------- categorie
    section("CATEGORIE (sola verifica: mai create/modificate)")
    s_cats_all = sanity.fetch_docs("category", "title")
    s_cats, s_cat_drafts = split_docs(s_cats_all)
    cat_idx = index_by_label(s_cats)
    print(f"Categorie su Sanity: {len(s_cats)} pubblicate, {len(s_cat_drafts)} bozze")
    category_ids: dict[str, str] = {}
    for title, n in sorted(cat_counts.items(), key=lambda kv: -kv[1]):
        found = cat_idx.get(norm_key(title), [])
        if len(found) == 1:
            category_ids[title] = found[0]["_id"]
            print(f"  OK       {title:<26} ({n:>5} articoli) -> {found[0]['_id']}"
                  f"  [slug: {found[0]['slug']}]")
        elif len(found) > 1:
            blocking.append(f"Categoria '{title}' ambigua su Sanity: "
                            + ", ".join(d["_id"] for d in found))
            print(f"  AMBIGUA  {title:<26} ({n:>5} articoli) -> {[d['_id'] for d in found]}")
        else:
            close = difflib.get_close_matches(
                norm_key(title), list(cat_idx), n=3, cutoff=0.5)
            blocking.append(f"Categoria '{title}' non trovata su Sanity")
            print(f"  MISMATCH {title:<26} ({n:>5} articoli) -> NESSUNA CORRISPONDENZA"
                  f"  (simili: {close or 'nessuna'})")
    extra = [d["label"] for d in s_cats if norm_key(d["label"] or "") not in
             {norm_key(t) for t in cat_counts}]
    if extra:
        print(f"Categorie su Sanity non usate dal DB: {extra}")

    # ------------------------------------------------------------------- tag
    section("TAG")
    s_tags_all = sanity.fetch_docs("tag", "title")
    s_tags, s_tag_drafts = split_docs(s_tags_all)
    print(f"Tag canonici dal DB (tag_map, esclusi DROP): {len(tags)} (attesi {EXPECTED_TAGS})")
    if len(tags) != EXPECTED_TAGS:
        print(f"  ATTENZIONE: attesi {EXPECTED_TAGS}, trovati {len(tags)}")
    print(f"Tag su Sanity: {len(s_tags)} pubblicati, {len(s_tag_drafts)} bozze")
    tag_wanted = {norm_key(t): t for t in tags}
    tag_idx = index_by_label(s_tags)
    ids_t, create_t, dup_t, coll_t = plan_creations(
        tag_wanted, tag_idx, "tag", set(all_ids),
        {d["slug"] for d in s_tags_all if d.get("slug")})
    already = [k for k in tag_wanted if k in tag_idx]
    print(f"Già esistenti su Sanity (riuso _id): {len(already)}")
    if len(already) <= 40:
        for k in already:
            d = tag_idx[k][0]
            case = "" if d["label"] == tag_wanted[k] else f"  [titolo su Sanity: '{d['label']}']"
            print(f"  = {tag_wanted[k]:<34} {d['_id']}{case}")
    else:
        diff_case = [(tag_wanted[k], tag_idx[k][0]["label"]) for k in already
                     if tag_idx[k][0]["label"] != tag_wanted[k]]
        print(f"  (elenco omesso) titoli con maiuscole/spazi diversi: {len(diff_case)}")
        for a, b in diff_case[:40]:
            print(f"    DB '{a}' vs Sanity '{b}'")
    print(f"Da creare: {len(create_t)}")
    if len(create_t) <= 200:
        for d in create_t:
            print(f"  + {d['display']:<34} {d['_id']}")
    else:
        for d in create_t[:50]:
            print(f"  + {d['display']:<34} {d['_id']}")
        print(f"  ... altri {len(create_t) - 50}")
    for w in dup_t:
        print(f"  DOPPIONE Sanity: {w}")
    print(f"Collisioni di slug risolte: {len(coll_t)}")
    for w in coll_t:
        print(f"  COLLISIONE: {w}")
    sanity_only = [d["label"] for d in s_tags if norm_key(d["label"] or "") not in tag_wanted]
    if sanity_only:
        print(f"Tag su Sanity non presenti nel DB canonico ({len(sanity_only)}): "
              f"{sanity_only[:40]}")

    # ----------------------------------------------------------------- autori
    section("AUTORI")
    s_auth_all = sanity.fetch_docs("author", "name")
    s_auth, s_auth_drafts = split_docs(s_auth_all)
    auth_idx = index_by_label(s_auth)
    print(f"Autori su Sanity: {len(s_auth)} pubblicati, {len(s_auth_drafts)} bozze")
    print(f"Articoli attivi senza riga in author_map: {unmapped_authors}")
    print(f"Autori singoli unici estratti dal DB: {len(author_display)}")
    ids_a, create_a, dup_a, coll_a = plan_creations(
        author_display, auth_idx, "author", set(all_ids),
        {d["slug"] for d in s_auth_all if d.get("slug")})
    existing_a = [k for k in author_display if k in auth_idx]
    print(f"Già esistenti su Sanity (riuso _id): {len(existing_a)}")
    for k in sorted(existing_a, key=lambda x: author_display[x].casefold()):
        d = auth_idx[k][0]
        case = "" if d["label"] == author_display[k] else f"  [nome su Sanity: '{d['label']}']"
        print(f"  = {author_display[k]:<34} {d['_id']}{case}")
    print(f"Da creare: {len(create_a)}")
    for d in create_a:
        print(f"  + {d['display']:<34} {d['_id']}")
    for w in dup_a:
        print(f"  DOPPIONE Sanity: {w}")
    print(f"Collisioni di slug risolte: {len(coll_a)}")
    for w in coll_a:
        print(f"  COLLISIONE: {w}")

    anomalies = [(author_display[k], author_anomalies(author_display[k])) for k in author_display]
    anomalies = [(n, i) for n, i in anomalies if i]
    print(f"\nNomi anomali ({len(anomalies)}):")
    for n, issues in sorted(anomalies, key=lambda x: x[0].casefold()):
        print(f"  ! {n}  -> {', '.join(issues)}")

    print(f"\nElenco completo new_author (grezzo -> split sulla virgola), {len(raw_authors)} valori:")
    for raw, n in raw_authors:
        parts = [clean_spaces(p) for p in raw.split(",") if clean_spaces(p)]
        if len(parts) > 1:
            print(f"  [{n:>5}] {raw}  ->  {parts}")
        else:
            print(f"  [{n:>5}] {raw}")

    # ----------------------------------------------------------------- riepilogo
    section("RIEPILOGO")
    to_create = [("tag", d, "tag") for d in create_t] + [("author", d, "author") for d in create_a]
    print(f"Categorie: {len(category_ids)}/{len(cat_counts)} abbinate")
    print(f"Tag      : {len(tag_wanted) - len(create_t)} riusati, {len(create_t)} da creare")
    print(f"Autori   : {len(author_display) - len(create_a)} riusati, {len(create_a)} da creare")
    print(f"Mutation createIfNotExists previste: {len(to_create)} "
          f"({-(-len(to_create) // BATCH_SIZE)} richieste da max {BATCH_SIZE})")
    if blocking:
        print("\nERRORI BLOCCANTI:")
        for b in blocking:
            print(f"  X {b}")

    if not execute:
        print("\nDRY-RUN completato: nessuna mutation inviata, nessun file scritto.")
        return
    if blocking:
        raise SystemExit("Esecuzione annullata a causa di errori bloccanti.")

    # ---------------------------------------------------------------- execute
    section("ESECUZIONE")
    docs = []
    for kind, d, _ in to_create:
        field = "title" if kind == "tag" else "name"
        docs.append({"createIfNotExists": {
            "_id": d["_id"], "_type": kind, field: d["display"],
            "slug": {"_type": "slug", "current": d["slug"]},
        }})
    for i in range(0, len(docs), BATCH_SIZE):
        batch = docs[i:i + BATCH_SIZE]
        res = sanity.mutate(batch)
        print(f"  batch {i // BATCH_SIZE + 1}: {len(batch)} mutation, "
              f"{len(res.get('results', []))} risultati")

    # rilettura finale degli _id
    final_ids: dict[str, set[str]] = {}
    for kind in ("tag", "author"):
        final_ids[kind] = set(sanity.query(f'*[_type == "{kind}"]._id'))
    missing = [d["_id"] for kind, d, _ in to_create if d["_id"] not in final_ids[kind]]
    if missing:
        raise SystemExit(f"_id non trovati su Sanity dopo la mutation: {missing}")
    for key, doc_id in ids_t.items():
        if doc_id not in final_ids["tag"]:
            raise SystemExit(f"Tag '{tag_wanted[key]}' -> _id {doc_id} assente su Sanity")
    for key, doc_id in ids_a.items():
        if doc_id not in final_ids["author"]:
            raise SystemExit(f"Autore '{author_display[key]}' -> _id {doc_id} assente su Sanity")
    print("  Verifica finale _id su Sanity: OK")

    out = {
        "meta": {"dataset": dataset,
                 "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds")},
        "categories": dict(sorted(category_ids.items())),
        "tags": {tag_wanted[k]: ids_t[k] for k in sorted(tag_wanted)},
        "authors": {author_display[k]: ids_a[k]
                    for k in sorted(author_display, key=lambda x: author_display[x].casefold())},
    }
    OUT_FILE.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"  Salvato {OUT_FILE.name}: {len(out['categories'])} categorie, "
          f"{len(out['tags'])} tag, {len(out['authors'])} autori")


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--dry-run", action="store_true", help="solo report (default)")
    group.add_argument("--execute", action="store_true", help="invia le mutation e salva il JSON")
    args = parser.parse_args()
    run(execute=args.execute)


if __name__ == "__main__":
    main()
