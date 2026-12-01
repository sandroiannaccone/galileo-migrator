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
from difflib import SequenceMatcher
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
        elif t == "relInline":
            if not (b.get("reference", {}).get("_ref") or (b.get("customTitle") and b.get("customUrl"))):
                errs.append("relInline senza reference né customTitle/customUrl")
        elif t == "socialEmbed":
            if not re.match(r"^https?://", b.get("url", "")):
                errs.append("socialEmbed url non valido")
        elif t == "htmlEmbed":
            if not b.get("code"):
                errs.append("htmlEmbed vuoto")
    return errs


# ----------------------------------------------------------------------------- utility blocchi PT
TRACK_PARAMS = ("srsltid", "_gl", "_ga", "_gac", "fbclid", "gclid")


def clean_url(u: str) -> str:
    """Rimuove utm_* e parametri di tracciamento, e il '#' vuoto."""
    p = urlparse((u or "").strip())
    q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
         if not k.lower().startswith("utm_") and k.lower() not in TRACK_PARAMS]
    return urlunparse(p._replace(query=urlencode(q)))


def btext(b: dict) -> str:
    return "".join(sp["text"] for sp in b.get("children", []))


def link_defs(b: dict) -> dict[str, dict]:
    return {d["_key"]: d for d in b.get("markDefs", []) if d.get("_type") == "link"}


def split_block_at(b: dict, off: int, conv: "Converter") -> tuple[dict | None, dict | None]:
    """Divide un blocco di testo all'offset (sui caratteri concatenati degli span)."""
    parts: list[list[dict]] = [[], []]
    pos = 0
    for sp in b["children"]:
        t = sp["text"]
        a, z = pos, pos + len(t)
        if z <= off:
            parts[0].append(dict(sp))
        elif a >= off:
            parts[1].append(dict(sp))
        else:
            parts[0].append({**sp, "text": t[: off - a]})
            parts[1].append({**sp, "text": t[off - a:]})
        pos = z
    out = []
    for n, spans in enumerate(parts):
        spans = [s_ for s_ in spans if s_["text"]]
        if not spans or not "".join(s_["text"] for s_ in spans).strip():
            out.append(None)
            continue
        spans[0]["text"] = spans[0]["text"].lstrip()
        spans[-1]["text"] = spans[-1]["text"].rstrip()
        spans = [s_ for s_ in spans if s_["text"]]
        used = {m for s_ in spans for m in s_["marks"]}
        key = conv.key()
        for i, s_ in enumerate(spans):
            s_["_key"] = f"{key}{i}"
        out.append({"_type": "block", "_key": key, "style": b["style"],
                    "markDefs": [d for d in b["markDefs"] if d["_key"] in used], "children": spans})
    return out[0], out[1]


# ----------------------------------------------------------------------------- recensioni libri
BOOK_CL = {
    "PUB": re.compile(r"\b(editore|casa editrice|edizioni|raffaello cortina|il mulino|il pensiero scientifico|"
                      r"bollati boringhieri|carocci|salerno editrice|dedalo|codice|castelvecchi|einaudi|adelphi|"
                      r"laterza|zanichelli|bompiani|mondadori|feltrinelli|il saggiatore|giunti|hoepli)\b", re.I),
    "PAGES": re.compile(r"(\bpp?\.?\s*\d{1,4}\b|\b\d{2,4}\s*(pagine|pag\.))", re.I),
    "PRICE": re.compile(r"(€\s*\d|\b\d+(?:[.,]\d{1,2})?\s*(€|euro)\b|\beuro\s*\d)", re.I),
    "ISBN": re.compile(r"\bISBN\b"),
    "TRAD": re.compile(r"\b(traduzione di|tradotto da|traduzione:)", re.I),
}
PUBLISHERS = [
    (r"raffaello cortina(?:\s+ed(?:itore|\.)?)?", "Raffaello Cortina Editore"),
    (r"il mulino", "Il Mulino"),
    (r"il pensiero scientifico(?:\s+editore)?", "Il Pensiero Scientifico Editore"),
    (r"edizioni dedalo|dedalo", "Edizioni Dedalo"),
    (r"codice edizioni|edizioni codice", "Codice Edizioni"),
    (r"bollati boringhieri", "Bollati Boringhieri"),
    (r"carocci(?:\s+editore)?", "Carocci Editore"),
    (r"salerno editrice", "Salerno Editrice"),
    (r"castelvecchi", "Castelvecchi"),
    (r"einaudi", "Einaudi"), (r"adelphi", "Adelphi"), (r"laterza", "Laterza"),
    (r"zanichelli", "Zanichelli"), (r"bompiani", "Bompiani"), (r"il saggiatore", "Il Saggiatore"),
]
PARTICLES = {"de", "di", "da", "del", "della", "van", "von", "der", "den", "le", "la", "dal", "dos", "ibn", "bin", "al", "el"}
IMG_RE = re.compile(r"<img\b[^>]*>", re.I)


def img_is_vertical(tag: Tag) -> bool:
    w, h = tag.get("width"), tag.get("height")
    try:
        W, H = int(w), int(h)
    except (TypeError, ValueError):
        f = re.search(r"-(\d{2,4})x(\d{2,4})\.(?:jpe?g|png|webp)", tag.get("src") or "", re.I)
        W, H = (int(f.group(1)), int(f.group(2))) if f else (0, 0)
    return bool(W and H >= 1.25 * W)


def img_source_url(img: Tag, att: dict[int, dict]) -> tuple[str | None, bool]:
    """URL a risoluzione piena: attachments (wp-image-ID) altrimenti src senza suffisso -WxH."""
    att_id = None
    for c in img.get("class") or []:
        m = re.fullmatch(r"wp-image-(\d+)", c)
        if m:
            att_id = int(m.group(1))
    row = att.get(att_id) if att_id else None
    if row and row["url"]:
        url, from_att = row["url"], True
    else:
        src = (img.get("data-src") or img.get("src") or "").strip()
        if not src:
            return None, False
        url, from_att = full_res_url(src), False
    if url.startswith("//"):
        url = "https:" + url
    elif url.startswith("/"):
        url = SITE + url
    return url, from_att


def _is_name(seg: str) -> bool:
    toks = seg.strip().split()
    if not 2 <= len(toks) <= 5:
        return False
    for t in toks:
        if re.fullmatch(r"[A-ZÀ-Ý]\.", t) or t.lower() in PARTICLES:
            continue
        if re.fullmatch(r"[A-ZÀ-Ý][\w’'\-]*", t) and not re.search(r"\d", t):
            continue
        return False
    return True


def _is_names(seg: str) -> bool:
    parts = [p for p in re.split(r"\s+e\s+|\s*&\s*|,\s*", seg.strip()) if p.strip()]
    return bool(parts) and all(_is_name(p) for p in parts)


def parse_book_card(text: str, link_url: str = "", pre_link_text: str = "", link_text: str = "") -> dict:
    """Estrae bookAuthor / bookTitle / publisher da una didascalia tipo
    'Autore, Titolo. Editore, anno, pp. N, € P'. Restituisce anche 'flags' per i casi dubbi."""
    flags: list[str] = []
    t = clean_text(text)
    m = re.search(r"[\s,\-–.]*\bpp?\.?\s*\d", t, re.I) or re.search(r"[\s,\-–.]*€\s*\d", t)
    if m:
        t = t[: m.start()]
    t = t.strip(" ,-–.")
    publisher, head = None, t
    best = None
    for pat, canon in PUBLISHERS:
        for mm in re.finditer(r"\b(?:%s)\b" % pat, t, re.I):
            if best is None or mm.start() > best[0]:
                best = (mm.start(), canon)
    if best:
        publisher, head = best[1], t[: best[0]]
    else:
        mm = re.search(r"\.\s+([^.]+?)[,\s]*(?:19|20)\d\d\s*$", t)
        if mm:
            publisher, head = clean_text(mm.group(1)), t[: mm.start() + 1]
            flags.append("editore-non-noto")
        else:
            flags.append("editore-?")
    head = head.strip(" ,-–.")
    head = re.sub(r"[.,]?\s*A cura di .*$", "", head, flags=re.I).strip(" ,-–.")

    author = title = None
    if pre_link_text and link_text and not any(p.search(link_text) for p in (BOOK_CL["PAGES"], BOOK_CL["PRICE"])):
        author, title = pre_link_text.strip(" ,-–."), link_text.strip(" ,-–.")
    if not author:
        left, sep, right = head.partition(" - ")
        if sep and _is_names(left) and right.strip():
            author, title = left.strip(), right.strip()
    if not author:
        segs = head.split(", ")
        i, names = 0, []
        while i < len(segs) - 1 and _is_names(segs[i]):
            names.append(segs[i].strip())
            i += 1
        if names:
            author, title = ", ".join(names), ", ".join(segs[i:]).strip()
    if not author:
        mm = re.search(r"(?<=\w{3})\.\s+", head)
        if mm and _is_names(head[: mm.start()]):
            author, title = head[: mm.start()].strip(), head[mm.end():].strip()
    if not author:
        us = re.search(r"/scheda-libro/([a-z0-9\-]+)/", link_url or "")
        if us:
            n = len(us.group(1).split("-"))
            words = head.split()
            if len(words) > n:
                author, title = " ".join(words[:n]), " ".join(words[n:])
                flags.append("autore-da-slug-url")
    if not author:
        flags.append("autore/titolo-non-separati")
        author, title = "", head
    return {"bookAuthor": author or "", "bookTitle": (title or "").strip(" ,-–."), "publisher": publisher or "", "flags": flags}


def extract_review(content: str, att: dict[int, dict], has_libri_tag: bool) -> tuple[str, dict | None]:
    """Cerca il [caption] con copertina + scheda libro. Restituisce (content senza quel caption, info)."""
    for m in SC_CAPTION.finditer(content or ""):
        soup = BeautifulSoup(m.group(2), "html.parser")
        img = soup.find("img")
        if img is None:
            continue
        links = [a for a in soup.find_all("a", href=True) if not a.find("img")]
        img_url, from_att = img_source_url(img, att)
        vertical = img_is_vertical(img)
        for a in soup.find_all("a"):
            if a.find("img"):
                a.decompose()
        img.extract()
        full = clean_text(soup.get_text(" "))
        clues = {k for k, p in BOOK_CL.items() if p.search(full)}
        if len(clues) < 2 or len(full) > 500 or not img_url:
            continue
        if not (vertical or has_libri_tag):
            continue
        pre = link_txt = ""
        link_url = clean_url(links[0]["href"]) if links else ""
        if links:
            first = links[0]
            frag = str(soup)
            idx = frag.find(str(first))
            if idx > 0:
                pre = html_to_text(frag[:idx])
            link_txt = clean_text(first.get_text(" "))
        card = parse_book_card(full, link_url, pre, link_txt)
        card.update({"url": link_url, "cover_url": img_url, "cover_from_attachments": from_att,
                     "vertical": vertical, "caption_text": full, "clues": sorted(clues)})
        return content[: m.start()] + content[m.end():], card
    return content, None


# ----------------------------------------------------------------------------- credits immagine
CREDIT_LABEL = re.compile(r"^\W*(Credits?|Crediti|Foto(?: di copertina)?|Immagine(?: di copertina)?|Photo|Cover|Copertina)\b", re.I)
CREDIT_REST = re.compile(r"^\s*(?:(?:immagine|foto|image|photo|cover|copertina)\s*(?:di copertina)?\s*(?:\([^)]*\)\s*)?)?(?:[:\-–]\s*|(?:di|da|by)\s+)", re.I)
PHOTO_PATH = re.compile(r"/(photos?|foto|illustrations?|vectors?|videos?)/", re.I)
PLATFORMS = {"unsplash": "Unsplash", "pixabay": "Pixabay", "pexels": "Pexels", "wikimedia commons": "Wikimedia Commons",
             "wikimedia": "Wikimedia", "wikipedia": "Wikipedia", "flickr": "Flickr"}
_PLAT = r"(wikimedia commons|wikimedia|unsplash|pixabay|pexels|wikipedia|flickr)"
PLAT_RE = re.compile(r"\s*,?\s+(?:su|da|via|on|from)\s+" + _PLAT + r"\b|\s*/\s*" + _PLAT + r"\b", re.I)
CAPTION_IS_CREDIT = re.compile(r"^\s*[\(\[]?\s*(foto|credit|credits|crediti|immagine|photo|courtesy)\b|unsplash|pixabay|pexels|wikimedia", re.I)
TRAILING_PAREN_CREDIT = re.compile(r"\(\s*((?:Credits?|Crediti|Foto|Immagine|Photo|Cover|Copertina)\b[^()]*)\)\s*$", re.I)


def normalize_credit(text: str) -> str:
    """Toglie parentesi esterne e prefissi (Credits immagine di copertina:, Foto di, ...), uniforma
    i connettori verso le piattaforme in 'Autore / Piattaforma'."""
    t = clean_text(text)
    for _ in range(2):
        t = t.strip()
        m = re.fullmatch(r"\((.*)\)", t)
        if m:
            t = m.group(1).strip()
        lm = CREDIT_LABEL.match(t)
        if lm:
            rest = t[lm.end():]
            rm = CREDIT_REST.match(rest)
            if rm:
                t = rest[rm.end():]
                continue
        break
    t = PLAT_RE.sub(lambda m: " / " + PLATFORMS[(m.group(1) or m.group(2)).lower()], t)
    return t.strip(" ,;:")


def caption_is_credit(caption: str) -> bool:
    return bool(caption and CAPTION_IS_CREDIT.search(caption))


def pick_credit_url(hrefs: list[str]) -> str | None:
    if not hrefs:
        return None
    if len(hrefs) > 1:
        for h in hrefs:
            p = urlparse(h)
            if re.search(r"(unsplash|pixabay)\.com$", p.netloc.lower()) and PHOTO_PATH.search(p.path):
                return clean_url(h)
    return clean_url(hrefs[0])


def extract_credits(blocks: list[dict], conv: "Converter", has_main_image: bool) -> dict | None:
    """Ultimi 2 elementi del body (blocchi di testo <= 160 caratteri) -> credit dell'immagine di copertina."""
    for i in range(len(blocks) - 1, max(len(blocks) - 3, -1), -1):
        b = blocks[i]
        if b["_type"] != "block" or b["style"] != "normal":
            continue
        raw = btext(b)
        if len(clean_text(raw)) > 160:
            continue
        keep, cb, via = None, b, False
        if re.match(r"^\W*via\s*:", raw, re.I):
            mm = re.search(r"\bImmagine\s*:", raw, re.I)
            if not mm:
                continue
            keep, cb = split_block_at(b, mm.start(), conv)
            via = True
            if cb is None:
                continue
        ctext = btext(cb).strip()
        lm = CREDIT_LABEL.match(ctext)
        if not lm:
            continue
        vm = re.search(r"\s+Via\s*:\s", btext(cb)[lm.end():] + " ", re.I)
        if vm and keep is None:  # "Credits: X Via: Wired.it" -> il "Via" resta nel corpo
            cb, keep = split_block_at(cb, lm.end() + vm.start(), conv)
            via = True
            if cb is None:
                continue
            ctext = btext(cb).strip()
        credit_text = normalize_credit(ctext)
        if not credit_text:
            continue
        defs = link_defs(cb)
        hrefs = []
        for sp in cb["children"]:
            for mk in sp["marks"]:
                if mk in defs and defs[mk]["href"] not in hrefs:
                    hrefs.append(defs[mk]["href"])
        info = {"creditText": credit_text, "creditUrl": pick_credit_url(hrefs), "label": lm.group(1),
                "via_split": via, "n_links": len(hrefs), "pos": i - len(blocks), "applied": has_main_image,
                "kind": "blocco"}
        if has_main_image:
            if via and keep is not None:
                blocks[i] = keep
            else:
                del blocks[i]
        return info
    return None


def extract_paren_credit(blocks: list[dict], conv: "Converter", has_main_image: bool) -> dict | None:
    """Ultimo blocco di testo che termina con '(Credits immagine di copertina: ...)' / '(Foto: ...)':
    estrae il credit e toglie solo la parentesi dal fondo, lasciando la frase precedente."""
    for i in range(len(blocks) - 1, max(len(blocks) - 3, -1), -1):
        b = blocks[i]
        if b["_type"] != "block":
            continue
        if b["style"] != "normal":
            return None
        raw = btext(b)
        m = TRAILING_PAREN_CREDIT.search(raw)
        if not m:
            return None
        before, cb = split_block_at(b, m.start(), conv)
        if cb is None:
            return None
        credit_text = normalize_credit(btext(cb))
        if not credit_text:
            return None
        defs = link_defs(cb)
        hrefs = []
        for sp in cb["children"]:
            for mk in sp["marks"]:
                if mk in defs and defs[mk]["href"] not in hrefs:
                    hrefs.append(defs[mk]["href"])
        info = {"creditText": credit_text, "creditUrl": pick_credit_url(hrefs), "label": "(parentesi)",
                "via_split": False, "n_links": len(hrefs), "pos": i - len(blocks), "applied": has_main_image,
                "kind": "parentesi"}
        if has_main_image:
            if before is not None:
                blocks[i] = before
            else:
                del blocks[i]
        return info
    return None


# ----------------------------------------------------------------------------- "Leggi anche" -> relInline
PREFIX_RE = re.compile(r"^\W*leggi\s+(?:anche|pure)(\s+su\s+galileo)?\W*$", re.I)
NON_ARTICLE_PARTS = {"wp-content", "wp-admin", "wp-json", "tag", "category", "author", "page", "feed", "wp-includes"}


def norm_alnum(s_: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", html.unescape(s_ or "").lower().replace("’", "'").replace("‘", "'"))


class LinkResolver:
    """Risolve un href interno a galileonet.it in: reference a post Sanity oppure dati custom per l'archivio MDX."""

    def __init__(self, conn: sqlite3.Connection, att: dict[int, dict], mp: "Mappers",
                 slug_to_id: dict[str, str], existing_ids: set[str], queue_wp: set[int]):
        self.att, self.mp, self.slug_to_id, self.existing_ids, self.queue_wp = att, mp, slug_to_id, existing_ids, queue_wp
        conn.row_factory = sqlite3.Row
        self.db = {r["slug"]: r for r in conn.execute(
            "SELECT wp_id, slug, title, pub_date, categories, thumbnail_id, is_deleted FROM articles")}
        skip = json.loads(SKIP_FILE.read_text(encoding="utf-8"))
        self.skip_by_wp_slug = {x["wp_slug"]: x for x in skip}
        self.skip_wp = {x["wp_id"] for x in skip}
        red = json.loads((BASE / "redirects_manual.json").read_text(encoding="utf-8"))
        self.redir = {x["wp_slug"]: x["sanity_slug"] for x in red}
        self.stats: Counter = Counter()
        self.live_ids: set[str] | None = None

    @staticmethod
    def slug_of(href: str) -> str | None:
        p = urlparse(href.strip())
        host = p.netloc.lower().replace("www.", "")
        if host != "galileonet.it":
            return None
        parts = [x for x in p.path.split("/") if x]
        if not parts or parts[0] in NON_ARTICLE_PARTS or any(x in NON_ARTICLE_PARTS for x in parts[:2]):
            return None
        last = parts[-1]
        if re.fullmatch(r"\d+", last):
            return None
        return last

    def resolve(self, href: str, cur_wp: int, cur_pub: str) -> tuple[dict | None, str]:
        """-> (target, motivo). target = {'kind': 'sanity'|'mdx', ...}"""
        slug = self.slug_of(href)
        if not slug:
            return None, "link-non-articolo"
        sid = None
        if slug in self.redir:
            sid = self.slug_to_id.get(self.redir[slug])
        if not sid and slug in self.skip_by_wp_slug:
            c = self.skip_by_wp_slug[slug]["sanity_id"]
            sid = c if c in self.existing_ids else self.slug_to_id.get(self.skip_by_wp_slug[slug]["sanity_slug"])
        if not sid and slug in self.slug_to_id:
            sid = self.slug_to_id[slug]
        if sid:
            if sid == f"post-wp-{cur_wp}":
                return None, "self-link"
            return {"kind": "sanity", "ref": sid, "weak": False, "src": "gia-su-sanity"}, "ok"
        r = self.db.get(slug)
        if r is None:
            return None, "slug-assente-nel-db"
        if r["is_deleted"]:
            return None, "articolo-eliminato"
        if r["wp_id"] == cur_wp:
            return None, "self-link"
        if r["wp_id"] in self.skip_wp:
            return None, "skip-senza-id-sanity"
        if r["pub_date"] >= MIN_DATE:
            if r["wp_id"] not in self.queue_wp:
                return None, "post>=2025-fuori-coda"
            ref_id = f"post-wp-{r['wp_id']}"
            # weak se il target è successivo o non esisterà dopo questa esecuzione (es. --wp-ids parziale)
            weak = r["pub_date"] > cur_pub or (self.live_ids is not None and ref_id not in self.live_ids)
            return {"kind": "sanity", "ref": ref_id, "weak": weak, "src": "in-coda"}, "ok"
        cat = self.mp.category(r)[0]
        img = None
        tid = (r["thumbnail_id"] or "").strip()
        if tid.isdigit() and int(tid) in self.att and self.att[int(tid)]["url"]:
            img = self.att[int(tid)]["url"]
        return {"kind": "mdx", "title": clean_text(html.unescape(r["title"] or "")), "url": f"/articoli/{r['slug']}",
                "kicker": cat, "image": img}, "ok"


def parse_link_block(b: dict) -> tuple[str, str, str | None] | None:
    """Blocco con UN solo link interno e testo non-link vuoto o = prefisso 'Leggi anche'.
    -> (href, anchor, prefisso|None)."""
    if b["_type"] != "block" or b["style"] != "normal":
        return None
    defs = link_defs(b)
    hrefs, linked, unlinked = set(), [], []
    for sp in b["children"]:
        ks = [m for m in sp["marks"] if m in defs]
        if ks:
            hrefs.add(defs[ks[0]]["href"])
            linked.append(sp["text"])
        else:
            unlinked.append(sp["text"])
    if len(hrefs) != 1:
        return None
    href = next(iter(hrefs))
    if not re.match(r"https?://(www\.)?galileonet\.it/", href, re.I) or "/wp-content/" in href:
        return None
    unl = clean_text("".join(unlinked))
    anchor = clean_text("".join(linked))
    if not anchor:
        return None
    if re.fullmatch(r"[\W_]*", unl):
        return href, anchor, None
    if PREFIX_RE.match(unl):
        return href, anchor, unl
    return None


def build_rel_inline(conv: "Converter", target: dict) -> dict:
    blk = {"_type": "relInline", "_key": conv.key()}
    if target["kind"] == "sanity":
        ref = {"_type": "reference", "_ref": target["ref"]}
        if target["weak"]:
            ref["_weak"] = True
        blk["reference"] = ref
    else:
        blk["customTitle"] = target["title"]
        blk["customUrl"] = target["url"]
        if target["kicker"]:
            blk["customKicker"] = target["kicker"]
        if target["image"]:
            blk["customImageUrl"] = target["image"]
    return blk


def convert_leggi_anche(conv: "Converter", resolver: LinkResolver, cur_wp: int, cur_pub: str) -> list[dict]:
    """Sostituisce in conv.blocks i blocchi isolati A/B/D/F con relInline. Restituisce il log."""
    blocks, out, log = conv.blocks, [], []
    i = 0
    while i < len(blocks):
        b = blocks[i]
        pl = parse_link_block(b)
        kind, consumed, anchor, href = None, 1, None, None
        if pl:
            href, anchor, prefix = pl
            if prefix:
                kind = "B" if PREFIX_RE.match(prefix).group(1) else "A"
            else:
                kind = "D"
        elif (b["_type"] == "block" and b["style"] == "normal" and not b["markDefs"]
              and PREFIX_RE.match(clean_text(btext(b))) and i + 1 < len(blocks)):
            nb = parse_link_block(blocks[i + 1])
            if nb and nb[2] is None:
                href, anchor, _ = nb
                kind, consumed = "F", 2
        if kind:
            target, why = resolver.resolve(href, cur_wp, cur_pub)
            if target and kind == "D":
                ttl = target["title"] if target["kind"] == "mdx" else None
                if ttl is None:  # titolo del post Sanity di destinazione: dal DB se possibile
                    slug = resolver.slug_of(href)
                    r = resolver.db.get(slug)
                    ttl = clean_text(html.unescape(r["title"])) if r else ""
                a, t_ = norm_alnum(anchor), norm_alnum(ttl)
                if not t_ or SequenceMatcher(None, a, t_).ratio() < 0.75:
                    target, why = None, "D-anchor-diverso-dal-titolo"
            if target:
                out.append(build_rel_inline(conv, target))
                log.append({"kind": kind, "target": target["kind"], "weak": target.get("weak", False),
                            "src": target.get("src", "mdx"), "href": href})
                i += consumed
                continue
            log.append({"kind": kind, "target": None, "why": why, "href": href})
        out.append(b)
        i += 1
    conv.blocks = out
    return log


# ----------------------------------------------------------------------------- dati DB
def load_attachments(conn: sqlite3.Connection) -> dict[int, dict]:
    return {i: {"url": u, "alt": a or "", "caption": c or "", "title": t or ""}
            for i, u, t, c, a in conn.execute(
                "SELECT attachment_id, url, title, caption, alt FROM attachments")}


def load_articles(conn: sqlite3.Connection, args) -> list[sqlite3.Row]:
    skip = {x["wp_id"] for x in json.loads(SKIP_FILE.read_text(encoding="utf-8"))}
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM articles WHERE is_deleted = 0 AND pub_date >= ? ORDER BY pub_date ASC, wp_id ASC",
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
def build(row, mp: Mappers, att: dict[int, dict], cache: dict[str, str], resolver: "LinkResolver | None" = None) -> dict:
    wp_id = row["wp_id"]
    cat_name, cat_id = mp.category(row)
    auth_ids, auth_missing = mp.authors(row)
    tag_ids, tag_missing = mp.tags(row)
    libri_id = mp.tag_ids.get(s.norm_key("libri"))
    had_libri = bool(libri_id and libri_id in tag_ids)

    # 1) recensione libro: estrae il [caption] con copertina + scheda dal contenuto grezzo
    content, review = extract_review(row["content"], att, had_libri)
    conv = convert_body(wp_id, content, att)
    # 2) "Leggi anche" -> relInline
    rel_log = convert_leggi_anche(conv, resolver, wp_id, row["pub_date"]) if resolver else []

    cover = None
    tid = (row["thumbnail_id"] or "").strip()
    if tid.isdigit() and int(tid) in att and att[int(tid)]["url"]:
        a = att[int(tid)]
        cover = {"url": a["url"], "alt": a["alt"], "caption": a["caption"]}
    # 3) credits immagine di copertina (ultimi 2 blocchi)
    caption_spurious, caption_raw = False, None
    if cover and caption_is_credit(cover["caption"]):  # la "caption" dell'attachment è in realtà un credit
        caption_spurious, caption_raw = True, cover["caption"]
        cover["caption"] = ""
    credit = extract_credits(conv.blocks, conv, bool(cover))
    if not credit:
        credit = extract_paren_credit(conv.blocks, conv, bool(cover))
    if not credit and caption_spurious:
        ct = normalize_credit(caption_raw)
        if ct:
            credit = {"creditText": ct, "creditUrl": None, "label": "(caption attachment)", "via_split": False,
                      "n_links": 0, "pos": 0, "applied": True, "kind": "fallback-caption"}
    abstract, abs_src = make_abstract(row, conv.blocks)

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
        if credit and credit["applied"]:
            mi["creditText"] = credit["creditText"]
            if credit["creditUrl"]:
                mi["creditUrl"] = credit["creditUrl"]
        doc["mainImage"] = mi

    if review:
        doc["isReview"] = True
        bd = {"bookTitle": review["bookTitle"] or doc["title"],
              "bookCover": {"_type": "image", "_sourceUrl": review["cover_url"]}}
        if review["bookAuthor"]:
            bd["bookAuthor"] = review["bookAuthor"]
        if review["publisher"]:
            bd["publisher"] = review["publisher"]
        if review["url"]:
            bd["url"] = review["url"]
        doc["bookDetails"] = bd
        if libri_id and not had_libri:
            doc.setdefault("tags", []).append({"_type": "reference", "_ref": libri_id,
                                               "_key": hashlib.sha1(f"{wp_id}:t:libri".encode()).hexdigest()[:12]})

    meta = {
        "wp_id": wp_id, "slug": row["slug"], "title": doc["title"], "abs_src": abs_src,
        "cat": cat_name, "cat_ok": bool(cat_id), "auth_missing": auth_missing, "n_auth": len(auth_ids),
        "tag_missing": tag_missing, "n_tags": len(tag_ids), "cover": bool(cover),
        "thumbnail_id": tid, "conv": conv, "errors": validate_body(conv.blocks),
        "review": review, "had_libri": had_libri, "libri_tag_available": bool(libri_id),
        "rel_log": rel_log, "credit": credit,
        "caption_spurious": caption_spurious, "caption_raw": caption_raw,
        "main_caption": cover["caption"] if cover else None,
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
    if "bookDetails" in doc and "bookCover" in doc["bookDetails"]:
        fix(doc["bookDetails"]["bookCover"])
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


def print_extras(metas: list[dict], overwrite: bool) -> None:
    sep = "=" * 78
    reviews = [m for m in metas if m["review"]]
    print(f"\n{sep}\nRECENSIONI LIBRI (isReview + bookDetails): {len(reviews)} rilevate\n{sep}")
    print(f"{'wp_id':>7} | {'bookAuthor':32.32} | {'bookTitle':46.46} | {'publisher':30.30} | cop | url | tag libri | note")
    for m in reviews:
        rv = m["review"]
        tag = "gia'" if m["had_libri"] else ("AGGIUNTO" if m["libri_tag_available"] else "MANCA id tag")
        note = ",".join(rv["flags"]) or "-"
        print(f"{m['wp_id']:>7} | {rv['bookAuthor']:32.32} | {rv['bookTitle']:46.46} | {rv['publisher']:30.30} | "
              f"{'si' if rv['cover_url'] else 'no':3} | {'si' if rv['url'] else 'no':3} | {tag:9} | {note}")
    print(f"   copertine da attachments (res. piena): {sum(1 for m in reviews if m['review']['cover_from_attachments'])}/{len(reviews)} "
          f"| immagine verticale: {sum(1 for m in reviews if m['review']['vertical'])}/{len(reviews)} "
          f"| con flag di dubbio: {sum(1 for m in reviews if m['review']['flags'])}")
    print(f"   tag 'libri' aggiunto: {[m['wp_id'] for m in reviews if not m['had_libri'] and m['libri_tag_available']]}")

    logs = [(m["wp_id"], e) for m in metas for e in m["rel_log"]]
    done = [(w, e) for w, e in logs if e["target"]]
    print(f"\n{sep}\nRELINLINE da 'Leggi anche'\n{sep}")
    print(f"Blocchi candidati (A/B/D/F con 1 link interno): {len(logs)} | convertiti: {len(done)} | lasciati paragrafo: {len(logs)-len(done)}")
    print(f"   convertiti per pattern: {dict(Counter(e['kind'] for _, e in done))}")
    ref = [e for _, e in done if e["target"] == "sanity"]
    print(f"   con reference Sanity: {len(ref)}  (già su Sanity: {sum(1 for e in ref if e['src']=='gia-su-sanity')}, "
          f"in coda >=2025: {sum(1 for e in ref if e['src']=='in-coda')}, di cui weak/forward: {sum(1 for e in ref if e['weak'])})")
    print(f"   con custom* verso MDX (<2025): {sum(1 for _, e in done if e['target']=='mdx')}")
    print(f"   motivi di non conversione: {dict(Counter(e['why'] for _, e in logs if not e['target']))}")
    print(f"   articoli con almeno un relInline: {len({w for w, _ in done})}")
    kicker_missing = 0
    for m in metas:
        pass

    cr = [(m["wp_id"], m["credit"]) for m in metas if m["credit"]]
    applied = [(w, c) for w, c in cr if c["applied"]]
    print(f"\n{sep}\nCREDITS IMMAGINE (mainImage.creditText / creditUrl)\n{sep}")
    print(f"Credit rilevati negli ultimi 2 blocchi: {len(cr)} | applicati (articolo con copertina): {len(applied)} | "
          f"senza mainImage (lasciati nel corpo): {len(cr)-len(applied)}")
    print(f"   con creditUrl: {sum(1 for _, c in applied if c['creditUrl'])} | senza link: {sum(1 for _, c in applied if not c['creditUrl'])} "
          f"| caso 'Via:... Immagine:' (Via lasciato nel corpo): {sum(1 for _, c in applied if c['via_split'])}")
    print(f"   etichette: {dict(Counter(c['label'].lower() for _, c in applied))}")
    print(f"   articoli con >=2 link nel credit: {sum(1 for _, c in applied if c['n_links'] >= 2)}")
    spur = [m for m in metas if m["caption_spurious"]]
    paren = [(w, c) for w, c in applied if c["kind"] == "parentesi"]
    fb = [(w, c) for w, c in applied if c["kind"] == "fallback-caption"]
    print(f"\nPULIZIA mainImage.caption: caption spuri (in realtà credit) ripuliti: {len(spur)} "
          f"| usati come fallback per creditText: {len(fb)} | scartati perché il credit era già nel testo: {len(spur)-len(fb)}")
    print(f"CREDIT TRA PARENTESI in coda all'ultimo paragrafo intercettati: {len(paren)}  wp_id={[w for w, _ in paren]}")
    print(f"   per origine del credit: {dict(Counter(c['kind'] for _, c in applied))}")
    print("   caption spuri scartati (wp_id | testo originale):")
    for m in spur[:12]:
        print(f"     {m['wp_id']} | {m['caption_raw'][:90]!r}")
    by_id = {m["wp_id"]: m for m in metas}
    ex, used = [], set()
    for pool in (paren, fb, [x for x in applied if x[1]["via_split"]], applied):
        for w, c in pool:
            if len(ex) >= 10:
                break
            host = urlparse(c["creditUrl"] or "").netloc.replace("www.", "")
            if w not in used and (pool is applied or (c["kind"], host) not in {(e[1]["kind"], urlparse(e[1]["creditUrl"] or "").netloc.replace("www.", "")) for e in ex}):
                used.add(w)
                ex.append((w, c))
    print("   10 esempi normalizzati (wp_id | mainImage.caption | creditText | creditUrl | origine):")
    for w, c in ex[:10]:
        print(f"   {w} | {by_id[w]['main_caption']!r} | {c['creditText'][:70]!r} | {c['creditUrl']} | {c['kind']}")
    print(f"\nOrdine export: pub_date ASC | scrittura: {'createOrReplace' if overwrite else 'createIfNotExists'}")


# ----------------------------------------------------------------------------- main
def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="(default) nessuna scrittura su Sanity")
    ap.add_argument("--execute", action="store_true", help="carica immagini e crea i post")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--wp-ids", type=str)
    ap.add_argument("--check-urls", action="store_true", help="in dry-run: HEAD sugli URL immagine")
    ap.add_argument("--overwrite", action="store_true",
                    help="usa createOrReplace (anche per i post-wp-N già presenti) invece di createIfNotExists; "
                         "gli articoli in skip_wp_ids.json non vengono mai toccati")
    args = ap.parse_args()
    if args.execute and args.dry_run:
        raise SystemExit("--execute e --dry-run sono incompatibili")
    execute = args.execute

    print(f"Modalità: {'EXECUTE' if execute else 'DRY-RUN (nessuna scrittura / upload)'}"
          f" | {'createOrReplace (--overwrite)' if args.overwrite else 'createIfNotExists'} | ordine: pub_date ASC")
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
    skip_wp = {x["wp_id"] for x in json.loads(SKIP_FILE.read_text(encoding="utf-8"))}
    # coda = tutti gli articoli >= 2025 non in skip (anche con --wp-ids/--limit, per risolvere i link)
    queue_wp = {r_["wp_id"] for r_ in conn.execute(
        "SELECT wp_id FROM articles WHERE is_deleted = 0 AND pub_date >= ?", (MIN_DATE,)) if r_["wp_id"] not in skip_wp}
    resolver = LinkResolver(conn, att, mp, slug_to_id, existing_ids, queue_wp)
    resolver.live_ids = set(existing_ids) | {f"post-wp-{r_['wp_id']}" for r_ in rows}
    built, skipped_slug, exist_ids, seen_slug = [], [], [], {}
    for r in rows:
        assert r["wp_id"] not in skip_wp, f"wp_id {r['wp_id']} è in skip_wp_ids.json"
        own = slug_to_id.get(r["slug"]) == f"post-wp-{r['wp_id']}"
        if r["slug"] in slug_to_id and not (args.overwrite and own):
            skipped_slug.append((r["wp_id"], r["slug"], slug_to_id[r["slug"]]))
            continue
        if r["slug"] in seen_slug:
            skipped_slug.append((r["wp_id"], r["slug"], f"duplicato interno con wp_id {seen_slug[r['slug']]}"))
            continue
        seen_slug[r["slug"]] = r["wp_id"]
        if f"post-wp-{r['wp_id']}" in existing_ids:
            exist_ids.append(r["wp_id"])
        built.append(build(r, mp, att, cache, resolver))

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
        print_extras(metas, args.overwrite)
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
        if f"post-wp-{meta['wp_id']}" in existing_ids and not args.overwrite:
            continue
        try:
            materialize(doc, lambda u: upload_image(sa, u, cache))
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"  ERRORE immagini wp_id {meta['wp_id']}: {e}")
            continue
        finally:
            save_cache(cache)
        batch.append({("createOrReplace" if args.overwrite else "createIfNotExists"): doc})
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
