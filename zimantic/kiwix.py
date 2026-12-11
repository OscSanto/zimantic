"""Which ZIMs kiwix-serve is serving, so result links open articles there when it runs (see search.py).

Asked when the server starts and each time the search page loads: if kiwix-serve stops, links switch to the
built-in viewer on the next page load, and back to kiwix-serve when it returns.
"""
from concurrent.futures import ThreadPoolExecutor, wait
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener

TIMEOUT = 0.3  # seconds for the whole check: a stuck kiwix-serve never holds up the search page longer


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # kiwix-serve answers a ZIM it serves with a redirect to its front page: that's the answer


_open = build_opener(_NoRedirect).open
_pool = ThreadPoolExecutor(max_workers=8)


def _serves(url: str) -> bool:
    try:
        with _open(Request(url, method="HEAD"), timeout=TIMEOUT) as response:
            return response.status < 400
    except HTTPError as e:   # 302: served; 404: kiwix-serve runs but doesn't have this ZIM
        return e.code < 400
    except OSError:          # not running, refused, timed out
        return False


def served(kiwix_url: str | None, names: list[str]) -> set[str]:
    """The ZIMs among `names` that kiwix-serve at `kiwix_url` serves, asked at the same time, within TIMEOUT.

    A kiwix_url without http(s):// (like /wiki/content, behind a proxy on the same site) can't be asked from
    here, so it's trusted to serve them all.
    """
    if not kiwix_url or not names:
        return set()
    if not kiwix_url.startswith(("http://", "https://")):
        return set(names)
    base = kiwix_url.rstrip("/")
    asked = {_pool.submit(_serves, f"{base}/{quote(name)}/"): name for name in names}
    done, _ = wait(asked, timeout=TIMEOUT)
    return {asked[f] for f in done if f.result()}
