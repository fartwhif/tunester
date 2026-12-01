# tunester

Dirty song name in, verified uncensored studio MP3 out.

Give it the phrase you half-remember — `"that screaming song about war"`,
`"Beck - Loser (1993)"`, a misspelling, a wrong artist attribution — and it
resolves the track, hunts for the original recording across Usenet,
archive.org and SoundCloud, proves the file it downloaded really is that
recording, and delivers `ARTIST - TITLE (YEAR).mp3` at **160 kbps CBR /
44.1 kHz / stereo**.

Everything outside that spec is rejected: covers, remixes, radio edits, clean
edits, live takes, lyric videos, previews, 12" B-sides mislabeled as the
A-side, and reissues whose tracklist no longer matches the original.

## Pipeline

`pipeline.py` runs five stages; `sources.py` does the searching, `llm.py`
wraps the chat endpoints, `app.py` is the CLI, `web.py` the HTTP API + UI.

1. **discover** — an LLM resolves the rough name to
   `{artist, title, year, cd_year, album}`. An explicitly typed
   `Artist - Title (YYYY)` is *pinned*: the LLM may fix a wrong artist name
   but may not swap the song for a more famous one with a similar title, and
   if it does, the requested values are kept; the typed year is kept as
   ground truth (the LLM's year is nondeterministic) and the album is
   re-derived from MusicBrainz for that year. With **no** typed year the
   LLM's guess is too flaky to trust, so the search year comes from
   MusicBrainz instead: the date of the first *studio* album the song
   appeared on (live/bootleg releases are skipped). That single year both
   scopes the album re-derivation and seeds the duration anchor — the two
   signals that pick the studio rip over a concert take. `--no-llm` uses
   a heuristic parse instead.

2. **search** — sources in priority order, best-to-worst, censored/altered
   uploads filtered out of the file pool:

   | id | source | notes |
   |---|---|---|
   | `nzb` | nzb.life (Usenet) | needs `TUNESTER_NZB_APIKEY` + NNTP creds; auto-skipped when unset |
   | `archive` | archive.org | includes `mediatype:(movies)` — an official video's audio track *is* the studio recording |
   | `soundcloud` | SoundCloud (yt-dlp) | full tracks are DRM-protected, so mostly covers/remixes remain usable |

   Selection is by **per-file** names, never the release title (scene names
   are false fronts), lossless CD rips before lossy, audio before video,
   oldest re-upload before fresh one. Up to `TUNESTER_TRIALS` (5) candidates
   per source. Two sourcing guards apply to album/CD-rip finding: archive
   **concert/soundboard/radio items are dropped whole** on item
   identifier+title+creator (`ob1993-01-08.aud`, `Live at …`, a `PoP dEFECT
   RADIO` creator) before any of their per-file uploads are considered — a
   taper names its files exactly like a rip, so per-file filters alone pick
   it — and album names have apostrophes stripped from the search queries on
   both nzb.life and archive.org (a `Dead Man's Party` query tokenizes into
   noise and misses the studio rips titled `Dead Mans Party`).

3. **verify** — the QC gate on each downloaded candidate, in order: ffprobe
   sanity (decodable, ≥20 s, not truncated) → **duration anchor** from
   MusicBrainz, applied to every candidate (the LLM is never consulted about
   length: it fabricates one and rationalizes the file it is shown; an
   archive file's own claimed length only feeds the truncation check, never
   the anchor, so a concert taper cannot pass by matching itself) →
   **AcoustID content gate** (chromaprint fingerprint — the only check that
   catches a file correctly named *and* correctly long whose audio is a
   different song: a confident identification of anything else, or of no
   submitted recording at all when MusicBrainz catalogues the target,
   rejects; a *queued* under-load answer is retried and otherwise the
   gate stays inconclusive rather than condemning) → **live-version
   rejection**, which does not take the model's word for it: a fingerprint
   identifying a `(Live at …)` take — or a live disambiguation tag on the
   matched catalogued recording — is refused, and so is any reply whose
   `version` is clean/radio/live/cover/remix even when the model also
   answered `match=true` → LLM version gate. Whatever gate rejects a
   candidate is logged with its reason.

4. **transcode** — ffmpeg `-vn -c:a libmp3lame -b:a 160k -ar 44100 -ac 2`
   (video containers ship as MKV/MP4; their audio is extracted).

5. **name** — `ARTIST - TITLE (YEAR).mp3`, then the finished file is
   re-probed against the output spec.

**Tag year**: the `(YYYY)` in the filename, the ID3 `date=` and the API's
`year` field are the **first standard CD release year**, not the studio year
(they differ for pre-CD songs). The studio year still drives every search and
the duration/curation windows.

**Album pluck**: for Usenet targets the `artist + album + year` release search
runs first and up to 10 releases have their *file manifests* checked (cached
NZBs), because the original album is the canonical source; direct search hits
are the fallback. Archive RAR/par2 releases are fetched whole, repaired and
extracted (`unar`, `par2`) before the track is plucked.

## Caches

Nothing is fetched, verified or encoded twice. Five stores live under
`TUNESTER_CACHE` (the container's `tunester-cache` volume — deliberately
*not* under the output dir, so `downloads/` stays nothing but delivered
files):

- **source entries** (`sources/`) — source URL + fetched file name, written
  the moment a fetch succeeds, *before* any gate has judged it: the fetch (an
  NNTP multi-part pull, an yt-dlp run, an archive.org GET) is the slow,
  quota-spending part of a run, so a candidate that dies at the duration
  anchor or the version gate costs the next tune the same minutes unless its
  bytes are kept. A hit skips the NNTP pull or HTTP fetch; the copy is
  ffprobe-checked and then runs the whole QC gate again, so a damaged entry —
  or a rejected one — costs a fast re-judgement, never a bad delivery.
  A whole-release pluck hits on the plucked track's own cached file instead of
  re-fetching the entire RAR set.
- **delivery entries** (`deliveries/`) — normalized artist + title, the identity the gates
  actually verified. A hit skips the search, the fetch, the gates and the
  transcode: the song was already found and verified once, so the stored
  copy is handed back after one output-spec re-check, a duration
  comparison with this run's MusicBrainz anchor, and one AcoustID
  fingerprint re-check (`Result.gate`, reported as `gate: "cache"` by
  `--json`) — so an entry seeded from a library file, or stored under an
  older rule, is caught before it is served; an objection drops the entry
  and the run re-tunes the song properly. The tag year is *not* in the
  key — which year a pre-CD song first appeared on CD is fuzzy and
  discovery does not answer it the same way twice — and a hit is written
  out under the stored entry's own name (its year included), so a
  recording the store already served never lands a second time under a
  second year.
- **API answers** (`lookups/`) — every MusicBrainz, AcoustID, nzb.life search,
  archive.org search/metadata and yt-dlp **search-listing** reply, keyed by the
  question that produced it (the request URL, the fingerprint + duration, the
  endpoint base + model id + `max_tokens` + the system and user prompt) and
  TTL'd by class: reference answers (MusicBrainz, AcoustID — they change on a
  yearly scale) live `TUNESTER_LOOKUP_TTL_HOURS` (72), catalog listings
  `TUNESTER_SEARCH_TTL_MINUTES` (60), LLM verdicts `TUNESTER_LLM_TTL_HOURS` (168);
  each knob at `0` turns that class's store off entirely. An LLM answer is keyed
  that way — the api key is NOT in it — so a re-tune re-reads the verdict that
  pinned the target and the gate verdicts every earlier candidate instead of paying
  the GPU (and its nondeterminism) again, a rotated api key keeps its verdicts, and
  a model swap moves to a different key instead of inheriting another model's call.
  Only success is published: a `queued` AcoustID answer, an HTTP 4xx/5xx, a transient
  nzb.life 5xx and a failed LLM call all leave nothing behind, so one bad moment
  never decides a later run's verdicts. The MusicBrainz reply cache replaces the
  1 req/s spacing gate on a hit — a hit is no request at all, so it short-circuits
  *before* the sleep. A yt-dlp **media** download is never cached here (it is the
  fetch, and its bytes go to `sources/`); `--no-llm` skips the LLM path (and so
  its store) outright.
- **NNTP sidecar text** (`nzb-text/`) — a release's tracklist/nfo, keyed by the
  group plus the exact message-ids of the parts pulled, i.e. the Usenet articles
  themselves, which are immutable once posted, so these carry **no expiry** (they
  follow the reference kill switch). The compilation scan's per-candidate
  multi-part NNTP round-trip is paid once per release forever: a scan that re-runs
  after every cached delivery fails on the duration gate still reads the same
  tracklist with no fetch.

All five subtrees share the one `<sha1>.bin` + `<sha1>.json` layout and the one
`TUNESTER_CACHE_MAX_MB` (30 GB) LRU cap — `pipeline._cache_evict` walks every
`*.bin` under the root, so the KB-sized answers count against it too and are
dropped oldest-use first along with the audio (a hit refreshes an entry's mtime,
so what is used survives). The JSON stores deliberately carry **no 1 KB floor**:
`{"results":[]}` is a few hundred bytes and an empty result list *is* a verdict
worth keeping, unlike a truncated media blob. Nothing about the cache can fail a
tune: an unwritable directory or a corrupt entry degrades to fetching and
verifying normally. `--no-cache` skips the reuse stores — source bytes,
deliveries and, via `lookups.enabled_scope(False)`, every answer store — for one
run. `TUNESTER_NZB_CACHE` is separate from both and always honoured: it is a
per-release XML manifest (a release's file list), never the song's audio, and the
final cached-manifest sweep reads it because *which releases exist on disk* is the
question it answers. `--seed-cache` indexes an existing `downloads/` into the
store so songs already delivered never need fetching; a seeded file must parse as
a delivery name, pass the output spec, and survive the fingerprint check (a file
whose audio is a different song or a live take is not seeded).

## CLI

```
python3 app.py "Gorillaz - Feel Up"              # -> ./downloads/…mp3
python3 app.py "that screaming song about war" -o /tmp/out --json
python3 app.py "Beck - Loser" --source nzb --keep-source
python3 app.py "Men Without Hats - Safety Dance" --no-llm
python3 app.py --serve --host 0.0.0.0 --port 8102
python3 app.py --seed-cache            # index ./downloads into the reuse store
```

| flag | meaning |
|---|---|
| `-o, --outdir` | output directory (default `$TUNESTER_OUTDIR` or `./downloads`) |
| `--cookies FILE` | Netscape cookies file for age/explicit access |
| `--source nzb\|archive\|soundcloud` | one source instead of the fallback chain |
| `--keep-source` | do not delete the run's temp working directory, so the downloaded source file (…/`tunester-XXXX`/`src.*`) can be inspected |
| `--no-llm` | skip LLM discovery and the LLM gate: discovery is a plain `Artist - Title` parse (free-form descriptions fail with `TuneError` — without the model there is nothing to resolve them), and verification runs probe/duration/AcoustID only. The version gate is the sole defense against a clean-titled cover/karaoke, so it is off |
| `--no-cache` | ignore the reuse store for this run and do not add its file to it |
| `--seed-cache` | copy the verified MP3s already in the output dir into the reuse store (names that do not parse as `ARTIST - TITLE (YEAR).mp3`, and files failing the output spec, are skipped), then exit |
| `--json` | print the result object (`artist`/`title`/`year`/`source`/`url`/`file`/`gate`/`duration`) |

`TuneError` prints `error: <reason>` on stderr and exits non-zero. The status
ticker (stage progress + every LLM prompt) is written to stdout throughout a
run, so with `--json` the result object is the **last** block on stdout, not the
only one.

## HTTP API + web UI

`python3 app.py --serve` serves a single-page queue UI on `/` plus a JSON API
(no auth — put it behind a proxy if you expose it):

| route | behavior |
|---|---|
| `POST /api/tune` | `{"name": "Artist - Title"}` → `202 {"id": "…"}`; bad/missing name → `400` |
| `GET /api/job/{id}` | the job: `status` (`running`/`done`/`error`/`cancelled`), `log`, and on success `file`/`filename`/`artist`/`title`/`year`; on failure `error` plus the discovered `artist`/`title`/`year` (discovery can succeed with no deliverable file) |
| `GET /api/jobs` | every job, newest first (`id`/`name`/`kind`/`status`/`filename`/`error`) |
| `GET /api/dl/{id}` | the finished MP3 (`audio/mpeg` attachment); `404` while unfinished, `410` if the file was removed |
| `GET /api/attempts?name=<name>` | the attempt ledger of the LAST run for that name: the song identity, the length anchor, the run's outcome, and one row per release it fetched — where it came from, what was decided about it and why, and where each verdict's answer came from (a service, or this disk, and how old that answer is). `404` when no run has ever been recorded under it; `?key=<40-hex>` reads one by song key instead |
| `GET /api/source/<40-hex>` | one candidate's cached source bytes in full (FLAC, a video container — whatever the gates heard, so a veto is judged on the audio that produced it). Honors a single `Range` (`206` + `Content-Range`; `416` when unsatisfiable), served `inline` under the name its source gave it; `404` when the cache no longer holds it |
| `GET /api/delivery/<40-hex>` | the finished MP3 the reuse store holds for that song key, same Range behavior |
| `POST /api/apply` | `{"key": "<song key>", "source": "<candidate blob key>", "name": "…"}` → `202 {"id": "…"}`: re-encode one candidate from that ledger and deliver it (`gate: "manual"`) WITHOUT writing the reuse store, so the next automatic tune of that song re-decides on its own evidence. Both keys must be 40-hex and the source must be a release the recorded run actually attempted; then poll `GET /api/job/{id}` and fetch `GET /api/dl/{id}` exactly as for a search |
| `POST /api/clear` | cancels queued/running jobs and drops the job state (in-flight workers abort at their next log call; downloaded files stay on disk) |
| `GET /api/health` | `{"ok": true}` |

Jobs run in worker threads; the queue is in memory and is cleared by
`/api/clear` or a container restart (the delivered files are on the volume).

Sibling services use this API: GrabbyTube's "Run via tunester" library action
posts `"author - title"`, polls the job, downloads the file, then marks the
track `tuned`. tunester joins the external `shared` docker network so they
reach it as `http://tunester:8102`.

## Configure

Copy `.env.example` to `.env`. Nothing machine-specific is hardcoded in the
source: every knob is read from the environment, and no credential is needed
to start — missing optional settings simply disable their feature.

| variable | default | notes |
|---|---|---|
| `TUNESTER_LLM_PRIMARY_BASE_URL` / `_MODEL` / `_API_KEY` | unset | first-choice OpenAI-compatible chat endpoint; the slot is skipped when the base URL is unset |
| `OPENAI_BASE_URL` / `OPENAI_API_KEY`, `TUNESTER_LLM_MODEL` | unset | second slot, same idea. Endpoints are tried in order per call: a refused/reset/DNS-failed one fails over immediately, a hung non-final one after `TUNESTER_LLM_FAILOVER_WAIT` (90 s) |
| `TUNESTER_LLM_TIMEOUT` / `_LOAD_WAIT` / `_FAILOVER_WAIT` / `_THINK_BUDGET` | `240` / `360` / `90` / `100` | per-request timeout, cold-start wait allowed for the last endpoint, budget for a hung non-final one, thinking-token budget |
| `TUNESTER_ACOUSTID_KEY` | unset | enables the AcoustID content gate (free key at acoustid.org; needs `fpcalc`, shipped in the image); the gate also re-verifies every reuse-store hit and every `--seed-cache` file. `TUNESTER_ACOUSTID_MIN_CONF` (0.7) is the score at which a confident identification of a *different* recording — or of a live take of the target — rejects. `TUNESTER_ACOUSTID_REQUIRE` (1) decides whether zero coverage rejects when MusicBrainz catalogues the target; `=0` downgrades it to a warning |
| `TUNESTER_OUTDIR` | `./downloads` | output directory (the container uses `/data`) |
| `TUNESTER_CACHE` | `$XDG_CACHE_HOME/tunester` | cache root for every store: fetched source bytes, finished MP3s, API answers, NNTP sidecar text, per-song attempt ledgers (`$HOME/.cache/tunester` when XDG is unset); the container uses the `tunester-cache` volume at `/cache` |
| `TUNESTER_CACHE_MAX_MB` | `30720` | cap on the whole cache root; LRU entries are evicted first (a hit counts as use) |
| `TUNESTER_ATTEMPTS` | `40` | how many attempt rows one song's ledger keeps. Nothing reads the ledger back, so this is a size guard only — it cannot change a verdict |
| `TUNESTER_LOOKUP_TTL_HOURS` | `72` | how long a cached MusicBrainz / AcoustID / archive.org-metadata answer stays good; `0` turns the answer store off (live calls every time) |
| `TUNESTER_SEARCH_TTL_MINUTES` | `60` | how long a cached nzb.life / archive.org / yt-dlp **listing** stays good; `0` turns that store off |
| `TUNESTER_LLM_TTL_HOURS` | `168` | how long a cached model verdict (discovery pin, version gate) stays good; `0` turns the LLM store off. Keyed by endpoint + model id + prompt, so a model swap never reuses another model's answer |
| `TUNESTER_WEB_HOST` / `TUNESTER_WEB_PORT` | `0.0.0.0` / `8102` | `--serve` bind |
| `TUNESTER_TRIALS` | `5` | candidates tried per source |
| `TUNESTER_SEARCH_DEPTH` | `15` | results requested per yt-dlp query (SoundCloud; nzb.life/archive.org have their own fixed result windows) |
| `TUNESTER_SEARCH_TIMEOUT`, `TUNESTER_HTTP_TIMEOUT`, `TUNESTER_DOWNLOAD_TIMEOUT` | `120` / `60` / `900` | per-operation budgets (s) |
| `TUNESTER_NZB_MAX_ARCHIVE_MB` | `1024` | cap on fetching a whole RAR/zip release for the archive pluck |
| `TUNESTER_NZB_CACHE` | `/data/.nzb-cache` | downloaded NZB manifests/releases (avoids repeat API pulls per release, and feeds the final cached-manifest sweep) |
| `TUNESTER_FFMPEG` / `TUNESTER_FFPROBE` / `TUNESTER_YTDLP` | `ffmpeg` / `ffprobe` / `yt-dlp` | external binaries |
| `WG_*` | see `.env.example` | WireGuard mesh tunnel (same template as the sibling services); unset → the entrypoint skips the tunnel |

Discovery needs **at least one** chat endpoint: with none configured every call
raises `LLMError` ("all LLMs failed"), and at discovery that surfaces as a
traceback. At the *gate* an unreachable LLM is non-fatal — the run logs
`LLM gate unavailable … proceeding filter-only` and the probe/duration/AcoustID
checks stand in for it.

Cookies for age/explicit YouTube material are picked up automatically from
`/shared-cookies/cookies.txt` (the compose mount of the sibling cookie vault),
then `../ytcookies/data/cookies.txt`, then `data/cookies.txt`, or `--cookies`.

## Run

Docker (the shipped path — image carries `ffmpeg`, `yt-dlp`, `fpcalc`,
`par2`, `unar`, `p7zip`, plus the WireGuard tools):

```
docker network create shared   # external bridge shared with the sibling services
docker compose up -d --build
docker logs tunester           # WireGuard handshake + "tunester listening on…"
curl -s localhost:8102/api/health
curl -s -X POST localhost:8102/api/tune -d '{"name":"Peter Gabriel - Sledgehammer"}'
curl -s localhost:8102/api/jobs
```

`./downloads` is mounted at `/data` (MP3 output), the named volume
`tunester-cache` at `/cache` (reuse store), `../ytcookies/data` at
`/shared-cookies`, and `.env` read-only at `/app/.env`. The NZB cache stays
under `/data/.nzb-cache`.

The container needs `NET_ADMIN` + `net.ipv4.conf.all.src_valid_mark=1` for the
tunnel; the entrypoint also pins the docker bridge subnet onto `eth0` in table
`51820` so the full-tunnel route table does not swallow replies from sibling
containers.

Bare host: any Python with `nntplib` — the image uses **3.12**; the module was
removed in 3.14 (PEP 594), and the pipeline imports it lazily inside the NNTP
fetch, so a newer interpreter merely logs `NNTP connect failed: No module named
'nntplib'` and gets nothing from Usenet instead of crashing. `ffmpeg`, `ffprobe`
and `yt-dlp` must be on `PATH`; there are no third-party Python dependencies.

```
python3 -m venv .venv && .venv/bin/python app.py --serve
```

## Status ticker

Every LLM call appends its full system + user prompt to the job log (single
choke point in `llm.py`), so `GET /api/job/{id}`'s `log` and `docker logs`
show exactly what was asked of the model and which gate each candidate died
on — which is how the curation rules in `AGENTS.md` were derived.
