# Zimantic

**Offline search that understands what you mean, for Kiwix ZIM files.**

Zimantic adds meaning based searching on ZIM files; the compressed offline copies of Wikipedia and other websites which are published by Kiwix.  

Ask a question, describe something without knowing its name, misspell it, or search in one of 100+ languages, and Zimantic looks for the article closest to what you mean. It works best in widely spoken languages. Everything runs offline, on low resource hardware as small
as a Raspberry Pi Zero 2 W.

| You type | Kiwix search | Zimantic |
|---|---|---|
| "what causes lockjaw" | *Tetanus* not in the top 20 | *Tetanus* at **#1** |
| "diabetis" (misspelled) | *Diabetes* not in the top 20 | *Diabetes* at **#1** |
| "糖尿病" (Chinese for "diabetes") | *Diabetes* not in the top 20 | *Diabetes* at **#1** |

*Searched in WikiMed, the Wikipedia medical encyclopedia ZIM. Results below.*

## Features

- **Search by meaning**: questions and descriptions find articles even when they share no words with the title.
- **Alternate names and misspellings**: "diabetis" finds *Diabetes*; "Leber's disease" finds *Leber's hereditary optic neuropathy*.
- **Multilingual**: one model covers 100+ languages; a query in one language finds articles written in another.
  Strongest in widely used languages (see the results below).
- **Several collections at once**: search any combination of your ZIMs, ranked together in one list.
- **Best of three searches**: combines meaning, title-word and Kiwix full-text search into a single ranking.
- **Clean results & previews**: redirects are merged into their article, so each article appears once, with its first paragraph as a preview.
- **Lightweight and offline**: runs on low resource devices, such as on a Raspberry Pi Zero 2 W (512 MB RAM), using ~250–300 MB while serving.
- **Web page and JSON API**: search from any browser on the network, or from your own programs.

Zimantic finds articles and can open them itself. If [kiwix-serve](https://kiwix.org/en/applications/) runs with
the same ZIMs, results open there instead, so Zimantic works alongside Kiwix rather than replacing it.

# How it works

### 1. Indexing a ZIM (`build`, once per ZIM)

**What gets read.** Every entry in the ZIM is visited once. Images, stylesheets and scripts are skipped.
Redirects, including the small "forwarding" pages some
ZIMs use instead of real redirects, are stored as **title-only** entries that point to their article.
Thus, searching "USA" still finds the United States page.

**Why the first paragraph.** For each article, Zimantic keeps the title plus the **first paragraph**.
Wikipedia's writer's guidelines require opening paragraph to summarize the whole article, so it's the
most compact description. That makes it the best text to compare with
questions and descriptions.

**Forming a clean paragraph.** Zimantic uses Wikipedia's page structure:
- it takes the first `<p>` with at least 50 characters, so pages that open with a one-liner like
  "Mercury may refer to:" (disambiguation pages, lists) are stored as title-only;
- it skips stylesheets, scripts and footnote markers like `[1]` inside the paragraph;
- it skips paragraphs that aren't the page's own: notices (license lines, "JavaScript is disabled"), menus and
  breadcrumbs ("Cookbook | Recipes | Ingredients | …"), and text many pages share (a site's menu, a banner, a
  section label), found by reading a sample of up to 2,000 pages before the build;
- a page with no such `<p>` takes its first text block of 100+ characters instead (a `<div>`, list item or table
  cell outside the page's menus, header and footer): quotes, recipe ingredients and course pages keep their
  text there;
- it keeps at most 1,000 characters.

**The article's picture.** The build also keeps one picture per article, shown next to its search result: the
first `<img>` (or `<video>` poster) in the page that isn't tiny (under 60 px), an icon, a formula or hidden. Images
that more than 10 pages share are left out, since those are the site's logo or buttons, not the article's.
Only the image's entry number is stored (about 80 KB for 6,000 pictures). Indexes built before this have no
pictures until rebuilt.

**Other ZIMs** (Stack Exchange, Gutenberg, TED, …) aren't refused: `build` runs on any ZIM and applies the same
rules to every HTML page. Beyond the rules above, nothing has been tuned for them, so results depend on how
each site lays out its pages. PDFs inside a ZIM are skipped.

**TED talks** are the exception: their pages list the title in ~25 languages before anything else, so the
first-paragraph rule took a translated title. Zimantic reads the talk's own description instead, and its length
from the end of its subtitle file. On the TED ocean ZIM's 550 test queries (7 languages) the right talk came
first for 64.7% instead of 50.9%, and was in the top 20 for 94.5% instead of 79.6%.

**Embedding.** The title and first paragraph are turned into a vector (a list of numbers describing their meaning), currently by
[multilingual-e5-small](https://huggingface.co/intfloat/multilingual-e5-small) (int8 ONNX, ~118 MB).
Input is capped at 256 tokens.

**Storage.** Each ZIM gets two files in `index_dir`:
- `<name>.sqlite`: titles, first paragraphs, paths, redirect targets, and a full-text index of the titles (SQLite FTS5).
- `<name>.faiss`: the vectors, in one of two layouts depending on aritlce count:

| ZIM size | Vector index | Why |
|---|---|---|
| Under 10,000 articles | **Flat**: the query is compared with every vector | Exact, and small enough (a few MB) that comparing everything is fast |
| 10,000 articles or more | **IVF + 8-bit (SQ8)**: vectors are grouped into 4·√n clusters, and each search only scans the closest `nprobe` clusters (64 by default) | Comparing millions of vectors per search is too slow. On WikiMed (70k articles), scanning 64 of 1,062 clusters (6%) was within a few points of scanning every cluster, at less than half the search time (26 ms vs 66 ms). 8-bit numbers were nearly exact. **Heavier compression (e.g. PQ48) lost ~25% of the top hits in earlier testing.** |

The `.faiss` file is memory-mapped: the operating system reads only the **clusters** a search touches instead of loading
the whole index into RAM. Clusters are found relative to the distance of query-to-cluster centres in vector space.

**Speed.** A build reads the ZIM in the order its articles are stored, sorts them by token count, and embeds small
batches on several worker threads at once while the next articles are being read. On an 8-core laptop that's
about 3× faster than one batch at a time. `embedding_workers` and `embed_threads` in `config.yaml` default
to `auto`, and `embedding_batch_tokens` to 1,000. See [docs/optimization.md](docs/optimization.md) for how it works and
`scripts/bench_embed.py` to measure your machine.

If a build stops, running it again resumes from the last saved window of articles.

### 2. Starting the server (`serve`, once)

At startup Zimantic loads the embedding model and opens every **finished** index; that is, the SQLite file
, the FAISS file, and the ZIM.
These stay open for as long as the server runs; **nothing is reloaded per search**. 

A lightweight HTML page is served through FastAPI and is accessible from any browser at `http://<host>:8090`
(the `port` in `config.yaml`).

### 3. Each search

1. **Embed the query** with the same model used to index
2. **Run three searches** on each selected ZIM. They find the best matches in different ways:

   | Search | Finds | Good at | Time |
   |---|---|---|---|
   | **Meaning** (FAISS) | Articles whose first-paragraph vector is closest to the query (cosine similarity) | Questions, descriptions, other languages | ~13 ms |
   | **Title words** (SQLite FTS5, BM25 ranking) | Titles containing every word of the query, including redirect titles | Exact titles, alternate names (via redirect titles) | ~4 ms |
   | **Full text** (the ZIM's own Kiwix index) | Articles containing the words anywhere | Words buried deep inside an article | ~8 ms |

3. **Collapse redirects**: every hit on a redirect is replaced by the article it points to, and duplicates are
   merged, so each article appears only once.
4. **Merge the three lists with Reciprocal Rank Fusion (RRF).** Their scores can't be compared
   (a cosine similarity, a BM25 score, a position in Kiwix's list), so RRF ignores scores and uses positions only:
   an article earns `1 / (60 + its position)` from each list it appears in. An article found near the top
   by several searches beats one that's first in just one.

*Timings measured on WikiMed; a whole search took 26 ms (median over 785 benchmark queries).
A Raspberry Pi Zero 2 W is much slower (around 150 ms).*

## Compared with Kiwix search


![Ask a question, get the article](docs/images/1-questions.png)
![Ask in another language](docs/images/3-languages.png)
![How often the right article comes first: Zimantic vs Kiwix](docs/images/0-scorecard.png)

*Measured on WikiMed, the Wikipedia medical encyclopedia ZIM (`wikipedia_en_medicine_maxi_2026-04`, 70,523 articles),
against kiwix-serve's full-text search.*

### Results by type of search

**#1** = the right article is the first result. **Top 5** = it's somewhere in the first five.
"Not in top 20" = it didn't appear in the first 20 results.

| Type of search | Example query → article wanted | Kiwix | Zimantic | #1 Kiwix → Zimantic | Top 5 Kiwix → Zimantic | Queries |
|---|---|---|---|---|---|---|
| Common single words | "tuberculosis" → *Tuberculosis* | #3 | **#1** | 33% → **100%** | 93% → **100%** | 15 |
| Exact titles | "Malaria" → *Malaria* | #2 | **#1** | 72% → **100%** | 100% → 100% | 25 |
| Alternate names | "Leber's disease" → *Leber's hereditary optic neuropathy* | #2 | **#1** | 52% → **82%** | 70% → **99%** | 200¹ |
| Misspellings | "diabetis" → *Diabetes* | not in top 20 | **#1** | 0% → **60%** | 7% → **83%** | 30 |
| First-sentence descriptions | "(INN) is a non-steroidal anti-inflammatory drug (NSAID)." → *Ampiroxicam* | #5 | **#1** | 72% → **83%** | 82% → **92%** | 200¹ |
| Describing it without the name | "poor blood flow to part of the brain that kills brain cells" → *Stroke* | #17 | **#1** | 8% → **37%** | 37% → **78%** | 60 |
| Questions | "what causes lockjaw" → *Tetanus* | not in top 20 | **#1** | 12% → **45%** | 28% → **80%** | 40 |
| Questions & phrases in other languages² | "Herzinfarkt" (German: heart attack) → *Myocardial infarction* | not in top 20 | **#1** | 0% → **33%** | 0% → **53%** | 30 |
| Words deep inside an article | "When undergoing lymphadenopathy, these are described as feeling like a "firm pea"." → *Facial lymph nodes* | **#1** | #2 | **68%** → 28% | **78%** → 76% | 200¹ |

¹ Generated automatically from the articles, not typed by real users. The other sets were written by hand; with 25–60 queries
each, treat their numbers as accurate to roughly ±12–18 points.
² Spanish, French, German, Chinese, Hindi, Arabic, Russian, Japanese, Swahili and Portuguese, mixed.

### Single words in other languages

The English articles searched with one word in another language, 15 common medical words per language
(malaria, diabetes, fever, cough, pregnancy, heart, blood, …). Translations were written for this test, so less common
languages may contain mistakes.

| Language | Example query → article wanted | Kiwix | Zimantic | #1 Kiwix → Zimantic | Top 5 Kiwix → Zimantic |
|---|---|---|---|---|---|
| English | "tuberculosis" → *Tuberculosis* | #3 | **#1** | 33% → **100%** | 93% → **100%** |
| Spanish | "dolor de cabeza" → *Headache* | not in top 20 | **#1** | 13% → **60%** | 20% → **73%** |
| French | "tuberculose" → *Tuberculosis* | #15 | **#1** | 13% → **53%** | 27% → **60%** |
| Portuguese | "coração" → *Heart* | #4 | **#1** | 13% → **53%** | 40% → **80%** |
| Afrikaans | "bloed" → *Blood* | not in top 20 | **#1** | 7% → **33%** | 20% → **33%** |
| Arabic | "سعال" → *Cough* | not in top 20 | **#1** | 0% → **20%** | 0% → **33%** |
| Hindi | "मलेरिया" → *Malaria* | not in top 20 | **#1** | 0% → **20%** | 0% → **33%** |
| Amharic | "ልብ" → *Heart* | not in top 20 | **#1** | 0% → **13%** | 0% → **13%** |
| Somali | "madax xanuun" → *Headache* | not in top 20 | **#1** | 0% → **13%** | 0% → **13%** |
| Swahili, Igbo, Zulu, Kinyarwanda | e.g. "ikholera" (Zulu) → *Cholera* | not in top 20 | **#1** | 0% → **7%** | 0–7% → 7% |
| Hausa, Yoruba | | | | 0% → 0% | 0% → 0% |

**Where Kiwix is still better, or cheaper:**
- **Words buried deep inside an article.** Kiwix indexes every word thus performs better on deeper searches (68% first vs 28%; in the top 5 they're nearly tied, 78% vs 76%). While Zimantic only indexes each article's title and first paragraph.
- **No setup.** Kiwix search works the moment a ZIM is added. Zimantic must index each ZIM
  first.
- **Smaller footprint.** Zimantic adds a `.sqlite` and `.faiss` per ZIM and needs more RAM.

## Requirements
- Python 3.12, 3.13 or 3.14 (the pinned numpy needs 3.12+; onnxruntime doesn't support 3.15 yet)
- A 64-bit OS (libzim has no 32-bit builds; on a Raspberry Pi, use 64-bit Raspberry Pi OS)
- About 120 MB for the embedding model, plus your ZIM files
- Wikipedia-style ZIM files (Zimantic relies on their predictable HTML structure to find the first paragraph)
- *Kiwix is optional.* Results open in Zimantic's own article viewer, or in
  [kiwix-serve](https://kiwix.org/en/applications/) when it runs with the same ZIMs (its address is `kiwix_url` in `config.yaml`).

## Where your files go

By default everything lives inside the project folder, so `config.yaml` works without changes:

```
zimantic/
├── config.yaml          ← settings (paths below are its defaults)
├── model/               ← model_dir: model.onnx + sentencepiece.bpe.model   (you download)
├── zims/                ← zim_dir:   your .zim files                          (you download)
├── indexes/             ← index_dir: <name>.sqlite + <name>.faiss            (created by build)
└── zimantic/           ← the program
```

Your files are somewhere else (a USB drive, another disk)? Point `zim_dir`, `model_dir` or `index_dir` in
`config.yaml` at them instead. These three folders are git-ignored, so ZIMs, models and indexes never get committed.

## Install

1. **Get the code** and enter the folder 
- run the next commands from here 
- `config.yaml` is read from this folder, so configure appropriately

   ```bash
   git clone https://github.com/OscSanto/zimantic.git
   cd zimantic
   ```

2. **Create a virtual environment and install the dependencies:**

   ```bash
   python3 -m venv .venv
   . .venv/bin/activate              # Windows: .venv\Scripts\activate
   pip install -r requirements.txt
   ```

3. **Download the model into `model/`** (keep these exact file names):

   ```bash
   mkdir -p model
   curl -L -o model/model.onnx https://huggingface.co/Xenova/multilingual-e5-small/resolve/main/onnx/model_quantized.onnx
   curl -L -o model/sentencepiece.bpe.model https://huggingface.co/intfloat/multilingual-e5-small/resolve/main/sentencepiece.bpe.model
   ```

   (`curl` is built into Linux, macOS and Windows 10+. On Windows PowerShell, use `curl.exe` and `mkdir model`.)

4. **Put your ZIM files in `zims/`.** Download them from [library.kiwix.org](https://library.kiwix.org)
   or [download.kiwix.org/zim](https://download.kiwix.org/zim/).

5. **Check `config.yaml`.** If you used the folders above, nothing needs changing. Otherwise point
   `zim_dir` / `model_dir` / `index_dir` at your folders. If kiwix-serve runs somewhere other than
   `localhost:8080`, set `kiwix_url` to it.

6. **Check that it runs:**

   ```bash
   python -m zimantic --help
   ```

## Use

```bash
python -m zimantic build wikipedia_en_medicine_maxi_2026-04   # index ZIMs in zim_dir by name (one or more)
python -m zimantic build --path /some/where/x.zim             # or index one ZIM file by its path
python -m zimantic serve                                      # web page on http://<host>:8090 after build is succesful
```

The name is the ZIM's file name without `.zim` (for `zims/wikipedia_en_medicine_maxi_2026-04.zim`,
use `wikipedia_en_medicine_maxi_2026-04`).

Results open in Zimantic's own article viewer (`/content/<zim>/<path>`). To open them in kiwix-serve instead,
with its toolbar, run it with the same ZIMs in a second terminal:

```bash
sudo apt install kiwix-tools             # Debian/Ubuntu/Raspberry Pi OS; other systems: kiwix.org/en/applications
kiwix-serve --port 8080 zims/*.zim       # matches the default kiwix_url in config.yaml
```

Zimantic asks kiwix-serve which ZIMs it serves when it starts and each time the search page loads (0.3 s at most).
Results from those ZIMs open in kiwix-serve; the rest, or all of them while kiwix-serve isn't running, open in Zimantic.
To always use Zimantic's viewer, leave `kiwix_url` empty.

If a build stops, run it again and it will automatically pick up where it left off.

To rebuild a ZIM, delete its `.sqlite` and `.faiss` from `index_dir` first.
Do the same after replacing a ZIM with a newer file of the same name: each index saves the UUID of the ZIM it was
built from, and `serve` skips an index whose ZIM file now has a different UUID (a build won't resume on one either).
Restart `serve` after building a new index so it picks it up.

Each ZIM gets two files in `index_dir`: `<name>.sqlite` (titles, first paragraphs) and
`<name>.faiss` (vectors). If building index is slow, consider building on a more powerful PC and copying over both files.

## JSON API

The server reads everything below when it starts, so restart it after building a new index.

| Request | Returns |
|---|---|
| `GET /api/search?q=...&zim=<name>&zim=<name2>&limit=20` | results: `title`, `lead`, `zim`, `path`, `url`, `score`, `image`, `duration` (no `zim` = all) |
| `GET /api/zims` | names of the indexed ZIMs |
| `GET /api/library` | one object per ZIM in `zim_dir` or `index_dir`, from its own metadata (example below) |
| `GET /api/zims/<name>/icon` | the ZIM's 48x48 logo (PNG), or 404 if it has none |
| `GET /content/<name>/<path>` | anything inside a searched ZIM (pages, styles, images, videos with byte ranges): the built-in article viewer. `/content/<name>/` opens the ZIM's front page |
| `GET /api/image?zim=<name>&path=<path>` | an image from inside the ZIM (only images), the `image` URL of a result. `image` is `null` when the article has no picture. `duration` is a video page's length in seconds (TED talks), `null` for other pages |

```json
{
  "name": "wikipedia_en_medicine_maxi_2026-04",
  "title": "WikiMed Medical Encyclopedia",
  "description": "The largest medical encyclopedia, from Wikipedia",
  "languages": ["eng"],
  "creator": "Wikipedia",
  "publisher": "openZIM",
  "date": "2026-04-11",
  "flavour": "maxi",
  "category": "wikipedia",
  "tags": ["wikipedia"],
  "articles": 362501,
  "media": {"pages": 102063, "images": 100895, "videos": 0, "audio": 0, "pdfs": 0, "epubs": 0},
  "size": 2215520569,
  "fulltext": true,
  "icon_url": "/api/zims/wikipedia_en_medicine_maxi_2026-04/icon",
  "index": "ready"
}
```

- `languages`: ISO 639-3 codes. A TED ZIM can list 20.
- `category`: from the ZIM's `_category:` tag (`wikipedia`, `stack_exchange`, `ted`, `wikibooks`...), or `""` without one.
- `articles`: the ZIM's own article count, which includes redirect pages. `media` counts files by type, from the
  ZIM's `Counter`. Images include icons and formulas, so `flavour` (`maxi`, `nopic`) tells better whether
  articles have pictures.
- `size`: the `.zim` file in bytes. If the `.zim` file is missing, the ZIM is still searchable from its index and
  listed with only its `name` (`size` and `icon_url` are `null`).
- `fulltext`: whether the ZIM has Kiwix's full-text index, used by full-text keyword search.
- `index`: `ready` (searchable), `building` (its index is unfinished) or `none` (in `zim_dir`, not indexed yet).
  Only `ready` ZIMs are searched; the others are listed so the page can show them.
