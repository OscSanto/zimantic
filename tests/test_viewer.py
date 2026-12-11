"""The built-in article viewer (/content/<zim>/<path>) and where result links point."""
from fastapi.testclient import TestClient

from zimantic.server import create_app


def client(search):
    return TestClient(create_app(search), follow_redirects=False)


def test_article(search):
    r = client(search).get("/content/tiny/Rainbow")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert "<h1>Rainbow</h1>" in r.text


def test_redirect_goes_to_the_real_article(search):
    r = client(search).get("/content/tiny/Arcoiris")
    assert r.status_code == 302
    assert r.headers["location"] == "/content/tiny/Rainbow"


def test_front_page(search):
    for url in ("/content/tiny", "/content/tiny/"):
        r = client(search).get(url)
        assert r.status_code == 302
        assert r.headers["location"] == "/content/tiny/Home"


def test_missing_page_and_zim(search):
    assert client(search).get("/content/tiny/Nothing").status_code == 404
    assert client(search).get("/content/other/Rainbow").status_code == 404


def test_link_opens_built_in_viewer_without_kiwix_url(search):
    assert search._articleRow("tiny", 1)["url"] == "/content/tiny/Rainbow"


def test_link_opens_kiwix_when_kiwix_url_is_set(search):
    search.cfg["kiwix_url"] = "http://box.local:8080/content/"
    assert search._articleRow("tiny", 1)["url"] == "http://box.local:8080/content/tiny/Rainbow"
