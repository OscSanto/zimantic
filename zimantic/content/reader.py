from __future__ import annotations

import codecs
import json
import logging
import posixpath
import re
import time
import unicodedata
from collections.abc import Iterator
from html import unescape
from html.parser import HTMLParser
from typing import TYPE_CHECKING, Any, ClassVar, Protocol, cast
from urllib.parse import unquote, urlsplit

if TYPE_CHECKING:
    from libzim.reader import Archive

from ..indexing.types import EntryRecord
from ..libzim_compat import get_entry_by_id
from ..redirects import RedirectError, resolve_redirect_entry
from .defaults import DEFAULT_MAX_HTML_BYTES, DEFAULT_PREVIEW_CHARS
from .path import normalize_archive_path

logger = logging.getLogger(__name__)

try:
    from selectolax.lexbor import LexborHTMLParser
except ImportError:
    LexborHTMLParser = None


def resolve_archive_href(
    base_path: str, href: str, *, unquote_path: bool = True
) -> str | None:
    parsed = urlsplit(href.strip())
    if parsed.scheme or parsed.netloc or not parsed.path:
        return None
    path = unquote(parsed.path) if unquote_path else parsed.path
    candidate = (
        path
        if path.startswith("/")
        else posixpath.join(posixpath.dirname(base_path), path)
    )
    return normalize_archive_path(candidate)


try:
    from libzim.reader import set_cluster_cache_max_size
except ImportError:
    pass
else:
    # libzim undercounts this cache: its 16 MB default really used ~170 MB.
    # 1 MB used ~4 MB and was not slower.
    set_cluster_cache_max_size(1 << 20)  # 1*2^20 = ~1MB

# Best-effort budget for one entry parse (HTML or PDF). Parsers check a shared
# deadline cooperatively during DOM traversal/PDF pages and return the partial
# result. Native HTML DOM construction is not interruptible. The builder passes
# no timeout (offline; skipping entries would silently degrade the index); the
# runtime preview path uses this default.
DEFAULT_PARSE_TIMEOUT = 5.0

# Parsing bookkeeping keeps one open block per candidate tag. Beyond this many
# nested containers the page is not prose: stop accumulating text for the outer
# blocks (marking them overflow) so per-chunk work stays bounded instead of
# growing with nesting depth.
MAX_ACTIVE_DEPTH = 200


class EntrySource(Protocol):
    """The part of a libzim ``Archive`` needed to read one entry by id.

    Companion lookups (``has_entry_by_path``/``get_entry_by_path``) only happen
    for app-shell pages, so keeping this seam narrow lets tests supply small
    in-memory archives without reimplementing the whole ``Archive`` API.
    """

    def get_entry_by_id(self, entry_id: int, /) -> Any: ...


MIN_BLOCK_CHARS = 50    # shorter blocks are ignored; the page remains searchable by title
# Per-item lexical body cap.  It is separate from the short embedding/preview
# excerpt and defaults to 1 MiB, matching the phase-04 global setting.
DEFAULT_MAX_BODY_TEXT_BYTES = 1 << 20
# This protects the builder from pathological decompressed entries while still
# accepting genuinely large articles by default. Profiles can lower it for
# memory-constrained machines.
DEFAULT_MAX_ENTRY_BYTES = 1 << 30
# text/html is the common case; XHTML parses the same way, plain text is split
# into an excerpt with a simple normalization, and PDFs are read through their
# embedded text layer.
_READABLE_MIMETYPES = frozenset({
    "text/html", "application/xhtml+xml", "text/plain", "application/pdf",
})
# Plain-text entries are usually article text (a text-based ZIM), but asset
# bundles also ship licenses, dotfiles and config as text/plain. Skip those so
# they never become search results. License/readme names are matched only in
# their conventional ALL CAPS form so a plain-text article such as
# "License_to_Wed" or a dictionary entry named "license" is still indexed.
_PLAIN_TEXT_ASSET = re.compile(
    r"(^|/)\.[^/]*$"  # dotfiles such as .gitignore
    # Non-prose, machine-readable or media files (with an optional ?query/#frag).
    r"|(?i:\.(?:json|jsonl|ya?ml|toml|ini|cfg|conf|js|mjs|cjs"
    r"|css|scss|less|xml|svg|png|jpe?g|gif|webp|ico|csv|tsv|log|lock|map"
    r"|handlebars|hbs|mustache|twig|liquid|jade|pug|ejs|tmpl|tpl))"
    r"(?:[?#][^/]*)?$"
    # License/notice files, which are conventionally ALL CAPS.
    r"|(^|/)(?:COPYING|LICEN[CS]E|PATENTS?|NOTICE|README|CHANGELOG|AUTHORS"
    r"|CONTRIBUTORS|MAKEFILE|DOCKERFILE)(?:[._-]|$)"
    # Anything inside a bundle's asset directory.
    r"|(?i:(^|/)(?:assets?|static|_static|_assets|media|vendor|node_modules"
    r"|mathjax|fonts?|images?|img|css|js|scripts?|downloads?)/)"
)
# HTML entries that are really assets with a wrong MIME type: an unmistakable
# non-HTML extension (scripts, stylesheets, JSON data, media). zimit crawls
# sometimes label a <site>.js or <site>.css as text/html, which would otherwise
# become a title-only search result.
_HTML_ASSET_PATH = re.compile(
    r"\.(?:js|mjs|cjs|css|scss|less|json|xml|svg|png|jpe?g|gif|webp|ico|map"
    r"|woff2?|ttf|otf|eot|mp3|mp4|webm|pdf)$",
    re.IGNORECASE,
)
REFRESH_SCAN_BYTES = 64 << 10
REFRESH_CONTENT = re.compile(r"^\s*0\s*;\s*url\s*=\s*(.*?)\s*$", re.IGNORECASE)
# Most pages have no meta refresh at all. A cheap marker test over the scan
# window avoids running a full HTMLParser over every article just to find out.
_META_REFRESH_MARKER = re.compile(
    rb"<meta\b[^>]*\bhttp-equiv\s*=\s*[\"']?\s*refresh\b", re.IGNORECASE
)
BOILERPLATE = re.compile(
    r"This article or its section is a stub\."
    r"|You can help by expanding the article\."
    r"|Our robots\.txt blocks googlebot\."
    r"|You're wasting your own time by spamming here\.",
    re.IGNORECASE,
)

# Some ZIMs render every article through a JavaScript app (an "SPA shell"): the
# HTML entry is a tiny stub that meta-refreshes into an app route such as
# index.html#/Bookshelves/Subject/Page, while the real body lives in a companion
# JSON file. Read only the stub and every article collapses onto the shell
# (title "index.html", excerpt "enable JavaScript"); read the JSON and the
# article is searchable by title, full text, and meaning, and its own ZIM path
# deep-links into the app route.
SPA_PAGE_ID = re.compile(r"_(\d+)$")
SPA_CONTENT_PATH = "content/page_content_{id}.json"
# The companion body is normally under "htmlBody"; accept the other keys some
# shells use so more app-shell ZIMs become searchable. "description" is plain
# text (video/playlist/channel metadata) rather than HTML.
SPA_BODY_KEYS = ("htmlBody", "body", "html", "content", "text", "description")
# Not every app bundle uses Kiwix's content JSON. Media bundles (for example
# youtube2zim) keep a "<slug>.json" beside the route, commonly under these
# directories; <slug> is the deep link's last path segment.
SPA_COMPANION_DIRS = ("", "videos", "playlists", "channels", "content", "pages", "posts", "items")
# A tag-like "<p ...>", "<br/>" or "<!doctype" (but not prose such as "a < b").
_HTML_TAG = re.compile(rb"<[a-zA-Z!/][^>]*>")
# A "lang-xx" class token. Pages that ship the same text in many languages
# (TED talks, and other parallel-translation scrapes) mark each copy this way;
# the "lang-default" copy is the document's primary language.
_ELEMENT_LANG = re.compile(r"(?:^|\s)lang-([a-z0-9-]+)")
# Markdown front-matter ("---\n...title: ...\n---") and syntax. ZIMs built from
# a docs/curriculum source (freeCodeCamp and friends) ship the article body as
# text/markdown; the HTML route is only a meta-refresh stub, so the markdown is
# read as the stub's companion.
_YAML_FRONTMATTER = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*\r?\n", re.DOTALL)
_MARKDOWN_FENCE = re.compile(r"```.*?```", re.DOTALL)
_MARKDOWN_SECTION = re.compile(r"(?m)^#{1,6}[ \t]*--[a-z0-9-]+--[ \t]*$")
_MARKDOWN_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_MARKDOWN_HTML = re.compile(r"<[^>]+>")
_MARKDOWN_HEADING = re.compile(r"(?m)^[ \t]{0,3}#{1,6}[ \t]*")
_MARKDOWN_MARKER = re.compile(r"(?m)^[ \t]{0,3}(?:[-*+]|\d+[.)])[ \t]+")
JS_SHELL_MARKERS = (b"<noscript", b'id="app"', b"id='app'")
JS_NOTICE_MAX_CHARS = 300
_PHET_SCRIPT_SRC = re.compile(
    rb"<script\b[^>]*\bsrc\s*=\s*[\"']([^\"']+)",
    re.IGNORECASE,
)
_PHET_PROJECT = re.compile(
    rb"window\.phet\.chipper\.project\s*=\s*[\"']([^\"']+)",
)
_PHET_LOCALE = re.compile(
    rb"window\.phet\.chipper\.locale\s*=\s*[\"']([^\"']+)",
)
_PHET_HTML_LANG = re.compile(
    rb"<html\b[^>]*\blang\s*=\s*[\"']([^\"']+)",
    re.IGNORECASE,
)
# Multi-language PhET ZIMs publish one page per locale. The suffix is the most
# reliable language marker when a page shares a bundle or the bundle omits its
# own locale (for example ``acid-base-solutions_pt_BR.html``).
_PHET_PATH_LOCALE = re.compile(
    r"_([A-Za-z]{2,3}(?:_[A-Za-z]{2,4})?)\.(?:x?html?)$",
    re.IGNORECASE,
)
_PHET_STRINGS_MARKER = b"window.phet.chipper.strings"
_PHET_MAX_BUNDLES = 4

# Page chrome that is navigation, maintenance or boilerplate rather than article
# text. Matching these by id, class token or ARIA role keeps category footers,
# navboxes and tables of contents out of excerpts (and therefore out of the
# embedding), which is a large share of the text on MediaWiki stubs.
SKIP_IDS = frozenset({
    "catlinks", "mw-hidden-catlinks", "printfooter", "footer",
    "toc", "mw-navigation", "sitefooter", "breadcrumbs",
})
SKIP_CLASSES = frozenset({
    "catlinks", "mw-hidden-catlinks", "mw-hidden-cats-hidden",
    "navbox", "vertical-navbox", "navbox-inner", "navbox-styles", "navbar",
    "metadata", "ambox", "mbox", "ombox", "messagebox",
    "toc", "toccolours",
    "mw-editsection", "hatnote", "reflist", "references",
    "mw-references-wrap", "noprint", "mw-jump-link",
    "portal", "sistersitebox", "sidebar",
    "shortdescription", "noindex", "printfooter", "stub", "boilerplate",
    "assistive", "visuallyhidden", "screen-reader-text", "sr-only",
    # Breadcrumbs and language pickers (PHP manual and similar).
    "breadcrumb", "breadcrumbs", "change-language",
    # LibreTexts/MindTouch app-shell topic listings.
    "mt-topic-hierarchy-listings", "mt-guide-listings", "mt-listing-detailed",
    # DevDocs/Sphinx attribution footer ("© … Licensed under …").
    "_attribution",
})
SKIP_ROLES = frozenset({"navigation", "banner", "contentinfo"})

# Persist disambiguation pages with a title suffix instead of a metadata table.
DISAMBIGUATION_SUFFIX = " (disambiguation)"
DISAMBIG_TITLE = re.compile(r"\s*\(disambiguation\)\s*$", re.IGNORECASE)
DISAMBIG_BOILERPLATE = re.compile(r"this disambiguation page", re.IGNORECASE)
DISAMBIG_HTML_MARKERS = re.compile(
    rb"this disambiguation page"          # template footer, wherever it renders
    rb"|category:[^\"'<>\s]{0,120}?disambig",  # rendered Category:…disambiguation link
    re.IGNORECASE,
)
WGCATEGORIES = re.compile(rb'"wgCategories"\s*:\s*(\[[^\]]*\])')

class _MetaRefresh(HTMLParser):
    def __init__(self):
        super().__init__()
        self.url = None

    def handle_starttag(self, tag, attrs):
        if self.url is not None or tag != "meta":
            return

        attributes = dict(attrs)
        http_equiv = (attributes.get("http-equiv") or "").strip().lower()
        content = attributes.get("content") or ""
        if http_equiv != "refresh":
            return

        match = REFRESH_CONTENT.fullmatch(content)
        if not match:
            return

        url = match.group(1).strip()
        if len(url) >= 2 and url[0] == url[-1] and url[0] in "'\"":
            url = url[1:-1].strip()
        if url:
            self.url = url


def _refresh_url(html: bytes):
    prefix = html[:REFRESH_SCAN_BYTES]
    if not _META_REFRESH_MARKER.search(prefix):
        return None
    parser = _MetaRefresh()
    parser.feed(prefix.decode("utf-8", "ignore"))
    return parser.url


class _TextExtractor:
    """Collect prioritized, visible text blocks from HTML traversal events."""

    CANDIDATE_PRIORITIES: ClassVar[dict[str, int]] = {
        "p": 0,
        "blockquote": 1,
        "pre": 1,
        "div": 1,
        "section": 1,
        "article": 1,
        "main": 1,
        "ol": 2,
        "li": 2,
    }
    SKIP_TAGS: ClassVar[set[str]] = {"head", "script", "style", "template"}
    CHROME_TAGS: ClassVar[set[str]] = {"aside", "footer", "header", "nav"}
    # Tags that never have a closing tag; while skipping a container we must not
    # push them or the open/close bookkeeping would drift.
    VOID_TAGS = frozenset({
        "area", "base", "br", "col", "embed", "hr", "img", "input",
        "link", "meta", "param", "source", "track", "wbr",
    })
    # Block-level tags end one text run and begin another. Inserting a space at
    # each boundary stops runs of text from concatenating when the source has no
    # whitespace between elements (headings, <dt>/<dd>, list links, and so on).
    SEPARATOR_TAGS: ClassVar[set[str]] = {
        "p", "blockquote", "pre", "div", "section", "article", "main",
        "ol", "ul", "li", "dl", "dt", "dd",
        "table", "thead", "tbody", "tfoot", "tr", "th", "td", "caption",
        "h1", "h2", "h3", "h4", "h5", "h6",
        "figure", "figcaption", "address", "hr", "br",
        "details", "summary", "form", "fieldset", "legend",
    }

    def __init__(self, min_block_chars: int = MIN_BLOCK_CHARS):
        self.min_block_chars = min_block_chars
        self.skipping = []  # open tags whose contents are not article text
        self.blocks = []
        self.active = []
        self.block_order = 0
        # Early termination bookkeeping (see _can_stop): a lang-* class disables
        # it, and _priority0_chars tracks closed top-priority (p) blocks.
        self._saw_lang = False
        self._priority0_chars = 0

    @staticmethod
    def _is_chrome(tag, attributes) -> bool:
        """True for navigation, maintenance or boilerplate containers."""
        if tag in _TextExtractor.SKIP_TAGS or tag in _TextExtractor.CHROME_TAGS:
            return True
        if tag == "sup" and "reference" in (attributes.get("class") or ""):
            return True
        if (attributes.get("aria-hidden") or "").casefold() == "true":
            return True
        if "hidden" in attributes:
            return True
        style = (attributes.get("style") or "").replace(" ", "").casefold()
        if "display:none" in style or "visibility:hidden" in style:
            return True
        if (attributes.get("role") or "").casefold() in SKIP_ROLES:
            return True
        identifier = (attributes.get("id") or "").casefold()
        if identifier in SKIP_IDS or identifier.endswith("footer"):
            return True
        classes = (attributes.get("class") or "").casefold().split()
        return any(
            name in SKIP_CLASSES or name.endswith("footer") for name in classes
        )

    def _separate(self) -> None:
        for block in self.active:
            if block.get("overflow"):
                continue
            parts = block["parts"]
            # Back-to-back block boundaries are common (nested divs, <br>).
            # One separator is enough; _text normalizes whitespace anyway.
            if not parts or parts[-1] != " ":
                parts.append(" ")

    def handle_starttag(self, tag, attrs):
        if self.skipping:
            # Track nested tags so the matching close ends the skip, not the
            # first nested close of the same name (a footer full of <div>s).
            if tag not in self.VOID_TAGS:
                self.skipping.append(tag)
            return
        attributes = dict(attrs)
        if self._is_chrome(tag, attributes):
            if tag not in self.VOID_TAGS:
                self.skipping.append(tag)
            return

        if tag in self.SEPARATOR_TAGS and self.active:
            self._separate()
        if tag in self.CANDIDATE_PRIORITIES:
            block = {
                "tag": tag,
                "priority": self.CANDIDATE_PRIORITIES[tag],
                "order": self.block_order,
                "nested": False,
                # A container opened past the nesting budget cannot be article
                # text; it tracks nesting only, so text and separators skip it.
                "overflow": len(self.active) >= MAX_ACTIVE_DEPTH,
                "parts": [],
            }
            classes = attributes.get("class") or ""
            if "lang-" in classes:
                match = _ELEMENT_LANG.search(classes)
                if match:
                    block["lang"] = match.group(1)
                    self._saw_lang = True
            self.blocks.append(block)
            self.active.append(block)
            self.block_order += 1

    def handle_endtag(self, tag):
        if self.skipping:
            if tag in self.VOID_TAGS:
                return
            if tag == self.skipping[-1]:
                self.skipping.pop()
            elif tag in self.skipping:  # mismatched nesting: unwind to the match
                while self.skipping and self.skipping[-1] != tag:
                    self.skipping.pop()
                if self.skipping:
                    self.skipping.pop()
            return
        if tag in self.CANDIDATE_PRIORITIES:
            for index in range(len(self.active) - 1, -1, -1):
                if self.active[index]["tag"] == tag:
                    block = self.active.pop(index)
                    text = self._text(block["parts"])
                    block["text"] = text
                    if len(text) >= self.min_block_chars:
                        for parent in self.active[:index]:
                            parent["nested"] = True
                        if block["priority"] == 0 and not block["nested"]:
                            self._priority0_chars += len(text)
                    break
        if tag in self.SEPARATOR_TAGS and self.active:
            self._separate()

    def handle_data(self, data):
        if self.skipping or not self.active:
            return
        for block in self.active:
            if not block.get("overflow"):
                block["parts"].append(data)

    @staticmethod
    def _text(parts):
        text = "".join(parts)
        # The boilerplate regex is much more expensive than a substring probe,
        # and almost every block has none of its phrases.
        folded = text.casefold()
        if (
            "stub" in folded
            or "expanding the article" in folded
            or "robots.txt" in folded
            or "spamming" in folded
        ):
            text = BOILERPLATE.sub(" ", text)
        return " ".join(text.split())

    def candidates(self) -> list[str]:
        # When the page repeats its text under lang-* classes, keep only the
        # lang-default copy (the document's primary language) so parallel
        # translations don't crowd the excerpt.
        langs = {block["lang"] for block in self.blocks if block.get("lang")}
        default_lang = "default" if "default" in langs else None
        candidates = []
        for block in self.blocks:
            if block["nested"] or block.get("overflow"):
                continue
            if default_lang is not None and block.get("lang") not in (None, default_lang):
                continue
            text = block.get("text", self._text(block["parts"]))
            if len(text) >= self.min_block_chars:
                candidates.append((block["priority"], block["order"], text))
        return [
            text
            for _, _, text in sorted(candidates, key=lambda candidate: candidate[:2])
    ]

    def _can_stop(self, max_chars: int) -> bool:
        """True once parsing the rest of the page cannot change the excerpt.

        The excerpt is the opening blocks in (priority, order) order, filled to
        ``max_chars``. Once the closed top-priority blocks already sum past that
        budget, no later block can sort before them (top priority is the minimum
        and order only grows), so the lead alone determines the result. An open
        non-nested container with a lower priority cannot displace that lead;
        only an open top-priority block could, because its earlier order would
        put it first. Overflow containers never yield text.
        """
        if self._saw_lang or self._priority0_chars < max_chars:
            return False
        return all(
            block["nested"] or block.get("overflow") or block["priority"] > 0
            for block in self.active
        )


class _StreamingTextExtractor(_TextExtractor, HTMLParser):
    """Stdlib fallback using the same block-selection and visibility rules."""

    def __init__(self, min_block_chars: int = MIN_BLOCK_CHARS):
        _TextExtractor.__init__(self, min_block_chars)
        HTMLParser.__init__(self)


def is_disambiguation(title: str, text: str, html: bytes = b"") -> bool:
    """True for a MediaWiki disambiguation page.

    Signals, any of which is enough: a "(disambiguation)" title suffix, the
    "This disambiguation page" template footer, or a disambiguation category
    (rendered link or wgCategories). ``text`` is checked first for the footer so
    template hubs never need the raw-HTML scan.
    """
    if DISAMBIG_TITLE.search(title):
        return True
    if DISAMBIG_BOILERPLATE.search(text):
        return True
    if not html:
        return False
    if DISAMBIG_HTML_MARKERS.search(html):
        return True
    categories = WGCATEGORIES.search(html)
    return bool(categories and re.search(rb"disambig", categories.group(1), re.IGNORECASE))


def disambiguation_title(title: str) -> str:
    """Return the stored title for a disambiguation page."""
    return title if DISAMBIG_TITLE.search(title) else title + DISAMBIGUATION_SUFFIX


# <script> and <style> content is never article text, and it can be tens of KB
# of CSS/JS. Strip it before DOM construction to avoid retaining those bodies.
_SCRIPT_STYLE = re.compile(rb"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)

# <head> (and a stray <title>) carry metadata, not visible text. They are
# stripped before the loader-shell emptiness check so an ordinary <title> does
# not hide the fact that the page body has no text (see _is_loader_shell).
_HEAD = re.compile(rb"<head\b[^>]*>.*?</head>", re.IGNORECASE | re.DOTALL)
_TITLE = re.compile(rb"<title\b[^>]*>.*?</title>", re.IGNORECASE | re.DOTALL)


def iter_text_blocks(
    html: bytes,
    max_chars: int | None = None,
    deadline: float | None = None,
    *,
    min_block_chars: int = MIN_BLOCK_CHARS,
) -> Iterator[str]:
    """Yield substantial article blocks, preferring paragraphs over fallbacks.

    Lexbor constructs an HTML5 DOM before traversal when available; otherwise
    stdlib HTMLParser feeds incrementally. ``max_chars`` stops
    traversal once the opening blocks provably fill that budget (see
    ``_TextExtractor._can_stop``). ``deadline`` is a ``time.monotonic()`` budget:
    check it before DOM construction and between traversal events, yielding
    collected text on expiry. Native DOM construction cannot be interrupted.
    ``min_block_chars`` defaults to the indexing prose threshold; summaries
    can lower it to retain short paragraphs.
    """
    if not html or (deadline is not None and time.monotonic() >= deadline):
        return
    if LexborHTMLParser is None:
        parser = _StreamingTextExtractor(min_block_chars)
        html = _SCRIPT_STYLE.sub(b" ", html)
        decoder = codecs.getincrementaldecoder("utf-8")("ignore")
        for start in range(0, len(html), 8192):
            if deadline is not None and time.monotonic() >= deadline:
                break
            parser.feed(decoder.decode(html[start:start + 8192]))
            if max_chars is not None and parser._can_stop(max_chars):
                break
        parser.feed(decoder.decode(b"", final=True))
        yield from parser.candidates()
        return
    parser = _TextExtractor(min_block_chars)
    text = _SCRIPT_STYLE.sub(b" ", html).decode("utf-8", "ignore")
    if deadline is not None and time.monotonic() >= deadline:
        return
    tree = LexborHTMLParser(text)
    node = tree.root
    closing = False
    while node is not None:
        if deadline is not None and time.monotonic() >= deadline:
            break
        tag = node.tag
        if not closing:
            if tag == "-text":
                parser.handle_data(node.text(deep=False))
            elif tag and not tag.startswith("-"):
                parser.handle_starttag(tag, node.attributes.items())
            if node.child is not None:
                node = node.child
                continue
        if tag and not tag.startswith("-"):
            parser.handle_endtag(tag)
        if max_chars is not None and parser._can_stop(max_chars):
            break
        if node.next is not None:
            node = node.next
            closing = False
        else:
            node = node.parent
            closing = True
    yield from parser.candidates()


def truncate_at_word_boundary(text: str, max_chars: int) -> str:
    """Limit text without cutting through a word when a boundary is available."""
    limit = max(1, int(max_chars))
    if len(text) <= limit:
        return text
    cut = text[:limit]
    boundary = max(cut.rfind(" "), cut.rfind("\n"), cut.rfind("\t"))
    return cut[:boundary].rstrip() if boundary > 0 else cut


def truncate_utf8(text: str, max_bytes: int) -> tuple[str, bool]:
    """Truncate at a valid UTF-8 character boundary.

    Returns ``(text, truncated)``.  The byte cap is applied to the encoded
    representation, never to a Python character count, so a multi-byte
    character is never split in half.
    """
    limit = max(1, int(max_bytes))
    encoded = str(text).encode("utf-8", "ignore")
    if len(encoded) <= limit:
        return str(text), False
    return encoded[:limit].decode("utf-8", "ignore"), True


def _join_blocks(candidates: list[str], max_chars: int) -> str:
    """Join the opening blocks up to ``max_chars``, truncating the last one.

    The bounded text is used for the embedding during indexing and can also be
    used as a preview during runtime result hydration. The model truncates it
    to ``embedding_tokens`` when it builds the vector, so there is no need to
    compute a separate token-budgeted text here; measured on real indexes this
    loses only a few characters of model input per article.
    """
    current = ""
    for candidate in candidates:
        separator = "\n\n" if current else ""
        available = max_chars - len(current) - len(separator)
        if available <= 0:
            break
        if len(candidate) <= available:
            current += separator + candidate
            continue
        fitted = truncate_at_word_boundary(candidate, available)
        if fitted:
            current += separator + fitted
        break
    # Nothing fit: keep a truncated opening block so the page still has a preview.
    return current or truncate_at_word_boundary(candidates[0], max_chars)


def extract_excerpt(
    html: bytes,
    max_preview_chars: int = DEFAULT_PREVIEW_CHARS,
    deadline: float | None = None,
) -> str:
    """Return the article's opening text, bounded to ``max_preview_chars``.

    The returned text is used as the UI preview at query time and as the
    embedding input during indexing; the embedder truncates it to
    ``embedding_tokens`` when it creates the vector. ``deadline`` bounds
    traversal cooperatively, not native DOM construction (see
    ``iter_text_blocks``).
    """
    max_chars = max(1, int(max_preview_chars))
    candidates = list(iter_text_blocks(html, max_chars=max_chars, deadline=deadline))
    if not candidates:
        return ""
    return _join_blocks(candidates, max_chars)


def extract_excerpt_and_body(
    html: bytes,
    max_preview_chars: int = DEFAULT_PREVIEW_CHARS,
    max_body_text_bytes: int = DEFAULT_MAX_BODY_TEXT_BYTES,
    deadline: float | None = None,
    *,
    input_truncated: bool = False,
) -> tuple[str, str, bool]:
    """Return the preview excerpt and lexical body from one HTML traversal.

    Indexing stores both a short embedding excerpt and a much longer body, so
    parsing the page twice repeats native DOM construction, traversal, and
    per-block normalization. Collecting the blocks once makes the two bounds
    derive from the same parse; the result is the same as calling
    :func:`extract_excerpt` and :func:`extract_body` separately.
    """
    preview_chars = max(1, int(max_preview_chars))
    body_chars = max(1, int(max_body_text_bytes))
    candidates = list(
        iter_text_blocks(
            html, max_chars=max(preview_chars, body_chars), deadline=deadline
        )
    )
    if not candidates:
        return "", "", input_truncated
    excerpt = _join_blocks(candidates, preview_chars)
    joined = (
        excerpt if body_chars == preview_chars else _join_blocks(candidates, body_chars)
    )
    body, byte_truncated = truncate_utf8(joined, body_chars)
    filled = len(joined) >= body_chars
    return excerpt, body, bool(byte_truncated or input_truncated or filled)


def extract_html_summary(
    html: bytes,
    max_chars: int = 400,
    deadline: float | None = None,
) -> str:
    """Prefer a page's description metadata, falling back to opening prose."""
    description = unescape(_meta_description(html))
    text = description
    if not text:
        candidates = list(iter_text_blocks(
            html, max_chars=max_chars, deadline=deadline, min_block_chars=1
        ))
        text = _join_blocks(candidates, max_chars) if candidates else ""
    return truncate_at_word_boundary(" ".join(text.split()), max_chars)


def extract_body(
    html: bytes,
    max_body_text_bytes: int = DEFAULT_MAX_BODY_TEXT_BYTES,
    deadline: float | None = None,
    *,
    input_truncated: bool = False,
) -> tuple[str, bool]:
    """Return bounded lexical body text and whether extraction cut it off.

    The cap is applied to encoded UTF-8 bytes.  Extraction continues beyond the
    short embedding excerpt; ``body_truncated`` is true only when the budget or
    an incomplete input parse actually removed text.
    """
    max_bytes = max(1, int(max_body_text_bytes))
    # A character budget equal to the byte budget is an upper bound; multi-byte
    # characters are then capped precisely below.
    candidates = list(
        iter_text_blocks(html, max_chars=max_bytes, deadline=deadline)
    )
    if not candidates:
        return "", input_truncated
    joined = _join_blocks(candidates, max_bytes)
    text, byte_truncated = truncate_utf8(joined, max_bytes)
    filled = len(joined) >= max_bytes
    return text, bool(byte_truncated or input_truncated or filled)


def _json_body(
    zim: Archive,
    path: str,
    max_entry_bytes: int = DEFAULT_MAX_ENTRY_BYTES,
) -> bytes | None:
    """Return a text body from the JSON entry at ``path``, or None.

    Companion bodies are subject to the same decompressed-size ceiling as the
    article that references them; otherwise a shell stub could bypass the
    build's memory guard through its JSON payload.
    """
    if not path or not zim.has_entry_by_path(path):
        return None
    try:
        item = zim.get_entry_by_path(path).get_item()
        size = int(getattr(item, "size", 0) or 0)
        if size > max_entry_bytes:
            logger.warning(
                "ignoring %s companion of %d bytes (limit %d)",
                path,
                size,
                max_entry_bytes,
            )
            return None
        payload = json.loads(bytes(item.content))
    except (LookupError, RuntimeError, TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    for key in SPA_BODY_KEYS:
        body = payload.get(key)
        if isinstance(body, str) and body.strip():
            return body.encode("utf-8")
    return None


def _fragment_slug(fragment: str) -> str:
    """Last path segment of an app deep link, query/hash stripped.

    ``/watch/getting-started-abc`` and ``/playlist/sql-basics`` yield
    ``getting-started-abc`` and ``sql-basics``.
    """
    path = fragment.split("?", 1)[0].split("#", 1)[0]
    parts = [part for part in path.split("/") if part]
    return parts[-1] if parts else ""


# Directories where a markdown companion for an app-shell route may live.
MARKDOWN_COMPANION_DIRS = ("", "content/curriculum", "curriculum", "content", "pages", "docs")
MARKDOWN_EXTENSIONS = (".md", ".markdown")
MARKDOWN_MIME_TYPES = frozenset({
    "text/markdown",
    "text/x-markdown",
    "text/plain",
    # Some freeCodeCamp ZIMs label Markdown companions as JavaScript.
    "application/javascript",
})


def _markdown_source(
    zim: Archive,
    path: str,
    max_entry_bytes: int = DEFAULT_MAX_ENTRY_BYTES,
) -> bytes | None:
    """Return the entry at ``path`` when it is a Markdown source, else None.

    Companions are recognized by their common Markdown extension or MIME type;
    ZIM packaging does not always keep those signals consistent. The
    decompressed-size ceiling applies to the companion, not just its stub.
    """
    if not path:
        return None
    try:
        if not zim.has_entry_by_path(path):
            return None
        item = zim.get_entry_by_path(path).get_item()
        size = int(getattr(item, "size", 0) or 0)
        mimetype = str(getattr(item, "mimetype", "") or "").split(";", 1)[0].strip().lower()
        extension = posixpath.splitext(path)[1].lower()
        if extension not in MARKDOWN_EXTENSIONS and mimetype not in MARKDOWN_MIME_TYPES:
            return None
        if size > max_entry_bytes:
            logger.warning(
                "ignoring %s companion of %d bytes (limit %d)",
                path,
                size,
                max_entry_bytes,
            )
            return None
        return bytes(item.content)
    except (KeyError, OSError, RuntimeError, TypeError, ValueError) as error:
        logger.debug("could not read markdown companion %s (%s)", path, error)
        return None


def _companion(
    zim: Archive,
    entry,
    fragment: str,
    max_entry_bytes: int = DEFAULT_MAX_ENTRY_BYTES,
):
    """Return an app-shell stub's companion body, or None.

    Returns ``("body", bytes)`` for a JSON companion whose text may be HTML or
    plain text, or ``("markdown", bytes)`` for a Markdown source. Several
    conventions are tried, most specific first:

    * Kiwix's ``content/page_content_<id>.json`` keyed by the numeric page id.
    * Media bundles that keep a ``<slug>.json`` companion for the deep link (for
      example ``videos/<slug>.json`` or ``playlists/<slug>.json``), or beside
      the stub entry itself.
    * Docs/curriculum bundles whose ``<route>.md`` holds the body (freeCodeCamp
      and similar), under the usual content directories or beside the stub.
    """
    slug = _fragment_slug(fragment)
    base = posixpath.dirname(entry.path)

    json_candidates = []
    match = SPA_PAGE_ID.search(entry.path)
    if match:
        json_candidates.append(SPA_CONTENT_PATH.format(id=match.group(1)))
    if slug:
        for directory in SPA_COMPANION_DIRS:
            json_candidates.append(
                posixpath.join(directory, slug + ".json") if directory else slug + ".json"
            )
        json_candidates.append(posixpath.join(base, slug + ".json"))
    for candidate in json_candidates:
        body = _json_body(zim, candidate, max_entry_bytes)
        if body is not None:
            return ("body", body)

    route = fragment.split("?", 1)[0].split("#", 1)[0].strip("/")
    if not route:
        return None
    names = (route, posixpath.basename(route))
    markdown_candidates = []
    for directory in MARKDOWN_COMPANION_DIRS:
        for name in names:
            for extension in MARKDOWN_EXTENSIONS:
                markdown_candidates.append(
                    posixpath.join(directory, name + extension)
                    if directory
                    else name + extension
                )
            markdown_candidates.append(
                posixpath.join(directory, name) if directory else name
            )
    markdown_candidates.extend(
        posixpath.join(base, names[1] + extension)
        for extension in MARKDOWN_EXTENSIONS
    )
    markdown_candidates.append(posixpath.join(base, names[1]))
    for candidate in markdown_candidates:
        source = _markdown_source(zim, candidate, max_entry_bytes)
        if source is not None:
            return ("markdown", source)
    return None


def _meta_description(html: bytes) -> str:
    """Return a meta/Open Graph description from the page head, if any.

    Used only as a fallback when no visible text blocks were found, so thin
    pages still get a preview and an embedding instead of being title-only.
    """
    best = ""
    for match in re.finditer(rb"<meta\b[^>]*>", html, re.IGNORECASE):
        tag = match.group(0)
        if not re.search(rb"(?:name|property)\s*=\s*[\"']?\s*(?:og:)?description\b", tag, re.IGNORECASE):
            continue
        content = re.search(rb"content\s*=\s*\"([^\"]*)\"", tag, re.IGNORECASE) or re.search(
            rb"content\s*=\s*'([^']*)'", tag, re.IGNORECASE
        )
        if content is None:
            continue
        text = content.group(1).decode("utf-8", "ignore")
        if len(text) > len(best):
            best = text
    return " ".join(best.split())


def is_javascript_shell(html: bytes, text: str) -> bool:
    """True when a page is only an "enable JavaScript" app shell.

    Such pages carry no article text. Indexing them pollutes meaning search with
    a boilerplate vector, and because they can share one shell target they also
    surface each other. The notice must be short, mention JavaScript, and sit
    beside a shell marker so a real article that merely discusses JavaScript is
    not dropped.
    """
    if not isinstance(text, str) or len(text) > JS_NOTICE_MAX_CHARS:
        return False
    folded = text.casefold()
    if "javascript" not in folded or ("enable" not in folded and "disabled" not in folded):
        return False
    return any(marker in html for marker in JS_SHELL_MARKERS)


def _clean_phet_string(value: str) -> str:
    """Normalize PhET's directional formatting marks and whitespace."""
    value = "".join(
        character
        for character in value
        if unicodedata.category(character) != "Cf"
    )
    return " ".join(value.split())


def _read_js_string_literal(text: str, start: int) -> tuple[str, int] | None:
    """Read one quoted JavaScript string without executing the bundle."""
    if start >= len(text) or text[start] not in {"'", '"'}:
        return None
    quote = text[start]
    pieces = []
    escapes = {
        "b": "\b",
        "f": "\f",
        "n": "\n",
        "r": "\r",
        "t": "\t",
        "v": "\v",
    }
    index = start + 1
    while index < len(text):
        character = text[index]
        index += 1
        if character == quote:
            return "".join(pieces), index
        if character != "\\":
            pieces.append(character)
            continue
        if index >= len(text):
            return None
        escaped = text[index]
        index += 1
        if escaped in escapes:
            pieces.append(escapes[escaped])
        elif escaped in {"x", "u"}:
            digits = 2 if escaped == "x" else 4
            value = text[index:index + digits]
            if len(value) != digits:
                return None
            try:
                pieces.append(chr(int(value, 16)))
            except ValueError:
                return None
            index += digits
        else:
            pieces.append(escaped)
    return None


def _decode_phet_strings(
    encoded: str,
    controls: dict[str, int],
) -> dict[str, dict[str, str]]:
    """Decode PhET's compact localization string format."""
    strings: dict[str, dict[str, str]] = {}
    languages: list[str] = []
    path: list[str] = []
    current_language = ""
    current_key = ""
    last_value = ""
    english_value: str | None = None
    translated_languages: set[str] = set()
    index = 0
    escape = max(controls.values()) + 1

    def read_literal() -> str:
        nonlocal index
        pieces = []
        while index < len(encoded):
            character = encoded[index]
            codepoint = ord(character)
            if codepoint < controls["A"] or codepoint > escape:
                pieces.append(character)
                index += 1
            elif codepoint == escape and index + 1 < len(encoded):
                pieces.append(encoded[index + 1])
                index += 2
            else:
                break
        return "".join(pieces)

    def assign(value: str) -> None:
        nonlocal last_value, english_value
        if current_language not in strings:
            return
        last_value = value
        strings[current_language][current_key] = value
        if current_language == "en":
            english_value = value
        translated_languages.add(current_language)

    while index < len(encoded):
        control = ord(encoded[index])
        index += 1
        if control == controls["A"]:
            path.append(read_literal())
        elif control == controls["B"]:
            path.append(read_literal() + "/")
        elif control == controls["C"]:
            path.append(read_literal() + ".")
        elif control == controls["D"]:
            if path:
                path.pop()
        elif control == controls["E"]:
            if path:
                path.pop()
            path.append(read_literal())
        elif control == controls["F"]:
            if path:
                path.pop()
            path.append(read_literal() + "/")
        elif control == controls["G"]:
            if path:
                path.pop()
            path.append(read_literal() + ".")
        elif control == controls["H"]:
            current_language = read_literal()
        elif control == controls["I"]:
            translated_languages.clear()
            english_value = None
            current_key = "".join(path)
        elif control == controls["J"]:
            for language in languages:
                if language not in translated_languages:
                    strings[language][current_key] = english_value or ""
        elif control == controls["K"]:
            assign(read_literal())
        elif control == controls["L"]:
            assign(f"\u202a{read_literal()}\u202c")
        elif control == controls["M"]:
            assign(f"\u202b{read_literal()}\u202c")
        elif control == controls["N"]:
            assign(last_value)
        elif control == controls["O"]:
            language = read_literal()
            strings[language] = {}
            languages.append(language)
    return strings


def _phet_strings(script: bytes) -> dict[str, dict[str, str]] | None:
    """Read literal or compact PhET localization data from one bundle."""
    marker = _PHET_STRINGS_MARKER
    marker_index = script.find(marker)
    if marker_index < 0:
        return None
    script_text = script.decode("utf-8", "ignore")
    marker_text = marker.decode("ascii")
    marker_index = script_text.find(marker_text)
    if marker_index < 0:
        return None
    assignment = script_text.find("=", marker_index + len(marker_text))
    if assignment < 0:
        return None
    source = script_text[assignment + 1:].lstrip()
    try:
        strings, _end = json.JSONDecoder().raw_decode(source)
    except (TypeError, ValueError):
        decoder_call = script_text.find("return m;})(", marker_index)
        if decoder_call < 0:
            return None
        literal = _read_js_string_literal(
            script_text,
            decoder_call + len("return m;})("),
        )
        if literal is None:
            return None
        control_matches = re.findall(
            r"let ([A-O])=f\((0x[0-9a-fA-F]+|\d+)\)",
            script_text[:decoder_call],
        )
        if len(control_matches) != 15:
            return None
        controls = {
            name: int(value, 0)
            for name, value in control_matches
        }
        strings = _decode_phet_strings(literal[0], controls)
    return strings if isinstance(strings, dict) else None


def _phet_locale_key(locale: str) -> str:
    """Normalize a locale for lookup while ignoring case and separators."""
    return locale.strip().replace("-", "_").casefold()


def _phet_locale_candidates(locale: str) -> Iterator[str]:
    """Yield a locale and its base language, most specific first."""
    normalized = locale.strip().replace("-", "_")
    if not normalized:
        return
    yield normalized
    base = normalized.split("_", 1)[0]
    if base != normalized:
        yield base


def _phet_localized_strings(
    strings: dict[str, dict[str, str]],
    locales: tuple[str, ...],
) -> dict[str, str] | None:
    """Pick the first available translation for the page's language.

    PhET locale slugs use underscores in ZIM paths and bundles but sometimes
    differ in case or separator. A locale such as ``de_DE`` also falls back to
    its base language (``de``) when only that translation exists.
    """
    available = {
        _phet_locale_key(locale): values
        for locale, values in strings.items()
        if isinstance(locale, str) and isinstance(values, dict)
    }
    for locale in locales:
        for candidate in _phet_locale_candidates(locale):
            localized = available.get(_phet_locale_key(candidate))
            if localized is not None:
                return localized
    return None


def _phet_path_locale(path: str) -> str:
    """Read the locale suffix PhET ZIMs put on localized simulation pages."""
    match = _PHET_PATH_LOCALE.search(path)
    return match.group(1) if match else ""


def _phet_excerpt(
    zim: Archive,
    entry,
    html: bytes,
    max_preview_chars: int,
    max_entry_bytes: int,
) -> str:
    """Extract localized UI strings from a PhET simulation shell."""
    if b"phet-sim-level" not in html:
        return ""
    script_sources = _PHET_SCRIPT_SRC.findall(html)
    if not script_sources:
        return ""

    for source in script_sources[:_PHET_MAX_BUNDLES]:
        try:
            script_path = resolve_archive_href(
                entry.path, source.decode("utf-8", "ignore")
            )
            if script_path is None or not zim.has_entry_by_path(script_path):
                continue
            item = zim.get_entry_by_path(script_path).get_item()
            mimetype = str(getattr(item, "mimetype", "") or "").split(";", 1)[0]
            if mimetype not in {"application/javascript", "text/javascript"}:
                continue
            size = int(getattr(item, "size", 0) or 0)
            if size > max_entry_bytes:
                continue
            script = bytes(item.content)
        except (KeyError, OSError, RuntimeError, TypeError, ValueError):
            continue

        strings = _phet_strings(script)
        if strings is None:
            continue

        locale_match = _PHET_LOCALE.search(script)
        bundle_locale = (
            locale_match.group(1).decode("utf-8", "ignore")
            if locale_match
            else ""
        )
        html_lang_match = _PHET_HTML_LANG.search(html)
        html_locale = (
            html_lang_match.group(1).decode("utf-8", "ignore")
            if html_lang_match
            else ""
        )
        # The page's own language wins over a shared bundle's default locale;
        # a mul ZIM can publish one page per language from the same scripts.
        localized = _phet_localized_strings(
            strings,
            (_phet_path_locale(entry.path), html_locale, bundle_locale),
        )
        if localized is None:
            localized = _phet_localized_strings(strings, ("en",))
        if localized is None:
            continue

        project_match = _PHET_PROJECT.search(script)
        project = (
            project_match.group(1).decode("utf-8", "ignore")
            if project_match
            else ""
        )
        project_key = re.sub(r"[^a-zA-Z0-9]+", "_", project).strip("_").upper()
        prefix = project_key + "/" if project_key else ""
        project_values = []
        other_values = []
        for key, value in localized.items():
            if prefix and isinstance(key, str) and key.startswith(prefix):
                project_values.append(value)
            else:
                other_values.append(value)
        values = project_values + other_values

        pieces = [_clean_phet_string(str(entry.title))]
        seen = set(pieces)
        for value in values:
            if not isinstance(value, str):
                continue
            cleaned = _clean_phet_string(value)
            if (
                cleaned
                and cleaned not in seen
                and any(character.isalpha() for character in cleaned)
            ):
                pieces.append(cleaned)
                seen.add(cleaned)
        return truncate_at_word_boundary(" ".join(pieces), max_preview_chars)
    return ""


def _is_loader_shell(html: bytes) -> bool:
    """True when a page ships no visible text, only script/style/link references.

    A JavaScript app that renders content it does not ship (PhET simulations and
    similar) has a body of only <script>/<link>/<style> elements and a title.
    Such pages are kept as title-only entries: giving them a shared meta
    description as the excerpt would collapse every article onto the shell.

    Head metadata (title, meta, ...) is not visible text, so it is stripped
    before checking for emptiness; otherwise the usual <title> would make every
    page look like it had a body and the check would never fire.
    """
    stripped = _HEAD.sub(b" ", html)
    stripped = _TITLE.sub(b" ", stripped)
    stripped = _SCRIPT_STYLE.sub(b" ", stripped)
    stripped = re.sub(rb"<[^>]+>", b" ", stripped)
    if stripped.strip():
        return False
    return (b"<script" in html or b"<link" in html) and bool(_HTML_TAG.search(html))


def _plain_text_excerpt(raw: bytes, max_chars: int) -> str:
    """Turn a non-HTML text entry into a single normalized excerpt."""
    text = raw.decode("utf-8", "ignore")
    return truncate_at_word_boundary(" ".join(text.split()), max_chars)


def _markdown_excerpt(
    raw: bytes,
    max_chars: int,
    deadline: float | None = None,
) -> tuple[str, str]:
    """Return ``(excerpt, front_matter_title)`` for a markdown document.

    Front matter and fenced code are dropped, section headings such as
    ``# --instructions--`` and list markers are removed, and link/image syntax
    is reduced to its label, so the excerpt is the prose a reader sees.
    ``deadline`` skips any remaining cleanup steps once the parse budget is
    spent, keeping the text normalized so far.
    """
    text = raw.decode("utf-8", "ignore")
    title = ""
    front = _YAML_FRONTMATTER.match(text)
    if front:
        title_match = re.search(r"(?m)^title[ \t]*:[ \t]*(.+?)[ \t]*$", front.group(1))
        if title_match:
            title = title_match.group(1).strip().strip("'\"")
        text = text[front.end():]

    def expired() -> bool:
        return deadline is not None and time.monotonic() >= deadline

    if not expired():
        text = _MARKDOWN_FENCE.sub(" ", text)
    if not expired():
        text = _MARKDOWN_SECTION.sub(" ", text)
    if not expired():
        text = _MARKDOWN_LINK.sub(r"\1", text)
    if not expired():
        text = _MARKDOWN_HTML.sub(" ", text)
    if not expired():
        text = _MARKDOWN_HEADING.sub("", text)
    if not expired():
        text = _MARKDOWN_MARKER.sub("", text)
        text = text.replace("`", "").replace("*", "").replace("~~", "")
    return truncate_at_word_boundary(" ".join(text.split()), max_chars), title


def extract_plain_text_document(
    raw: bytes,
    max_preview_chars: int = DEFAULT_PREVIEW_CHARS,
    max_body_text_bytes: int = DEFAULT_MAX_BODY_TEXT_BYTES,
) -> tuple[str, str, bool]:
    """Return ``(excerpt, body, body_truncated)`` for a plain-text file.

    Whitespace is normalized for both the short excerpt and the lexical body.
    The body cap is applied at a UTF-8 character boundary.
    """
    text = raw.decode("utf-8", "ignore")
    full = " ".join(text.split())
    excerpt = truncate_at_word_boundary(full, max_preview_chars)
    body, truncated = truncate_utf8(full, max_body_text_bytes)
    encoded = len(full.encode("utf-8", "ignore"))
    truncated = truncated or encoded > len(body.encode("utf-8", "ignore"))
    return excerpt, body, truncated


def extract_markdown_document(
    raw: bytes,
    max_preview_chars: int = DEFAULT_PREVIEW_CHARS,
    max_body_text_bytes: int = DEFAULT_MAX_BODY_TEXT_BYTES,
) -> tuple[str, str, str, bool]:
    """Return ``(title, excerpt, body, body_truncated)`` for Markdown.

    The existing Markdown normalizer removes front matter and fenced code and
    reduces link/image syntax to its label.  No new dependency is introduced.
    """
    body_text, title = _markdown_excerpt(raw, max_body_text_bytes)
    body, truncated = truncate_utf8(body_text, max_body_text_bytes)
    truncated = truncated or len(body_text.encode("utf-8", "ignore")) >= max_body_text_bytes
    excerpt = truncate_at_word_boundary(body_text, max_preview_chars)
    return title, excerpt, body, truncated


def _pdf_module():
    """Return the PyMuPDF module, imported lazily, or None when unavailable.

    PDFs are a small share of most ZIMs, so MuPDF's native library is loaded only
    the first time one is actually read. A server that never touches a PDF (or a
    build of a PDF-free ZIM) never pays for it.
    """
    try:
        import pymupdf
    except ImportError:  # pragma: no cover - pymupdf is a declared dependency
        return None
    return pymupdf


def extract_pdf_excerpt(
    raw: bytes,
    max_preview_chars: int = DEFAULT_PREVIEW_CHARS,
    deadline: float | None = None,
) -> str:
    """Return a PDF's opening text, bounded to ``max_preview_chars``.

    Only whole pages are read, and only until the character budget is filled, so
    a long document costs little. A scanned PDF has no text layer and yields an
    empty string, which the caller treats as "not indexable" rather than storing
    a title-only or boilerplate entry. A password-protected or malformed PDF is
    skipped the same way instead of failing the build. ``deadline`` bounds the
    page loop so a hostile PDF cannot monopolize a request.
    """
    if not raw:
        return ""
    pymupdf = _pdf_module()
    if pymupdf is None:
        return ""
    max_chars = max(1, int(max_preview_chars))
    try:
        document = pymupdf.open(stream=raw, filetype="pdf")
    except Exception:
        return ""
    try:
        if document.needs_pass:
            return ""
        pieces: list[str] = []
        total = 0
        for page in document:
            if deadline is not None and time.monotonic() >= deadline:
                break
            try:
                text = page.get_text("text")
            except Exception as error:
                logger.debug("failed to extract PDF page text: %s", error)
                continue
            normalized = " ".join(text.split())
            if not normalized:
                continue
            pieces.append(normalized)
            total += len(normalized) + 1
            if total >= max_chars:
                break
    finally:
        document.close()
    return truncate_at_word_boundary(" ".join(pieces), max_chars)


def _read_pdf_entry(
    entry,
    entry_id: int,
    raw: bytes,
    max_preview_chars: int,
    deadline: float | None = None,
    max_body_text_bytes: int = DEFAULT_MAX_BODY_TEXT_BYTES,
) -> EntryRecord | None:
    excerpt = extract_pdf_excerpt(raw, max_preview_chars, deadline=deadline)
    if len(excerpt) < MIN_BLOCK_CHARS:
        # No text layer (a scan), password-protected, or malformed: skip it
        # rather than store a title-only entry with no searchable body.
        return None
    body = extract_pdf_excerpt(raw, max_body_text_bytes, deadline=deadline)
    body, truncated = truncate_utf8(body, max_body_text_bytes)
    truncated = truncated or len(body.encode("utf-8")) >= max_body_text_bytes
    return EntryRecord(
        entry_id, entry.title, excerpt, entry.path, None, body, truncated
    )


def _read_plain_text_entry(
    entry,
    entry_id: int,
    raw: bytes,
    max_preview_chars: int,
    max_body_text_bytes: int = DEFAULT_MAX_BODY_TEXT_BYTES,
    *,
    input_truncated: bool = False,
) -> EntryRecord | None:
    # Bundled licenses, dotfiles and configs are text/plain too; only real
    # article text should become a search result.
    if _PLAIN_TEXT_ASSET.search(entry.path) or _PLAIN_TEXT_ASSET.search(entry.title):
        return None
    excerpt = _plain_text_excerpt(raw, max_preview_chars)
    # Require real prose: a two-byte .gitignore or a stray asset is not an
    # article, but a text ZIM entry is.
    if len(excerpt) < MIN_BLOCK_CHARS or is_javascript_shell(raw, excerpt):
        return None
    title = (
        disambiguation_title(entry.title)
        if is_disambiguation(entry.title, excerpt, raw)
        else entry.title
    )
    full_text = " ".join(raw.decode("utf-8", "ignore").split())
    body = truncate_at_word_boundary(full_text, max_body_text_bytes)
    body, truncated = truncate_utf8(body, max_body_text_bytes)
    truncated = (
        truncated
        or input_truncated
        or len(full_text.encode("utf-8")) > len(body.encode("utf-8"))
    )
    return EntryRecord(
        entry_id, title, excerpt, entry.path, None, body, truncated
    )


def _redirect_target(entry):
    """Follow a redirect chain to its final article, or None when it cannot be resolved.

    Serving resolves redirects recursively (``resolve_redirect_entry``), so
    indexing must store the same final target instead of only the first hop. A
    cycle, an error, or an over-long chain yields None.
    """
    try:
        return resolve_redirect_entry(entry)
    except RedirectError:
        return None


def _refresh_target(entry_path: str, refresh_url: str) -> tuple[str, str] | None:
    """Resolve a meta-refresh URL to ``(archive path, fragment)``.

    Meta refresh targets may be relative or site-absolute (``/index.html``),
    and may carry a query string before the fragment. Only the path identifies
    an archive entry; the query is not part of the ZIM path.
    """
    parsed = urlsplit(refresh_url.strip())
    fragment = unquote(parsed.fragment)
    if not parsed.path:
        if parsed.scheme or parsed.netloc:
            return None
        # A fragment-only refresh stays on the current entry; its companion may
        # still supply the real body.
        return entry_path, fragment
    path = resolve_archive_href(entry_path, refresh_url)
    if path is None:
        return None
    return path, fragment


def _read_html_entry(
    zim: Archive,
    entry,
    entry_id: int,
    html: bytes,
    max_preview_chars: int,
    deadline: float | None = None,
    max_entry_bytes: int = DEFAULT_MAX_ENTRY_BYTES,
    truncated: bool = False,
    allow_phet: bool = True,
    max_body_text_bytes: int = DEFAULT_MAX_BODY_TEXT_BYTES,
) -> EntryRecord | None:
    def with_body(
        title: str,
        excerpt: str,
        *,
        body_source: bytes | None = None,
        body: str | None = None,
        body_truncated: bool = False,
        path: str | None = None,
        target_id: int | None = None,
    ) -> EntryRecord:
        if body is None:
            if body_source is None:
                body_source = html
            body, extracted_truncated = extract_body(
                body_source,
                max_body_text_bytes,
                deadline,
                input_truncated=truncated,
            )
            body_truncated = body_truncated or extracted_truncated
        else:
            body, byte_truncated = truncate_utf8(body, max_body_text_bytes)
            body_truncated = body_truncated or byte_truncated
        if not body and excerpt:
            # A byte cap can truncate a multi-byte opening character to an
            # empty body. Keep the excerpt rather than publishing no body text.
            body = excerpt
            body_truncated = False
        return EntryRecord(
            entry_id,
            title,
            excerpt,
            entry.path if path is None else path,
            target_id,
            body,
            body_truncated,
        )

    if _HTML_ASSET_PATH.search(entry.path) and not _HTML_TAG.search(html):
        # A script/data file served as HTML (zimit crawls do this for <site>.js)
        # has no markup. A real page that merely ends in .js — a cheatsheet
        # about Commander.js — does contain HTML tags, so keep it.
        return None
    refresh_url = _refresh_url(html)

    if refresh_url:
        target = _refresh_target(entry.path, refresh_url)
        if target is None:
            return None
        path, fragment = target
        if not zim.has_entry_by_path(path):
            return None
        companion = (
            _companion(zim, entry, fragment, max_entry_bytes)
            if fragment
            else None
        )
        if companion is not None:
            kind, body_source = companion
            if kind == "markdown":
                excerpt, md_title = _markdown_excerpt(
                    body_source, max_preview_chars, deadline=deadline
                )
                if excerpt and not is_javascript_shell(body_source, excerpt):
                    markdown_body = _markdown_excerpt(
                        body_source, max_body_text_bytes, deadline=deadline
                    )[0]
                    return with_body(
                        entry.title or md_title,
                        excerpt,
                        body=markdown_body,
                        body_truncated=len(markdown_body.encode("utf-8")) >= max_body_text_bytes,
                    )
            else:
                # Keep this page's own title and path: it is a deep link into the
                # app route, and its body is real text. Storing the shell target
                # instead would collapse every article onto "index.html".
                excerpt = extract_excerpt(
                    body_source, max_preview_chars=max_preview_chars, deadline=deadline
                )
                if not excerpt and not _HTML_TAG.search(body_source):
                    # Plain-text companions (video/playlist descriptions) have no
                    # HTML blocks, so normalize them directly. An HTML body with no
                    # visible text stays empty instead of leaking its markup.
                    excerpt = _plain_text_excerpt(body_source, max_preview_chars)
                if excerpt and not is_javascript_shell(body_source, excerpt):
                    title = (
                        disambiguation_title(entry.title)
                        if is_disambiguation(entry.title, excerpt, body_source)
                        else entry.title
                    )
                    if _HTML_TAG.search(body_source):
                        return with_body(
                            title, excerpt, body_source=body_source
                        )
                    plain_body = _plain_text_excerpt(
                        body_source, max_body_text_bytes
                    )
                    return with_body(
                        title,
                        excerpt,
                        body=plain_body,
                        body_truncated=len(plain_body.encode("utf-8")) >= max_body_text_bytes,
                    )
        redirect = _redirect_target(zim.get_entry_by_path(path))
        if redirect is None or redirect.path == entry.path:
            return None
        return EntryRecord(
            entry_id,
            entry.title,
            "",
            redirect.path,
            redirect._index,
        )

    if allow_phet:
        excerpt = _phet_excerpt(
            zim,
            entry,
            html,
            max_preview_chars,
            max_entry_bytes,
        )
        if excerpt:
            return with_body(entry.title, excerpt)

    excerpt, body, body_truncated = extract_excerpt_and_body(
        html,
        max_preview_chars=max_preview_chars,
        max_body_text_bytes=max_body_text_bytes,
        deadline=deadline,
        input_truncated=truncated,
    )
    if is_javascript_shell(html, excerpt):
        # An app shell with no article text: nothing useful to index.
        return None
    if not excerpt:
        # No visible blocks. An app shell has nothing to index even if its head
        # carries a title/description; otherwise a meta description is better
        # than a title-only entry.
        if any(marker in html for marker in JS_SHELL_MARKERS):
            return None
        if _is_loader_shell(html):
            # A JS app that renders content it does not ship: keep the page as
            # title-only, without a shared meta description that would collapse
            # every article onto the shell.
            return EntryRecord(entry_id, entry.title, "", entry.path, None)
        excerpt = truncate_at_word_boundary(_meta_description(html), max_preview_chars)
        if not excerpt:
            # Empty page: no visible text and no usable metadata. Loader shells
            # and truncation-limited parses were handled above; a disambiguation
            # hub still needs its stored title suffix.
            if not truncated and not is_disambiguation(entry.title, "", html):
                return None
    disambiguation = is_disambiguation(entry.title, excerpt, html)
    title = disambiguation_title(entry.title) if disambiguation else entry.title
    return with_body(
        title, excerpt, body=body, body_truncated=body_truncated
    )


def read_entry(
    zim: EntrySource,
    i: int,
    fast: bool = False,
    max_html_bytes: int = DEFAULT_MAX_HTML_BYTES,
    max_entry_bytes: int = DEFAULT_MAX_ENTRY_BYTES,
    max_preview_chars: int = DEFAULT_PREVIEW_CHARS,
    timeout: float | None = None,
    max_body_text_bytes: int = DEFAULT_MAX_BODY_TEXT_BYTES,
) -> EntryRecord | None:
    """Return an ``EntryRecord`` for the entry, or None when it is not indexable.

    Redirects (real ones, and small meta refresh pages) get empty excerpts and the
    path and id of the page they point to, so they are searchable by title only.

    fast=True stores the title and path without reading the article body, so no
    text (and therefore no vector or body posting) is produced.

    ``timeout`` shares a ``time.monotonic()`` deadline between HTML traversal
    and PDF pages. On expiry the entry yields the text collected so far;
    native HTML DOM construction cannot be interrupted. The builder passes no
    timeout so nothing is silently dropped offline.

    ``max_body_text_bytes`` bounds the separately indexed lexical body; the
    embedding excerpt keeps its existing short ``max_preview_chars`` limit.
    """
    entry = get_entry_by_id(zim, i)
    if entry.is_redirect:
        target = _redirect_target(entry)
        if target is None:
            return None
        return EntryRecord(i, entry.title, "", target.path, target._index)

    item = entry.get_item()
    mimetype = item.mimetype.split(";", 1)[0].strip().lower()
    if mimetype not in _READABLE_MIMETYPES:
        return None

    if fast:
        # Keep the cheap asset filters that do not require a full parse: a fast
        # index should not turn licenses/configs or mislabeled script files
        # into title-only search results.
        if mimetype == "text/plain" and (
            _PLAIN_TEXT_ASSET.search(entry.path)
            or _PLAIN_TEXT_ASSET.search(entry.title)
        ):
            return None
        if mimetype in {"text/html", "application/xhtml+xml"}:
            try:
                entry_limit = max(1, int(max_entry_bytes))
            except (TypeError, ValueError):
                entry_limit = DEFAULT_MAX_ENTRY_BYTES
            entry_size = int(getattr(item, "size", 0) or 0)
            if entry_size > entry_limit:
                return None
            try:
                head = bytes(item.content[:REFRESH_SCAN_BYTES])
            except (KeyError, RuntimeError, TypeError, ValueError):
                return None
            if _HTML_ASSET_PATH.search(entry.path) and not _HTML_TAG.search(head):
                return None
            # A fast index still needs the small amount of metadata that comes
            # from the page itself: disambiguation suffixes, meta-refresh shell
            # targets, and app-shell companions. Discard the excerpt afterwards
            # because fast indexes do not store article text.
            record = _read_html_entry(
                cast(Any, zim),
                entry,
                i,
                head,
                max_preview_chars,
                max_entry_bytes=entry_limit,
                truncated=entry_size > len(head),
                allow_phet=False,
                max_body_text_bytes=1,
            )
            if record is not None:
                return EntryRecord(i, record.title, "", record.path, record.target_id)
            return EntryRecord(i, entry.title, "", entry.path, None)
        return EntryRecord(i, entry.title, "", entry.path, None)

    try:
        entry_limit = max(1, int(max_entry_bytes))
    except (TypeError, ValueError):
        entry_limit = DEFAULT_MAX_ENTRY_BYTES
    entry_size = int(getattr(item, "size", 0) or 0)
    if entry_size > entry_limit:
        return None

    deadline = (
        time.monotonic() + float(timeout) if timeout is not None else None
    )

    content = item.content
    try:
        html_limit = max(1, int(max_html_bytes))
    except (TypeError, ValueError):
        html_limit = DEFAULT_MAX_HTML_BYTES
    # A PDF cannot be parsed from a prefix (its cross-reference table sits at the
    # end), and libzim has already decompressed the whole entry, so read it whole.
    raw = bytes(content) if mimetype == "application/pdf" else bytes(content[:html_limit])
    truncated = mimetype != "application/pdf" and len(content) > html_limit
    del content, item

    if mimetype == "application/pdf":
        return _read_pdf_entry(
            entry,
            i,
            raw,
            max_preview_chars,
            deadline=deadline,
            max_body_text_bytes=max_body_text_bytes,
        )
    if mimetype == "text/plain":
        return _read_plain_text_entry(
            entry,
            i,
            raw,
            max_preview_chars,
            max_body_text_bytes,
            input_truncated=truncated,
        )
    return _read_html_entry(
        cast(Any, zim),
        entry,
        i,
        raw,
        max_preview_chars,
        deadline=deadline,
        max_entry_bytes=entry_limit,
        truncated=truncated,
        max_body_text_bytes=max_body_text_bytes,
    )
