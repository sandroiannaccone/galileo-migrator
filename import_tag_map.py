#!/usr/bin/env python3
"""Applica le correzioni a mappa_tag.csv e importa la mappa in galileo_archive.db (tag_map).

articles.tags NON viene modificata: i dati grezzi restano reversibili (come per author_map).
"""

import csv
import sqlite3
from collections import Counter
from pathlib import Path

BASE = Path(__file__).resolve().parent
DB_FILE = BASE / "galileo_archive.db"
CSV_FILE = BASE / "mappa_tag.csv"
EXPECTED_ROWS = 2460
EXPECTED_ACTIVE = 21591

_CORRECTIONS_BY_TARGET = {
    "DROP": ["nikola tesla", "guerre stellari", "libro bianco"],
    "sanità": ["pronto soccorso", "medicina sociale"],
    "microbiologia": ["biofilm"],
    "biologia": ["meccanismi cellulari", "organismi pluricellulari"],
    "alimentazione": ["gastronomia", "gastronomia molecolare", "dieta mediterranea"],
    "editoria scientifica": ["articoli scientifici"],
    "inquinamento": ["particolato"],
    "energia": ["batterie al litio", "fonti non rinnovabili"],
    "evoluzione": ["creazionismo"],
    "farmaci": ["reazioni avverse"],
    "smartphone": ["nomofobia"],
    "astronomia": ["leonidi", "eventi astronomici 2023", "eventi astronomici 2024",
                   "eventi astronomici 2025"],
    "economia": ["esportazioni"],
    "astrofisica": ["fast radio burst"],
    "radiazioni": ["onde radio"],
    "chimica": ["fulminato di mercurio"],
    "sistema immunitario": ["immunosorveglianza"],
    "agricoltura": ["fitosanitari"],
    "psicologia": ["psicologia sociale"],
    "etologia": ["eusocialità"],
    "comportamento": ["socialità"],
    "geopolitica": ["social forum"],
    "malattie rare": ["anemia mediterranea"],
    "malattie infettive": ["malattia del sonno"],
    "diritti umani": ["giorno della memoria", "carceri"],
    "fisica": ["infrasuoni", "ultrasuoni"],
    "armamenti": ["marina usa"],
    "internet": ["posta elettronica"],
    "sessualità": ["viagra femminile"],
    "sole": ["tempesta solare"],
    "epidemiologia": ["pandemia", "pandemie"],
    "crisi climatica": ["artico", "poli", "polo nord"],
    "fisica delle particelle": ["infn"],
    "geologia": ["scienze della terra"],
    "oncologia": ["neuroblastoma"],
    "botanica": ["biologia vegetale"],
    "paleontologia": ["paleozoologia"],
    "nanotecnologie": ["nanotubi di carbonio", "nanoscienze"],
    "diagnostica": ["medicina digitale"],
}
CORRECTIONS = {old: new for new, olds in _CORRECTIONS_BY_TARGET.items() for old in olds}


def apply_corrections() -> list[dict]:
    raw = CSV_FILE.read_bytes()
    has_bom = raw.startswith(b"\xef\xbb\xbf")
    with open(CSV_FILE, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames
        rows = list(reader)

    seen = set()
    changed = 0
    for r in rows:
        key = r["old_tag"].strip().casefold()
        if key in CORRECTIONS:
            seen.add(key)
            if r["new_tag"] != CORRECTIONS[key]:
                r["new_tag"] = CORRECTIONS[key]
                changed += 1
    missing = sorted(set(CORRECTIONS) - seen)
    print(f"Correzioni richieste: {len(CORRECTIONS)} | trovate nel CSV: {len(seen)} | "
          f"righe modificate: {changed}")
    if missing:
        raise SystemExit(f"old_tag non trovati nel CSV: {missing} — interrompo.")

    with open(CSV_FILE, "w", newline="", encoding="utf-8-sig" if has_bom else "utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(rows)
    return rows


def main() -> None:
    rows = apply_corrections()
    if len(rows) != EXPECTED_ROWS:
        raise SystemExit(f"Attese {EXPECTED_ROWS} righe, trovate {len(rows)}: interrompo.")
    if any(not r["new_tag"].strip() for r in rows):
        raise SystemExit("Righe con new_tag vuoto: interrompo.")
    keys = Counter(r["old_tag"].strip() for r in rows)
    dups = [k for k, n in keys.items() if n > 1]
    if dups:
        raise SystemExit(f"old_tag duplicati: {dups[:10]} — interrompo.")

    conn = sqlite3.connect(DB_FILE)
    try:
        with conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS tag_map ("
                "old_tag TEXT PRIMARY KEY, new_tag TEXT NOT NULL)"
            )
            conn.executemany(
                "INSERT OR REPLACE INTO tag_map (old_tag, new_tag) VALUES (?, ?)",
                [(r["old_tag"].strip(), r["new_tag"].strip()) for r in rows],
            )

        n_map = conn.execute("SELECT COUNT(*) FROM tag_map").fetchone()[0]
        canon = conn.execute(
            "SELECT COUNT(DISTINCT new_tag) FROM tag_map WHERE new_tag != 'DROP'"
        ).fetchone()[0]
        n_drop = conn.execute(
            "SELECT COUNT(*) FROM tag_map WHERE new_tag = 'DROP'"
        ).fetchone()[0]
        print(f"\ntag_map: {n_map} righe ({n_drop} DROP)")
        print(f"Tag canonici unici (esclusi DROP): {canon}")

        # Distribuzione tag canonici per articolo attivo (articles.tags resta invariata)
        tmap = {k.casefold(): v for k, v in conn.execute("SELECT old_tag, new_tag FROM tag_map")}
        active = conn.execute(
            "SELECT tags FROM articles WHERE is_deleted = 0"
        ).fetchall()
        print(f"Articoli attivi: {len(active)} (attesi {EXPECTED_ACTIVE})")
        buckets = Counter()
        unmapped = Counter()
        for (tags,) in active:
            canon_tags = set()
            for t in (tags or "").split(","):
                t = t.strip()
                if not t:
                    continue
                new = tmap.get(t.casefold())
                if new is None:
                    unmapped[t] += 1
                elif new != "DROP":
                    canon_tags.add(new)
            n = len(canon_tags)
            buckets["0" if n == 0 else "1" if n == 1 else "2-4" if n <= 4 else "5+"] += 1
        print("\nDistribuzione tag canonici per articolo:")
        for b in ("0", "1", "2-4", "5+"):
            print(f"  {b:>4}: {buckets[b]}")
        print(f"Tag grezzi non presenti in tag_map: {len(unmapped)} "
              f"({sum(unmapped.values())} occorrenze)")
        for t, c in unmapped.most_common(10):
            print(f"  {t!r}: {c}")

        print("\nPRAGMA integrity_check:", conn.execute("PRAGMA integrity_check").fetchone()[0])
    finally:
        conn.close()


if __name__ == "__main__":
    main()
