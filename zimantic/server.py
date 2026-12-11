import threading
from pathlib import Path
from urllib.parse import quote
import uvicorn
#localhost:8090/docs
from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

STATIC = Path(__file__).parent / "static"  # the search page: index.html, app.css, app.js


def create_app(searchClass) -> FastAPI:
    app = FastAPI(title="zimantic")
    lock = threading.Lock()  # one search at a time keeps RAM predictable on the Pi

    # Each page load asks kiwix-serve again which ZIMs it serves (at most 0.3 s), so the results' links follow
    # it: to kiwix-serve while it runs, to the built-in viewer (/content below) when it doesn't.
    @app.get("/", include_in_schema=False)
    def page():
        searchClass.check_kiwix()
        return FileResponse(STATIC / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/api/zims")
    def zims():
        return list(searchClass.indexes)  

    # One object per ZIM (see library.library_info): the searchable ones, then those without a finished
    # index ("index": "building" or "none"). Read at startup: no ZIM is touched here.
    @app.get("/api/library")
    def library():
        return list(searchClass.library.values())

    # The ZIM's own logo (48x48 PNG), kept in memory since startup. Logos only change with a new ZIM file,
    # which gets a new name, so browsers may keep them a day.
    @app.get("/api/zims/{name}/icon")
    def icon(name: str):
        if name not in searchClass.icons:
            raise HTTPException(404, "this ZIM has no logo, or isn't in zim_dir")
        content, mimetype = searchClass.icons[name]
        return Response(content, media_type=mimetype, headers={"Cache-Control": "max-age=86400"})

    # An image from inside a ZIM, for a result's picture ("image" in /api/search). Only image entries are
    # served. Not under the search lock: reading one image doesn't wait for a search to finish.
    @app.get("/api/image")
    def image(zim: str, path: str):
        found = searchClass.image(zim, path)
        if not found:
            raise HTTPException(404, "no such image in this ZIM")
        content, mimetype = found
        return Response(content, media_type=mimetype, headers={"Cache-Control": "max-age=86400"})

    # TODO: limit has multiple duplicates in config.yaml, here, and server.py with conflicting logic
    @app.get("/api/search")
    def api_search(q: str, zim: list[str] | None = Query(None), limit: int = Query(searchClass.cfg["results"], ge=1, le=100)):
        with lock:
            return searchClass.search(q, zim, limit)

    # The built-in article viewer: result links open here when kiwix_url is empty. Serves anything inside a
    # searched ZIM (pages, styles, scripts, images), like kiwix-serve's /content/<zim>/<path>. Entries never
    # change inside a ZIM file, so browsers may keep them a day. Not under the search lock, like /api/image.
    @app.get("/content/{name}", include_in_schema=False)
    @app.get("/content/{name}/{path:path}", include_in_schema=False)
    def content(name: str, path: str = "", range_: str | None = Header(None, alias="range")):
        found = searchClass.article(name, path)
        if not found:
            raise HTTPException(404, "no such page in this ZIM")
        if found[0] == "redirect":
            return RedirectResponse(f"/content/{quote(name)}/{quote(found[1])}", status_code=302)
        _, body, mimetype = found
        headers = {"Cache-Control": "max-age=86400", "Accept-Ranges": "bytes"}
        # Byte ranges let a video seek; Safari (and so iPhones) won't play a video without them.
        span = _byte_range(range_, len(body))
        if span == "unsatisfiable":
            return Response(status_code=416, headers={"Content-Range": f"bytes */{len(body)}"})
        if span:
            start, end = span
            headers["Content-Range"] = f"bytes {start}-{end}/{len(body)}"
            return Response(body[start:end + 1], status_code=206, media_type=mimetype, headers=headers)
        return Response(body, media_type=mimetype, headers=headers)

    return app


def _byte_range(header: str | None, size: int) -> tuple[int, int] | str | None:
    """(first, last) byte, inclusive, asked for by a "Range: bytes=..." header; "unsatisfiable" if it starts past
    the end; None to send the whole file (no header, several ranges, or one we can't read)."""
    if not header or not header.startswith("bytes=") or "," in header:
        return None
    first, _, last = header[6:].strip().partition("-")
    try:
        if first:                                   # bytes=500-999 or bytes=500-
            start, end = int(first), int(last) if last else size - 1
        else:                                       # bytes=-500: the last 500 bytes
            count = int(last)
            if count == 0:
                return "unsatisfiable"
            start, end = max(0, size - count), size - 1
    except ValueError:
        return None
    if start >= size or end < start:
        return "unsatisfiable"
    return start, min(end, size - 1)


def serve(searchClass, port: int) -> None:
    searchClass.check_kiwix()
    if searchClass.cfg.get("kiwix_url"):
        print(f"zimantic: kiwix-serve serves {len(searchClass.on_kiwix)} of {len(searchClass.indexes)} ZIMs; "
              f"the rest open in the built-in viewer")
    # 0.0.0.0: reachable from other devices on the network, not only this machine.
    uvicorn.run(create_app(searchClass), host="0.0.0.0", port=port, log_level="warning")
