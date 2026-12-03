# Small embedding model on the Air (#90): design only

Status: design, 2026-12-02. Nothing is installed, downloaded, started or configured. Runtime and model choice add a
dependency, so building this needs the owner's approval ([ESCALATE]).

## Recommendation

1. Phase 0, no model: SQLite FTS5 search over past sessions and memory. Build a 50-query relevance set from it.
2. Phase 1, only if phase 0 misses too much: `nomic-embed-text-v1.5` Q8_0 on the Air, started per use, one process,
   gone when idle. No resident daemon. Bulk indexing off-peak, behind the memory gate below.
3. Do not enable phase 1 while #103's remaining item (a memory-aware cap and queue for backends) is open, unless the
   owner accepts the gate below in its place.

## What the Air has

Measured 2026-12-02 ~18:09 during a busy period, read-only (`vm_stat`, `sysctl`, `ps`, `df`):

| Item | Value |
|---|---|
| Machine | M2, 16 GiB, shared by provider, child tasks and test suites |
| Free / speculative | 124 MiB / 125 MiB |
| Wired | 2.03 GiB |
| Inactive (partly reclaimable) | 3.57 GiB |
| Compressor occupies / holds | 5.90 GiB / 15.61 GiB |
| Swap | 1,175 of 2,048 MiB used |
| Load average | 24.3 / 18.5 / 13.2 |
| Headless CLIs | at least 24 processes of 158–268 MB RSS each (the top 25 listed; RSS counts shared pages) |
| Disk free | 25 GiB |
| Claude transcripts on the Air | 747 MB, 719 `.jsonl` files |
| Ollama, MLX | not found on PATH |

Two later load readings: 33.5 / 47.8 / 44.0 at 18:41. `memory_pressure` reported 48 % free at the same time. That figure counts compressible and reclaimable pages; swap use
and the compressor are the better warning. One sample, not a distribution.

## Constraints from #103

- On 2026-11-13 eight child tasks pushed load to ~29 and the OS killed three backends (signal 9). Their work was left
  uncommitted. Every child's model session runs on the Air whatever its task host is.
- Still open there: "N concurrent tasks queue instead of being killed". The current cap,
  `CORTADOS_PROVIDER_MAX_SESSIONS` (default 128), counts conversations, not memory. 128 × ~200 MB RSS is ~25 GB, so it
  does not protect 16 GiB. Today's sample is already near the November load.
- Therefore the embedder must lose every contest: it may be refused or killed at any time, and nothing on the routing
  path may wait for it.

## Model numbers

| Item | nomic-embed-text-v1.5 | Source |
|---|---|---|
| Parameters, output | ~137 M, 768 dimensions, Matryoshka to 256 | model knowledge; the card could not be fetched, re-check |
| File | Q4_K_M 84.1 MB · Q8_0 146 MB · F16 274 MB | nomic-ai GGUF repository listing |
| Context | 2,048 tokens by default in the GGUF (longer needs RoPE settings) | same repository |
| Prefixes | `search_document: ` / `search_query: ` required | model knowledge, re-check |
| Process memory, Q8_0, batch 1, 2,048 tokens | 0.3–0.5 GB | ESTIMATE: weights + compute buffer + runtime; not measured |

An encoder keeps no KV cache, so memory does not grow with conversations. Q8_0 over F16 saves 128 MB of weights; Q4 saves
only another 62 MB, not worth an unmeasured recall loss.

Index size (arithmetic), per 100,000 chunks: 768 × float32 = 307 MB; 256 × float32 = 102 MB; 256 × int8 = 25.6 MB.
Choose 256 × int8, memory-mapped, rescored by FTS text. A brute-force scan of 25.6 MB needs no vector database.

Corpus: 747 MB of raw JSONL is an upper bound; tool output and base64 should be dropped. At ~1,600 characters per chunk
with 15 % overlap (1,360 new characters), 747 MB gives at most ~549,000 chunks (141 MB at 256 × int8). If a fifth is
prose, ~110,000 chunks (28 MB). Backfill time = chunks ÷ rate: 110,000 at 10/s is 3.1 h, at 30/s 1.0 h. Both rates are
placeholders until measured on the Air.

## Design

- **Where.** Indexer and index on the Air; index files 0600 in a 0700 folder under `$CORTADOS_HOME`, never in the repo.
- **What.** Memory files and the user/assistant text of transcripts. Not tool results, system text, credentials or
  anything the transcript redactor removes. Redact before embedding: vectors of secrets are still secrets.
- **Access.** A local stdio tool; no port. Results are file + line pointers, with text read from the source on demand.
- **Freshness.** Incremental by (file, inode, size, mtime, byte offset). Deleting a source removes its rows and vectors
  at the next pass. The model id, quantization, dimension and chunker version are stored; any change means a rebuild.
- **Fallback.** No embedder, refused, or timeout 2 s: FTS5 results with a visible `lexical only` mark.

### Memory gate (checked before each start and each batch)

| Rule | Value | Reason |
|---|---|---|
| Processes | 1, host-wide lock | two would double the footprint |
| Memory ceiling | 768 MB, the parent kills above it | estimate × ~1.5; re-set after measuring |
| Swap used | refuse above 1,024 MiB | today's busy sample (1,175) must refuse |
| Load (1 min) | refuse bulk above 6, query above 12 | 8 cores; today's sample must refuse both |
| Headless CLIs | refuse bulk above 8 | eight is where #103 happened |
| Test suite running | refuse bulk | suites are the other heavy load |
| Idle exit | 60 s after the last query | nothing resident |
| Batch | 1 chunk, ≤ 2,048 tokens, `nice 19`, checkpoint every 100 | a kill costs at most 100 chunks |

The gate refuses rather than queues; the next scheduled pass tries again.

## Alternatives

| Option | Air memory | Verdict |
|---|---|---|
| FTS5 only | ~0 resident | phase 0; may be enough |
| Embed on the Studio | ~0 | strongest fallback: `s1/nightly.sh` records nomic already sharing that GPU (not checked live). Sends session text over the tailnet and depends on the Studio; contradicts "on the Air", so the owner decides |
| Ollama on the Air | daemon + model, default keep-alive | no: a resident daemon, and the local lane's gate rules would apply |
| Cloud embeddings | ~0 | no: private transcripts leave the machines |

## Acceptance before enabling (none done)

- [ ] Owner approves runtime + model dependency, and phase 1 before or after #103's cap.
- [ ] Peak footprint of the process on the Air ≤ 768 MB over a 1,000-chunk run (`footprint`, not RSS alone).
- [ ] Query p95 cold ≤ 3 s, warm ≤ 300 ms; chunks/s recorded.
- [ ] Recall@10 on the 50-query set at least 10 points above FTS5 alone; otherwise stay with phase 0.
- [ ] With 8 child tasks running: bulk refuses, no backend exits with −9, swap does not grow.
- [ ] Killing the process mid-batch loses ≤ 100 chunks and corrupts nothing.
- [ ] A planted fake secret appears in neither index nor results.
