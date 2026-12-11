"""Search every built ZIM index at once: meaning (FAISS), title keywords (SQLite FTS),
and full-text keywords (the Kiwix index inside the ZIM)."""
import re
import sqlite3
from pathlib import Path
from urllib.parse import quote

import faiss
from libzim.search import Query, Searcher
from libzim.reader import Archive

from . import kiwix
from .library import library_icon, library_info


class Search:
    def __init__(self, cfg: dict, embedder):
        self.cfg = cfg
        self.embedder = embedder
        self.indexes = {}  # zim name -> (sqlite connection, faiss index, archive, Kiwix full-text searcher)
        self.library = {}  # zim name -> title, languages, category... for the search page (library.library_info)
        self.icons = {}    # zim name -> (logo bytes, mime type), a few KB each
        self.pictures = set()  # zim names whose index has an images table (built by a version that keeps them)
        self.videos = set()    # zim names whose index has a videos table (lengths of video pages)
        self.on_kiwix = set()  # zim names kiwix-serve serves right now (check_kiwix); the rest open built in

        # establish sqlite conn to `astronomy.sqlite` containing: title, 1st para, paths, redirect targets, FTS5 title index.
        #FAISS index, conn, libzim's cluster cache should be preserved (file in OS cache (cached vs dry run: ~10ms vs 165ms for reading header AND ~5m vs 40ms for Searcher + query)
        building = set()
        for db_path in sorted(Path(cfg["index_dir"]).glob("*.sqlite")):
            # check_same_thread -> server's worker threads share db connection, with LOCK: in server.py making them take turns
            db = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, check_same_thread=False)
            if not db.execute("SELECT 1 FROM meta WHERE key = 'done'").fetchone():
                building.add(db_path.stem)  # still building: listed below, not searched
                db.close()
                continue

            faissIndex = faiss.read_index(str(db_path.with_suffix(".faiss")), faiss.IO_FLAG_MMAP_IFC | faiss.IO_FLAG_READ_ONLY)
            if hasattr(faissIndex, "nprobe"): # on flat: no "nprobe", only IV indexes have nprobe
                faissIndex.nprobe = cfg["nprobe"]

            zim_path = Path(cfg["zim_dir"]) / f"{db_path.stem}.zim"
            zimArchive = Archive(str(zim_path)) if zim_path.exists() else None # libzim file handler. reads header and directory pointers
            if zimArchive and not self._same_zim(db, db_path.stem, zimArchive):
                db.close()
                continue
            searcher = Searcher(zimArchive) if zimArchive and zimArchive.has_fulltext_index else None #Xapian full text list for the ZIM
            
            if zimArchive and db.execute("SELECT 1 FROM sqlite_master WHERE name = 'images'").fetchone():
                self.pictures.add(db_path.stem)
            if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'videos'").fetchone():
                self.videos.add(db_path.stem)
            self.indexes[db_path.stem] = (db, faissIndex, zimArchive, searcher) 
            self._add_library(db_path.stem, zimArchive, zim_path, "ready")

        # ZIMs in zim_dir that can't be searched yet (no index, or one still building) are listed too, so the
        # search page can say so. Their metadata is read once here; the file isn't kept open.
        for zim_path in sorted(Path(cfg["zim_dir"]).glob("*.zim")):
            if zim_path.stem not in self.library:
                self._add_library(zim_path.stem, Archive(str(zim_path)), zim_path,
                                  "building" if zim_path.stem in building else "none")

    def _add_library(self, name: str, zim: Archive | None, zim_path: Path, index: str) -> None:
        """Read what the search page shows about a ZIM (library.library_info), and keep its logo."""
        size = zim_path.stat().st_size if zim else None
        icon = library_icon(zim)
        if icon:
            self.icons[name] = icon
        icon_url = f"/api/zims/{quote(name)}/icon" if icon else None  # served by server.py
        self.library[name] = library_info(name, zim, size, icon_url, index)

    @staticmethod
    def _same_zim(db, name: str, zim: Archive) -> bool:
        """Whether the index was built from this ZIM file, by the UUID the build saved (see build.py).

        A newer ZIM saved under the old name has other entry numbers, and full-text hits (entry numbers in the
        new file) would be looked up as rows of the old index: wrong articles, with no error. So such an index
        is skipped. Indexes built before UUIDs were saved have none and are used as before.
        """
        row = db.execute("SELECT value FROM meta WHERE key = 'zim_uuid'").fetchone()
        if row is None:
            print(f"zimantic: {name}: index has no ZIM UUID (built before they were saved), so it can't be checked "
                  f"against the ZIM file. Rebuild it to have it checked")
            return True
        if row[0] != str(zim.uuid):
            print(f"zimantic: skipping {name}: its index was built from a different file with this name "
                  f"(ZIM UUID {row[0]}, the file now has {zim.uuid}). Delete its .sqlite and .faiss and build again")
            return False
        return True

    def search(self, query: str, zim: list[str] | None = None, limit: int = 20) -> list[dict]:
        names = []
        if not zim: # user returned None or empty from dropdown -> fetch all  
            names.extend(self.indexes) # indexed zims   
        else: 
            for name in zim:
                if name in self.indexes: # skip zim's not indexed. 
                    names.append(name)
        
        extrafetch = 2 * limit  #redirects collapse several rows, so fetch extra
        queryVector = self.embedder.embed([f"query: {query}"])
        titleWords = " ".join(f'"{w}"' for w in re.findall(r"\w+", query))  

        semantic, keyword = [], []

        for name in names:
            db, faissIndex, zimArchive, searcher = self.indexes[name]

            #if IVF: self.nprobe internally. 
            similarityScore, ids = faissIndex.search(queryVector, extrafetch) # euclidean inner product normalized, row IDs of nearest aritcles
            
            for s, i in zip(similarityScore[0], ids[0]):
                if i >= 0: #Faiss returns real matches only, if real matches < extrafetch -> fill leftover with ID: -1 & score: -1
                    semantic.append((float(s), name, int(i)))

            if titleWords:
                # ranking formula bm25 is the scorer with rarer words being valued higher 
                # lower bm25 score = better 
                TITLE_SEARCH = "SELECT rowid, bm25(docs) FROM docs WHERE docs MATCH ? ORDER BY rank LIMIT ?"
                for rowid, bm25 in db.execute(TITLE_SEARCH, (titleWords, extrafetch)):
                    keyword.append((bm25, name, rowid))

        fulltext = self._fulltext(query, names, extrafetch)

        semantic.sort(reverse=True)  # higher similarity is better
        keyword.sort()               # lower bm25 is better
        fulltext.sort()              # Kiwix gives no comparable scores: interleave each ZIM's #1, #2, ...

        #####################################################
        # FUSION: 
        #    - Semantic, keyword, full-text
        #    - These lists have different valued scoring systems. (cosine 0-1, BM25 -neg, kiwix positioning). 
        # RRF uses only their ranking positions:
        #    - Being found by serveral lists matter most. Each list adds weight/(60 + ranking); weight is 1,
        #      except the full-text list on long queries (see fulltextWeight).
        #    - Article near top on all 3 lists beats article that's #1 on only one list.  
        # Long queries: (10+ words) 
        #    - Long queries are usually a remembered or pasted sentenced 
        #    - Kiwix's full-text search performs the best on exact wordings, thus its list weights are adjusted to 2x. 
        # In testing this took sentences from deep inside a page from 28% -> 62% (WikiMed) and
        # 11-45% -> 69-81% (StackExchange), with questions, titles and other languages unchanged. 
        #####################################################
        if len(re.findall(r"\w+", query)) >= self.cfg.get("long_query", 10):
            fulltextWeight = 2
        else:
            fulltextWeight = 1

        docs, score = {}, {}
        for ranked, weight in [(semantic, 1), (keyword, 1), (fulltext, fulltextWeight)]:
            pages = {}
            for _, name, rowid in ranked[:extrafetch]:
                doc = self._articleRow(name, rowid)
                if doc:
                    pages.setdefault((name, doc["path"]), doc)
            for rank, (key, doc) in enumerate(pages.items()):
                docs.setdefault(key, doc)
                score[key] = score.get(key, 0) + weight / (60 + rank)
        top = sorted(score, key=score.get, reverse=True)[:limit]
        for key in top:
            docs[key]["score"] = score[key]
            rowid = docs[key].pop("row")
            docs[key]["image"] = self._picture(key[0], rowid)
            docs[key]["duration"] = self._duration(key[0], rowid)
        for doc in docs.values():
            doc.pop("row", None)


        return [docs[key] for key in top]

    def _fulltext(self, query: str, names: list[str], wanted: int) -> list[tuple]:
        """Kiwix full-text hits as (rank, zim name, entry id), enough for the first `wanted` of the merged list.

        Kiwix scores can't be compared between ZIMs, so the list is merged by rank: every ZIM's #1, then every
        #2... and only the first `wanted` are used. Each hit costs ~2.4 ms, because libzim 4.1 builds a text
        snippet for it from the whole article (we only need the path). Fetching `wanted` hits from every ZIM
        was 60 x 19 = 1,140 hits for 60 used: ~680 ms of a ~760 ms search on 19 ZIMs.

        So each ZIM is asked for its next hits only while the merged list is short, all to the same depth, in
        pages (get_results(start, count)). Every hit not fetched ranks below every hit kept, so the first
        `wanted` are exactly the same as before.
        """
        searches = {}
        for name in names:
            searcher = self.indexes[name][3]
            if searcher:
                searches[name] = searcher.search(Query().set_query(query))
        hits, depth, active = [], 0, list(searches)
        while active and len(hits) < wanted:
            step = -(-(wanted - len(hits)) // len(active))  # the rest, shared out: ceil((wanted - have) / ZIMs)
            more = []
            for name in active:
                zimArchive = self.indexes[name][2]
                page = list(searches[name].get_results(depth, step))  # libzim 4: objects with .path
                hits += [(depth + r, name, zimArchive.get_entry_by_path(hit.path)._index) for r, hit in enumerate(page)]
                if len(page) == step:  # it may have more
                    more.append(name)
            active, depth = more, depth + step
        return hits

    def _articleRow(self, name: str, rowid: int) -> dict | None:
        db = self.indexes[name][0]

        rowInfo = "SELECT title, lead, path, target, rowid FROM docs WHERE rowid = ?"
        row = db.execute(rowInfo, (rowid,)).fetchone()

        # real article: target is NULL
        # redirect: target holds row ID of artcle it points to
        if row and row[3] is not None: # Grab actual article
            row = db.execute(rowInfo, (row[3],)).fetchone()
        if not row:
            return None
        
        title, lead, path, _target, rowid = row

        return {"title": title, "lead": lead, "zim": name, "path": path, "url": self._article_url(name, path),
                "score": 0.0, "row": rowid}

    def check_kiwix(self) -> None:
        """Ask kiwix-serve (kiwix_url) which searched ZIMs it serves. Called at start-up and on each page load."""
        self.on_kiwix = kiwix.served(self.cfg.get("kiwix_url"), list(self.indexes))

    def _article_url(self, name: str, path: str) -> str:
        """Where a result opens: kiwix-serve if it serves this ZIM, else the built-in viewer (server.py /content)."""
        if name in self.on_kiwix:
            return f"{self.cfg['kiwix_url'].rstrip('/')}/{quote(name)}/{quote(path)}"
        return f"/content/{quote(name)}/{quote(path)}"

    def _picture(self, name: str, rowid: int) -> str | None:
        """URL of the article's picture (build._write_images), served by /api/image; None if it has none.

        Only looked up for the results returned, not for every candidate: one SQLite lookup each.
        """
        if name not in self.pictures:
            return None
        db, _, zimArchive, _ = self.indexes[name]
        image = db.execute("SELECT image FROM images WHERE id = ?", (rowid,)).fetchone()
        if not image:
            return None
        return f"/api/image?zim={quote(name)}&path={quote(zimArchive.get_entry_by_id(image[0]).path)}"

    def _duration(self, name: str, rowid: int) -> int | None:
        """Length in seconds of the page's video, or None when the page isn't a video page."""
        if name not in self.videos:
            return None
        found = self.indexes[name][0].execute("SELECT seconds FROM videos WHERE id = ?", (rowid,)).fetchone()
        return found[0] if found else None

    def image(self, name: str, path: str) -> tuple[bytes, str] | None:
        """(bytes, mime type) of an image inside a searched ZIM, or None. Only images: not pages or scripts."""
        zimArchive = self.indexes[name][2] if name in self.indexes else None
        if not zimArchive or not zimArchive.has_entry_by_path(path):
            return None
        entry = zimArchive.get_entry_by_path(path)
        item = (entry.get_redirect_entry() if entry.is_redirect else entry).get_item()
        if not item.mimetype.startswith("image/"):
            return None
        return bytes(item.content), item.mimetype

    def article(self, name: str, path: str) -> tuple | None:
        """What the built-in viewer shows for /content/<name>/<path>, from a searched ZIM.

        ("redirect", path) for a redirect entry, and for path "" (the ZIM's front page): the browser is sent to
        the real path, so the page's relative links (to other articles, styles, images) resolve next to it.
        ("item", bytes, mime type) for anything else: articles, styles, scripts, images, videos. None if missing.
        """
        zimArchive = self.indexes[name][2] if name in self.indexes else None
        if not zimArchive:
            return None
        if not path:
            if not zimArchive.has_main_entry:
                return None
            entry = zimArchive.main_entry
        elif zimArchive.has_entry_by_path(path):
            entry = zimArchive.get_entry_by_path(path)
        else:
            return None
        if entry.is_redirect or not path:
            for _ in range(10):  # follow a chain of redirects, but never loop forever
                if not entry.is_redirect:
                    break
                entry = entry.get_redirect_entry()
            return "redirect", entry.path
        item = entry.get_item()
        return "item", bytes(item.content), item.mimetype
