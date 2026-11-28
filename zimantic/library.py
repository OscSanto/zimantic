"""What the search page shows about each library (a ZIM today): its title, languages, category, size...

Read once when the server starts, so a search never reads it again. Separate from zim.py on purpose:
importing zim.py shrinks libzim's cache for index builds, which the server shouldn't get.
"""
from libzim.reader import Archive


def _metadata(zim: Archive, key: str) -> str:
    """A ZIM metadata value as text, or "" when the ZIM doesn't have it."""
    if key not in zim.metadata_keys:
        return ""
    return bytes(zim.get_metadata(key)).decode("utf-8", "replace").strip()


def library_info(name: str, zim: Archive | None, size: int | None) -> dict:
    """What the search page shows about one ZIM: its title, languages, category, size...

    Read once when the server starts. Everything comes from the ZIM's metadata (a few small entries) and
    its header, so this takes milliseconds and reads no articles.

    Tags are ";"-separated. Kiwix's scrapers add "_key:value" tags, e.g. "_category:wikipedia", "_videos:yes";
    the rest are plain words ("wikipedia", "stack_exchange"). category is "" when a ZIM has no _category tag
    (freecodecamp, for one).
    zim is None when the index exists but the .zim file is gone: search still works from the index
    (titles, first paragraphs, vectors), so the ZIM is still listed, with only its name.
    """
    info = {"name": name, "title": name, "description": "", "languages": [], "creator": "", "publisher": "",
            "date": "", "flavour": "", "category": "", "tags": [], "articles": None, "size": size,
            "fulltext": False}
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
        fulltext=zim.has_fulltext_index,     # Kiwix's full-text index, used by full-text keyword search
    )
    return info
