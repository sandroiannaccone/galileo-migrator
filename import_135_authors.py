#!/usr/bin/env python3
"""Importa proposta_135_autori.csv in author_map (INSERT OR REPLACE) e verifica la copertura."""

import csv
import sqlite3
from pathlib import Path

BASE = Path(__file__).resolve().parent
DB_FILE = BASE / "galileo_archive.db"
CSV_FILE = BASE / "proposta_135_autori.csv"
EXPECTED_ROWS = 135


def main() -> None:
    with open(CSV_FILE, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    if len(rows) != EXPECTED_ROWS:
        raise SystemExit(f"Attese {EXPECTED_ROWS} righe, trovate {len(rows)}: interrompo.")
    if any(not r["new_author"].strip() for r in rows):
        raise SystemExit("Righe con new_author vuoto: interrompo.")

    conn = sqlite3.connect(DB_FILE)
    try:
        before = conn.execute("SELECT COUNT(*) FROM author_map").fetchone()[0]
        with conn:
            conn.executemany(
                "INSERT OR REPLACE INTO author_map (old_author, new_author) VALUES (?, ?)",
                [(r["old_author"], r["new_author"].strip()) for r in rows],
            )
        after = conn.execute("SELECT COUNT(*) FROM author_map").fetchone()[0]
        print(f"Righe CSV importate: {len(rows)}")
        print(f"author_map: {before} -> {after} righe")

        # Copertura: autori attivi (inclusi NULL e '') non presenti in author_map
        uncovered = conn.execute(
            """
            SELECT COALESCE(a.author, '<NULL>'), COUNT(*) FROM articles a
            WHERE a.is_deleted = 0
              AND NOT EXISTS (
                  SELECT 1 FROM author_map m
                  WHERE m.old_author = COALESCE(a.author, '')
              )
            GROUP BY a.author
            """
        ).fetchall()
        distinct_active = conn.execute(
            "SELECT COUNT(DISTINCT COALESCE(author, '')) FROM articles WHERE is_deleted = 0"
        ).fetchone()[0]
        print(f"Autori attivi distinti (NULL/'' inclusi): {distinct_active}")
        print(f"Autori attivi NON coperti da author_map: {len(uncovered)}")
        for author, n in uncovered:
            print(f"   {author!r}: {n}")

        # Autori individuali unici: split per virgola su tutti i new_author
        new_authors = [r[0] for r in conn.execute("SELECT DISTINCT new_author FROM author_map")]
        individuals = {
            part.strip()
            for value in new_authors
            for part in value.split(",")
            if part.strip()
        }
        print(f"new_author distinti: {len(new_authors)}")
        print(f"Autori individuali unici (split per virgola): {len(individuals)}")
        multi = [v for v in new_authors if "," in v]
        print(f"  di cui new_author multi-firma (con virgola): {len(multi)}")

        print(f"PRAGMA integrity_check: {conn.execute('PRAGMA integrity_check').fetchone()[0]}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
