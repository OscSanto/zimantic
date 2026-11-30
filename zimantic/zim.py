import codecs
import posixpath
import re
from html import unescape
from html.parser import HTMLParser
from urllib.parse import unquote

import numpy as np
from libzim.reader import Archive, set_cluster_cache_max_size

# libzim undercounts this cache: its 16 MB default really used ~170 MB. 1 MB used ~4 MB and wasn't slower.
set_cluster_cache_max_size(1 << 20) # 1*2^20 = ~1MB

MIN_LEAD = 50    # shorter first paragraphs? -> page searchable by title only
MIN_BLOCK = 100  # text blocks are taken only from this length: shorter ones were mostly profile lines
                 # ("Member since 2013, 8 profile views"), reference lines and lists of links
MAX_LEAD = 1000  # characters kept for display; the model reads at most 256 tokens anyway

REFRESH = re.compile(rb"http-equiv=\"refresh\" content=\"0;\s*URL='?([^'\"]+)", re.I)

class _Found(Exception): # stop feed() early
    pass

# ---------- What text a page gets
# The first <p> of 50+ characters, as before, except text that isn't the page's own:
#   - text many pages share (a site's menu, a "please update" banner, a section label): found by
#     shared_texts() before the build, by reading a sample of pages
#   - notices and menus, by their form (NOTICE, looks_like_menu): in a ZIM of a few dozen pages nothing is
#     "shared by many", so a license line or "JavaScript is disabled" has to be recognised by itself
# A page with no such <p> takes its first text block of 100+ characters instead: a <div>, <li>, <td>... outside
# the page's menus, header and footer. Quotes (Wikiquote), recipe ingredients (Wikibooks) and course pages
# (Open edX) keep their text in those, not in <p>.
BLOCKS = {"div", "li", "td", "th", "dd", "dt", "section", "blockquote", "article", "main", "pre"}
CHROME = {"nav", "header", "footer", "aside", "form", "button", "select", "svg", "template", "noscript"}
NOTICE_MAX = 300  # notices are short: a longer paragraph about Creative Commons is an article, not a notice
NOTICE = re.compile(
    r"\bissued from\b.*\bavailable under\b"         # mwoffliner's footer: "This article is issued from..."
    r"|\b(text|content|page|work|article|material|site) (is |are )?(available|licen[cs]ed|released) under\b"
    r"|^\W*(licen[cs]ed|available|released) under\b"
    r"|^\W*(creative commons|cc[ -]by\S*|gnu free documentation)\b.{0,80}$"  # a license's name alone on a line
    r"|\b(enable|turn on|activate|allow) javascript\b|\bjavascript (is|must be|needs to be) (disabled|enabled|"
    r"required|turned on|switched off)|\bjavascript isn.t running|\b(without|requires?) javascript\b"
    r"|^\W*(©|\(c\)|copyright\s*(©|\(c\))?\s*\d{4})|\bcopyright\s*(©|\(c\))|\ball rights reserved\b"
    r"|\b(we|this (site|website)) uses? cookies\b|\baccept (all )?cookies\b", re.I)
MENU_ITEM = 40  # characters: the longest part of a menu or breadcrumb
MENU_SPLIT = re.compile(r"\s+[|›»>·•]\s+")
LABEL = re.compile(r"^[^:]{1,25}:\s")


def looks_like_menu(text: str) -> bool:
    """A menu, breadcrumb or metadata line rather than prose.

    "Cookbook | Recipes | Ingredients | Equipment | ..." (Wikibooks), "Asia > South Asia > India" (Wikivoyage),
    "Book ID: pro-git | Languages: ja" (papers2zim).
    """
    parts = MENU_SPLIT.split(text)
    if len(parts) >= 3 and max(map(len, parts)) <= MENU_ITEM:  # every part short: prose with a "|" in it isn't
        return True
    return len(parts) >= 2 and all(LABEL.match(part) for part in parts)


def not_own_text(text: str, shared) -> bool:
    return text in shared or looks_like_menu(text) or (len(text) <= NOTICE_MAX and NOTICE.search(text) is not None)


class _PageText(HTMLParser):
    """Collects the page's first <p> of its own (see above), and its first text block in case there is none.

    How it runs: we never call the handle_* methods ourselves. HTMLParser.feed(html) reads the
    HTML left to right and calls them as it goes, in whatever order the HTML has:
        <p>         -> handle_starttag("p", attrs)
        some text   -> handle_data("some text")
        </p>        -> handle_endtag("p")
    HTMLParser's own versions do nothing; this class overrides them.
    """

    # The handle_* methods are called by feed() in the order the HTML has.
    def __init__(self, shared=frozenset(), keep_all=False):
        super().__init__()
        self.shared = shared
        self.keep_all = keep_all  # for shared_texts(): collect the first candidates instead of stopping at one
        self.in_p = False
        self.skipping = []  # open <style>, <script> or footnote <sup> tags

        # Scratch buffer for the <p> being read.
        # Text arrives in pieces, e.g. ["A ", "black hole", " is a region of ", "spacetime", "…"].
        # Emptied at every <p>; joined at </p>.
        self.text = []

        self.chrome = []  # open <nav>, <header>, <footer>... : their text is never the page's
        self.blocks = []  # open text blocks: [tag, pieces of their own text]
        self.block = ""   # the first text block of the page's own, in case no <p> is
        self.lead = ""    # final answer
        self.paragraph_texts = []  # keep_all: the page's first <p> texts of MIN_LEAD+ characters...
        self.block_texts = []      # ...and its first block texts

    # Called at every opening tag.
    def handle_starttag(self, tag, attrs):
        if tag == "p":  # a new paragraph starts: collect it from scratch
            self.in_p=True
            self.text = []

        # keep junk inside <p> out
        elif tag in ("style", "script") or (tag == "sup" and "reference" in (dict(attrs).get("class") or "")):
            self.skipping.append(tag)
        elif tag in CHROME:
            self.chrome.append(tag)
        elif tag in BLOCKS and not self.chrome:
            self.blocks.append([tag, []])

    def handle_endtag(self, tag):
        if self.skipping and self.skipping[-1] == tag:  # the <style>/<script>/<sup> we were skipping ended
            self.skipping.pop()
        elif tag == "p" and self.in_p:
            self.in_p = False
            text = " ".join("".join(self.text).split())  # glue the pieces, collapse newlines/extra spaces
            if len(text) >= MIN_LEAD:
                text = text[:MAX_LEAD]
                if self.keep_all:
                    self.paragraph_texts.append(text)
                    if (len(self.paragraph_texts) == SAMPLE_PARAGRAPHS
                            or len(self.paragraph_texts) + len(self.block_texts) >= SAMPLE_TEXTS):
                        raise _Found
                elif not not_own_text(text, self.shared):
                    self.lead = text
                    raise _Found  # done: skip the rest of the article
            # too short ("Mercury may refer to:"), or not the page's own: wait for the next <p>
        elif self.chrome and self.chrome[-1] == tag:
            self.chrome.pop()
        elif self.blocks and tag in BLOCKS:
            # close the block (and any left open inside it, as browsers do)
            for k in range(len(self.blocks) - 1, -1, -1):
                if self.blocks[k][0] == tag:
                    break
            else:
                return
            while len(self.blocks) > k:
                text = " ".join("".join(self.blocks.pop()[1]).split())
                if len(text) >= MIN_BLOCK:
                    text = text[:MAX_LEAD]
                    if self.keep_all:
                        self.block_texts.append(text)
                        if len(self.paragraph_texts) + len(self.block_texts) >= SAMPLE_TEXTS:
                            raise _Found
                    elif not self.block and not not_own_text(text, self.shared):
                        self.block = text

    def handle_data(self, data):
        if self.skipping:
            return
        if self.in_p:
            self.text.append(data)
        elif self.blocks and not self.chrome and (self.keep_all or not self.block):
            for block in self.blocks:  # every open block: a block's text includes its links, <b>, inner blocks...
                block[1].append(data)       # ...but not its <p>s: text in a <p> is the <p>'s


CHUNK = 65536  # bytes of HTML per feed() call (64 KB); most leads are found in the first chunk
def _parse(html: bytes, parser: _PageText) -> _PageText:
    # "ignore" drops bytes that aren't valid UTF-8 rather than crashing.
    decoder = codecs.getincrementaldecoder("utf-8")("ignore")
    try:
        for start in range(0, len(html), CHUNK):
            parser.feed(decoder.decode(html[start:start + CHUNK]))  # feed() calls the handle_* methods
    except _Found:
        pass
    return parser


def first_paragraph(html: bytes, shared=frozenset()) -> str:
    """The page's text: its first <p> of its own, else its first text block of its own; "" for a title-only page."""
    parser = _parse(html, _PageText(shared))
    return parser.lead or parser.block


SAMPLE = 2000    # pages read before a build to find shared text (all pages of a small ZIM)
SAMPLE_PARAGRAPHS = 50  # per sampled page, texts up to its 50th <p> or 60th text: a page's text comes from there
SAMPLE_TEXTS = 60         # (an Open edX page lists the course's 38 section labels as <p>s before its own text)
SHARED_ROUNDS = 100       # each round can only find the next label down such a list
SHARED_MAX = 10  # text on more than this many pages is a site's own, not a page's (as for pictures)


def shared_texts(zim: Archive, order: np.ndarray, sizes: np.ndarray) -> frozenset:
    """Texts that many pages would take as their text: a site's menu, a banner, a section label on every page.

    Read from up to SAMPLE HTML pages spread evenly over the ZIM, in storage order, before the build: the
    build embeds pages as it reads them, so it has to know beforehand. In a small ZIM that is every page, and
    text more than min(10, a quarter of the pages) of them would take is shared. In a sample, text 3 or more
    sampled pages would take is: ~0.15% of the ZIM's pages, at least 2,000 pages in full Wikipedia. Text
    shared by fewer pages than the sample can see stays, as before.

    Only the text a page would take counts, not every paragraph on it: a Stack Exchange tag page quotes the
    start of each question in it, and counting those made questions lose their own first paragraph. So the
    choice is played out on the sample: count what each page takes, call text many take shared, and again
    for the pages whose text that removed (a page under a banner and a menu loses both), until nothing new is
    found (at most SHARED_ROUNDS times).
    The same sample is read every time, so a resumed build uses the same set.
    """
    pages = order[sizes >= 2000]  # smaller pages are mostly redirect stubs
    if len(pages) > SAMPLE:
        pages = pages[np.linspace(0, len(pages) - 1, SAMPLE).astype(np.int64)]
        many = 3
    else:
        many = min(SHARED_MAX, max(2, len(pages) // 4)) + 1
    sampled = []
    for i in pages:
        try:
            html = bytes(zim.get_entry_by_id(int(i)).get_item().content)
        except Exception:
            continue
        parser = _parse(html, _PageText(keep_all=True))
        sampled.append((parser.paragraph_texts, parser.block_texts))

    def takes(paragraphs, blocks, shared):  # as first_paragraph() would choose
        for text in paragraphs:
            if not not_own_text(text, shared):
                return text
        return next((text for text in blocks if not not_own_text(text, shared)), None)

    shared = frozenset()
    for _ in range(SHARED_ROUNDS):
        counts = {}
        for paragraphs, blocks in sampled:
            text = takes(paragraphs, blocks, shared)
            if text:
                counts[text] = counts.get(text, 0) + 1
        found = {text for text, n in counts.items() if n >= many}
        if not found:
            break
        shared |= found
    return shared


# ---------- The article's picture, shown next to its search result
IMG_TAG = re.compile(rb"<(img|video)\b[^>]*>", re.I)  # a video's picture is its poster (TED talks)
IMG_ATTR = re.compile(r"""([\w:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
STYLE_PX = re.compile(r"(?:^|;)\s*(width|height)\s*:\s*(\d+(?:\.\d+)?)px", re.I)
NOT_A_PICTURE = re.compile(r"icon|math|emoji|avatar", re.I)  # in class or id: Wikipedia formulas, site icons
MIN_IMAGE_SIDE = 60  # px; anything smaller is an icon, a flag or an inline formula
MAX_IMAGES = 3       # candidates per page; the build drops the ones many pages share (see build._write_images)


def image_candidates(zim: Archive, html: bytes, page_path: str) -> list[int]:
    """Entry ids of up to MAX_IMAGES images in the page's first CHUNK bytes that could be its picture:
    <img> sources and <video> posters, in page order.

    Skipped: tiny images (width or height under MIN_IMAGE_SIDE, from attributes or inline style),
    icons and formulas (class or id), hidden ones, images from other sites, and anything not in the ZIM
    as an image. Site logos and buttons pass these checks (cooking.stackexchange's logo, TED's
    "back to list" image, gobyexample's run button are on every page), which is why the build keeps
    several candidates and later drops images that many pages share.
    A regular expression over the bytes, not the paragraph parser: ~0.05 ms per page.
    """
    found = []
    for tag in IMG_TAG.finditer(html, 0, CHUNK):
        attrs = {m[1].lower(): unescape(m[2] if m[2] is not None else m[3])
                 for m in IMG_ATTR.finditer(tag[0].decode("utf-8", "ignore"))}
        sides = [attrs.get("width"), attrs.get("height")] + [px for _, px in STYLE_PX.findall(attrs.get("style", ""))]
        try:
            if any(side and float(side) < MIN_IMAGE_SIDE for side in sides):
                continue
        except ValueError:  # width="100%"
            pass
        src = attrs.get("poster" if tag[1].lower() == b"video" else "src", "").split("#")[0].split("?")[0]
        if (not src or src.startswith(("data:", "http:", "https:", "//")) or attrs.get("aria-hidden") == "true"
                or NOT_A_PICTURE.search(attrs.get("class", "") + " " + attrs.get("id", ""))):
            continue
        path = posixpath.normpath(posixpath.join(posixpath.dirname(page_path), unquote(src)))
        if not zim.has_entry_by_path(path):
            continue
        entry = zim.get_entry_by_path(path)
        if entry.is_redirect:
            entry = entry.get_redirect_entry()
        if entry._index not in found and entry.get_item().mimetype.startswith("image/"):
            found.append(entry._index)
            if len(found) == MAX_IMAGES:
                break
    return found


# ---------- Video pages (TED ZIMs)
# A TED talk's page lists its title in ~25 languages as <p> elements before the description, so the
# first-paragraph rule took a translated title: "5 things you should know about back pain" was stored as its
# Polish title, with no description. The description in the talk's own language is marked "lang-default".
DESCRIPTION = re.compile(rb'<p class="description lang-default">(.*?)</p>', re.S)
TAG = re.compile(r"<[^>]+>")


def page_description(html: bytes) -> str:
    """A video page's own description (TED ZIMs), cut like a first paragraph; "" for other pages."""
    found = DESCRIPTION.search(html)
    if not found:
        return ""
    text = " ".join(unescape(TAG.sub(" ", found[1].decode("utf-8", "ignore"))).split())
    return text[:MAX_LEAD] if len(text) >= MIN_LEAD else ""


# The page doesn't say how long the video is; its subtitles do: the last cue ends near the video's end.
TRACK = re.compile(rb'<track\b[^>]*?\bsrc="([^"]+)"')
CUE_END = re.compile(rb"-->\s*(?:(\d+):)?(\d{1,2}):(\d{2})[.,]")


def video_seconds(zim: Archive, html: bytes, page_path: str) -> int | None:
    """Length of the page's video in seconds, from the end of its first subtitle file; None without one."""
    if b"<video" not in html:
        return None
    track = TRACK.search(html)
    if not track:
        return None
    path = posixpath.normpath(posixpath.join(posixpath.dirname(page_path), unquote(track[1].decode("utf-8", "ignore"))))
    if not zim.has_entry_by_path(path):
        return None
    ends = CUE_END.findall(bytes(zim.get_entry_by_path(path).get_item().content)[-2000:])
    if not ends:
        return None
    hours, minutes, seconds = ends[-1]
    return int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds)


def storage_order(zim: Archive) -> np.ndarray:
    """Entry ids in the order their content is stored in the file (libzim's iter_efficient).

    A ZIM stores articles in compressed blocks ("clusters") of several articles each. Entry ids follow the
    article paths (alphabetical), which jump between clusters, so reading by id decompresses the same cluster
    again and again. Reading in storage order decompresses each cluster once (2.7x faster reading in testing,
    with the same 1 MB cache) and reads the disk front to back, which SD cards and USB drives like.
    The order is the same every time the file is opened, so an unfinished build can resume in it.
    """
    return np.fromiter((entry._index for entry in zim.iter_efficient()), dtype=np.uint32)


def storage_order_and_page_sizes(zim: Archive) -> tuple[np.ndarray, np.ndarray]:
    """storage_order(), plus each entry's HTML size in bytes (0 for redirects, images, CSS...), in one pass.

    The build's progress bar advances by these sizes. Counting entries was far off: redirects are most of
    a ZIM's entries, take almost no time, and come first in storage order, so on wikipedia_en_top the bar
    showed 70% when 5% of the work was done. Counting HTML pages was off the other way, because small
    redirect pages and title-only pages are bunched near the end. Big pages are the ones with text to embed,
    and the size comes from the ZIM's index without decompressing anything (about 20 s for 930,000 entries).
    """
    ids, sizes = [], []
    for entry in zim.iter_efficient():
        ids.append(entry._index)
        size = 0
        if not entry.is_redirect:
            item = entry.get_item()
            if item.mimetype.startswith("text/html"):
                size = item.size
        sizes.append(size)
    return np.array(ids, dtype=np.uint32), np.array(sizes, dtype=np.uint32)


def read_entry(zim: Archive, i: int, shared=frozenset()):
    """Return (id, title, lead, path, target_id, image ids, video seconds) for an HTML page, or None.

    Redirects (real ones, and small meta refresh pages) get lead "" and the
    path and id of the page they point to, so they are searchable by title only.
    image ids: the page's candidate pictures (image_candidates), [] for redirects.
    video seconds: the length of the page's video (video_seconds), None for pages without one.
    shared: texts many pages share (shared_texts), never taken as a page's text.
    """
    entry = zim.get_entry_by_id(i)
    if entry.is_redirect:
        target = entry.get_redirect_entry()
        return i, entry.title, "", target.path, target._index, [], None
    
    item = entry.get_item()
    if not item.mimetype.startswith("text/html"): 
        return None
    
    html = bytes(item.content)
    refresh = REFRESH.search(html[:2000]) if len(html) < 2000 else None
    
    if refresh:
        url = unquote(refresh.group(1).decode("utf-8", "ignore").split("#")[0])
        path = posixpath.normpath(posixpath.join(posixpath.dirname(entry.path), url))
        if not zim.has_entry_by_path(path):
            return None
        target = zim.get_entry_by_path(path)
        return i, entry.title, "", target.path, target._index, [], None
    lead = page_description(html) or first_paragraph(html, shared)
    return (i, entry.title, lead, entry.path, None, image_candidates(zim, html, entry.path),
            video_seconds(zim, html, entry.path))
