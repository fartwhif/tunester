"""HTTP API + web UI for tunester (served at tunester.example.com)."""
import json
import re
import threading
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from pipeline import (Options, apply_cached, attempts_by_key, attempts_for,
                      delivery_blob, sanitize_name, source_blob, tune)

# Content type per cached-source extension. Everything here is offered IN FULL
# to a human ear, so the type is whatever the browser can actually play: the
# video containers are the audio track of a video release pluck (see
# `pipeline.NZB_VIDEO_EXTS`), and a container a browser cannot play simply
# downloads, which is also a way to inspect what a gate rejected.
SOURCE_TYPES = {
    "mp3": "audio/mpeg",
    "flac": "audio/flac",
    "ogg": "audio/ogg",
    "oga": "audio/ogg",
    "opus": "audio/ogg",
    "wav": "audio/wav",
    "m4a": "audio/mp4",
    "aac": "audio/aac",
    "aiff": "audio/aiff",
    "aif": "audio/aiff",
    "wma": "audio/x-ms-wma",
    "mp4": "video/mp4",
    "m4v": "video/mp4",
    "mkv": "video/x-matroska",
    "mov": "video/quicktime",
    "avi": "video/x-msvideo",
    "webm": "video/webm",
    "bin": "application/octet-stream",
}


def _blob_name(path: Path, meta: dict) -> str:
    """A download name for one cached blob: the name the source served, when the
    sidecar kept it (it does - the QC gate judges multi-track releases on it),
    else the blob's own name plus its extension."""
    name = str(meta.get("name") or "").strip()
    if not name:
        ext = str(meta.get("ext") or path.suffix.lstrip(".")).lower()
        name = f"{path.stem[:16]}.{ext}" if ext else path.stem
    return sanitize_name(name) or "source"

_JOBS: dict[str, dict] = {}
_LOCK = threading.Lock()


class _Cancelled(Exception):
    """Raised from a job's log callback when the queue is cleared."""


def _clear_all() -> int:
    """Cancel every job and drop all job state. In-flight workers abort
    at their next log() call, which is bounded by the current LLM or
    download step (TUNESTER_LLM_TIMEOUT / TUNESTER_DOWNLOAD_TIMEOUT).
    Downloaded files are left in place."""
    with _LOCK:
        jobs = list(_JOBS.values())
        for job in jobs:
            job["cancelled"] = True
        _JOBS.clear()
    return len(jobs)


def _new_job(name: str, outdir: Path, kind: str = "tune",
             key: str = "", source: str = "") -> dict:
    """Start one job: a full search (`tune`), or the manual override of its
    verdict (`apply_cached`, which needs the song `key` and the source blob
    `source` the panel was showing). Both are jobs, not synchronous requests:
    a search is minutes, and even a human-approved re-encode of a cached pluck
    is a minute of ffmpeg plus a full-decode check - so the poll-then-`/api/dl`
    contract a client already has works for either."""
    job = {
        "id": uuid.uuid4().hex[:12],
        "name": name,
        "status": "running",
        "log": [],
        "file": None,
        "filename": None,
        "artist": None,
        "title": None,
        "year": None,
        "error": None,
        "kind": kind,
        "key": key,
        "source": source,
    }
    with _LOCK:
        _JOBS[job["id"]] = job
    threading.Thread(target=_run, args=(job, name, outdir), daemon=True).start()
    return job


def _run(job: dict, name: str, outdir: Path) -> None:
    def log(msg: str) -> None:
        if job.get("cancelled"):
            raise _Cancelled()
        job["log"].append(msg)
        print(msg, flush=True)

    try:
        if job.get("kind") == "apply":
            res = apply_cached(job.get("key") or "", job.get("source") or "",
                               outdir, log=log)
        else:
            res = tune(name, Options(outdir=outdir), log=log)
        job["file"] = str(res.file)
        job["filename"] = res.file.name
        job["artist"] = res.artist
        job["title"] = res.title
        job["year"] = res.year
        job["status"] = "done"
    except _Cancelled:
        # The job entry is already gone from _JOBS; this just ends the
        # worker thread at the next stage boundary instead of letting it
        # burn through the source fallback chain.
        job["status"] = "cancelled"
        print(f"job {job['id']} cancelled (queue cleared)", flush=True)
    except Exception as e:
        job["error"] = str(e)
        # Discovery may have succeeded even when no verified file was
        # delivered: keep the fixup data (artist/title/year) on the job.
        t = getattr(e, "target", None)
        if t is not None:
            job["artist"] = t.artist
            job["title"] = t.title
            job["year"] = t.year
        job["status"] = "error"
    except SystemExit as e:
        # sys.exit() inside the pipeline is a BaseException: a plain
        # `except Exception` let such worker threads die silently,
        # leaving the job stuck at "running" forever.
        job["error"] = f"worker exited (SystemExit {e.code})"
        job["status"] = "error"


UI_HTML = """<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>tunester</title>
<style>
  :root { color-scheme: dark; }
  body { font: 15px/1.5 system-ui, sans-serif; background: #0e1116; color: #d8dee9;
         max-width: 720px; margin: 4rem auto; padding: 0 1rem; }
  h1 { font-size: 1.6rem; } h1 span { color: #4fd6be; }
  p.sub { color: #8a93a5; }
  textarea { width: 100%; box-sizing: border-box; min-height: 90px; resize: vertical;
             background: #171c24; color: #d8dee9; border: 1px solid #2c3442;
             border-radius: 8px; padding: .7rem; font: inherit; }
  button { margin-top: .6rem; background: #4fd6be; color: #0e1116; border: 0; border-radius: 8px;
           padding: .6rem 1.4rem; font: inherit; font-weight: 600; cursor: pointer; }
  button:disabled { opacity: .5; cursor: default; }
  pre { background: #12161d; border: 1px solid #2c3442; border-radius: 8px; padding: .8rem;
        font: 12.5px/1.6 ui-monospace, monospace; white-space: pre-wrap; word-break: break-word;
        min-height: 2rem; max-height: 400px; overflow: auto; }
  a.dl { display: inline-block; margin-top: .8rem; color: #4fd6be; font-weight: 600; }
  .err { color: #f28fad; }
  .q { margin-top: 2.5rem; border-top: 1px solid #2c3442; padding-top: 1rem; }
  .q .row { display: flex; justify-content: space-between; align-items: center; }
  .q h2 { font-size: 1.15rem; margin: 0; }
  .q button { margin-top: 0; padding: .45rem 1.1rem; font-size: 13.5px; }
  .q ul { list-style: none; padding: 0; margin: .6rem 0 0; }
  .q li { display: flex; gap: .6rem; align-items: baseline; padding: .3rem 0;
          color: #8a93a5; font-size: 13.5px; }
  .q .st { font-weight: 600; flex: none; min-width: 64px; }
  .st.running { color: #f2c94c; } .st.done { color: #4fd6be; }
  .st.error, .st.cancelled { color: #f28fad; }
  .q a { color: #4fd6be; text-decoration: none; }
  .q .err { font-size: 12.5px; }
</style></head>
<body>
<h1>tune<span>ster</span></h1>
<p class="sub">Dirty song name in, verified uncensored MP3 out
(160 kbps CBR / 44.1 kHz / stereo).<br>
Sources, best to worst: YouTube, SoundCloud, archive.org, YouTube (deep).</p>
<textarea id="name" placeholder="e.g. the loud rtm song about killing in the name"></textarea>
<button id="go" onclick="tuneIt()">Tune it</button>
<pre id="log"></pre>
<a id="dl" class="dl" hidden></a>
<div class="q">
  <div class="row"><h2>Queue</h2>
  <button id="clear" onclick="clearQueue()" disabled>Clear queue (0)</button></div>
  <ul id="jobs"></ul>
</div>
<script>
let job = null, timer = null;
async function tuneIt() {
  const name = document.getElementById('name').value.trim();
  if (!name) return;
  const btn = document.getElementById('go'), log = document.getElementById('log'),
        dl = document.getElementById('dl');
  btn.disabled = true; log.textContent = ''; dl.hidden = true;
  const r = await fetch('/api/tune', {method: 'POST',
    headers: {'Content-Type': 'application/json'}, body: JSON.stringify({name})});
  const d = await r.json();
  if (!r.ok) { log.textContent = 'error: ' + (d.error || r.status); btn.disabled = false; return; }
  job = d.id;
  timer = setInterval(poll, 1500);
  poll();
  refreshJobs();
}
async function poll() {
  if (!job) return;
  const r = await fetch('/api/job/' + job);
  const j = await r.json();
  refreshJobs();
  if (r.status === 404) {
    // the job was cleared while we were polling
    clearInterval(timer);
    document.getElementById('log').textContent += '\\njob cleared';
    return;
  }
  document.getElementById('log').textContent =
    (j.log || []).join('\\n') + (j.status === 'running' ? '\\n...' : '');
  if (j.status !== 'running') {
    clearInterval(timer);
    const btn = document.getElementById('go'), dl = document.getElementById('dl');
    btn.disabled = false;
    if (j.status === 'done' && j.filename) {
      dl.href = '/api/dl/' + job; dl.textContent = 'Download: ' + j.filename;
      dl.hidden = false;
    } else if (j.error) {
      document.getElementById('log').textContent += '\\nerror: ' + j.error;
      document.getElementById('log').classList.add('err');
    }
  }
}
async function refreshJobs() {
  const r = await fetch('/api/jobs');
  const d = await r.json();
  const ul = document.getElementById('jobs');
  const btn = document.getElementById('clear');
  ul.innerHTML = '';
  btn.disabled = !d.jobs.length;
  btn.textContent = 'Clear queue (' + d.jobs.length + ')';
  for (const j of d.jobs) {
    const li = document.createElement('li');
    const st = document.createElement('span');
    st.className = 'st ' + j.status;
    st.textContent = j.status;
    const nm = document.createElement('span');
    nm.textContent = (j.kind === 'apply' ? 'pick: ' : '') + j.name;
    li.append(st, nm);
    if (j.status === 'done' && j.filename) {
      const a = document.createElement('a');
      a.href = '/api/dl/' + j.id;
      a.textContent = j.filename;
      li.append(a);
    } else if (j.error) {
      const er = document.createElement('span');
      er.className = 'err';
      er.textContent = j.error.slice(0, 140);
      li.append(er);
    }
    ul.appendChild(li);
  }
}
async function clearQueue() {
  const btn = document.getElementById('clear');
  btn.disabled = true;
  const r = await fetch('/api/clear', {method: 'POST'});
  const d = await r.json();
  document.getElementById('log').textContent +=
    '\\ncleared ' + d.cleared + ' job(s) from the queue';
  if (job) { job = null; if (timer) clearInterval(timer); }
  document.getElementById('go').disabled = false;
  refreshJobs();
}
refreshJobs();
</script>
</body></html>
"""


class Handler(BaseHTTPRequestHandler):
    server_version = "tunester/1.0"
    outdir: Path = Path("downloads")

    def log_message(self, fmt, *args):
        print("[http]", fmt % args, flush=True)

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj) -> None:
        self._send(code, json.dumps(obj).encode(), "application/json")

    def _body(self) -> tuple[dict, str]:
        """(parsed JSON body, error text); tolerates an empty body."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(length) or b"{}"), ""
        except json.JSONDecodeError:
            return {}, "invalid JSON"

    def do_GET(self):
        if self.path == "/":
            self._send(200, UI_HTML.encode(), "text/html; charset=utf-8")
            return
        if self.path == "/api/health":
            self._json(200, {"ok": True})
            return
        if self.path == "/api/jobs":
            with _LOCK:
                jobs = [
                    {k: job[k] for k in ("id", "name", "status", "filename",
                                         "error", "kind")}
                    for job in _JOBS.values()
                ]
            jobs.reverse()
            self._json(200, {"jobs": jobs})
            return
        m = re.match(r"^/api/job/([\w]+)$", self.path)
        if m:
            with _LOCK:
                job = _JOBS.get(m.group(1))
            self._json(200 if job else 404, job or {"error": "unknown job"})
            return
        # What the tuner decided, for the person who has to live with it. A
        # library panel polls this, so it is two file reads and no search: see
        # `attempts_for` for how a NAME is resolved to a ledger.
        m = re.match(r"^/api/attempts\?(.*)$", self.path)
        if m:
            q = urllib.parse.parse_qs(m.group(1))
            key = (q.get("key") or [""])[0].strip()
            got = attempts_by_key(key) if key else \
                attempts_for((q.get("name") or [""])[0])
            self._json(200 if got else 404,
                       got or {"error": "no attempt record for that name"})
            return
        # One cached SOURCE blob (a candidate's bytes, for auditioning) or one
        # stored DELIVERY (a cache-hit run's answer). Auditioning serves the
        # bytes IN FULL, including a FLAC or a video container, with its own
        # extension's content type: a person judging a version veto has to hear
        # what the gate heard, not a re-encode of it. Browsers stream
        # `Content-Type: audio/*` progressively, and the FLAC plucks are tens
        # of MB, so Range is honored - without it a seeking player downloads the
        # whole file before it can play.
        m = re.match(r"^/api/(source|delivery)/([0-9a-f]{40})$", self.path)
        if m:
            got = source_blob(m.group(2)) if m.group(1) == "source" \
                else delivery_blob(m.group(2))
            if got is None:
                self._json(404, {"error": "not cached"})
                return
            self._serve_blob(*got)
            return
        m = re.match(r"^/api/dl/([\w]+)$", self.path)
        if m:
            with _LOCK:
                job = _JOBS.get(m.group(1))
            if not job or job.get("status") != "done" or not job.get("file"):
                self._json(404, {"error": "not ready"})
                return
            path = Path(job["file"])
            if not path.exists():
                self._json(410, {"error": "file gone"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Content-Disposition",
                             f'attachment; filename="{job["filename"]}"')
            self.send_header("Content-Length", str(path.stat().st_size))
            self.end_headers()
            with open(path, "rb") as f:
                self.wfile.write(f.read())
            return
        self._json(404, {"error": "not found"})

    def _serve_blob(self, path: Path, meta: dict) -> None:
        """Serve a cached blob whole, honoring one Range request."""
        size = path.stat().st_size
        ext = str(meta.get("ext") or path.suffix.lstrip(".")).lower()
        ctype = SOURCE_TYPES.get(ext, "application/octet-stream")
        start, end, code = 0, size - 1, 200
        rng = self.headers.get("Range", "")
        m = re.match(r"^bytes=(\d*)-(\d*)$", rng) if rng else None
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), size - 1)
            else:  # a suffix range: the last N bytes
                start = max(0, size - int(m.group(2)))
            if start > end or start >= size:
                self._send(416, b"", "text/plain")
                return
            code = 206
        try:
            length = end - start + 1
            with open(path, "rb") as f:
                f.seek(start)
                body = f.read(length)
        except OSError:
            self._json(410, {"error": "file gone"})
            return
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(len(body)))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Content-Disposition",
                         f'inline; filename="{_blob_name(path, meta)}"')
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path == "/api/clear":
            n = _clear_all()
            print(f"queue cleared: {n} job(s)", flush=True)
            self._json(200, {"cleared": n})
            return
        # The manual override: re-encode one candidate the recorded run already
        # fetched and deliver it. See `pipeline.apply_cached` for exactly which
        # gates a human is replacing here (the search and the version gates -
        # not the probe, not the output spec) and why the tuner's own delivery
        # store is left alone, so a pick never silently changes what the next
        # automatic tune of that song decides.
        if self.path == "/api/apply":
            body, err = self._body()
            if err:
                self._json(400, {"error": err})
                return
            key = str(body.get("key") or "").strip()
            source = str(body.get("source") or "").strip()
            if not re.fullmatch(r"[0-9a-f]{40}", key):
                self._json(400, {"error": "key required (song key)"})
                return
            if not re.fullmatch(r"[0-9a-f]{40}", source):
                self._json(400, {"error": "source required (candidate blob key)"})
                return
            job = _new_job(str(body.get("name") or "").strip(), self.outdir,
                           kind="apply", key=key, source=source)
            self._json(202, {"id": job["id"]})
            return
        if self.path != "/api/tune":
            self._json(404, {"error": "not found"})
            return
        body, err = self._body()
        if err:
            self._json(400, {"error": err})
            return
        name = str(body.get("name") or "").strip()
        if not name:
            self._json(400, {"error": "name required"})
            return
        job = _new_job(name, self.outdir)
        self._json(202, {"id": job["id"]})


def serve(host: str, port: int, outdir: Path) -> None:
    Handler.outdir = outdir
    try:
        outdir.mkdir(parents=True, exist_ok=True)
    except PermissionError as e:
        raise SystemExit(f"cannot create output dir {outdir}: {e} (use -o OUTDIR)")
    httpd = ThreadingHTTPServer((host, port), Handler)
    print(f"tunester listening on http://{host}:{port} (output: {outdir})", flush=True)
    httpd.serve_forever()
