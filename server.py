"""HTTP API + test page for perfectclone. Works from curl, bots, Lovable, anything that can POST JSON."""
import hmac
import io
import json
import os
import sys
import threading
import time
import traceback
import uuid
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

sys.path.insert(0, str(Path(__file__).parent / "src"))

API_KEY = os.environ.get("API_KEY", "")  # optional: if set, POST/download need X-API-Key
DATA = Path(os.environ.get("DATA_DIR", "/tmp/clones"))
DATA.mkdir(parents=True, exist_ok=True)
HTML = (Path(__file__).parent / "static" / "index.html").read_bytes()
JOBS = {}
RESUME = []
SLOT = threading.Semaphore(int(os.environ.get("MAX_CONCURRENT", "1")))


def save(jid):
    """Persist a job so it survives page closes, restarts and a phone going offline."""
    try:
        d = DATA / jid
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / "job.json.tmp"
        tmp.write_text(json.dumps(JOBS[jid]))
        tmp.replace(d / "job.json")
    except OSError:
        pass


def load_jobs():
    for f in DATA.glob("*/job.json"):
        try:
            job = json.loads(f.read_text())
        except ValueError:
            continue
        jid = f.parent.name
        if job.get("status") in ("queued", "running"):
            if job.get("params"):  # continue from the last checkpoint
                job.update(status="queued")
                job["log"].append("Servidor reiniciado: reanudando desde el último punto guardado")
                RESUME.append(jid)
            else:
                job.update(status="error", error="Interrumpido: el servidor se reinició mientras clonaba. Vuelve a lanzarlo.")
        JOBS[jid] = job
        save(jid)


class Log:
    def __init__(self, job, jid):
        self.job, self.jid = job, jid

    def __call__(self, *a):
        self.job["log"].append(" ".join(str(x) for x in a))
        del self.job["log"][:-200]
        save(self.jid)


# ---- chunked, supervised execution -------------------------------------------------------------
# Each phase runs as its own process. A watchdog watches the whole process tree (Chromium included);
# if it eats the machine it is killed and the work is retried in smaller pieces. There is no
# overall time limit: a job takes as long as it takes.
SRC = str(Path(__file__).parent / "src")
CLK, NCPU, PAGE = os.sysconf("SC_CLK_TCK"), os.cpu_count() or 1, os.sysconf("SC_PAGE_SIZE")
DEEP_BATCH = int(os.environ.get("DEEP_BATCH", "3"))
CPU_LIMIT_SECS = int(os.environ.get("CPU_LIMIT_SECS", "120"))   # saturated this long -> stop and split
CRAWL_BATCH = int(os.environ.get("CRAWL_BATCH", "5"))
COOLDOWN = int(os.environ.get("COOLDOWN_SECS", "10"))


def mem_limit_mb():
    if os.environ.get("MAX_RSS_MB"):
        return int(os.environ["MAX_RSS_MB"])
    total = 0
    try:
        v = Path("/sys/fs/cgroup/memory.max").read_text().strip()
        total = int(v) // 2**20 if v.isdigit() else 0
    except OSError:
        pass
    if not total:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal"):
                total = int(line.split()[1]) // 1024
                break
    return int(total * 0.75) or 1500


def tree_usage(root):
    """(memory MB, cpu ticks) of a process and all its descendants."""
    kids, info = {}, {}
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            f = Path(f"/proc/{d}/stat").read_text()
            r = f[f.rindex(")") + 2:].split()
            pid, ppid = int(d), int(r[1])
            info[pid] = (int(r[11]) + int(r[12]), int(r[21]) * PAGE)
            kids.setdefault(ppid, []).append(pid)
        except (OSError, ValueError, IndexError):
            continue
    mem = ticks = 0
    todo = [root]
    while todo:
        pid = todo.pop()
        t, rss = info.get(pid, (0, 0))
        ticks += t
        try:  # PSS counts memory shared between Chromium processes once
            for line in Path(f"/proc/{pid}/smaps_rollup").read_text().splitlines():
                if line.startswith("Pss:"):
                    rss = int(line.split()[1]) * 1024
                    break
        except OSError:
            pass
        mem += rss
        todo += kids.get(pid, [])
    return mem // 2**20, ticks


def run_phase(jid, args, log):
    """Run one worker phase. Returns 'ok', 'killed' (too heavy) or 'failed'."""
    import signal
    import subprocess

    env = dict(os.environ, PYTHONPATH=SRC, PYTHONUNBUFFERED="1")
    proc = subprocess.Popen(
        [sys.executable, "-m", "perfectclone.worker", args[0], str(DATA / jid), *map(str, args[1:])],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env, start_new_session=True,
    )
    threading.Thread(target=lambda: [log(ln.rstrip()) for ln in proc.stdout], daemon=True).start()
    limit, last, last_t, saturated, killed = mem_limit_mb(), 0, time.time(), 0.0, None
    while proc.poll() is None:
        time.sleep(2)
        try:
            mem, ticks = tree_usage(proc.pid)
        except OSError:
            continue
        now = time.time()
        cpu = max(0, ticks - last) / (CLK * NCPU * (now - last_t)) if last else 0
        saturated = saturated + (now - last_t) if cpu >= 0.95 else (0 if cpu < 0.8 else saturated)
        last, last_t = max(ticks, last), now
        if mem > limit:
            killed = f"memoria {mem} MB > límite {limit} MB"
        elif saturated >= CPU_LIMIT_SECS:
            killed = f"CPU al máximo durante {int(saturated)} s"
        if killed:
            log(f"  Parando el proceso: {killed}")
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            proc.wait()
            return "killed"
    return "ok" if proc.returncode == 0 else "failed"


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def run_job(jid):
    job = JOBS[jid]
    log = Log(job, jid)
    params, out = job["params"], DATA / jid
    out.mkdir(parents=True, exist_ok=True)
    (out / "params.json").write_text(json.dumps(params))
    with SLOT:
        job["status"] = "running"
        save(jid)
        try:
            if job.get("phase", "crawl") == "crawl":
                state, fails = out / "crawl_state.json", 0
                job.setdefault("crawl_batch", CRAWL_BATCH)
                while not read_json(state, {}).get("finished"):
                    done = len(read_json(state, {}).get("pages", []))
                    log(f"Rastreo: {done} páginas listas (lote de {job['crawl_batch']})")
                    r = run_phase(jid, ["crawl", job["crawl_batch"]], log)
                    if r == "ok":
                        fails = 0
                    elif r == "failed" and not state.exists():
                        raise RuntimeError("; ".join(job["log"][-2:]) or "crawl failed")
                    elif job["crawl_batch"] > 1:
                        job["crawl_batch"] = max(1, job["crawl_batch"] // 2)
                        log(f"  Lote demasiado pesado: sigo en lotes de {job['crawl_batch']}")
                        time.sleep(COOLDOWN)
                    else:
                        fails += 1
                        if fails >= 3:  # give up on the page at the head of the queue
                            st = read_json(state, {"queue": [], "skipped": []})
                            if st.get("queue"):
                                bad = st["queue"].pop(0)
                                st["skipped"].append({"url": bad, "reason": "demasiado pesada para esta máquina"})
                                state.write_text(json.dumps(st))
                                log(f"  Salto {bad} tras 3 intentos")
                            fails = 0
                        time.sleep(COOLDOWN)
                    save(jid)
                if not read_json(state, {}).get("pages"):
                    sk = read_json(state, {}).get("skipped") or [""]
                    raise RuntimeError(f"No pages could be loaded. {sk[0]}")
                if run_phase(jid, ["mirror"], log) != "ok":
                    raise RuntimeError("; ".join(job["log"][-2:]) or "mirror failed")
                job.update(phase="deep" if params.get("deep", True) else "intel", deep_next=0, batch=DEEP_BATCH)
                save(jid)
            pages = read_json(out / "pages.json", [])
            if job["phase"] == "deep":
                skipped_pages, fails = job.setdefault("skipped_pages", []), 0
                while job["deep_next"] < len(pages):
                    n, batch = job["deep_next"], job["batch"]
                    log(f"Extracción profunda: páginas {n + 1}-{min(n + batch, len(pages))} de {len(pages)} (lote de {batch})")
                    r = run_phase(jid, ["deep", n, batch], log)
                    if r == "ok":
                        job.update(deep_next=n + batch)
                        fails = 0
                    elif batch > 1:
                        job["batch"] = max(1, batch // 2)
                        log(f"  Lote demasiado pesado: sigo en lotes de {job['batch']}")
                        time.sleep(COOLDOWN)
                    else:
                        fails += 1
                        if fails >= 3:
                            log(f"  Salto la página {pages[n]} tras 3 intentos")
                            skipped_pages.append(pages[n])
                            job.update(deep_next=n + 1)
                            fails = 0
                        time.sleep(COOLDOWN * fails or COOLDOWN)
                    save(jid)
                job["phase"] = "intel"
                save(jid)
            if job["phase"] == "intel":
                run_phase(jid, ["intel"], log)
            res = read_json(out / "result.json", {})
            job.update(
                status="done", phase="done", pages=res.get("pages"), assets=res.get("assets"),
                failures=res.get("failures"), external_hosts=res.get("external_hosts"), apis=res.get("apis"),
                skipped=res.get("skipped"), deep=read_json(out / "deep" / "summary.json"),
                intel=read_json(out / "intel_summary.json"),
            )
        except BaseException as e:  # noqa: BLE001
            traceback.print_exc()
            job.update(status="error", error=f"{type(e).__name__}: {e}")
        save(jid)


def job_view(jid, base, full=False):
    j = dict(JOBS[jid])
    j.pop("params", None)
    j["id"] = jid
    j["log"] = j["log"][-30:]
    if j.get("apis") and not full:
        j["apis_count"] = len(j["apis"])
        j["apis"] = j["apis"][:100]
    if j["status"] == "done":
        j["preview_url"] = f"{base}/preview/{jid}/"
        j["download_url"] = f"{base}/api/jobs/{jid}/download"
    return j


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def base(self):
        proto = self.headers.get("X-Forwarded-Proto", "http")
        return f"{proto}://{self.headers.get('Host', 'localhost')}"

    def send(self, code, body, ctype="application/json", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def authed(self):
        if not API_KEY:
            return True
        key = self.headers.get("X-API-Key") or self.headers.get("Authorization", "").removeprefix("Bearer ")
        return hmac.compare_digest(key, API_KEY)

    def do_OPTIONS(self):
        self.send(204, b"", extra={
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type, X-API-Key, Authorization",
        })

    do_HEAD = lambda self: self.do_GET()  # noqa: E731

    def do_GET(self):
        path = unquote(urlparse(self.path).path)
        parts = [p for p in path.split("/") if p]
        if path == "/":
            return self.send(200, HTML, "text/html; charset=utf-8", {"X-Auth-Required": str(bool(API_KEY)).lower()})
        if path == "/health":
            return self.send(200, {"ok": True})
        if path == "/api" or path == "/api/":
            return self.send(200, {
                "service": "perfectclone API", "auth": "X-API-Key header" if API_KEY else "none",
                "endpoints": {
                    "POST /api/clone": {"url": "https://example.com", "max_pages": 20, "strip_trackers": False},
                    "GET /api/jobs": "recent jobs", "GET /api/jobs/{id}": "status, log, preview_url, download_url",
                    "GET /api/jobs/{id}/download": "zip of the cloned site",
                    "GET /preview/{id}/": "browse the clone",
                },
            })
        if parts == ["api", "jobs"]:
            recent = sorted(JOBS.items(), key=lambda kv: kv[1].get("created", 0), reverse=True)[:30]
            return self.send(200, [{"id": k, "url": v.get("url"), "status": v["status"], "created": v.get("created", 0)} for k, v in recent])
        if parts[:2] == ["api", "jobs"] and len(parts) >= 3:
            jid = parts[2]
            if jid not in JOBS:
                return self.send(404, {"error": "job not found"})
            if len(parts) == 3:
                return self.send(200, job_view(jid, self.base()))
            if len(parts) == 4 and parts[3] == "download":
                if not self.authed():
                    return self.send(401, {"error": "invalid API key"})
                site = DATA / jid / "site"
                if JOBS[jid]["status"] != "done" or not site.exists():
                    return self.send(409, {"error": "job not finished"})
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                    for f in site.rglob("*"):
                        if f.is_file():
                            z.write(f, Path("site") / f.relative_to(site))
                    for extra in ("apis", "extract", "deep", "intel"):
                        for f in (DATA / jid / extra).rglob("*"):
                            if f.is_file():
                                z.write(f, Path("_" + extra) / f.relative_to(DATA / jid / extra))
                return self.send(200, buf.getvalue(), "application/zip",
                                 {"Content-Disposition": f'attachment; filename="clone-{jid}.zip"'})
        if parts and parts[0] == "preview" and len(parts) >= 2:
            return self.preview(parts[1], parts[2:], path.endswith("/"), set_cookie=True)
        # Cloned pages reference /static/app.js, /api/services ... from the domain root, so once a
        # preview is opened, unknown root paths are answered from that clone (cookie).
        jid = self.cookie_clone()
        if jid:
            return self.preview(jid, parts, path.endswith("/"))
        self.send(404, {"error": "not found"})

    def cookie_clone(self):
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "pc_clone" and v in JOBS:
                return v
        return None

    def preview(self, jid, rest, slash, set_cookie=False):
        site = (DATA / jid / "site").resolve()
        if jid not in JOBS or not site.exists():
            return self.send(404, {"error": "no such clone"})
        target = (site.joinpath(*rest)).resolve()
        if site not in target.parents and target != site:
            return self.send(403, {"error": "forbidden"})
        if target.is_dir():
            target = target / "index.html"
        if not target.is_file() and target.with_suffix(".html").is_file():
            target = target.with_suffix(".html")
        if not target.is_file():
            return self.send(404, {"error": "file not found"})
        import mimetypes
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype.endswith(("javascript", "json")):
            ctype += "; charset=utf-8"
        self.send(200, target.read_bytes(), ctype,
                  {"Set-Cookie": f"pc_clone={jid}; Path=/; SameSite=Lax"} if set_cookie else None)

    def do_POST(self):
        if urlparse(self.path).path.rstrip("/") != "/api/clone":
            return self.send(404, {"error": "not found"})
        if not self.authed():
            return self.send(401, {"error": "invalid API key"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            data = json.loads(self.rfile.read(n) or b"{}")
            url = str(data.get("url", "")).strip()
            if url and "://" not in url:
                url = "https://" + url
            u = urlparse(url)
            if u.scheme not in ("http", "https") or not u.netloc:
                return self.send(400, {"error": "'url' must be a valid http(s) URL"})
            max_pages = max(1, min(int(data.get("max_pages", 20)), int(os.environ.get("MAX_PAGES_LIMIT", "100"))))
        except (ValueError, TypeError):
            return self.send(400, {"error": "invalid JSON body"})
        jid = uuid.uuid4().hex[:12]
        JOBS[jid] = {"status": "queued", "url": url, "log": [], "created": int(time.time()), "phase": "crawl",
                     "params": {"url": url, "max_pages": max_pages, "strip_trackers": bool(data.get("strip_trackers")),
                                "ignore_robots": bool(data.get("ignore_robots")), "deep": data.get("deep", True) is not False}}
        save(jid)
        threading.Thread(target=run_job, args=(jid,), daemon=True).start()
        self.send(202, {"id": jid, "status": "queued", "status_url": f"{self.base()}/api/jobs/{jid}"})

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))


if __name__ == "__main__":
    load_jobs()
    for _jid in RESUME:
        threading.Thread(target=run_job, args=(_jid,), daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "8080"))), Handler).serve_forever()
