"""Test fixtures: a tiny ZIM made on the fly, and a Search that serves it without a model or vector index."""
import sqlite3

import pytest
from libzim.reader import Archive
from libzim.writer import Creator, Hint, Item, StringProvider

from zimantic.search import Search

VIDEO = bytes(range(256)) * 4  # 1,024 bytes, every byte value: easy to check a slice


class _Item(Item):
    def __init__(self, path, title, mimetype, content):
        super().__init__()
        self.path, self.title, self.mimetype, self.content = path, title, mimetype, content

    def get_path(self):
        return self.path

    def get_title(self):
        return self.title

    def get_mimetype(self):
        return self.mimetype

    def get_contentprovider(self):
        return StringProvider(self.content)

    def get_hints(self):
        return {Hint.FRONT_ARTICLE: self.mimetype == "text/html", Hint.COMPRESS: self.mimetype == "text/html"}


@pytest.fixture(scope="session")
def tiny_zim(tmp_path_factory):
    """A ZIM with a front page, an article, a redirect to it, and a video."""
    path = tmp_path_factory.mktemp("zim") / "tiny.zim"
    with Creator(str(path)).config_indexing(False, "eng") as creator:
        creator.set_mainpath("Home")
        creator.add_metadata("Title", "Tiny")
        creator.add_metadata("Language", "eng")
        creator.add_item(_Item("Home", "Home", "text/html", '<html><body><a href="Rainbow">Rainbow</a></body></html>'))
        creator.add_item(_Item("Rainbow", "Rainbow", "text/html", "<html><body><h1>Rainbow</h1></body></html>"))
        creator.add_item(_Item("videos/clip.webm", "", "video/webm", VIDEO))
        creator.add_redirection("Arcoiris", "Arcoiris", "Rainbow", {Hint.FRONT_ARTICLE: True})
    return path


@pytest.fixture
def search(tiny_zim):
    """A Search over the tiny ZIM: only what serving articles and building result links needs."""
    s = Search.__new__(Search)
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.execute("CREATE TABLE docs (title, lead, path, target)")
    db.execute("INSERT INTO docs VALUES ('Rainbow', 'An optical effect.', 'Rainbow', NULL)")
    s.cfg = {"results": 20, "kiwix_url": ""}
    s.indexes = {"tiny": (db, None, Archive(str(tiny_zim)), None)}
    s.library, s.icons, s.pictures, s.videos, s.on_kiwix = {}, {}, set(), set(), set()
    return s
