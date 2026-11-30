# Build speed: how index builds use the CPU

A build reads every entry of a ZIM file and turns each article's title and first paragraph into a vector
(multilingual-e5-small, ONNX, int8). This page explains what makes that slow or fast, what zimantic does about
it, and how to measure your own machine.

All numbers are from `wikipedia_en_top_nopic_2026-09`, a 40,000-entry slice (2,571 articles to embed), on a
Ryzen 7 8840HS laptop (8 cores / 16 threads, 16 GB), plugged in. Median of 2 runs.

## The short version

| Change | Why it helps | Build speed (articles/s) |
|---|---|---|
| Before | one batch at a time, every thread on it; reading and embedding take turns | 29.4 |
| Sort by length + several model calls at once + small batches + read while embedding | no padding waste, no threads waiting on each other, CPU never idle | 54.5 (1.9×) |
| + read the ZIM in storage order | each compressed cluster decompressed once | **93.5 (3.2×)** |

```mermaid
xychart-beta
    title "Build speed (articles/s, higher is better)"
    x-axis ["before", "sorted + parallel", "+ storage order"]
    y-axis "articles/s" 0 --> 100
    bar [29.4, 54.5, 93.5]
```

## 1. How the model uses the CPU

The model runs as about 300 steps in a fixed order (matrix multiplies, attention, normalization). A **batch**
is a group of texts run through those steps together, as one table of numbers.

There are two ways to use several cores:

```mermaid
flowchart LR
    subgraph A["Split each step (one call, many threads)"]
        direction TB
        s1["step 1: 16 threads share it"] --> w1["all wait for the slowest"] --> s2["step 2: 16 threads share it"] --> w2["all wait..."]
    end
    subgraph B["Several calls at once (one thread each)"]
        direction TB
        c1["worker 1: batch A, all steps"]
        c2["worker 2: batch B, all steps"]
        c3["worker 3: batch C, all steps"]
    end
```

- **Splitting each step**, ONNX Runtime's default: after each of the ~300 steps, every thread waits until the
  slowest one finishes. The more threads, the more waiting. It's worse with hyperthreads, where two threads
  share one core's math units, and when the OS pauses a thread for something else.
- **Several calls at once**: each worker thread runs a whole batch on its own and never waits for the others.
  All workers share **one** copy of the model, loaded once, because the model's weights are read-only. ONNX
  Runtime releases Python's lock (the GIL) while it runs, so the calls really run in parallel.

zimantic builds now use the second way: `embedding_workers` worker threads, each with `embed_threads: 1`.
Searches still use the first way, because there's one query at a time and it should finish as fast as possible.

## 2. Padding, and why sorting helps

The model needs every text in a batch to have the same number of tokens, so shorter texts are filled up with
padding to the length of the longest. The padding is computed and then thrown away.

| Batch | Token counts | Padded to | Computed | Wasted |
|---|---|---|---|---|
| Unsorted | 20, 30, 250 | 250 | 750 | 450 (60%) |
| Sorted | 20, 25, 30 | 30 | 90 | 15 (17%) |

Part of the model's cost (attention) grows with length², so long padded batches cost even more. A build now
reads a **window** of 512 articles, sorts it by length, and cuts it into batches. Sorting alone was **2.6×
faster** on full Wikipedia paragraphs, which vary more in length than first paragraphs.

**Sort by tokens, not characters.** The model's cost is in tokens, and characters per token differ by language
(counted on the evaluation queries):

| Language | Characters per token |
|---|---|
| English, Spanish | 4.0 |
| French, Swahili | 3.7 |
| Hindi, Arabic | 3.1 |
| Chinese | 1.3 |

Sorting by characters still left 14–18% of the computed tokens as padding on the ZIMs below. So each text is
tokenized once on the reading thread, the window is sorted by token count, and the workers get the token ids.
Padding counted on 8 windows of 512 articles per ZIM:

| ZIM | Sorted by characters | Sorted by tokens |
|---|---|---|
| wikipedia_en_top | 14.1% | 1.2% |
| WikiMed | 13.8% | 1.6% |
| cooking.stackexchange | 17.7% | 3.7% |

That is also about 21% less attention work. Measured on 40,000-entry slices: 1.17–1.21× faster and 0.05–0.14 GB
less peak RAM.

## 3. Batch size

Big batches spread a call's fixed overhead (Python, tokenizing, starting and syncing threads) over more texts.
With one thread per call, that overhead is small, and small batches win instead:
- a window of 512 gives 64 batches of 8, so all worker threads stay busy until the window is done. Batches of
  32 give only 16, and some workers sit idle at the end;
- less working memory per call;
- less padding left after sorting.

| `batch_size` (sorted, 15 workers × 1 thread) | Articles/s |
|---|---|
| 32 | 65.3 |
| **8** | **93.5** |

**Batches by tokens, not by count.** A fixed 8 texts per call still made some calls far heavier than others: 8
long texts are 2,048 tokens, 8 short ones under 300. The most expensive batch cost 1.8–6.9× the median one, so
some workers were still busy after the rest had finished, and the heaviest calls set peak RAM. Now each call gets
as many texts as fit in `embedding_batch_tokens` (default 1,000), counting padding: with the window sorted, a
batch of n texts whose longest is w tokens costs n × w. The most expensive batch is now 1.0–1.1× the median.

| `embedding_batch_tokens` (sorted by tokens) | wikipedia_en_top | WikiMed | cooking |
|---|---|---|---|
| fixed 8 texts | 73.0 | 120.8 | 186.3 |
| **1,000** | **79.3** | **122.6** | 182.7 |
| 2,000 | 22% slower than 1,000 | 15% slower | 7% slower |

Articles/s from the prototype, 40,000-entry slices. A 2,000-token budget brings back padding (2.5–17.8%).

## 4. Reading while embedding

```mermaid
sequenceDiagram
    participant R as main thread (reads the ZIM)
    participant W as worker threads (embed)
    participant D as SQLite
    R->>R: read window 1
    R->>W: window 1 (sorted, in batches)
    par
        W->>W: embed window 1
    and
        R->>R: read window 2
    end
    W-->>R: vectors of window 1
    R->>D: write window 1 + resume point (one transaction)
    R->>W: window 2
```

The main thread reads the next window while the worker threads embed the current one. Each window is written in
one transaction together with the point to resume from, so a build stopped at any moment resumes cleanly.
This is why `embedding_workers: auto` is **hardware threads − 1**: the remaining thread reads.

## 5. Reading the ZIM in storage order

A ZIM stores articles in compressed **clusters**, blocks of several articles, in the order the file was
written. Entry ids follow article paths (alphabetical), which jump between clusters. libzim keeps recently
decompressed clusters in a small cache (zimantic sets 1 MB, to keep RAM low when serving). Reading in id order
therefore decompresses many clusters several times: 4,148 cluster switches for 2,284 clusters in the test
slice.

libzim 4.1 lists entries in storage order (`Archive.iter_efficient()`), so zimantic reads them in that order.
Listing takes about 10 s for 930,000 entries, once per build. Each cluster is then decompressed exactly once,
and the disk is read front to back, which helps SD cards and USB drives most. (The table was measured with
zimantic's own storage order from before libzim 4.1; libzim's order read as fast in a 20,000-article test.)

| How the ZIM is read | Reading only (articles/s) | Extra RAM |
|---|---|---|
| id order, 1 MB cache | 133 | — |
| id order, 64 MB cache | 304 | +700 MB (libzim's cache uses ~11× the size it's set to) |
| **storage order, 1 MB cache** | **354** | **+4 MB** |

Old-style or damaged ZIMs fall back to id order.

## Does the index change?

The SQLite file (titles, first paragraphs, paths, redirects) is **identical**: the same 158,642 rows on the
Cooking Stack Exchange ZIM, and both files byte-for-byte identical on a small ZIM. Vectors change very slightly,
and search results barely move:

| Check (Cooking Stack Exchange, old build vs new build) | Result |
|---|---|
| Each text embedded alone vs in a batch, old batching (id order, 32) | mean cosine 0.99766 |
| Same, new batching (sorted, 8) | mean cosine 0.99775 |
| Same text embedded alone twice | 0.9999998 |
| Same top result, 200 queries | 100% |
| Top-10 overlap, 200 queries | 81% |

Why vectors move at all: the int8 model scales its numbers across the **whole batch** (dynamic quantization),
so a text's vector depends a little on which texts share its batch. That was already true before; the new
batching is as close to "each text alone" as the old one. The differences in the top 10 come from
near-ties being reordered, and from the vector index's groups being trained on slightly different vectors.
A full build of this ZIM took **698 s before and 241 s after (2.9×)**.

## 6. Hyperthreads and core counts

A physical core with hyperthreading runs two hardware threads, and both share the core's math units. Model math
keeps those units busy, so the second thread adds little:

| Worker threads (1 thread each) on 8 cores / 16 threads | Articles/s |
|---|---|
| 8 (one per core) | 80.7 |
| 15 (one per hardware thread, minus the reader) | 83.3 |

The build prints what it detected at start, for example
`AMD Ryzen 7 8840HS: 8 cores / 16 threads, 15.3 GB RAM (9.1 GB free), Windows AMD64`.

| Machine | `auto` workers | Notes |
|---|---|---|
| 8 cores / 16 threads PC | 15 | 8 would be about as fast with half the worker memory |
| Raspberry Pi 5 (4 cores, no hyperthreads) | 3 | on a 4-thread test, 23.9 → 44.8 articles/s (1.9×); a Pi CPU is slower in absolute terms |
| Raspberry Pi Zero 2 W (4 cores, 512 MB) | 1 (capped by free RAM, see 7) | RAM is the limit; large ZIMs are best built on a PC and copied over |
| 1–2 threads | 1 | still gets sorting, small batches, storage order and overlap |

## 7. RAM

Worker threads share one copy of the model, but each running call needs its own working memory. Peak RAM
during a build (`bench_embed.py`, 15,000 entries, Windows):

| Worker threads | batch_size | Peak RAM |
|---|---|---|
| — (model, tokenizer, ZIM open) | — | 0.30 GB |
| 1 | 8 | 0.33 GB |
| 4 | 8 | 0.48 GB |
| 8 | 8 | 0.59 GB |
| 15 | 8 | 0.67 GB |
| 15 | 32 | **1.39 GB** |

These were measured before token budgets. With `embedding_batch_tokens: 1000` (15 workers, 40,000-entry slices):

| ZIM | 8 texts per call | 1,000 tokens per call |
|---|---|---|
| wikipedia_en_top | 0.88 GB | **0.58 GB** |
| WikiMed | 0.90 GB | **0.60 GB** |
| cooking | 0.69 GB | **0.52 GB** |

A call's working memory grows with texts × width, plus attention tables of width × width per text. A budget caps
every call, and peak RAM is roughly all workers' calls at once, so capping the biggest call lowers the peak.
On a Raspberry Pi 5 (3 workers): 0.70 → 0.47 GB.

```mermaid
xychart-beta
    title "Peak build RAM (GB) by worker threads, batch_size 8"
    x-axis ["model only", "1", "4", "8", "15"]
    y-axis "GB" 0 --> 1
    line [0.30, 0.33, 0.48, 0.59, 0.67]
```

So `embedding_workers: auto` also checks the RAM **free when the build starts**:

```
workers = min(hardware threads - 1,  (free RAM - 300 MB model - 128 MB reserve) / (24 KB x embedding_batch_tokens))
```

- **Cost per worker:** 24 KB × `embedding_batch_tokens` is 24 MB at 1,000, on the cautious side of the 15–19 MB
  measured.
- **The reserve:** 128 MB is left for the OS and a search server on the same machine.
- **When even one worker doesn't fit:** the build prints a warning, for example on a Pi Zero 2 W with other
  programs running.

The build start line says why it chose its worker count, for example:

```
settings: 8 embedding workers (limited by free RAM (700 MB free, ~24 MB per worker)) x 1 threads, 1000 tokens per model call
```

After each ZIM, `release_memory()` gives freed memory back to the OS. On Linux, glibc otherwise keeps it reserved
for the process (`malloc_trim`). Windows and macOS do this on their own. The ONNX Runtime memory pool ("arena")
stays off: same speed, about 600 MB less held after a build.

Batch 8 also saves RAM. At 15 worker threads, batch 32 needed 2.1× the peak RAM of batch 8 and was slower.

## 8. Settings

| Setting | Default | Meaning |
|---|---|---|
| `embedding_batch_tokens` | 1000 | tokens per model call, counting padding (replaces `batch_size`) |
| `embedding_workers` | auto = hardware threads − 1, capped by free RAM | model calls running at once while building |
| `embed_threads` | auto = 1 with several workers, else all cores | threads inside one model call |

## 9. Measure your machine

```
python scripts/bench_embed.py wikipedia_en_top_nopic_2026-09
```

It runs the real build loop on a slice of the ZIM, writes nothing, and prints one Markdown row: hardware,
settings, articles/s, peak RAM and the estimated embedding time for the whole ZIM. Flags (`--workers`,
`--threads`, `--batch-tokens`, `--order id`) try other settings. Please share rows from machines not listed yet.

## 10. Finding shared text before a build

Before embedding, a build reads up to 2,000 pages spread over the ZIM to find text many pages share (a site
menu, a banner, a section label), so no page gets it as its text (`zim.shared_texts`). It parses at most 50
paragraphs or 60 text blocks per page and runs once per build:

| ZIM | Pages | Sampling | Texts found |
|---|---|---|---|
| TED ocean | 195 | 0.3 s | 0 |
| Stack Exchange cooking | 63,608 | 8 s | 39 |
| Wikibooks | 102,034 | 12 s | 12 |
| WikiMed | 71,520 | 23 s | 0 |
| Wikipedia astronomy (maxi) | 28,443 | 30 s | 0 |
| Full English Wikipedia (nopic) | 19.7M entries | 24 s | 0 |

Under 30 s everywhere: a few percent of a small ZIM's build, nothing on a large one. Embedding speed is unchanged.

## Things that made no difference

| Tried | Result |
|---|---|
| ONNX Runtime memory pool ("arena") on vs off | same speed. Off keeps about 600 MB less after a build |
| `allow_spinning = 0` (threads sleep instead of spinning while waiting) | no change with 1 thread per worker |
| Reading in a separate process (own GIL) | no faster than a reading thread |
| `MAX_TOKENS` 128 instead of 256 | ~1.05× faster; search quality not yet evaluated |
