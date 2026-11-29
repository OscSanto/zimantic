"""What the search page shows about each library (a ZIM today): its title, languages, category, size...

Read once when the server starts, so a search never reads it again. Separate from zim.py on purpose:
importing zim.py shrinks libzim's cache for index builds, which the server shouldn't get.
"""
import re

from libzim.reader import Archive

# Counter metadata: "mime=count;mime=count...". A mime type can itself contain ";" and "="
# ('image/svg+xml; charset=utf-8; profile="..."=8460'), so a pair ends at "=<digits>" followed by ";" or the end.
COUNTER_PAIR = re.compile(r"([a-z]+/.*?)=(\d+)(?=;|$)")
MAX_ICON = 256 << 10  # bytes; a 48x48 logo is a few KB
MEDIA_KIND = {"text/html": "pages", "application/pdf": "pdfs", "application/epub+zip": "epubs",
              "image": "images", "video": "videos", "audio": "audio"}


def _metadata(zim: Archive, key: str) -> str:
    """A ZIM metadata value as text, or "" when the ZIM doesn't have it."""
    if key not in zim.metadata_keys:
        return ""
    return bytes(zim.get_metadata(key)).decode("utf-8", "replace").strip()


def media_counts(counter: str) -> dict:
    """How many pages, images, videos, audio files, PDFs and EPUBs a ZIM holds, from its Counter metadata.

    The search page uses these for its Videos, Audio and Documents tabs. Book ZIMs (Gutenberg) hold EPUBs,
    not PDFs. Images include icons and formulas: "nopic" Wikibooks still lists 142,135 (mostly math SVGs),
    so the flavour ("maxi", "nopic") says better whether articles have pictures.
    """
    counts = {"pages": 0, "images": 0, "videos": 0, "audio": 0, "pdfs": 0, "epubs": 0}
    for mime, n in COUNTER_PAIR.findall(counter):
        mime = mime.split(";")[0].strip()  # "text/html; charset=iso-8859-1" -> "text/html"
        kind = MEDIA_KIND.get(mime) or MEDIA_KIND.get(mime.split("/")[0])
        if kind:
            counts[kind] += int(n)
    return counts


def library_icon(zim: Archive | None) -> tuple[bytes, str] | None:
    """The ZIM's logo as (image bytes, mime type), or None when it has none.

    Kiwix ZIMs carry a 48x48 PNG ("Illustration_48x48@1" metadata), 0.7-5.5 KB on the ZIMs tested, so the
    server keeps every logo in memory instead of reading the ZIM per request. A ZIM with only other
    sizes gets its smallest one, skipped if over MAX_ICON.
    """
    if zim is None:
        return None
    illustrations = zim.get_illustrations_info()  # width, height, scale of each logo the ZIM has
    if not illustrations:
        return None
    best = min(illustrations, key=lambda i: ((i.width, i.scale) != (48, 1.0), i.width * i.scale))
    item = zim.get_illustration_item_info(best)
    content = bytes(item.content)
    return (content, item.mimetype) if len(content) <= MAX_ICON else None


def library_info(name: str, zim: Archive | None, size: int | None, icon_url: str | None = None,
                 index: str = "ready") -> dict:
    """What the search page shows about one ZIM: its title, languages, category, size...

    Read once when the server starts. Everything comes from the ZIM's metadata (a few small entries) and
    its header, so this takes milliseconds and reads no articles.

    Tags are ";"-separated. Kiwix's scrapers add "_key:value" tags, e.g. "_category:wikipedia", "_videos:yes";
    the rest are plain words ("wikipedia", "stack_exchange"). category is "" when a ZIM has no _category tag
    (freecodecamp, for one).
    zim is None when the index exists but the .zim file is gone: search still works from the index
    (titles, first paragraphs, vectors), so the ZIM is still listed, with only its name.
    index: "ready" (searchable), "building" (an unfinished index) or "none" (a ZIM in zim_dir with no index yet).
    """
    info = {"name": name, "title": name, "description": "", "languages": [], "creator": "", "publisher": "",
            "date": "", "flavour": "", "category": "", "tags": [], "articles": None, "media": None,
            "size": size, "fulltext": False, "icon_url": icon_url, "index": index}
    if zim is None:
        return info

    tags = [t.strip() for t in _metadata(zim, "Tags").split(";") if t.strip()]
    flags = dict(t[1:].split(":", 1) for t in tags if t.startswith("_") and ":" in t)
    info.update(
        title=_metadata(zim, "Title") or name,
        description=_metadata(zim, "Description"),
        languages=[code for code in _metadata(zim, "Language").split(",") if code],  # ISO 639-3: "eng", "spa"
        creator=_metadata(zim, "Creator"),
        publisher=_metadata(zim, "Publisher"),
        date=_metadata(zim, "Date"),
        flavour=_metadata(zim, "Flavour"),   # "maxi" (with pictures), "nopic", "mini"...
        category=flags.get("category", ""),
        tags=[t for t in tags if not t.startswith("_")],
        articles=zim.article_count,
        media=media_counts(_metadata(zim, "Counter")),
        fulltext=zim.has_fulltext_index,     # Kiwix's full-text index, used by full-text keyword search
    )
    return info
