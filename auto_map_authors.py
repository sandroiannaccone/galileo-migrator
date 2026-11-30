#!/usr/bin/env python3
"""Popola author_map con regole deterministiche e conservative.

Scrive SOLO nella tabella author_map di galileo_archive.db (la tabella articles
non viene toccata). Richiede che esista il backup galileo_archive.db.bak_pre_authors.

Regole:
  1. LAl9mX1fUl, redazione, Redazione, Galileo, '' -> "Redazione di Galileo"
  2. Pulizia meccanica: html.unescape, rimozione tag HTML, asterischi finali,
     collasso spazi, strip
  3. Accorpamento varianti che differiscono solo per maiuscole/minuscole
     (preferisce Title Case, poi la più frequente)
  4. Copia identica (dopo pulizia) per i nomi singoli puliti
  5. ESCLUSI i casi ambigui: co-autori (e, &, /, ;, ' and ', ' - '), virgole/qualifiche,
     cifre, URL/@, stringhe troppo lunghe
"""

from __future__ import annotations

import html
import re
import sqlite3
from collections import defaultdict
from pathlib import Path

DB_FILE = Path(__file__).resolve().parent / "galileo_archive.db"
BACKUP_FILE = Path(__file__).resolve().parent / "galileo_archive.db.bak_pre_authors"

FALLBACK_AUTHOR = "Redazione di Galileo"
HASH_AUTHOR = "LAl9mX1fUl"
REDAZIONE_VALUES = {HASH_AUTHOR.lower(), "redazione", "galileo", ""}
MAX_NAME_LENGTH = 60

TAG_RE = re.compile(r"<[^>]*>")
SPACE_RE = re.compile(r"\s+")
AMBIGUOUS_PATTERNS = [
    ("co-autore 'e'", re.compile(r"\s+e\s+", re.IGNORECASE)),
    ("co-autore 'and'", re.compile(r"\s+and\s+", re.IGNORECASE)),
    ("&", re.compile(r"&")),
    ("/", re.compile(r"/")),
    (";", re.compile(r";")),
    ("trattino separatore", re.compile(r"\s+[-–—]\s+")),
    ("virgola/qualifica", re.compile(r",")),
    ("cifre", re.compile(r"\d")),
    ("url/@", re.compile(r"@|https?:|www\.", re.IGNORECASE)),
]
LOWER_PARTICLES = {"di", "de", "del", "della", "dei", "da", "van", "von", "la", "le", "lo", "d'", "e"}


def clean_name(raw: str | None) -> str:
    """Pulizia meccanica del nome."""
    text = html.unescape(raw or "")
    text = TAG_RE.sub(" ", text)
    text = text.replace("\xa0", " ")
    text = SPACE_RE.sub(" ", text).strip()
    text = text.rstrip("*").strip()
    return SPACE_RE.sub(" ", text).strip()


def is_redazione(cleaned: str) -> bool:
    return cleaned.lower() in REDAZIONE_VALUES


def ambiguity_reason(cleaned: str) -> str | None:
    if len(cleaned) > MAX_NAME_LENGTH:
        return "troppo lungo"
    for label, pattern in AMBIGUOUS_PATTERNS:
        if pattern.search(cleaned):
            return label
    return None


def is_title_case(name: str) -> bool:
    return all(
        word[:1].isupper() or word.lower() in LOWER_PARTICLES
        for word in name.split(" ")
        if word
    )


def pick_canonical(variants: list[tuple[str, int]]) -> str:
    """variants: [(nome_pulito, n_articoli)] — preferisce Title Case, poi frequenza."""
    totals: dict[str, int] = defaultdict(int)
    for name, count in variants:
        totals[name] += count
    title_case = {n: c for n, c in totals.items() if is_title_case(n)}
    pool = title_case or totals
    return max(pool.items(), key=lambda item: (item[1], item[0]))[0]


def main() -> None:
    if not DB_FILE.exists():
        raise SystemExit(f"Database non trovato: {DB_FILE}")
    if not BACKUP_FILE.exists():
        raise SystemExit(f"Backup mancante, interrompo: {BACKUP_FILE}")

    conn = sqlite3.connect(DB_FILE)
    try:
        rows = conn.execute(
            """
            SELECT author, COUNT(*) FROM articles
            WHERE is_deleted = 0
            GROUP BY author
            """
        ).fetchall()
        existing = conn.execute("SELECT COUNT(*) FROM author_map").fetchone()[0]
        print(f"Autori attivi distinti (valori raw): {len(rows)}")
        print(f"Righe già presenti in author_map: {existing}")

        to_insert: list[tuple[str, str]] = []
        groups: dict[str, list[tuple[str, str, int]]] = defaultdict(list)  # fold -> (raw, cleaned, n)
        redazione_count = 0

        for raw, count in rows:
            cleaned = clean_name(raw)
            if is_redazione(cleaned):
                to_insert.append((raw if raw is not None else "", FALLBACK_AUTHOR))
                redazione_count += 1
                continue
            if ambiguity_reason(cleaned):
                continue
            groups[cleaned.lower()].append((raw, cleaned, count))

        merged_groups = 0
        for variants in groups.values():
            canonical = pick_canonical([(cleaned, n) for _, cleaned, n in variants])
            if len({cleaned for _, cleaned, _ in variants}) > 1:
                merged_groups += 1
            for raw, _cleaned, _n in variants:
                to_insert.append((raw, canonical))

        with conn:  # singola transazione
            conn.executemany(
                "INSERT OR REPLACE INTO author_map (old_author, new_author) VALUES (?, ?)",
                to_insert,
            )

        inserted_total = conn.execute("SELECT COUNT(*) FROM author_map").fetchone()[0]
        print(f"\nRighe inserite in author_map: {len(to_insert)} (totale ora in tabella: {inserted_total})")
        print(f"  -> verso '{FALLBACK_AUTHOR}': {redazione_count}")
        print(f"  -> nomi singoli/accorpati: {len(to_insert) - redazione_count}")
        print(f"  -> gruppi con varianti accorpate (maiuscole/spazi/HTML): {merged_groups}")

        residual = conn.execute(
            """
            SELECT a.author, COUNT(*) AS n
            FROM articles a
            WHERE a.is_deleted = 0
              AND a.author NOT IN (SELECT old_author FROM author_map)
            GROUP BY a.author
            ORDER BY n DESC, a.author
            """
        ).fetchall()
        residual_articles = sum(n for _, n in residual)
        print(f"\nAutori attivi ancora scoperti: {len(residual)} ({residual_articles} articoli)")
        print("--- RESIDUI (articoli | autore | motivo) ---")
        for author, n in residual:
            reason = ambiguity_reason(clean_name(author)) or "?"
            print(f"{n:>4} | {author!r} | {reason}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
