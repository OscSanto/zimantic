"""Kiwix first, built-in viewer as backup: links follow which ZIMs kiwix-serve serves, checked on page load."""
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from zimantic import kiwix
from zimantic.server import create_app


def fake_kiwix(serves: set[str], delay: float = 0.0) -> ThreadingHTTPServer:
    """A stand-in for kiwix-serve: /content/<zim>/ redirects to the front page for the ZIMs in `serves`, else 404."""
    class Handler(BaseHTTPRequestHandler):
        def do_HEAD(self):
            time.sleep(delay)
            zim = self.path.strip("/").split("/")[1]
            self.send_response(302 if zim in serves else 404)
            if zim in serves:
                self.send_header("Location", f"/content/{zim}/Home")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def kiwix_with(request):
    servers = []

    def start(serves, delay=0.0):
        server = fake_kiwix(serves, delay)
        servers.append(server)
        return f"http://127.0.0.1:{server.server_address[1]}/content"
    yield start
    for server in servers:
        server.shutdown()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_only_zims_kiwix_serves(kiwix_with):
    url = kiwix_with({"wikipedia", "ted"})
    assert kiwix.served(url, ["wikipedia", "ted", "cooking"]) == {"wikipedia", "ted"}


def test_kiwix_not_running():
    t0 = time.perf_counter()
    assert kiwix.served(f"http://127.0.0.1:{free_port()}/content", ["wikipedia"]) == set()
    assert time.perf_counter() - t0 < 0.5


def test_slow_kiwix_counts_as_absent_after_0_3_s(kiwix_with):
    url = kiwix_with({"wikipedia"}, delay=1.0)
    t0 = time.perf_counter()
    assert kiwix.served(url, ["wikipedia"]) == set()
    assert time.perf_counter() - t0 < 0.5


def test_no_kiwix_url():
    assert kiwix.served("", ["wikipedia"]) == set()


def test_relative_kiwix_url_is_trusted():
    assert kiwix.served("/wiki/content", ["wikipedia", "ted"]) == {"wikipedia", "ted"}


def test_page_load_switches_links_between_kiwix_and_built_in(search, kiwix_with):
    page = TestClient(create_app(search))
    search.cfg["kiwix_url"] = kiwix_with({"tiny"})
    page.get("/")
    assert search._articleRow("tiny", 1)["url"] == search.cfg["kiwix_url"] + "/tiny/Rainbow"

    search.cfg["kiwix_url"] = kiwix_with(set())  # kiwix-serve now runs without this ZIM
    page.get("/")
    assert search._articleRow("tiny", 1)["url"] == "/content/tiny/Rainbow"
