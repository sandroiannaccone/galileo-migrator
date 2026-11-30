#!/usr/bin/env python3
"""Allinea i tag già presenti su Sanity al vocabolario dei 182 canonici.

  (default) --dry-run  calcola e stampa il piano, senza scrivere nulla.
  --execute            1) backup completo (sanity_tags_backup.json)
                       2) title minuscolo sui tag canonici con maiuscole
                       3) rimappa/rimuove/deduplica le reference nei post (e drafts.*)
                       4) elimina i tag non canonici
                       5) verifica finale.

Usa sanity_entities_map.json, tag_map (galileo_archive.db, mode=ro) e il .env.
"""

import argparse
import json
import secrets
import sys
from datetime import datetime, timezone
from pathlib import Path

import sync_sanity_entities as s

BASE = Path(__file__).resolve().parent
MAP_FILE = BASE / "sanity_entities_map.json"
BACKUP_FILE = BASE / "sanity_tags_backup.json"
OUT_OF_MAP_OK = {"bambino", "droga", "pensiero"}  # fuori tag_map: da rimuovere
POST_BATCH = 20

# Post che resterebbero con 0 tag dopo la pulizia -> tag canonico di ripiego.
# Chiave: _id del post pubblicato (senza prefisso drafts.).
FALLBACK_TAGS: dict[str, str] = {
    # "droga" + "ketamina" rimossi: articolo sulla dissociazione indotta dalla ketamina
    "d63e467a-8837-47fc-9b1c-4ae9b8b593d8": "neuroscienze",
}


def base_id(doc_id: str) -> str:
    return doc_id.removeprefix("drafts.")


def plan(sanity: s.Sanity):
    entities = json.loads(MAP_FILE.read_text(encoding="utf-8"))
    canon_ids: dict[str, str] = entities["tags"]  # title canonico -> _id
    canon_by_id = {v: k for k, v in canon_ids.items()}

    conn = s.open_db_readonly()
    try:
        tag_map = {s.norm_key(a): b for a, b in conn.execute(
            "SELECT old_tag, new_tag FROM tag_map")}
    finally:
        conn.close()

    tags = sanity.query('*[_type == "tag"]')
    posts = sanity.query('*[_type == "post"]')

    retitle, obsolete = [], []  # obsolete: (doc, action) action = new canonical title | None
    for t in tags:
        key = s.norm_key(t.get("title", ""))
        if key in canon_ids:
            if t["_id"] != canon_ids[key]:
                raise SystemExit(f"Tag canonico '{key}' ha _id {t['_id']} != mappa {canon_ids[key]}")
            if t["title"] != key:
                retitle.append(t)
        else:
            new = tag_map.get(key)
            if new is None:
                if key not in OUT_OF_MAP_OK:
                    raise SystemExit(f"Tag non canonico '{t['title']}' né in tag_map né tra i 3 attesi.")
                action = None
            elif new == "DROP":
                action = None
            else:
                if new not in canon_ids:
                    raise SystemExit(f"new_tag '{new}' (da '{t['title']}') non è nella mappa canonica.")
                action = new
            obsolete.append((t, action))

    obsolete_action = {t["_id"]: (t, a) for t, a in obsolete}

    post_patches, zero_report, fallback_used = [], [], []
    for p in posts:
        old = p.get("tags") or []
        new, seen, touched = [], set(), False
        for item in old:
            ref = item.get("_ref")
            if ref in obsolete_action:
                touched = True
                action = obsolete_action[ref][1]
                if action is None:
                    continue
                ref = canon_ids[action]
                item = {**item, "_ref": ref}
            if ref in seen:
                touched = True
                continue
            seen.add(ref)
            new.append(item)
        if not touched:
            continue
        if not new:
            fb = FALLBACK_TAGS.get(base_id(p["_id"]))
            zero_report.append(p)
            if fb:
                if fb not in canon_ids:
                    raise SystemExit(f"Fallback '{fb}' non è un tag canonico.")
                new.append({"_key": secrets.token_hex(6), "_ref": canon_ids[fb], "_type": "reference"})
                fallback_used.append((p, fb))
        post_patches.append((p, old, new))
    return canon_ids, canon_by_id, retitle, obsolete, post_patches, zero_report, fallback_used


def describe(canon_by_id, obsolete_action, refs):
    return [obsolete_action.get(r, (None, None))[0]["title"] if r in obsolete_action
            else canon_by_id.get(r, r) for r in refs]


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--execute", action="store_true")
    args = ap.parse_args()

    project, dataset, token = s.load_config()
    sanity = s.Sanity(project, dataset, token)
    print(f"Sanity {project}/{dataset} — modalità {'EXECUTE' if args.execute else 'DRY-RUN'}")

    canon_ids, canon_by_id, retitle, obsolete, patches, zero, fb_used = plan(sanity)
    obs_action = {t["_id"]: (t, a) for t, a in obsolete}

    print(f"\nTag canonici da rendere minuscoli: {[t['title'] for t in retitle]}")
    print(f"Tag non canonici da eliminare: {len(obsolete)}")
    print(f"Post (inclusi drafts.*) da aggiornare: {len(patches)}")
    for p, old, new in patches:
        o = describe(canon_by_id, obs_action, [i["_ref"] for i in old])
        n = [canon_by_id.get(i["_ref"], i["_ref"]) for i in new]
        print(f"  {p['_id']} | {p.get('title', '')[:60]}\n      {o}  ->  {n}")
    if zero:
        print("\nPOST CHE RESTEREBBERO SENZA TAG:")
        for p in zero:
            fb = dict((q["_id"], f) for q, f in fb_used).get(p["_id"])
            print(f"  {p['_id']} | {p.get('title')}  -> ripiego: {fb or 'NON DEFINITO'}")
        if any(base_id(p["_id"]) not in FALLBACK_TAGS for p in zero):
            print("\nDefinire FALLBACK_TAGS per i post indicati prima di procedere.")
            if args.execute:
                raise SystemExit("Esecuzione annullata.")

    if not args.execute:
        print("\nDRY-RUN: nessuna mutation inviata, nessun file scritto.")
        return

    # 1) backup completo
    backup = {
        "meta": {"dataset": dataset, "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds")},
        "tags": sanity.query('*[_type == "tag"] | order(_id asc)'),
        "posts": sanity.query('*[_type == "post"] | order(_id asc)'),
    }
    BACKUP_FILE.write_text(json.dumps(backup, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nBackup: {BACKUP_FILE.name} ({len(backup['tags'])} tag, {len(backup['posts'])} post)")

    # 2) title minuscolo
    muts = [{"patch": {"id": t["_id"], "ifRevisionID": t["_rev"],
                       "set": {"title": t["title"].lower()}}} for t in retitle]
    if muts:
        sanity.mutate(muts)
        print(f"Title minuscolo: {len(muts)} tag aggiornati")

    # 3) post
    pm = [{"patch": {"id": p["_id"], "ifRevisionID": p["_rev"], "set": {"tags": new}}}
          for p, _, new in patches]
    for i in range(0, len(pm), POST_BATCH):
        sanity.mutate(pm[i:i + POST_BATCH])
    print(f"Post aggiornati: {len(pm)}")

    # 4) delete: solo se nessun documento li referenzia più
    ids = [t["_id"] for t, _ in obsolete]
    still = sanity.query('*[_id in $ids]{_id, "n": count(*[references(^._id)])}'.replace(
        "$ids", json.dumps(ids)))
    blocked = [x for x in still if x["n"]]
    if blocked:
        raise SystemExit(f"Tag ancora referenziati, eliminazione annullata: {blocked}")
    sanity.mutate([{"delete": {"id": i}} for i in ids])
    print(f"Tag eliminati: {len(ids)}")

    # 5) verifica finale
    verify(sanity, canon_ids)


def verify(sanity: s.Sanity, canon_ids: dict[str, str]) -> None:
    print("\n=== VERIFICA FINALE ===")
    tags = sanity.query('*[_type == "tag"]{_id, title}')
    n_pub = [t for t in tags if not t["_id"].startswith("drafts.")]
    non_lower = [t["title"] for t in tags if t["title"] != t["title"].lower()]
    orphans = [t["title"] for t in tags if t["title"].lower() not in canon_ids
               or canon_ids[t["title"].lower()] != t["_id"]]
    print(f"Documenti tag su Sanity: {len(tags)} (pubblicati {len(n_pub)}) — attesi 182")
    print(f"Tag con maiuscole: {len(non_lower)} {non_lower}")
    print(f"Tag non canonici/orfani: {len(orphans)} {orphans}")
    existing = {t["_id"] for t in tags}
    posts = sanity.query('*[_type == "post"]{_id, title, "tags": tags[]{_ref}}')
    dangling = [(p["_id"], r["_ref"]) for p in posts for r in (p["tags"] or [])
                if r["_ref"] not in existing]
    non_canon_refs = [(p["_id"], r["_ref"]) for p in posts for r in (p["tags"] or [])
                      if r["_ref"] not in set(canon_ids.values())]
    deref_missing = sanity.query('count(*[_type == "post" && count(tags[!defined(@->_id)]) > 0])')
    dups = [p["_id"] for p in posts
            if len({r["_ref"] for r in (p["tags"] or [])}) != len(p["tags"] or [])]
    empty = [p["_id"] for p in posts if not p["tags"]]
    print(f"Post controllati (inclusi drafts.*): {len(posts)}")
    print(f"Reference a _id inesistenti: {len(dangling)} {dangling} | via GROQ deref: {deref_missing}")
    print(f"Reference a tag non canonici: {len(non_canon_refs)}")
    print(f"Post con reference duplicate: {len(dups)} | post senza tag: {len(empty)}")
    ok = (len(tags) == 182 and not non_lower and not orphans and not dangling
          and not deref_missing and not non_canon_refs and not dups)
    print("ESITO:", "OK" if ok else "ATTENZIONE: controlli non superati")


if __name__ == "__main__":
    main()
