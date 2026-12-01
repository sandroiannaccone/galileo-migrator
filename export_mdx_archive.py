#!/usr/bin/env python3
"""Esporta l'archivio storico WordPress (pub_date < 2025-01-01, esclusi skip_wp_ids.json) come file
Markdown in ../galileo-mvp/src/content/archivio/{YYYY}/{slug}.md.

Modalità:
  --dry-run   (default) elabora tutto in memoria e stampa il report, senza scrivere file.
  --execute   scrive i file .md (non sovrascrive i file esistenti, salvo --overwrite).
  --overwrite sovrascrive i file già presenti.
  --wp-ids 1,2,3  restringe il perimetro a quei wp_id.
  --pilot     set fisso di ~25 articoli rappresentativi di varie epoche.

Riusa la pipeline di export_sanity_posts.py (Converter HTML -> blocchi, credits, "Leggi anche",
parser schede libro, mappature autori/categorie/tag) e rende i blocchi come HTML dentro file .md
(un blocco per riga, separati da riga vuota: nessun escaping Markdown da gestire).

Frontmatter conforme a ../galileo-mvp/src/content/config.ts (collection `archivio`).
"""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

from bs4 import BeautifulSoup, Comment, NavigableString, Tag

import export_sanity_posts as e
import sync_sanity_entities as s

BASE = Path(__file__).resolve().parent
OUT_DIR = (BASE.parent / "galileo-mvp" / "src" / "content" / "archivio").resolve()
CUTOFF = "2025-01-01"
REDAZIONE = "Redazione di Galileo"
COLLISIONS_FILE = BASE / "archivio_slug_collisions.json"

MOJIBAKE_WP_IDS = [27842, 27843, 27844, 27856, 34020]

PILOT_IDS = [
    25684,  # 1996
    33358,  # 2003
    27842, 27843, 27844, 27856, 34020,  # mojibake 2004
    36262,  # 2009
    65613,  # 2016
    109635,  # 2020
    114886, 118424,  # 2021
    68782, 98779, 105274, 108274, 128497,  # "Leggi anche" A/B/D/F
    25168, 28034, 29160, 69794, 69862,  # schede libro (<p>+<br>, "Il libro", 3 <p>, img+scheda)
    114656, 122566,  # credits Unsplash
]


# ----------------------------------------------------------------------------- utilità
def esc(text: str) -> str:
    return html.escape(text or "", quote=False)


def esc_attr(text: str) -> str:
    return html.escape(text or "", quote=True)


def yq(text: str) -> str:
    """Stringa YAML double-quoted (JSON è YAML valido)."""
    text = re.sub(r"[\u2028\u2029\x85]", " ", text or "")
    return json.dumps(text, ensure_ascii=False)


_HOST_LABEL = re.compile(r"^[a-z0-9_](?:[a-z0-9_-]*[a-z0-9_])?$", re.I)
_TRAIL_JUNK = re.compile(r"(?:%20|%09|%0a|%0d|%c2%a0|[\s.,;:!?)\]}>'\"\u201d\u2019\u00bb])+$", re.I)


def valid_url(url: str | None) -> str | None:
    """URL http(s) accettato da WHATWG new URL() / z.string().url(): schema, host (label DNS, IDNA), porta
    e percent-encoding rigorosi. Se non recuperabile -> None (il campo opzionale va omesso)."""
    u = (url or "").replace("\u00a0", " ").strip().strip("<>\"'")
    if not u:
        return None
    if u.startswith("//"):
        u = "https:" + u
    if not re.match(r"^https?://", u, re.I):
        return None
    # punteggiatura/spazi spurii in coda (anche gia' percent-encoded)
    u = _TRAIL_JUNK.sub("", u)
    m = re.match(r"^(https?)://([^/?#]*)(.*)$", u, re.I | re.S)
    if not m:
        return None
    scheme, auth, rest = m.group(1).lower(), m.group(2), m.group(3)
    if "@" in auth:
        userinfo, _, hostport = auth.rpartition("@")
        userinfo = quote(userinfo, safe="%:-._~!$&'()*+,;=") + "@"
    else:
        userinfo, hostport = "", auth
    pm = re.match(r"^(.*?)(?::(\d*))?$", hostport)
    host, port = pm.group(1), pm.group(2) or ""
    host = host.rstrip(".")
    if not host or re.search(r"[\s%/\\<>\"^`{|}\x00-\x1f\x7f,;()\[\]]", host):
        return None
    try:
        host = host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None
    labels = host.split(".")
    if len(labels) < 2 or len(host) > 253 or not all(len(x) <= 63 and _HOST_LABEL.match(x) for x in labels):
        return None
    if not re.search(r"[a-z]", labels[-1]) and not re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", host):
        return None
    if port:
        if int(port) > 65535:
            return None
        port = ":" + str(int(port))
    rest = quote(rest, safe=":/?#[]@!$&'()*+,;=%-._~")
    rest = re.sub(r"%(?![0-9A-Fa-f]{2})", "%25", rest)
    return f"{scheme}://{userinfo}{host}{port}{rest}"


# ----------------------------------------------------------------------------- mojibake
_CONT = ("[\u0080-\u00bf\u20ac\u201a\u0192\u201e\u2026\u2020\u2021\u02c6\u2030\u0160\u2039\u0152\u017d"
         "\u2018\u2019\u201c\u201d\u2022\u2013\u2014\u02dc\u2122\u0161\u203a\u0153\u017e\u0178]")
MOJI_RUN = re.compile(rf"[\u00c2-\u00df]{_CONT}|[\u00e0-\u00ef]{_CONT}{{2}}|[\u00f0-\u00f4]{_CONT}{{3}}")


def _to_bytes(run: str) -> bytes | None:
    out = bytearray()
    for ch in run:
        try:
            out += ch.encode("cp1252")
        except UnicodeEncodeError:
            if ord(ch) < 256:
                out += ch.encode("latin-1")
            else:
                return None
    return bytes(out)


def fix_mojibake(text: str) -> tuple[str, int]:
    """Ripara UTF-8 letto come cp1252/latin-1 ('Ã¨' -> 'è', 'â€™' -> '’'). -> (testo, n. sostituzioni)."""
    if not text:
        return text, 0
    n = 0

    def repl(m: re.Match) -> str:
        nonlocal n
        b = _to_bytes(m.group(0))
        if b is None:
            return m.group(0)
        try:
            fixed = b.decode("utf-8")
        except UnicodeDecodeError:
            return m.group(0)
        n += 1
        return fixed

    return MOJI_RUN.sub(repl, text), n


def has_mojibake(text: str) -> bool:
    return bool(re.search(r"Ã[\u0080-\u00bf]|â€|Ã\w", text or ""))


# ----------------------------------------------------------------------------- slug
RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
SLUG_OK = re.compile(r"^[a-z0-9][a-z0-9_-]*$")  # file-safe; i doppi trattini dei vecchi slug WP restano (URL invariati)


def normalize_slug(slug: str, wp_id: int) -> str:
    raw = unquote((slug or "").strip())
    if SLUG_OK.match(raw) and raw not in RESERVED:
        return raw
    t = unicodedata.normalize("NFKD", raw.replace("’", "'")).encode("ascii", "ignore").decode("ascii").lower()
    t = re.sub(r"[^a-z0-9]+", "-", t).strip("-")
    if not t:
        t = f"articolo-{wp_id}"
    if t in RESERVED:
        t = f"{t}-{wp_id}"
    return t


def compute_slugs(conn, rows, skip: list[dict]) -> tuple[dict[int, str], list[dict], set[str]]:
    """Slug finale per ogni articolo d'archivio + elenco collisioni risolte."""
    redirects = json.loads((BASE / "redirects_manual.json").read_text(encoding="utf-8"))
    skip_wp = {x["wp_id"] for x in skip}
    sanity: dict[str, str] = {}
    for r in conn.execute("SELECT wp_id, slug FROM articles WHERE is_deleted = 0 AND pub_date >= ?", (CUTOFF,)):
        if r["wp_id"] not in skip_wp and r["slug"]:
            sanity.setdefault(r["slug"].lower(), f"Sanity (>=2025) wp_id {r['wp_id']}")
    for x in skip:
        sanity.setdefault(x["sanity_slug"].lower(), f"Sanity (skip) wp_id {x['wp_id']}")
        sanity.setdefault(x["wp_slug"].lower(), f"redirect skip wp_id {x['wp_id']}")
    for x in redirects:
        sanity.setdefault(x["sanity_slug"].lower(), f"Sanity (redirect) wp_id {x['wp_id']}")
        sanity.setdefault(x["wp_slug"].lower(), f"redirect manuale wp_id {x['wp_id']}")
    used: dict[str, str] = {}
    out: dict[int, str] = {}
    collisions: list[dict] = []
    for r in rows:  # già ordinate per pub_date, wp_id
        wp = r["wp_id"]
        base = normalize_slug(r["slug"], wp)
        why = None
        if base.lower() in sanity:
            why = f"collisione con {sanity[base.lower()]}"
        elif base.lower() in used:
            why = f"collisione interna con {used[base.lower()]}"
        final = base
        if why:
            final = f"{base}-{wp}"
            n = 2
            while final.lower() in sanity or final.lower() in used:
                final = f"{base}-{wp}-{n}"
                n += 1
        elif base != (r["slug"] or ""):
            collisions.append({"wp_id": wp, "slug": r["slug"], "final": base, "motivo": "slug normalizzato"})
        if why:
            collisions.append({"wp_id": wp, "slug": r["slug"], "final": final, "motivo": why})
        used[final.lower()] = f"archivio wp_id {wp}"
        out[wp] = final
    return out, collisions, set(sanity)


# ----------------------------------------------------------------------------- resolver link interni
class ArchiveResolver:
    """Come export_sanity_posts.LinkResolver, ma restituisce sempre dati custom (kind='mdx') con URL
    /articoli/{slug finale}, valido sia per l'archivio sia per i post Sanity."""

    def __init__(self, conn, att, mp, slug_map: dict[int, str], skip: list[dict]):
        self.att, self.mp, self.slug_map = att, mp, slug_map
        conn.row_factory = __import__("sqlite3").Row
        self.db: dict[str, object] = {}
        for r in conn.execute("SELECT wp_id, slug, title, pub_date, categories, thumbnail_id, is_deleted FROM articles"):
            cur = self.db.get(r["slug"])
            if cur is None or (cur["is_deleted"] and not r["is_deleted"]):
                self.db[r["slug"]] = r
        self.skip_by_wp_slug = {x["wp_slug"]: x for x in skip}
        self.skip_wp = {x["wp_id"] for x in skip}
        red = json.loads((BASE / "redirects_manual.json").read_text(encoding="utf-8"))
        self.redir = {x["wp_slug"]: x["sanity_slug"] for x in red}
        self.stats: Counter = Counter()

    slug_of = staticmethod(e.LinkResolver.slug_of)

    def lookup(self, href: str):
        """-> (final_slug, row, title) oppure (None, motivo, None)."""
        slug = self.slug_of(href)
        if not slug:
            return None, "link-non-articolo", None
        row = self.db.get(slug)
        if slug in self.redir:
            sk = self.skip_by_wp_slug.get(slug)
            title = sk["title"] if sk else (row["title"] if row else "")
            return self.redir[slug], row, title
        if slug in self.skip_by_wp_slug:
            sk = self.skip_by_wp_slug[slug]
            return sk["sanity_slug"], row, sk["title"]
        if row is None:
            return None, "slug-assente-nel-db", None
        if row["is_deleted"]:
            return None, "articolo-eliminato", None
        if row["wp_id"] in self.skip_wp:
            return None, "skip-senza-slug-sanity", None
        if row["pub_date"] >= CUTOFF:
            return row["slug"], row, row["title"]
        if row["wp_id"] not in self.slug_map:
            return None, "archivio-non-esportato", None
        return self.slug_map[row["wp_id"]], row, row["title"]

    def internal_url(self, href: str) -> str | None:
        final, _, _ = self.lookup(href)
        if not final:
            return None
        frag = ""
        if "#" in href:
            frag = "#" + href.split("#", 1)[1]
        return f"/articoli/{final}{frag}"

    def resolve(self, href: str, cur_wp: int, cur_pub: str):
        final, row, title = self.lookup(href)
        if not final:
            return None, row
        if row is not None and not isinstance(row, str) and row["wp_id"] == cur_wp:
            return None, "self-link"
        img = None
        kicker = None
        if row is not None and not isinstance(row, str):
            tid = (row["thumbnail_id"] or "").strip()
            if tid.isdigit() and int(tid) in self.att and self.att[int(tid)]["url"]:
                img = valid_url(self.att[int(tid)]["url"])
            kicker = self.mp.category(row)[0]
        return {"kind": "mdx", "title": e.clean_text(html.unescape(title or "")), "url": f"/articoli/{final}",
                "kicker": kicker, "image": img}, "ok"


# ----------------------------------------------------------------------------- recensioni (schede in <p>)
CLUE = re.compile(r"(\b(?:19|20)\d\d\b|\bpp?\.?\s*\d|\bpagine\b|€|\beuro\b|\blire\b|\blit\.|\bL\.\s*\d|ISBN|"
                  r"\bedizioni\b|\beditore\b|\bpress\b)", re.I)
LIBRO_HEAD = re.compile(r"^\W*(il libro|la scheda|scheda del libro|scheda)\W*$", re.I)
ORDER_LINK = re.compile(r"^\W*(ordina|acquista|compra)\b", re.I)
BLOCK_NAMES = {"p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "ul", "ol", "blockquote", "figure",
               "section", "table", "tr"}


def raw_lines(content: str) -> list[dict]:
    """Righe 'visive' del contenuto grezzo: {'text','bold','imgs','href'}. <br>, blocchi e (solo a livello
    radice, dove wpautop li trasforma in <br>) gli a-capo separano le righe."""
    text = re.sub(r"<!--.*?-->", "", content or "", flags=re.S)
    soup = BeautifulSoup(text, "html.parser")
    lines: list[dict] = []
    cur: list[tuple[str, bool]] = []
    pend_imgs: list[Tag] = []
    cur_href: list[str] = []

    def flush() -> None:
        nonlocal cur, pend_imgs, cur_href
        txt = e.clean_text("".join(t for t, _ in cur))
        if txt:
            nonblank = [b for t, b in cur if t.strip()]
            lines.append({"text": txt, "bold": bool(nonblank) and all(nonblank), "imgs": pend_imgs,
                          "href": cur_href[0] if cur_href else ""})
            pend_imgs, cur_href = [], []
        cur = []

    def walk(node, bold: bool, top: bool) -> None:
        if isinstance(node, Comment):
            return
        if isinstance(node, NavigableString):
            parts = str(node).split("\n") if top else [str(node)]
            for i, part in enumerate(parts):
                if i > 0:
                    flush()
                cur.append((part, bold))
            return
        if not isinstance(node, Tag):
            return
        name = node.name.lower()
        if name == "br":
            flush()
        elif name in BLOCK_NAMES:
            flush()
            for ch in node.children:
                walk(ch, bold, False)
            flush()
        elif name in ("strong", "b"):
            for ch in node.children:
                walk(ch, True, top)
        elif name in ("em", "i", "span") and top:
            for ch in node.children:
                walk(ch, bold, top)
        elif name == "img":
            pend_imgs.append(node)
        elif name in ("script", "style"):
            return
        else:
            if name == "a" and node.get("href"):
                cur_href.append(node["href"])
            for ch in node.children:
                walk(ch, bold, False)

    for ch in list(soup.children):
        walk(ch, False, True)
    flush()
    return lines


def _publisher(info: str) -> str:
    best = None
    for pat, canon in e.PUBLISHERS:
        for m in re.finditer(r"\b(?:%s)\b" % pat, info, re.I):
            if best is None or m.start() < best[0]:
                best = (m.start(), canon)
    if best:
        return best[1]
    first = re.split(r"[,;]\s*(?:19|20)\d\d|\s(?:19|20)\d\d\b|(?<=\D)(?:19|20)\d\d\b|,\s*pp?\b|;|\bpp?\.?\s*\d", info, maxsplit=1)[0]
    first = first.split(",")[0]  # "Mondadori, Milano" / "Feltrinelli, maggio" -> solo l'editore
    first = re.sub(r"^\s*di\s+(?=[A-Z])", "Di ", first.strip())
    first = first.strip(" ,;-–.")
    return first if 2 <= len(first) <= 80 else ""


def parse_text_card(lines: list[dict], i: int) -> dict | None:
    """Scheda a partire da lines[i]: autore / titolo (in grassetto) / righe editore-anno-pagine-prezzo."""
    if i + 2 >= len(lines):
        return None
    a, t = lines[i], lines[i + 1]
    author = a["text"]
    if a["bold"] or len(author) > 110 or len(author.split()) > 12 or re.search(r"[\d:]", author):
        return None
    if re.match(r"(?i)^(leggi|il libro|la scheda|ordina|credits?|foto)\b", author):
        return None
    if not t["bold"] or not 2 <= len(t["text"]) <= 250:
        return None
    info = [lines[i + 2]]
    if info[0]["bold"] or not CLUE.search(info[0]["text"]) or len(info[0]["text"]) > 200:
        return None
    j = i + 3
    while j < len(lines) and len(info) < 3 and not lines[j]["bold"] and len(lines[j]["text"]) <= 80 \
            and CLUE.search(lines[j]["text"]) and not re.match(r"(?i)^(prefazione|introduzione|traduzione)", lines[j]["text"]):
        info.append(lines[j])
        j += 1
    info_text = " ".join(x["text"] for x in info)
    if re.search(r"\b\d+\s*(?:min|minuti)\b|\bregia\b|\bfilm\b|\bdvd\b|\bcd\b|\bdocumentario\b", info_text, re.I):
        return None  # scheda di un film/DVD, non di un libro
    author = author.strip(" ,;")
    return {"author": author, "title": t["text"].strip(" ,-–."), "publisher": _publisher(info_text),
            "texts": [author, t["text"], *[x["text"] for x in info]], "n": j - i,
            "cover_img": next((im for im in a["imgs"]), None), "order_href": ""}


def find_text_card(lines: list[dict]) -> tuple[dict | None, str, str]:
    """-> (card, origine, note). Ambiguo (più schede diverse) => (None, '', 'ambigua')."""
    found: list[tuple[int, dict, str]] = []
    for i in range(0, min(6, len(lines))):
        c = parse_text_card(lines, i)
        if c:
            found.append((i, c, "inizio"))
            break
    for k, ln in enumerate(lines):
        if LIBRO_HEAD.match(ln["text"]):
            for i in (k + 1, k + 2):
                c = parse_text_card(lines, i)
                if c:
                    if not any(f[0] == i for f in found):
                        found.append((i, c, "il-libro"))
                    break
    if not found:
        return None, "", ""
    if len(found) > 1:
        return None, "", "ambigua"
    i, c, origin = found[0]
    nxt = i + c["n"]
    if nxt < len(lines):
        if ORDER_LINK.match(lines[nxt]["text"]) and lines[nxt]["href"]:
            c["order_href"] = lines[nxt]["href"]
            nxt += 1
        if parse_text_card(lines, nxt):  # due schede consecutive: ambiguo
            return None, "", "ambigua"
    c["order_line_after"] = nxt > i + c["n"]
    return c, origin, ""


def trim_block_prefix(b: dict, need: int) -> dict | None:
    """Toglie dall'inizio del blocco i caratteri che 'consumano' `need` caratteri alfanumerici normalizzati."""
    if need <= 0 or b["style"] != "normal":
        return None
    text = e.btext(b)
    got, cut = 0, None
    for idx, ch in enumerate(text):
        got += len(e.norm_alnum(ch))
        if got >= need:
            cut = idx + 1
            break
    if cut is None or got != need:
        return None
    nb = {**b, "children": [dict(sp) for sp in b["children"]]}
    n = cut
    for sp in nb["children"]:
        k = min(n, len(sp["text"]))
        sp["text"] = sp["text"][k:]
        n -= k
    nb["children"] = [sp for sp in nb["children"] if sp["text"]]
    if nb["children"]:
        nb["children"][0]["text"] = nb["children"][0]["text"].lstrip(" ,;.-–")
        nb["children"] = [sp for sp in nb["children"] if sp["text"]]
    used = {m for sp in nb["children"] for m in sp["marks"]}
    nb["markDefs"] = [d for d in nb["markDefs"] if d["_key"] in used]
    return nb if nb["children"] else None


def apply_text_card(conv, card: dict, att, origin: str) -> dict | None:
    """Allinea la scheda ai blocchi convertiti e la rimuove. None se non allineabile (corpo intatto)."""
    blocks = conv.blocks
    target = e.norm_alnum(" ".join(card["texts"]))
    if not target:
        return None
    for i in range(len(blocks)):
        acc, j = "", i
        while j < len(blocks) and blocks[j]["_type"] == "block" and len(acc) < len(target):
            acc += e.norm_alnum(e.btext(blocks[j]))
            j += 1
        partial_tail = False
        if acc != target:
            # scheda e testo nello stesso <p> (dopo <br><br>): accetto solo se la scheda è un prefisso esatto
            if not (acc.startswith(target) and j > i):
                continue
            partial_tail = True
        if partial_tail:
            need = len(target) - len(e.norm_alnum("".join(e.btext(blocks[k]) for k in range(i, j - 1))))
            tail = trim_block_prefix(blocks[j - 1], need)
            if tail is None:
                continue
            blocks[j - 1] = tail
            j -= 1  # l'ultimo blocco resta (accorciato)
        lo, hi = i, j  # blocchi [lo, hi)
        cover_url = None
        if card["cover_img"] is not None and lo > 0 and blocks[lo - 1]["_type"] == "imageBlock":
            cover_url = blocks[lo - 1]["image"].get("_sourceUrl")
            lo -= 1
        url = ""
        if card["order_href"] and hi < len(blocks) and blocks[hi]["_type"] == "block" \
                and ORDER_LINK.match(e.btext(blocks[hi])):
            for d in e.link_defs(blocks[hi]).values():
                url = e.clean_url(d["href"])
                break
            hi += 1
        if lo > 0 and blocks[lo - 1]["_type"] == "block" and LIBRO_HEAD.match(e.btext(blocks[lo - 1])):
            lo -= 1
        del blocks[lo:hi]
        return {"card_pos": lo, "bookAuthor": card["author"], "bookTitle": card["title"], "publisher": card["publisher"],
                "url": url, "cover_url": cover_url or "", "flags": [f"scheda-testo-{origin}"],
                "cover_from_attachments": False, "vertical": False, "kind": "testo"}
    return None


BR_RUN = re.compile(r"(?:<br\s*/?>\s*){2,}", re.I)


def normalize_breaks(content: str) -> str:
    """Due o più <br> consecutivi = fine paragrafo. Il Converter spezza i blocchi sui doppi a-capo
    ('\\n\\n'), anche dentro <p>/<div>: i <div> contenitore vengono già resi trasparenti, quindi il
    risultato sono <p> reali di primo livello."""
    return BR_RUN.sub("\n\n", content or "")


def _img_dims(img: Tag) -> tuple[int, int]:
    try:
        return int(img.get("width")), int(img.get("height"))
    except (TypeError, ValueError):
        f = re.search(r"-(\d{2,4})x(\d{2,4})\.(?:jpe?g|png|webp)", img.get("src") or "", re.I)
        return (int(f.group(1)), int(f.group(2))) if f else (0, 0)


def vertical_urls(content: str, att) -> set[str]:
    """URL (come li emette il Converter) delle immagini con height >= 1.2 * width."""
    out = set()
    for img in BeautifulSoup(content or "", "html.parser").find_all("img"):
        w, h = _img_dims(img)
        if w and h >= 1.2 * w:
            url, _ = e.img_source_url(img, att)
            if url:
                out.add(url)
    return out


def promote_cover(blocks: list[dict], review: dict, vert: set[str]) -> bool:
    """Se la recensione non ha copertina: sposta in bookCoverUrl l'unica immagine plausibile del corpo
    (verticale, oppure adiacente alla scheda rimossa) e la toglie dal corpo."""
    cands: dict[int, str] = {}
    for i, b in enumerate(blocks):
        if b["_type"] == "imageBlock" and b["image"].get("_sourceUrl") in vert:
            cands[i] = b["image"]["_sourceUrl"]
    pos = review.get("card_pos")
    if pos is not None:
        for i in (pos - 1, pos):
            if 0 <= i < len(blocks) and blocks[i]["_type"] == "imageBlock":
                cands[i] = blocks[i]["image"].get("_sourceUrl", "")
    cands = {i: u for i, u in cands.items() if u}
    if len(cands) != 1:
        return False
    (i, url), = cands.items()
    review["cover_url"] = url
    del blocks[i]
    return True


FIGURE_RE = re.compile(r"<figure\b[^>]*>(.*?)</figure>", re.S | re.I)
FIGCAP_RE = re.compile(r"<figcaption\b[^>]*>(.*?)</figcaption>", re.S | re.I)


def figures_as_caption(content: str) -> str:
    def f(m):
        inner = m.group(1)
        im = re.search(r"<img\b[^>]*>", inner, re.I)
        cap = FIGCAP_RE.search(inner)
        if not im or not cap:
            return m.group(0)
        return f"[caption]{im.group(0)} {cap.group(1)}[/caption]"
    return FIGURE_RE.sub(f, content or "")


def find_review(content: str, att, had_libri: bool, raw_tags: str):
    """Ordine: [caption]/<figure> con copertina + scheda; poi scheda in <p>/<br> / 3 <p> / "Il libro".
    -> (content, review|None, flags). Per la via testuale il content torna invariato (rimozione sui blocchi)."""
    new_content, rv = e.extract_review(figures_as_caption(content), att, had_libri)
    if rv:
        reliable = rv["bookTitle"] and "autore/titolo-non-separati" not in rv["flags"] and len(rv["bookTitle"]) >= 2
        if reliable:
            rv["kind"] = "caption"
            return new_content, rv, []
        return content, None, ["caption-ambigua"]
    plausible = had_libri or re.search(r"libri|recension", raw_tags or "", re.I)
    if plausible:
        card, origin, note = find_text_card(raw_lines(content))
        if card:
            return content, {"card": card, "origin": origin, "kind": "testo-pending"}, []
        if note:
            return content, None, ["scheda-" + note]
    return content, None, []


# ----------------------------------------------------------------------------- rendering HTML
class Renderer:
    def __init__(self, resolver: ArchiveResolver, wp_id: int):
        self.res = resolver
        self.wp_id = wp_id
        self.stats: Counter = Counter()
        self.warn: list[str] = []

    def href(self, href: str) -> str | None:
        href = (href or "").strip()
        if href.lower().startswith(("mailto:", "tel:")):
            return href
        href = re.sub(r"^https?://(?:%20|\s)*(https?):?//", r"\1://", href, flags=re.I)  # 'http://http//x' -> 'http://x'
        if re.match(r"https?://", href, re.I):
            internal = self.res.internal_url(href)
            if internal:
                self.stats["link_interni_riscritti"] += 1
                return internal
            if re.match(r"https?://(www\.)?galileonet\.it/", href, re.I) and self.res.slug_of(href):
                self.stats["link_interni_non_risolti"] += 1
        u = valid_url(href)
        if not u:
            self.warn.append(f"href scartato: {href[:80]}")
        return u

    @staticmethod
    def _fmt(sp: dict) -> str:
        t = esc(sp["text"])
        if "strong" in sp["marks"]:
            t = f"<strong>{t}</strong>"
        if "em" in sp["marks"]:
            t = f"<em>{t}</em>"
        return t

    def inline(self, b: dict) -> str:
        defs = {d["_key"]: d for d in b["markDefs"]}
        spans = b["children"]
        out, i = [], 0
        while i < len(spans):
            lk = tuple(m for m in spans[i]["marks"] if m in defs)
            j, run = i, []
            while j < len(spans) and tuple(m for m in spans[j]["marks"] if m in defs) == lk:
                run.append(spans[j])
                j += 1
            inner = "".join(self._fmt(sp) for sp in run)
            if lk:
                h = self.href(defs[lk[0]]["href"])
                if h:
                    inner = f'<a href="{esc_attr(h)}">{inner}</a>'
            out.append(inner)
            i = j
        return "".join(out)

    @staticmethod
    def _strip_prefix(b: dict, n: int) -> dict:
        nb = {**b, "children": [dict(sp) for sp in b["children"]]}
        for sp in nb["children"]:
            if n <= 0:
                break
            cut = min(n, len(sp["text"]))
            sp["text"] = sp["text"][cut:]
            n -= cut
        nb["children"] = [sp for sp in nb["children"] if sp["text"]]
        return nb

    def image(self, b: dict) -> str | None:
        url = valid_url(b["image"].get("_sourceUrl"))
        if not url:
            self.warn.append(f"immagine inline scartata (URL non valido): {b['image'].get('_sourceUrl', '')[:80]}")
            return None
        layout = b.get("layout", "standard")
        out = (f'<figure class="portable-image-box image-layout-{layout}"><img src="{esc_attr(url)}" '
               f'alt="{esc_attr(b.get("alt", ""))}" loading="lazy" decoding="async" referrerpolicy="no-referrer" />')
        if b.get("caption"):
            out += f'<figcaption class="image-caption"><span class="caption-text">{esc(b["caption"])}</span></figcaption>'
        self.stats["img_figure"] += 1
        return out + "</figure>"

    def rel_inline(self, b: dict, grouped: bool = False) -> str | None:
        title, url = b.get("customTitle"), b.get("customUrl")
        if not title or not url:
            return None
        label = "" if grouped else '<span class="rel-inline-label">Leggi anche</span>'
        out = (f'<aside class="rel-inline-box"><a href="{esc_attr(url)}" class="rel-inline-link">'
               f'{label}<div class="rel-inline-body">')
        if b.get("customImageUrl"):
            out += (f'<div class="rel-inline-thumb"><img src="{esc_attr(b["customImageUrl"])}" alt="" loading="lazy" '
                    f'referrerpolicy="no-referrer" /></div>')
        out += '<div class="rel-inline-content">'
        if b.get("customKicker"):
            out += f'<span class="rel-inline-kicker">{esc(b["customKicker"])}</span>'
        out += f'<span class="rel-inline-title">{esc(title)}</span></div></div></a></aside>'
        self.stats["rel_inline"] += 1
        return out

    def social(self, b: dict) -> str | None:
        url = valid_url(b.get("url"))
        if not url:
            return None
        m = re.match(r"https?://(?:www\.)?(?:youtube\.com/watch\?(?:.*&)?v=|youtu\.be/)([\w-]+)", url)
        if m:
            src = f"https://www.youtube.com/embed/{m.group(1)}"
        else:
            m = re.match(r"https?://(?:www\.)?vimeo\.com/(\d+)", url)
            src = f"https://player.vimeo.com/video/{m.group(1)}" if m else None
        self.stats["embed"] += 1
        if src:
            return (f'<div class="embed-wrapper"><iframe src="{src}" width="560" height="315" loading="lazy" '
                    f'allowfullscreen style="max-width:100%;border:0"></iframe></div>')
        return f'<p><a href="{esc_attr(url)}">{esc(url)}</a></p>'

    @staticmethod
    def html_embed(b: dict) -> str | None:
        code = re.sub(r"\n\s*\n+", "\n", (b.get("code") or "").strip())
        return f'<div class="embed-wrapper">{code}</div>' if code else None

    def render(self, blocks: list[dict]) -> str:
        parts: list[str] = []
        i, n = 0, len(blocks)
        while i < n:
            b = blocks[i]
            t = b["_type"]
            if t == "block":
                text = e.btext(b)
                if b["style"] == "normal" and text.startswith("• "):
                    items = []
                    while i < n and blocks[i]["_type"] == "block" and blocks[i]["style"] == "normal" \
                            and e.btext(blocks[i]).startswith("• "):
                        items.append(f"<li>{self.inline(self._strip_prefix(blocks[i], 2))}</li>")
                        i += 1
                    parts.append("<ul>" + "".join(items) + "</ul>")
                    self.stats["liste"] += 1
                    continue
                m = re.match(r"^(\d+)\. ", text)
                if b["style"] == "normal" and m and m.group(1) == "1":
                    j, items, expect = i, [], 1
                    while j < n and blocks[j]["_type"] == "block" and blocks[j]["style"] == "normal":
                        mm = re.match(r"^(\d+)\. ", e.btext(blocks[j]))
                        if not mm or int(mm.group(1)) != expect:
                            break
                        items.append(f"<li>{self.inline(self._strip_prefix(blocks[j], len(mm.group(0))))}</li>")
                        expect += 1
                        j += 1
                    if len(items) >= 2:
                        parts.append("<ol>" + "".join(items) + "</ol>")
                        self.stats["liste"] += 1
                        i = j
                        continue
                inner = self.inline(b)
                if inner.strip():
                    if b["style"] == "h2":
                        parts.append(f"<h2>{inner}</h2>")
                    elif b["style"] == "blockquote":
                        parts.append(f"<blockquote><p>{inner}</p></blockquote>")
                    else:
                        parts.append(f"<p>{inner}</p>")
            elif t == "imageBlock":
                h = self.image(b)
                if h:
                    parts.append(h)
            elif t == "relInline":
                j = i
                while j < n and blocks[j]["_type"] == "relInline":
                    j += 1
                if j - i >= 2:
                    items = [self.rel_inline(x, grouped=True) for x in blocks[i:j]]
                    items = [x for x in items if x]
                    if len(items) >= 2:
                        parts.append('<aside class="rel-inline-group"><span class="rel-inline-label">Leggi anche</span>'
                                     '<div class="rel-inline-grid">' + "".join(items) + "</div></aside>")
                        self.stats["rel_group"] += 1
                        i = j
                        continue
                    self.stats["rel_inline"] -= len(items)
                h = self.rel_inline(b)
                if h:
                    parts.append(h)
            elif t == "socialEmbed":
                h = self.social(b)
                if h:
                    parts.append(h)
            elif t == "htmlEmbed":
                h = self.html_embed(b)
                if h:
                    parts.append(h)
            i += 1
        return "\n\n".join(parts)


# ----------------------------------------------------------------------------- build di un articolo
def build_article(row, mp: e.Mappers, att, resolver: ArchiveResolver, slug_map: dict[int, str], redazione_id: str) -> dict:
    wp_id = row["wp_id"]
    warnings: list[str] = []
    fatal: list[str] = []

    # 0) mojibake
    moji = 0
    fixed = {}
    for k in ("title", "excerpt", "content"):
        fixed[k], n = fix_mojibake(row[k] or "")
        moji += n
    data = {k: row[k] for k in row.keys()}
    data.update(fixed)
    # URL relativi malformati ('http:/wp-content/...') -> sito WordPress originale
    data["content"] = re.sub(r"""(["'])https?:/(?!/)""", lambda m: m.group(1) + e.SITE + "/", data["content"])

    cat_name, cat_id = mp.category(row)
    auth_ids, auth_missing = mp.authors(row)
    tag_ids, tag_missing = mp.tags(row)
    fallback_author = False
    if not auth_ids:
        auth_ids, fallback_author = [redazione_id], True
    if not cat_id:
        fatal.append("categoryId non risolto")
    libri_id = mp.tag_ids.get(s.norm_key("libri"))
    had_libri = bool(libri_id and libri_id in tag_ids)

    # 1) recensione
    content, review, rflags = find_review(data["content"], att, had_libri, row["tags"])
    vert = vertical_urls(content, att) if review else set()
    conv = e.convert_body(wp_id, normalize_breaks(content), att)
    if review and review["kind"] == "testo-pending":
        review = apply_text_card(conv, review["card"], att, review["origin"])
        if review is None:
            rflags.append("scheda-non-allineabile")
    if review and not review.get("cover_url"):
        if promote_cover(conv.blocks, review, vert):
            conv.stats["cover_promossa"] += 1
    # 2) "Leggi anche"
    rel_log = e.convert_leggi_anche(conv, resolver, wp_id, row["pub_date"])

    # 3) copertina + credits
    cover = None
    tid = (row["thumbnail_id"] or "").strip()
    if tid.isdigit() and int(tid) in att and att[int(tid)]["url"]:
        a = att[int(tid)]
        cover = {"url": a["url"], "alt": a["alt"], "caption": e.html_to_text(a["caption"])}
    caption_spurious, caption_raw = False, None
    if cover and e.caption_is_credit(cover["caption"]):
        caption_spurious, caption_raw = True, cover["caption"]
        cover["caption"] = ""
    credit = e.extract_credits(conv.blocks, conv, bool(cover)) or e.extract_paren_credit(conv.blocks, conv, bool(cover))
    if not credit and caption_spurious:
        ct = e.normalize_credit(caption_raw)
        if ct:
            credit = {"creditText": ct, "creditUrl": None, "label": "(caption attachment)", "via_split": False,
                      "n_links": 0, "pos": 0, "applied": True, "kind": "fallback-caption"}

    abstract, abs_src = e.make_abstract(data, conv.blocks)
    body_errors = e.validate_body(conv.blocks)

    rend = Renderer(resolver, wp_id)
    body_html = rend.render(conv.blocks)
    warnings += rend.warn

    # ---- frontmatter
    fm: dict = {"title": e.clean_text(html.unescape(data["title"] or "")), "date": row["pub_date"][:10]}
    if not fm["title"]:
        fatal.append("titolo vuoto")
    fm["authorIds"] = auth_ids
    fm["categoryId"] = cat_id
    tags_out = list(tag_ids)
    if review and libri_id and libri_id not in tags_out:
        tags_out.append(libri_id)
    if tags_out:
        fm["tagIds"] = tags_out
    if abstract:
        fm["abstract"] = abstract
    if cover:
        u = valid_url(cover["url"])
        if u:
            fm["legacyCoverUrl"] = u
        else:
            warnings.append(f"legacyCoverUrl scartato: {cover['url'][:80]}")
        if cover["caption"]:
            fm["imageCaption"] = cover["caption"]
        if credit and credit["applied"]:
            fm["imageCreditText"] = credit["creditText"]
            if credit["creditUrl"]:
                cu = valid_url(credit["creditUrl"])
                if cu:
                    fm["imageCreditUrl"] = cu
                else:
                    warnings.append(f"imageCreditUrl scartato: {credit['creditUrl'][:80]}")
    if review:
        fm["isReview"] = True
        bd = {"bookTitle": review["bookTitle"]}
        if review["bookAuthor"]:
            bd["bookAuthor"] = review["bookAuthor"]
        if review["publisher"]:
            bd["publisher"] = review["publisher"]
        for key, src in (("bookCoverUrl", review.get("cover_url")), ("url", review.get("url"))):
            if src:
                v = valid_url(src)
                if v:
                    bd[key] = v
                else:
                    warnings.append(f"bookDetails.{key} scartato: {src[:80]}")
        fm["bookDetails"] = bd

    fm_errors = validate_frontmatter(fm)
    fatal += fm_errors
    text = render_frontmatter(fm) + "\n" + body_html + "\n"
    return {"wp_id": wp_id, "slug": slug_map[wp_id], "year": row["pub_date"][:4], "fm": fm, "text": text,
            "fatal": fatal, "warnings": warnings, "moji": moji, "rel_log": rel_log, "review": review,
            "review_flags": rflags, "credit": credit, "abs_src": abs_src, "stats": rend.stats + Counter(conv.stats),
            "auth_missing": auth_missing, "tag_missing": tag_missing, "fallback_author": fallback_author,
            "body_errors": body_errors, "n_blocks": len(conv.blocks), "cover": bool(cover),
            "caption_spurious": caption_spurious}


def validate_frontmatter(fm: dict) -> list[str]:
    errs = []
    for k in ("title", "date", "categoryId"):
        if not fm.get(k):
            errs.append(f"campo obbligatorio mancante: {k}")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", fm.get("date", "")):
        errs.append("date non YYYY-MM-DD")
    if not fm.get("authorIds"):
        errs.append("authorIds vuoto")
    for k in ("legacyCoverUrl", "imageCreditUrl"):
        if k in fm and valid_url(fm[k]) != fm[k]:
            errs.append(f"{k} non valido")
    for k in ("bookCoverUrl", "url"):
        if k in fm.get("bookDetails", {}) and valid_url(fm["bookDetails"][k]) != fm["bookDetails"][k]:
            errs.append(f"bookDetails.{k} non valido")
    if "bookDetails" in fm and not fm["bookDetails"].get("bookTitle"):
        errs.append("bookDetails senza bookTitle")
    return errs


def render_frontmatter(fm: dict) -> str:
    out = ["---", f"title: {yq(fm['title'])}", f"date: {yq(fm['date'])}", "authorIds:"]
    out += [f"  - {yq(a)}" for a in fm["authorIds"]]
    out.append(f"categoryId: {yq(fm['categoryId'])}")
    if fm.get("tagIds"):
        out.append("tagIds:")
        out += [f"  - {yq(t)}" for t in fm["tagIds"]]
    for k in ("abstract", "legacyCoverUrl", "imageCaption", "imageCreditText", "imageCreditUrl"):
        if fm.get(k):
            out.append(f"{k}: {yq(fm[k])}")
    if fm.get("isReview"):
        out.append("isReview: true")
        out.append("bookDetails:")
        for k in ("bookTitle", "bookAuthor", "publisher", "bookCoverUrl", "url"):
            if fm["bookDetails"].get(k):
                out.append(f"  {k}: {yq(fm['bookDetails'][k])}")
    out.append("---")
    return "\n".join(out) + "\n"


# ----------------------------------------------------------------------------- report
def print_report(results: list[dict], collisions: list[dict], total_perimeter: int, pilot_info: list | None) -> list:
    sep = "=" * 78
    print(f"\n{sep}\nREPORT ESPORTAZIONE ARCHIVIO\n{sep}")
    print(f"Articoli elaborati: {len(results)} (perimetro <{CUTOFF}, attivi, non in skip: {total_perimeter})")

    real_coll = [c for c in collisions if c["motivo"] != "slug normalizzato"]
    norm = [c for c in collisions if c["motivo"] == "slug normalizzato"]
    print(f"\nCOLLISIONI DI SLUG (risolte con {{slug}}-{{wp_id}}): {len(real_coll)}")
    for c in real_coll[:25]:
        print(f"   wp_id {c['wp_id']}: {c['slug']} -> {c['final']}   [{c['motivo']}]")
    print(f"   slug normalizzati (caratteri non ammessi): {len(norm)} {[ (c['wp_id'], c['slug'], c['final']) for c in norm[:5]]}")

    done = [(r["wp_id"], x) for r in results for x in r["rel_log"] if x["target"]]
    cand = [(r["wp_id"], x) for r in results for x in r["rel_log"]]
    print(f"\nRELINLINE (<aside class=\"rel-inline-box\">): candidati {len(cand)} | generati {len(done)} "
          f"| per pattern {dict(Counter(x['kind'] for _, x in done))} | articoli coinvolti {len({w for w, _ in done})}")
    print(f"   non convertiti (lasciati testo/link): {dict(Counter(x['why'] for _, x in cand if not x['target']))}")

    rev = [r for r in results if r["review"]]
    print(f"\nRECENSIONI isReview rilevate: {len(rev)} | per via: {dict(Counter(r['review']['kind'] for r in rev))}")
    print(f"   con bookCoverUrl: {sum(1 for r in rev if r['fm']['bookDetails'].get('bookCoverUrl'))} | con editore: "
          f"{sum(1 for r in rev if r['fm']['bookDetails'].get('publisher'))} | con autore: "
          f"{sum(1 for r in rev if r['fm']['bookDetails'].get('bookAuthor'))} | con url: "
          f"{sum(1 for r in rev if r['fm']['bookDetails'].get('url'))}")
    print(f"   copertine promosse dal corpo: {sum(1 for r in results if r['stats'].get('cover_promossa'))}")
    ngroups = sum(r["stats"].get("rel_group", 0) for r in results)
    in_groups = sum(1 for r in results for _ in range(r["stats"].get("rel_group", 0)))
    print(f"   rel-inline-group creati: {ngroups} in {sum(1 for r in results if r['stats'].get('rel_group'))} articoli")
    amb = Counter(f for r in results for f in r["review_flags"])
    print(f"   casi ambigui lasciati intatti: {dict(amb)}")

    cr = [r for r in results if r["credit"] and r["credit"]["applied"]]
    print(f"\nCREDITS estratti (imageCreditText): {len(cr)} | con imageCreditUrl: {sum(1 for r in cr if 'imageCreditUrl' in r['fm'])}"
          f" | origine {dict(Counter(r['credit']['kind'] for r in cr))}")
    print(f"   imageCaption valorizzate: {sum(1 for r in results if 'imageCaption' in r['fm'])} | "
          f"caption spuri ripuliti: {sum(1 for r in results if r['caption_spurious'])}")

    print("\nMOJIBAKE 2004 (5 casi noti):")
    for r in results:
        if r["wp_id"] in MOJIBAKE_WP_IDS:
            residue = has_mojibake(r["text"]) or "\ufffd" in r["text"]
            print(f"   wp_id {r['wp_id']}: sostituzioni {r['moji']:3d} | residui mojibake/U+FFFD: {'SI' if residue else 'no'}")
    left = [r["wp_id"] for r in results if r["wp_id"] not in MOJIBAKE_WP_IDS and r["moji"]]
    resid_all = [r["wp_id"] for r in results if has_mojibake(r["text"])]
    print(f"   altri articoli riparati: {left} | articoli con mojibake residuo nell'output: {resid_all[:10]}")

    st: Counter = Counter()
    for r in results:
        st.update(r["stats"])
    print("\nCOSTRUTTI: " + ", ".join(f"{k}={v}" for k, v in sorted(st.items())))
    print(f"\nMAPPATURE: senza categoria: {[r['wp_id'] for r in results if not r['fm'].get('categoryId')][:10]} | "
          f"fallback Redazione: {sum(1 for r in results if r['fallback_author'])} | "
          f"autori non risolti: {sum(1 for r in results if r['auth_missing'])} | "
          f"senza tag: {sum(1 for r in results if not r['fm'].get('tagIds'))} | tag non risolti: {sum(1 for r in results if r['tag_missing'])}")
    print(f"   abstract: {dict(Counter(r['abs_src'] for r in results))} | body vuoti: {[r['wp_id'] for r in results if r['n_blocks']==0][:10]}")

    warn = [(r["wp_id"], w) for r in results for w in r["warnings"]]
    print(f"\nWARNING / URL SCARTATI: {len(warn)}")
    kinds = Counter(re.sub(r":.*", "", w) for _, w in warn)
    print(f"   per tipo: {dict(kinds)}")
    for w, m in warn[:15]:
        print(f"   {w}: {m}")
    be = [(r["wp_id"], r["body_errors"][:2]) for r in results if r["body_errors"]]
    print(f"   validazione blocchi (non bloccante, il rendering li neutralizza): {len(be)} articoli {be[:5]}")

    fatal = [(r["wp_id"], r["fatal"]) for r in results if r["fatal"]]
    print(f"\nERRORI FATALI: {len(fatal)}")
    for w, f in fatal[:20]:
        print(f"   {w}: {f}")
    return fatal


# ----------------------------------------------------------------------------- main
def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="(default) nessuna scrittura")
    ap.add_argument("--execute", action="store_true", help="scrive i file .md")
    ap.add_argument("--overwrite", action="store_true", help="sovrascrive i file già presenti")
    ap.add_argument("--wp-ids", type=str)
    ap.add_argument("--pilot", action="store_true", help="set fisso di articoli rappresentativi")
    args = ap.parse_args()
    if args.execute and args.dry_run:
        raise SystemExit("--execute e --dry-run sono incompatibili")

    print(f"Modalità: {'EXECUTE' if args.execute else 'DRY-RUN (nessuna scrittura)'}"
          f"{' | --overwrite' if args.overwrite else ''}{' | --pilot' if args.pilot else ''} | output: {OUT_DIR}")
    conn = s.open_db_readonly()
    att = e.load_attachments(conn)
    mp = e.Mappers(conn)
    conn.row_factory = __import__("sqlite3").Row
    skip = json.loads(e.SKIP_FILE.read_text(encoding="utf-8"))
    skip_wp = {x["wp_id"] for x in skip}
    all_rows = [r for r in conn.execute(
        "SELECT * FROM articles WHERE is_deleted = 0 AND pub_date < ? ORDER BY pub_date ASC, wp_id ASC", (CUTOFF,))
        if r["wp_id"] not in skip_wp]
    print(f"Perimetro: {len(all_rows)} articoli | attachments: {len(att)}")

    slug_map, collisions, _ = compute_slugs(conn, all_rows, skip)
    redazione_id = mp.auth_ids.get(s.norm_key(REDAZIONE))
    if not redazione_id:
        raise SystemExit(f"Autore fallback '{REDAZIONE}' assente in sanity_entities_map.json")
    resolver = ArchiveResolver(conn, att, mp, slug_map, skip)

    rows = all_rows
    wanted: set[int] | None = None
    if args.pilot:
        wanted = set(PILOT_IDS)
    if args.wp_ids:
        ids = {int(x) for x in args.wp_ids.split(",") if x.strip()}
        wanted = ids if wanted is None else wanted | ids
    if wanted is not None:
        rows = [r for r in all_rows if r["wp_id"] in wanted]
        missing = wanted - {r["wp_id"] for r in rows}
        if missing:
            print(f"ATTENZIONE: wp_id non nel perimetro (skip/eliminati/>=2025): {sorted(missing)}")

    results = []
    for n, r in enumerate(rows, 1):
        results.append(build_article(r, mp, att, resolver, slug_map, redazione_id))
        if n % 2000 == 0:
            print(f"  elaborati {n}/{len(rows)}", flush=True)

    fatal = print_report(results, collisions, len(all_rows), None)

    if not args.execute:
        return
    if fatal:
        raise SystemExit("Interrotto: errori fatali presenti, nessun file scritto.")
    written = skipped = 0
    paths = []
    for r in results:
        d = OUT_DIR / r["year"]
        d.mkdir(parents=True, exist_ok=True)
        path = d / f"{r['slug']}.md"
        if path.exists() and not args.overwrite:
            skipped += 1
            continue
        path.write_text(r["text"], encoding="utf-8", newline="\n")
        written += 1
        paths.append(path)
    if collisions:
        COLLISIONS_FILE.write_text(json.dumps(collisions, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\nScritti {written} file, saltati (già presenti) {skipped}. Collisioni salvate in {COLLISIONS_FILE.name}")
    for r in results:
        print(f"   /articoli/{r['slug']}   ({r['year']}, wp_id {r['wp_id']})")


if __name__ == "__main__":
    main()
