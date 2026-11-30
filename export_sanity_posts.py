#!/usr/bin/env python3
"""Esporta su Sanity gli articoli WordPress >= 2025-01-01 (non in skip_wp_ids.json).

Modalità:
  --dry-run  (default) simula tutta la pipeline, nessuna scrittura/upload su Sanity
             (vengono fatte solo GET di lettura per gli slug esistenti).
  --execute  carica le immagini (con cache) e crea i post con createIfNotExists.
  --limit N / --wp-ids 1,2,3  restringono il perimetro (pilota).

Schema verificato su ../galileo-mvp/galileo-giornale-di-scienza/schemaTypes:
  post: title, slug, publishedAt, abstract, layout, mainCategory(ref), tags[ref], authors[ref],
        mainImage{asset,alt,caption,creditText,creditUrl}, seoTitle, seoDescription, focusKeyword,
        isRicercaItalia, excludeFromHero, ...
  body: block (stili normal/h2/blockquote, NIENTE liste; decorators strong/em;
        annotazioni link/internalLink/sidenote), imageBlock, socialEmbed, htmlEmbed,
        relInline, newsletterInText, paper.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import mimetypes
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import requests
from bs4 import BeautifulSoup, Comment, NavigableString, Tag

import sync_sanity_entities as s

BASE = Path(__file__).resolve().parent
DB_FILE = BASE / "galileo_archive.db"
SKIP_FILE = BASE / "skip_wp_ids.json"
ENTITIES_FILE = BASE / "sanity_entities_map.json"
CACHE_FILE = BASE / "sanity_asset_cache.json"
MIN_DATE = "2025-01-01"
SITE = "https://www.galileonet.it"
BATCH_DOCS = 10

DROP_TAGS = {"script", "style", "button", "hr", "noscript", "svg", "form", "input", "select",
             "textarea", "head", "meta", "link", "template"}
INLINE_TRANSPARENT = {"span", "u", "sub", "sup", "font", "small", "mark", "abbr", "cite", "code",
                      "s", "strike", "del", "ins", "big", "tt", "label", "time", "bdi", "wbr"}
BLOCK_TRANSPARENT = {"p", "div", "section", "article", "main", "aside", "header", "footer", "nav",
                     "center", "pre", "address", "table", "thead", "tbody", "tfoot", "tr", "td",
                     "th", "dl", "dt", "dd", "details", "summary", "figcaption", "body", "html"}
HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
SUB_MAP = str.maketrans("0123456789+-\u2212=()", "\u2080\u2081\u2082\u2083\u2084\u2085\u2086\u2087\u2088\u2089\u208a\u208b\u208b\u208c\u208d\u208e")
SUP_MAP = str.maketrans("0123456789+-\u2212=()", "\u2070\u00b9\u00b2\u00b3\u2074\u2075\u2076\u2077\u2078\u2079\u207a\u207b\u207b\u207c\u207d\u207e")
SIZE_SUFFIX = re.compile(r"-\d{2,4}x\d{2,4}(?=\.[A-Za-z0-9]{3,4}$)")
THUMB_SUFFIX = SIZE_SUFFIX
SOCIAL_HOSTS = ("youtube.com", "youtu.be", "vimeo.com", "twitter.com", "x.com", "bsky.app")


# ----------------------------------------------------------------------------- helpers
def clean_text(text: str) -> str:
    text = (text or "").replace("\xa0", " ").replace("\u200b", "").replace("\ufeff", "")
    return re.sub(r"\s+", " ", text).strip()


def html_to_text(fragment: str) -> str:
    return clean_text(BeautifulSoup(fragment or "", "html.parser").get_text(" "))


def pub_to_utc(pub_date: str) -> str:
    """pub_date WordPress è in ora locale del sito (Europe/Rome) -> ISO UTC."""
    dt = datetime.strptime(pub_date[:19], "%Y-%m-%d %H:%M:%S")
    try:
        from zoneinfo import ZoneInfo
        dt = dt.replace(tzinfo=ZoneInfo("Europe/Rome")).astimezone(timezone.utc)
    except Exception:  # tzdata assente: UTC+1/+2 approssimato non è affidabile -> uso UTC
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def full_res_url(url: str) -> str:
    return SIZE_SUFFIX.sub("", url)


# ----------------------------------------------------------------------------- HTML -> Portable Text
class Converter:
    def __init__(self, wp_id: int, attachments: dict[int, dict]):
        self.wp_id = wp_id
        self.att = attachments
        self.blocks: list[dict] = []
        self.cur: dict | None = None
        self.style = "normal"
        self.script = None      # "sub" / "sup" dentro <sub>/<sup>
        self.plain = 0          # >0: ignora marks (dentro heading)
        self.n = 0              # contatore chiavi
        self.stats: Counter = Counter()
        self.unmapped: Counter = Counter()
        self.issues: list[str] = []
        self.images: list[dict] = []   # {url, via, alt, caption}

    # --- chiavi deterministiche
    def key(self) -> str:
        self.n += 1
        return hashlib.sha1(f"{self.wp_id}:{self.n}".encode()).hexdigest()[:12]

    # --- gestione blocco corrente
    def _open(self) -> dict:
        if self.cur is None:
            self.cur = {"_type": "block", "_key": self.key(), "style": self.style,
                        "markDefs": [], "children": []}
        return self.cur

    def flush(self) -> None:
        cur, self.cur = self.cur, None
        if not cur:
            return
        spans = cur["children"]
        if spans:
            spans[0]["text"] = spans[0]["text"].lstrip()
            spans[-1]["text"] = spans[-1]["text"].rstrip()
        merged: list[dict] = []
        for sp in spans:
            if not sp["text"]:
                continue
            if merged and merged[-1]["marks"] == sp["marks"]:
                merged[-1]["text"] += sp["text"]
            else:
                merged.append(sp)
        if not merged or not "".join(sp["text"] for sp in merged).strip():
            return
        for i, sp in enumerate(merged):
            sp["_key"] = f"{cur['_key']}{i}"
        used = {m for sp in merged for m in sp["marks"]}
        cur["markDefs"] = [d for d in cur["markDefs"] if d["_key"] in used]
        cur["children"] = merged
        self.blocks.append(cur)

    def add_text(self, text: str, marks: tuple) -> None:
        text = text.replace("\xa0", " ").replace("\u200b", "").replace("\ufeff", "")
        if self.script:
            tr = text.translate(SUB_MAP if self.script == "sub" else SUP_MAP)
            if tr != text:
                self.stats[f"{self.script}_convertito"] += 1
            if re.search(r"[A-Za-z]", text):
                self.stats[f"{self.script}_con_lettere"] += 1
            text = tr
        parts = re.split(r"\n[ \t\r]*\n+", text)
        for i, part in enumerate(parts):
            if i > 0:
                self.flush()
            part = re.sub(r"\s+", " ", part)
            if not part:
                continue
            blk = self._open()
            if blk["children"]:
                last = blk["children"][-1]["text"]
                if last.endswith(" ") and part.startswith(" "):
                    part = part[1:]
            elif part.isspace():
                continue
            blk["children"].append({"_type": "span", "_key": "", "text": part,
                                    "marks": [] if self.plain else list(marks)})

    # --- immagini
    def resolve_image(self, img: Tag, caption: str = "", align: str = "") -> None:
        classes = img.get("class") or []
        att_id = None
        for c in classes:
            m = re.fullmatch(r"wp-image-(\d+)", c)
            if m:
                att_id = int(m.group(1))
        src = (img.get("data-src") or img.get("src") or "").strip()
        row = self.att.get(att_id) if att_id else None
        if row and row["url"]:
            url, via = row["url"], "attachments"
        elif src:
            url, via = full_res_url(src), "src-derivato" if full_res_url(src) != src else "src"
        else:
            self.issues.append("img senza src")
            return
        if url.startswith("//"):
            url = "https:" + url
        elif url.startswith("/"):
            url = SITE + url
        alt = clean_text(img.get("alt", "")) or (row["alt"] if row else "")
        cap = caption or (row["caption"] if row else "")
        layout = {"alignleft": "left", "alignright": "right"}.get(align, "standard")
        if not align:
            for c in classes:
                if c in ("alignleft", "alignright"):
                    layout = "left" if c == "alignleft" else "right"
        self.flush()
        blk = {"_type": "imageBlock", "_key": self.key(), "layout": layout,
               "image": {"_type": "image", "_sourceUrl": url}}
        if alt:
            blk["alt"] = alt
        if cap:
            blk["caption"] = cap
        self.blocks.append(blk)
        self.images.append({"url": url, "via": via, "att_id": att_id, "has_att": bool(row)})
        self.stats["img_inline"] += 1
        if att_id and not row:
            self.stats["img_wp_id_senza_attachment"] += 1

    # --- embed
    def embed_url(self, url: str, caption: str = "") -> None:
        self.flush()
        url = url.strip()
        m = re.match(r"https?://(?:www\.)?youtube\.com/embed/([\w-]+)", url)
        if m:
            url = f"https://www.youtube.com/watch?v={m.group(1)}"
        if url.startswith("//"):
            url = "https:" + url
        blk = {"_type": "socialEmbed", "_key": self.key(), "url": url}
        if caption:
            blk["caption"] = caption
        self.blocks.append(blk)
        self.stats["embed_social"] += 1

    def embed_html(self, code: str, caption: str = "") -> None:
        self.flush()
        blk = {"_type": "htmlEmbed", "_key": self.key(), "code": code}
        if caption:
            blk["caption"] = caption
        self.blocks.append(blk)
        self.stats["embed_html"] += 1

    def handle_iframe(self, node: Tag) -> None:
        src = (node.get("src") or node.get("data-src") or "").strip()
        if not src:
            self.stats["iframe_vuoto"] += 1
            self.issues.append("iframe/embed vuoto scartato")
            return
        host = urlparse(src if "//" in src else "//" + src).netloc.lower()
        if any(host.endswith(h) for h in ("youtube.com", "youtu.be", "youtube-nocookie.com", "vimeo.com", "player.vimeo.com")):
            self.embed_url(src)
        else:
            self.embed_html(str(node))
            self.issues.append(f"iframe htmlEmbed: {host}")
        self.stats["iframe"] += 1

    # --- link
    def make_link(self, href: str) -> dict | None:
        href = (href or "").strip()
        if not href or href.startswith(("#", "javascript:", "data:")):
            return None
        if href.startswith("//"):
            href = "https:" + href
        elif href.startswith("/"):
            href = SITE + href
        elif not re.match(r"^(https?|mailto|tel):", href, re.I):
            if re.match(r"^[\w.-]+\.[a-z]{2,}(/|$)", href, re.I):
                href = "https://" + href
            else:
                return None
        p = urlparse(href)
        if p.scheme in ("http", "https"):
            if not p.netloc:
                return None
            q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
                 if k not in ("_gl", "_ga", "_gac")]
            href = urlunparse(p._replace(query=urlencode(q)))
        return {"_type": "link", "_key": self.key(), "href": href}

    # --- walker
    def walk(self, node, marks: tuple = ()) -> None:
        if isinstance(node, Comment):
            return
        if isinstance(node, NavigableString):
            self.add_text(str(node), marks)
            return
        if not isinstance(node, Tag):
            return
        name = node.name.lower()

        # placeholder da shortcode
        if node.get("data-sc"):
            kind, url = node["data-sc"], node.get("data-url", "")
            if kind == "embed":
                self.embed_url(url)
            elif kind == "video":
                self.embed_html(f'<video controls width="{node.get("data-w","640")}" '
                                f'height="{node.get("data-h","360")}" src="{url}"></video>')
                self.stats["video_shortcode"] += 1
            elif kind == "audio":
                self.embed_html(f'<audio controls src="{url}"></audio>')
                self.stats["audio_shortcode"] += 1
            return
        if node.get("data-wpcap"):
            img = node.find("img")
            fc = node.find("figcaption")
            if img is not None:
                self.resolve_image(img, clean_text(fc.get_text(" ")) if fc else "",
                                   node.get("data-align", ""))
                self.stats["caption_shortcode"] += 1
            return

        if name in DROP_TAGS:
            return
        if name == "br":
            self.add_text(" ", marks)
            return
        if name in ("strong", "b"):
            self._children(node, marks + ("strong",))
            return
        if name in ("em", "i"):
            self._children(node, marks + ("em",))
            return
        if name == "a":
            if node.find("img") and not clean_text(node.get_text(" ")):
                self._children(node, marks)
                return
            link = self.make_link(node.get("href", ""))
            if link is None or self.plain:
                self._children(node, marks)
                return
            blk = self._open()
            blk["markDefs"].append(link)
            host = urlparse(link["href"]).netloc.lower()
            self.stats["link_interno" if host.endswith("galileonet.it") else "link_esterno"] += 1
            self._children(node, marks + (link["_key"],))
            return
        if name == "img":
            self.resolve_image(node)
            return
        if name == "iframe":
            self.handle_iframe(node)
            return
        if name == "figure":
            self.flush()
            img = node.find("img")
            if img is not None:
                fc = node.find("figcaption")
                self.resolve_image(img, clean_text(fc.get_text(" ")) if fc else "")
                return
            if node.find("iframe") is not None:
                self._children(node, marks)
                return
            if clean_text(node.get_text(" ")):
                self._children(node, marks)
            else:
                self.stats["figure_vuota"] += 1
                self.issues.append("figure vuota scartata")
            return
        if name in HEADINGS:
            self.flush()
            text = clean_text(node.get_text(" "))
            if not text:
                return
            if name != "h2":
                self.stats[f"heading_{name}"] += 1
            if re.match(r"(?i)leggi anche|leggi pure|leggi tutto", text):
                self.stats["leggi_anche"] += 1
                self._children(node, marks)
                self.flush()
                return
            old, self.style = self.style, "h2"
            self.plain += 1
            self._children(node, ())
            self.plain -= 1
            self.flush()
            self.style = old
            return
        if name == "blockquote":
            cls = " ".join(node.get("class") or [])
            if "twitter-tweet" in cls or "bluesky-embed" in cls or "instagram-media" in cls:
                links = [a["href"] for a in node.find_all("a", href=True)
                         if re.search(r"(twitter|x)\.com/.+/status/|bsky\.app/profile|instagram\.com/", a["href"])]
                if links and "instagram" not in links[-1]:
                    self.embed_url(links[-1])
                else:
                    self.embed_html(str(node))
                self.stats["blockquote_embed"] += 1
                return
            self.flush()
            old, self.style = self.style, "blockquote"
            self._children(node, marks)
            self.flush()
            self.style = old
            self.stats["blockquote"] += 1
            return
        if name in ("ul", "ol"):
            self.flush()
            self.stats["lista"] += 1
            idx = 0
            for li in node.find_all("li", recursive=False):
                idx += 1
                self.flush()
                self.add_text(("• " if name == "ul" else f"{idx}. "), ())
                self._children(li, marks)
                self.flush()
            # li annidati/altri figli non-li
            for ch in node.children:
                if isinstance(ch, Tag) and ch.name not in ("li",):
                    self.walk(ch, marks)
            return
        if name == "li":
            self.flush()
            self.add_text("• ", ())
            self._children(node, marks)
            self.flush()
            return
        if name in INLINE_TRANSPARENT:
            if name in ("sub", "sup"):
                self.stats[f"inline_{name}"] += 1
                old, self.script = self.script, name
                self._children(node, marks)
                self.script = old
                return
            self._children(node, marks)
            return
        if name in BLOCK_TRANSPARENT:
            self.flush()
            self._children(node, marks)
            self.flush()
            return
        self.unmapped[name] += 1
        self._children(node, marks)

    def _children(self, node: Tag, marks: tuple) -> None:
        for ch in list(node.children):
            self.walk(ch, marks)


SC_CAPTION = re.compile(r"\[caption([^\]]*)\](.*?)\[/caption\]", re.S | re.I)
SC_EMBED = re.compile(r"\[embed[^\]]*\]\s*(https?://[^\[\s]+)\s*\[/embed\]", re.S | re.I)
SC_VIDEO = re.compile(r"\[video([^\]]*)\]\s*(?:\[/video\])?", re.I)
SC_AUDIO = re.compile(r"\[audio([^\]]*)\]\s*(?:\[/audio\])?", re.I)
SC_ANY = re.compile(r"\[/?([a-z][a-z0-9_-]{2,})(?:\s[^\]]*)?\]", re.I)
KNOWN_BRACKET_NOISE = set()


def preprocess(content: str) -> tuple[str, Counter]:
    seen: Counter = Counter()
    text = re.sub(r"<!--.*?-->", "", content or "", flags=re.S)  # commenti (anche Gutenberg)

    def cap(m):
        attrs, inner = m.group(1), m.group(2)
        seen["caption"] += 1
        align = (re.search(r'align="?(\w+)', attrs) or [None, ""])[1]
        frag = BeautifulSoup(inner, "html.parser")
        img = frag.find("img")
        if img is None:
            return html.escape(clean_text(frag.get_text(" ")))
        if img.parent is not None and img.parent.name == "a" and not clean_text(img.parent.get_text(" ")):
            img.parent.replace_with(img)
        img.extract()
        caption = clean_text(frag.get_text(" "))
        fig = BeautifulSoup("", "html.parser")
        f = fig.new_tag("figure", attrs={"data-wpcap": "1", "data-align": align})
        f.append(img)
        fc = fig.new_tag("figcaption")
        fc.string = caption
        f.append(fc)
        return str(f)

    text = SC_CAPTION.sub(cap, text)

    def emb(m):
        seen["embed"] += 1
        return f'<div data-sc="embed" data-url="{html.escape(m.group(1), quote=True)}"></div>'

    text = SC_EMBED.sub(emb, text)

    def vid(m):
        seen["video"] += 1
        attrs = m.group(1)
        url = (re.search(r'(?:mp4|src)="([^"]+)"', attrs) or [None, ""])[1]
        w = (re.search(r'width="(\d+)"', attrs) or [None, "640"])[1]
        h = (re.search(r'height="(\d+)"', attrs) or [None, "360"])[1]
        return f'<div data-sc="video" data-url="{html.escape(url, quote=True)}" data-w="{w}" data-h="{h}"></div>'

    text = SC_VIDEO.sub(vid, text)

    def aud(m):
        seen["audio"] += 1
        url = (re.search(r'(?:mp3|src)="([^"]+)"', m.group(1)) or [None, ""])[1]
        return f'<div data-sc="audio" data-url="{html.escape(url, quote=True)}"></div>'

    text = SC_AUDIO.sub(aud, text)
    return text, seen


def convert_body(wp_id: int, content: str, attachments: dict[int, dict]) -> Converter:
    conv = Converter(wp_id, attachments)
    text, seen = preprocess(content)
    for k, v in seen.items():
        conv.stats[f"shortcode_{k}"] += v
    # shortcode residui non gestiti (esclusi segnaposto)
    plain_view = re.sub(r"<[^>]+>", " ", text)
    for m in SC_ANY.finditer(plain_view):
        conv.unmapped[f"[{m.group(1)}]"] += 1
    soup = BeautifulSoup(text, "html.parser")
    conv._children(soup, ())
    conv.flush()
    # collassa blocchi dopo "Leggi anche" duplicati non necessario; verifica spazi doppi
    for b in conv.blocks:
        if b["_type"] == "block":
            for sp in b["children"]:
                sp["text"] = re.sub(r" {2,}", " ", sp["text"])
    return conv


# ----------------------------------------------------------------------------- validazione PT
ALLOWED_STYLES = {"normal", "h2", "blockquote"}
ALLOWED_TYPES = {"block", "imageBlock", "socialEmbed", "htmlEmbed", "relInline", "newsletterInText", "paper"}


def validate_body(blocks: list[dict]) -> list[str]:
    errs: list[str] = []
    keys: set[str] = set()

    def chk(k, where):
        if not k or k in keys:
            errs.append(f"_key duplicata/mancante ({where})")
        keys.add(k)

    for b in blocks:
        t = b.get("_type")
        if t not in ALLOWED_TYPES:
            errs.append(f"tipo non nello schema: {t}")
            continue
        chk(b.get("_key"), t)
        if t == "block":
            if b.get("style") not in ALLOWED_STYLES:
                errs.append(f"stile non valido: {b.get('style')}")
            defs = {d["_key"]: d for d in b["markDefs"]}
            for d in b["markDefs"]:
                chk(d["_key"], "markDef")
                if d["_type"] == "link" and not re.match(r"^(https?://[^/\s]+|mailto:|tel:)", d.get("href", "")):
                    errs.append(f"href non valido: {d.get('href')}")
            for sp in b["children"]:
                chk(sp["_key"], "span")
                if not sp["text"]:
                    errs.append("span vuoto")
                for m in sp["marks"]:
                    if m not in ("strong", "em") and m not in defs:
                        errs.append(f"mark orfano: {m}")
        elif t == "imageBlock":
            u = b["image"].get("_sourceUrl", "")
            if not re.match(r"^https?://", u):
                errs.append(f"url immagine non valido: {u}")
        elif t == "socialEmbed":
            if not re.match(r"^https?://", b.get("url", "")):
                errs.append("socialEmbed url non valido")
        elif t == "htmlEmbed":
            if not b.get("code"):
                errs.append("htmlEmbed vuoto")
    return errs


# ----------------------------------------------------------------------------- dati DB
def load_attachments(conn: sqlite3.Connection) -> dict[int, dict]:
    return {i: {"url": u, "alt": a or "", "caption": c or "", "title": t or ""}
            for i, u, t, c, a in conn.execute(
                "SELECT attachment_id, url, title, caption, alt FROM attachments")}


def load_articles(conn: sqlite3.Connection, args) -> list[sqlite3.Row]:
    skip = {x["wp_id"] for x in json.loads(SKIP_FILE.read_text(encoding="utf-8"))}
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM articles WHERE is_deleted = 0 AND pub_date >= ? ORDER BY pub_date, wp_id",
        (MIN_DATE,)).fetchall()
    rows = [r for r in rows if r["wp_id"] not in skip]
    if args.wp_ids:
        wanted = {int(x) for x in args.wp_ids.split(",") if x.strip()}
        rows = [r for r in rows if r["wp_id"] in wanted]
        missing = wanted - {r["wp_id"] for r in rows}
        if missing:
            print(f"ATTENZIONE: wp_id non nel perimetro (skip/non attivi/<2025): {sorted(missing)}")
    if args.limit:
        rows = rows[: args.limit]
    return rows


class Mappers:
    def __init__(self, conn: sqlite3.Connection):
        ent = json.loads(ENTITIES_FILE.read_text(encoding="utf-8"))
        self.cat_ids = {s.norm_key(k): v for k, v in ent["categories"].items()}
        self.tag_ids = {s.norm_key(k): v for k, v in ent["tags"].items()}
        self.auth_ids = {s.norm_key(k): v for k, v in ent["authors"].items()}
        self.overrides = dict(conn.execute(
            "SELECT wp_id, target_category FROM article_overrides WHERE is_deleted = 0"))
        self.cat_map = dict(conn.execute("SELECT old_cat, new_cat FROM category_map"))
        self.author_map = dict(conn.execute("SELECT old_author, new_author FROM author_map"))
        self.tag_map = {s.norm_key(o): n for o, n in conn.execute("SELECT old_tag, new_tag FROM tag_map")}

    def category(self, row) -> tuple[str | None, str | None]:
        name = self.overrides.get(row["wp_id"])
        if not name:
            for old in (c.strip() for c in (row["categories"] or "").split(",")):
                new = self.cat_map.get(old)
                if new and new != "🗑️ CESTINA":
                    name = new
                    break
        if not name:
            return None, None
        return name, self.cat_ids.get(s.norm_key(name))

    def authors(self, row) -> tuple[list[str], list[str]]:
        raw = self.author_map.get(row["author"])
        ids, missing = [], []
        for part in (raw or "").split(","):
            nm = s.clean_spaces(part)
            if not nm:
                continue
            i = self.auth_ids.get(s.norm_key(nm))
            if i:
                if i not in ids:
                    ids.append(i)
            else:
                missing.append(nm)
        if raw is None:
            missing.append(f"<author non in author_map: {row['author']}>")
        return ids, missing

    def tags(self, row) -> tuple[list[str], list[str]]:
        ids, missing = [], []
        for t in (row["tags"] or "").split(","):
            t = t.strip()
            if not t:
                continue
            new = self.tag_map.get(s.norm_key(t))
            if new is None or new == "DROP":
                continue
            i = self.tag_ids.get(s.norm_key(new))
            if not i:
                missing.append(new)
            elif i not in ids:
                ids.append(i)
        return ids, missing


def make_abstract(row, blocks: list[dict]) -> tuple[str, str]:
    ex = html_to_text(row["excerpt"])
    if ex:
        return ex, "excerpt"
    for b in blocks:
        if b["_type"] == "block" and b["style"] == "normal":
            text = "".join(sp["text"] for sp in b["children"]).strip()
            if len(text) >= 60 and not re.match(r"(?i)leggi anche|•|\d+\.", text):
                if len(text) <= 240:
                    return text, "primo-paragrafo"
                cut = text[:240]
                m = list(re.finditer(r"[.!?](?=\s)", cut))
                if m and m[-1].end() >= 100:
                    return cut[: m[-1].end()], "primo-paragrafo"
                return cut.rsplit(" ", 1)[0].rstrip(",;: ") + "…", "primo-paragrafo"
    return "", "vuoto"


# ----------------------------------------------------------------------------- costruzione documento
def build(row, mp: Mappers, att: dict[int, dict], cache: dict[str, str]) -> dict:
    wp_id = row["wp_id"]
    conv = convert_body(wp_id, row["content"], att)
    cat_name, cat_id = mp.category(row)
    auth_ids, auth_missing = mp.authors(row)
    tag_ids, tag_missing = mp.tags(row)
    abstract, abs_src = make_abstract(row, conv.blocks)

    cover = None
    tid = (row["thumbnail_id"] or "").strip()
    if tid.isdigit() and int(tid) in att and att[int(tid)]["url"]:
        a = att[int(tid)]
        cover = {"url": a["url"], "alt": a["alt"], "caption": a["caption"]}

    doc = {
        "_id": f"post-wp-{wp_id}",
        "_type": "post",
        "title": clean_text(html.unescape(row["title"] or "")),
        "slug": {"_type": "slug", "current": row["slug"]},
        "publishedAt": pub_to_utc(row["pub_date"]),
        "layout": "standard",
        "isRicercaItalia": bool(row["is_ricerca_italia"]),
        "excludeFromHero": False,
        "body": conv.blocks,
    }
    if abstract:
        doc["abstract"] = abstract
    if cat_id:
        doc["mainCategory"] = {"_type": "reference", "_ref": cat_id}
    if auth_ids:
        doc["authors"] = [{"_type": "reference", "_key": hashlib.sha1(f"{wp_id}:a:{i}".encode()).hexdigest()[:12],
                           "_ref": a} for i, a in enumerate(auth_ids)]
    if tag_ids:
        doc["tags"] = [{"_type": "reference", "_key": hashlib.sha1(f"{wp_id}:t:{i}".encode()).hexdigest()[:12],
                        "_ref": t} for i, t in enumerate(tag_ids)]
    if (row["seo_title"] or "").strip():
        doc["seoTitle"] = clean_text(row["seo_title"])
    if (row["seo_description"] or "").strip():
        doc["seoDescription"] = clean_text(row["seo_description"])
    if (row["seo_keyword"] or "").strip():
        doc["focusKeyword"] = clean_text(row["seo_keyword"])
    if cover:
        mi = {"_type": "image", "_sourceUrl": cover["url"]}
        if cover["alt"]:
            mi["alt"] = cover["alt"]
        if cover["caption"]:
            mi["caption"] = cover["caption"]
        doc["mainImage"] = mi

    meta = {
        "wp_id": wp_id, "slug": row["slug"], "title": doc["title"], "abs_src": abs_src,
        "cat": cat_name, "cat_ok": bool(cat_id), "auth_missing": auth_missing, "n_auth": len(auth_ids),
        "tag_missing": tag_missing, "n_tags": len(tag_ids), "cover": bool(cover),
        "thumbnail_id": tid, "conv": conv, "errors": validate_body(conv.blocks),
        "n_blocks": len(conv.blocks), "cover_url": cover["url"] if cover else None,
    }
    return {"doc": doc, "meta": meta}


# ----------------------------------------------------------------------------- Sanity I/O
def fetch_existing(sa: "s.Sanity") -> tuple[dict[str, str], set[str]]:
    rows = sa.query('*[_type == "post"]{_id, "slug": slug.current}')
    return {r["slug"]: r["_id"] for r in rows if r.get("slug")}, {r["_id"] for r in rows}


def load_cache() -> dict[str, str]:
    if CACHE_FILE.exists():
        return json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    return {}


def save_cache(cache: dict[str, str]) -> None:
    CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")


def upload_image(sa: "s.Sanity", url: str, cache: dict[str, str]) -> str:
    if url in cache:
        return cache[url]
    r = requests.get(url, timeout=60, headers={"User-Agent": "galileo-migrator/1.0"})
    r.raise_for_status()
    fname = Path(urlparse(url).path).name or "image"
    ctype = r.headers.get("Content-Type") or mimetypes.guess_type(fname)[0] or "application/octet-stream"
    api = f"https://{sa.project_id}.api.sanity.io/{s.API_VERSION}/assets/images/{sa.dataset}"
    up = requests.post(api, params={"filename": fname}, data=r.content,
                       headers={**sa._headers, "Content-Type": ctype}, timeout=120)
    if up.status_code >= 400:
        raise RuntimeError(f"upload {url}: HTTP {up.status_code} {up.text[:200]}")
    asset_id = up.json()["document"]["_id"]
    cache[url] = asset_id
    return asset_id


def materialize(doc: dict, resolver) -> dict:
    """Sostituisce i segnaposto `_sourceUrl` con asset reference."""
    def fix(img: dict) -> None:
        url = img.pop("_sourceUrl", None)
        if url:
            img["asset"] = {"_type": "reference", "_ref": resolver(url)}
    if "mainImage" in doc:
        fix(doc["mainImage"])
    for b in doc["body"]:
        if b["_type"] == "imageBlock":
            fix(b["image"])
    return doc


# ----------------------------------------------------------------------------- report
def pilot_picks(metas: list[dict], exclude: set[int]) -> list[tuple[int, str]]:
    def feat(m, f):
        return m["conv"].stats.get(f, 0)
    cands = [m for m in metas if m["wp_id"] not in exclude and not m["errors"]]
    picks: list[tuple[int, str]] = []
    used: set[int] = set()

    def pick(label, pred, key=lambda m: m["n_blocks"]):
        for m in sorted([c for c in cands if c["wp_id"] not in used and pred(c)], key=key):
            picks.append((m["wp_id"], label))
            used.add(m["wp_id"])
            return

    pick("semplice: testo + copertina + autore + tag (campione medio)",
         lambda m: m["conv"].stats.get("img_inline", 0) == 0 and m["abs_src"] == "excerpt" and m["cover"] and m["n_tags"] >= 2 and m["n_auth"] >= 1 and 8 <= m["n_blocks"] <= 16,
         key=lambda m: abs(m["n_blocks"] - 12))
    pick("immagine inline con wp-image-ID + [caption]", lambda m: feat(m, "caption_shortcode") >= 1 and m["conv"].stats.get("img_wp_id_senza_attachment", 0) == 0)
    pick("embed YouTube/iframe", lambda m: feat(m, "embed_social") >= 1 or feat(m, "iframe") >= 1)
    pick("excerpt vuoto (abstract dal primo paragrafo)", lambda m: m["abs_src"] == "primo-paragrafo")
    pick("lista <ul> / heading non-h2 / blockquote", lambda m: feat(m, "lista") or feat(m, "blockquote") or feat(m, "heading_h3") or feat(m, "heading_h4"))
    pick("autori multipli", lambda m: m["n_auth"] >= 2)
    return picks[:5]


def print_report(metas: list[dict], skipped_slug: list[tuple], exist_ids: list[int], total_in_scope: int,
                 url_checks: dict[str, int] | None) -> None:
    sep = "=" * 78
    print(f"\n{sep}\nREPORT DRY-RUN\n{sep}")
    print(f"Articoli nel perimetro (>= {MIN_DATE}, attivi, non in skip): {total_in_scope}")
    print(f"Collisioni di slug con Sanity (saltati): {len(skipped_slug)}")
    for wp, slug, sid in skipped_slug:
        print(f"   wp_id {wp}  slug={slug}  -> {sid}")
    print(f"Documenti post-wp-N già presenti su Sanity (createIfNotExists no-op): {len(exist_ids)} {exist_ids[:10]}")
    print(f"Articoli da creare: {len(metas)}")

    empty_ex = [m["wp_id"] for m in metas if m["abs_src"] != "excerpt"]
    print(f"\nEXCERPT VUOTO: {len(empty_ex)}  (fallback primo paragrafo: "
          f"{sum(1 for m in metas if m['abs_src']=='primo-paragrafo')}, ancora vuoti: "
          f"{sum(1 for m in metas if m['abs_src']=='vuoto')})")
    print("   wp_id:", empty_ex)

    with_cover = sum(1 for m in metas if m["cover"])
    cover_urls = {m["cover_url"] for m in metas if m["cover_url"]}
    inline = [i for m in metas for i in m["conv"].images]
    inline_urls = {i["url"] for i in inline}
    all_urls = cover_urls | inline_urls
    cache = load_cache()
    print(f"\nIMMAGINI")
    print(f"   copertine: {with_cover}/{len(metas)}  (senza copertina: {[m['wp_id'] for m in metas if not m['cover']]})")
    print(f"   inline: {len(inline)} immagini in {sum(1 for m in metas if m['conv'].images)} articoli, {len(inline_urls)} URL unici")
    print(f"   origine URL inline: {dict(Counter(i['via'] for i in inline))}")
    print(f"   wp-image-ID senza attachment in tabella: {sum(m['conv'].stats.get('img_wp_id_senza_attachment',0) for m in metas)}")
    print(f"   URL unici totali da caricare: {len(all_urls)}  (già in cache: {sum(1 for u in all_urls if u in cache)}, "
          f"da caricare: {sum(1 for u in all_urls if u not in cache)})")
    thumb_pat = [u for u in all_urls if SIZE_SUFFIX.search(u)]
    print(f"   URL con suffisso miniatura -WxH residuo: {len(thumb_pat)} {thumb_pat[:5]}")
    bad_host = Counter(urlparse(u).netloc for u in all_urls)
    print(f"   host: {dict(bad_host)}")
    if url_checks is not None:
        bad = {u: c for u, c in url_checks.items() if c != 200}
        print(f"   verifica HEAD: {len(url_checks)} URL, non-200: {len(bad)}")
        for u, c in list(bad.items())[:15]:
            print(f"      {c}  {u}")

    st: Counter = Counter()
    unm: Counter = Counter()
    unm_art: dict[str, list[int]] = defaultdict(list)
    for m in metas:
        st.update(m["conv"].stats)
        for k, v in m["conv"].unmapped.items():
            unm[k] += v
            unm_art[k].append(m["wp_id"])
    print("\nCOSTRUTTI CONVERTITI / ATTENZIONI")
    for k in sorted(st):
        arts = [m["wp_id"] for m in metas if m["conv"].stats.get(k)]
        extra = f"  articoli={arts[:12]}{'...' if len(arts) > 12 else ''}" if k in (
            "iframe", "iframe_vuoto", "figure_vuota", "lista", "blockquote", "blockquote_embed", "video_shortcode",
            "audio_shortcode", "embed_html", "heading_h1", "heading_h4", "heading_h5", "heading_h6", "inline_sub",
            "inline_sup", "img_wp_id_senza_attachment") else ""
        print(f"   {k:32s} {st[k]:6d}{extra}")
    print("\nTAG/SHORTCODE NON MAPPATI (trattati come trasparenti o lasciati nel testo):")
    if not unm:
        print("   nessuno")
    for k, v in unm.most_common():
        print(f"   {k:20s} x{v}  articoli={unm_art[k][:10]}")

    emb_html = [(m["wp_id"], i) for m in metas for i in m["conv"].issues if i.startswith("iframe htmlEmbed")]
    print(f"\nEMBED htmlEmbed (schema lo supporta): {emb_html}")
    print("Schema NON supporta: liste (convertite in paragrafi con '• '/'N. '), h1/h3-h6 (-> h2 o normal), "
          "sub/sup (convertiti in Unicode), internalLink verso post non ancora importati (usato link con href assoluto).")

    print(f"\nMAPPATURE")
    print(f"   senza categoria risolta: {[m['wp_id'] for m in metas if not m['cat_ok']]}")
    am = [(m['wp_id'], m['auth_missing']) for m in metas if m['auth_missing']]
    print(f"   autori non risolti: {am}")
    print(f"   articoli senza autori: {[m['wp_id'] for m in metas if m['n_auth']==0]}")
    tm = [(m['wp_id'], m['tag_missing']) for m in metas if m['tag_missing']]
    print(f"   tag non risolti: {tm}")
    print(f"   articoli senza tag: {[m['wp_id'] for m in metas if m['n_tags']==0]}")
    print(f"   distribuzione categorie: {dict(Counter(m['cat'] for m in metas))}")

    errs = [(m["wp_id"], m["errors"][:3]) for m in metas if m["errors"]]
    print(f"\nVALIDAZIONE PORTABLE TEXT: articoli con errori = {len(errs)}/{len(metas)}")
    for e in errs[:20]:
        print("   ", e)
    empty_body = [m["wp_id"] for m in metas if m["n_blocks"] == 0]
    print(f"   articoli con body vuoto: {empty_body}")
    print(f"   blocchi totali: {sum(m['n_blocks'] for m in metas)}")

    print("\nPILOTA SUGGERITO (5 wp_id):")
    picks = pilot_picks(metas, set())
    for wp, why in picks:
        print(f"   {wp}  {why}")
    print("   comando: python export_sanity_posts.py --dry-run --wp-ids " + ",".join(str(p[0]) for p in picks))


# ----------------------------------------------------------------------------- main
def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="(default) nessuna scrittura su Sanity")
    ap.add_argument("--execute", action="store_true", help="carica immagini e crea i post")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--wp-ids", type=str)
    ap.add_argument("--check-urls", action="store_true", help="in dry-run: HEAD sugli URL immagine")
    args = ap.parse_args()
    if args.execute and args.dry_run:
        raise SystemExit("--execute e --dry-run sono incompatibili")
    execute = args.execute

    print(f"Modalità: {'EXECUTE' if execute else 'DRY-RUN (nessuna scrittura / upload)'}")
    conn = s.open_db_readonly()
    att = load_attachments(conn)
    mp = Mappers(conn)
    rows = load_articles(conn, args)
    total_in_scope = len(rows)
    print(f"Articoli nel perimetro: {total_in_scope} | attachments caricati: {len(att)}")

    sa = s.Sanity(*s.load_config())
    slug_to_id, existing_ids = fetch_existing(sa)
    print(f"Post già su Sanity (pubblicati + drafts): {len(existing_ids)} | slug: {len(slug_to_id)}")

    cache = load_cache()
    built, skipped_slug, exist_ids, seen_slug = [], [], [], {}
    for r in rows:
        if r["slug"] in slug_to_id:
            skipped_slug.append((r["wp_id"], r["slug"], slug_to_id[r["slug"]]))
            continue
        if r["slug"] in seen_slug:
            skipped_slug.append((r["wp_id"], r["slug"], f"duplicato interno con wp_id {seen_slug[r['slug']]}"))
            continue
        seen_slug[r["slug"]] = r["wp_id"]
        if f"post-wp-{r['wp_id']}" in existing_ids:
            exist_ids.append(r["wp_id"])
        built.append(build(r, mp, att, cache))

    metas = [b["meta"] for b in built]

    if not execute:
        url_checks = None
        if args.check_urls:
            urls = sorted({m["cover_url"] for m in metas if m["cover_url"]} |
                          {i["url"] for m in metas for i in m["conv"].images})

            def head(u):
                try:
                    return u, requests.head(u, timeout=20, allow_redirects=True, headers={"User-Agent": "galileo-migrator/1.0"}).status_code
                except Exception:
                    return u, -1
            with ThreadPoolExecutor(8) as ex:
                url_checks = dict(ex.map(head, urls))
        print_report(metas, skipped_slug, exist_ids, total_in_scope, url_checks)
        return

    # ---- EXECUTE
    bad = [m["wp_id"] for m in metas if m["errors"] or not m["cat_ok"]]
    if bad:
        raise SystemExit(f"Interrotto: articoli con errori di validazione/categoria: {bad}")
    print(f"Creazione di {len(built)} post (skip slug esistenti: {len(skipped_slug)})")
    created = failed = 0
    batch: list[dict] = []
    for b in built:
        doc, meta = b["doc"], b["meta"]
        if f"post-wp-{meta['wp_id']}" in existing_ids:
            continue
        try:
            materialize(doc, lambda u: upload_image(sa, u, cache))
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"  ERRORE immagini wp_id {meta['wp_id']}: {e}")
            continue
        finally:
            save_cache(cache)
        batch.append({"createIfNotExists": doc})
        if len(batch) >= BATCH_DOCS:
            sa.mutate(batch)
            created += len(batch)
            batch = []
            print(f"  creati {created}")
    if batch:
        sa.mutate(batch)
        created += len(batch)
    print(f"Fatto: creati/confermati {created}, falliti {failed}")


if __name__ == "__main__":
    main()
