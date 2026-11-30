"""Importa proposta_197_manuali.csv in article_overrides replicando step2_gui.py.

Categoria:  INSERT OR REPLACE article_overrides (wp_id, categoria, 0)
Cestino:    INSERT OR REPLACE article_overrides (wp_id, '🗑️ CESTINA', 1)
            + UPDATE articles SET is_deleted = 1
"""
import csv
import sqlite3
from pathlib import Path

BASE = Path(__file__).parent
DB = BASE / "galileo_archive.db"
CSV_PATH = BASE / "proposta_197_manuali.csv"

CATEGORIES = {
    "Corpo e Mente", "Pianeta e Animali", "Noi Umani",
    "Spazio ed Esplorazione", "Materia e Numeri", "Futuri",
}
TRASH_OPTION = "🗑️ CESTINA"

with open(CSV_PATH, newline="", encoding="utf-8-sig") as f:
    rows = list(csv.DictReader(f))
assert len(rows) == 197, len(rows)

conn = sqlite3.connect(DB)
saved = deleted = 0
for r in rows:
    wp_id = int(r["wp_id"])
    action = r["proposed_action"].strip()
    if action == "CESTINA":
        conn.execute(
            "INSERT OR REPLACE INTO article_overrides (wp_id, target_category, is_deleted) VALUES (?, ?, 1)",
            (wp_id, TRASH_OPTION),
        )
        conn.execute("UPDATE articles SET is_deleted = 1 WHERE wp_id = ?", (wp_id,))
        deleted += 1
    elif action in CATEGORIES:
        conn.execute(
            "INSERT OR REPLACE INTO article_overrides (wp_id, target_category, is_deleted) VALUES (?, ?, 0)",
            (wp_id, action),
        )
        saved += 1
    else:
        raise ValueError(f"azione non valida per {wp_id}: {action!r}")
conn.commit()
print(f"categorizzati: {saved}, cestinati: {deleted}")

print("integrity_check:", conn.execute("PRAGMA integrity_check").fetchone()[0])
print("attivi totali:", conn.execute("SELECT COUNT(*) FROM articles WHERE is_deleted=0").fetchone()[0])
print("attivi senza override:", conn.execute(
    "SELECT COUNT(*) FROM articles WHERE is_deleted=0 AND wp_id NOT IN (SELECT wp_id FROM article_overrides)"
).fetchone()[0])
print("distribuzione categorie (articoli attivi):")
for cat, n in conn.execute(
    """SELECT o.target_category, COUNT(*) FROM articles a
       JOIN article_overrides o ON a.wp_id = o.wp_id
       WHERE a.is_deleted = 0 GROUP BY o.target_category ORDER BY 2 DESC"""
):
    print(f"  {cat}: {n}")
conn.close()
