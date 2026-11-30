#!/usr/bin/env python3
"""Importa gli attachment degli export WordPress in galileo_archive.db (tabella attachments).

Riusa la sanitizzazione/riparazione XML di step1_extract.py e non modifica `articles`.
"""

import glob
import re
import sqlite3
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import step1_extract as s1

BASE = Path(__file__).resolve().parent
DB_FILE = BASE / "galileo_archive.db"

CREATE_SQL = """
CREATE TABLE IF NOT EXISTS attachments (
    attachment_id INTEGER PRIMARY KEY,
    url           TEXT,
    title         TEXT,
    caption       TEXT,
    alt           TEXT
)
"""


def clean(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    conn = sqlite3.connect(DB_FILE)
    conn.execute(CREATE_SQL)
    conn.commit()

    total = 0
    for path in sorted(glob.glob(str(BASE / "export_galileo*.xml"))):
        print(f"Parsing {Path(path).name}")
        root = ET.parse(s1.open_sanitized_xml(path)).getroot()
        rows = []
        for item in root.iter("item"):
            if s1.get_text(item, "wp:post_type") != "attachment":
                continue
            att_id = s1.get_text(item, "wp:post_id")
            if not att_id:
                continue
            alt = ""
            for pm in item.findall("wp:postmeta", s1.NAMESPACES):
                if s1.get_text(pm, "wp:meta_key") == "_wp_attachment_image_alt":
                    alt = clean(s1.get_text(pm, "wp:meta_value"))
                    break
            rows.append((
                int(att_id),
                s1.get_text(item, "wp:attachment_url"),
                clean(s1.get_text(item, "title")),
                clean(s1.get_text(item, "excerpt:encoded")),
                alt,
            ))
        with conn:
            conn.executemany(
                "INSERT OR REPLACE INTO attachments "
                "(attachment_id, url, title, caption, alt) VALUES (?, ?, ?, ?, ?)", rows)
        total += len(rows)
        print(f"  attachment letti: {len(rows)}")

    with conn:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_attachments_url ON attachments(url)")

    n = conn.execute("SELECT COUNT(*) FROM attachments").fetchone()[0]
    no_url = conn.execute(
        "SELECT COUNT(*) FROM attachments WHERE url IS NULL OR url = ''").fetchone()[0]
    with_alt = conn.execute(
        "SELECT COUNT(*) FROM attachments WHERE alt != ''").fetchone()[0]
    with_cap = conn.execute(
        "SELECT COUNT(*) FROM attachments WHERE caption != ''").fetchone()[0]
    print(f"\nattachment letti dagli XML: {total} | righe uniche in attachments: {n}")
    print(f"senza URL: {no_url} | con alt: {with_alt} | con caption: {with_cap}")

    # copertura thumbnail
    def coverage(where: str, params=()):
        rows = conn.execute(
            f"SELECT a.wp_id, a.thumbnail_id, x.url FROM articles a "
            f"LEFT JOIN attachments x ON x.attachment_id = CAST(a.thumbnail_id AS INTEGER) "
            f"WHERE a.is_deleted = 0 AND a.thumbnail_id != '' {where}", params).fetchall()
        return rows

    import json
    skip = {x["wp_id"] for x in json.loads((BASE / "skip_wp_ids.json").read_text(encoding="utf-8"))}

    allr = coverage("")
    found = [r for r in allr if r[2]]
    print(f"\nthumbnail_id totali (articoli attivi): {len(allr)} "
          f"({len({r[1] for r in allr})} id distinti)")
    print(f"  con URL in attachments: {len(found)} | senza URL: {len(allr) - len(found)}")
    missing = sorted((r[1], r[0]) for r in allr if not r[2])
    for tid, wp in missing[:25]:
        print(f"    mancante: thumbnail_id={tid} (articolo {wp})")
    if len(missing) > 25:
        print(f"    ... altri {len(missing) - 25}")

    new = [r for r in coverage("AND a.pub_date >= '2025-01-01'") if r[0] not in skip]
    all_new = conn.execute(
        "SELECT wp_id, thumbnail_id FROM articles WHERE is_deleted = 0 "
        "AND pub_date >= '2025-01-01'").fetchall()
    all_new = [r for r in all_new if r[0] not in skip]
    nf = [r for r in new if r[2]]
    print(f"\nArticoli >= 2025-01-01 non in skip_wp_ids.json: {len(all_new)}")
    print(f"  con thumbnail_id valorizzato: {len(new)} | con URL: {len(nf)} | "
          f"senza URL: {len(new) - len(nf)}")
    print(f"  senza thumbnail_id: {len(all_new) - len(new)}")
    for r in new:
        if not r[2]:
            print(f"    mancante: thumbnail_id={r[1]} (articolo {r[0]})")

    print("\nPRAGMA integrity_check:", conn.execute("PRAGMA integrity_check").fetchone()[0])
    conn.close()


if __name__ == "__main__":
    main()
