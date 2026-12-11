import threading
from pathlib import Path
from urllib.parse import quote
import uvicorn
#localhost:8090/docs
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

STATIC = Path(__file__).parent / "static"  # the search page: index.html, app.css, app.js


def create_app(searchClass) -> FastAPI:
    app = FastAPI(title="zimantic")
    lock = threading.Lock()  # one search at a time keeps RAM predictable on the Pi

    @app.get("/", include_in_schema=False)
    def page():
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
    def content(name: str, path: str = ""):
        found = searchClass.article(name, path)
        if not found:
            raise HTTPException(404, "no such page in this ZIM")
        if found[0] == "redirect":
            return RedirectResponse(f"/content/{quote(name)}/{quote(found[1])}", status_code=302)
        _, body, mimetype = found
        return Response(body, media_type=mimetype, headers={"Cache-Control": "max-age=86400"})

    return app


def serve(searchClass, port: int) -> None:
    # 0.0.0.0: reachable from other devices on the network, not only this machine.
    uvicorn.run(create_app(searchClass), host="0.0.0.0", port=port, log_level="warning")
