# Search speed: where a search's time goes

A search runs three lists over every ZIM that is on, then merges them (see `zimantic/search.py`):
meaning (FAISS vectors), title keywords (SQLite), and full-text keywords (the Kiwix index inside the ZIM).

Numbers below: 19 indexed ZIMs (the 5 evaluation ZIMs plus 14 small ones of other types), 30 results, all ZIMs
searched, Ryzen 7 8840HS laptop, median of 8 queries after a warm-up.

| Part | Time |
|---|---|
| Embed the query | 5 ms |
| Vector search, 19 ZIMs | 37 ms |
| Title search, 19 ZIMs | 12 ms |
| Kiwix full-text, 19 ZIMs, 60 hits each | **682 ms** |
| Whole search | 759 ms |

## Kiwix full-text hits

The full-text search itself takes about 1 ms. Reading each hit costs ~2.4 ms more, because libzim 4.1 builds a
text snippet for every hit from the whole article, and zimantic only uses the hit's path
(upstream fix: openzim/python-libzim#298, `include_snippets=False`, not released yet). Threads don't help: libzim
keeps Python's lock while it builds snippets.

| Hits per ZIM (4 large ZIMs) | Time |
|---|---|
| 60 | 585 ms |
| 30 | 289 ms |
| 20 | 195 ms |
| 10 | 93 ms |

Kiwix scores can't be compared between ZIMs, so the hits are merged by rank (every ZIM's #1, then every #2...)
and only the first 2 x limit are used. Asking every ZIM for 2 x limit hits was 1,140 hits for 60 used on 19
ZIMs. Now each ZIM is asked for its next hits only while the merged list is short, all to the same depth, so
every hit left out ranks below every hit kept.

| 19 ZIMs, 30 results | Before | Now |
|---|---|---|
| Kiwix hits read | 1,140 | ~61 |
| Search (median of 40 queries) | 787 ms | 341 ms |

Results are identical: 480 searches compared (40 queries, all 19 / 1 / 2 / 5 ZIMs, 10 / 20 / 30 results), same
ZIM, path and score for every result. A search on a single ZIM reads the same hits as before, so it isn't faster.

Still open: the ~60 hits left cost ~190 ms. Using fewer of them changes the results, so that needs the evaluation.
