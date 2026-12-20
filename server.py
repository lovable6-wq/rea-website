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
        if job.get("status") in ("queued", "running"):
            job.update(status="error", error="Interrumpido: el servidor se reinició mientras clonaba. Vuelve a lanzarlo.")
        JOBS[f.parent.name] = job
        save(f.parent.name)


class Log:
    def __init__(self, job, jid):
        self.job, self.jid = job, jid

    def __call__(self, *a):
        self.job["log"].append(" ".join(str(x) for x in a))
        del self.job["log"][:-200]
        save(self.jid)


def run_job(jid, url, max_pages, strip_trackers, ignore_robots, deep_on=True):
    job = JOBS[jid]
    log = Log(job, jid)
    with SLOT:
        job["status"] = "running"
        save(jid)
        try:
            from perfectclone.crawl import crawl
            from perfectclone.edit import localize
            from perfectclone.mirror import mirror
            from perfectclone.trackers import strip

            out = DATA / jid
            site = out / "site"
            recorded = []
            pages, assets, external, skipped = crawl(
                url, max_pages=max_pages, respect_robots=not ignore_robots, log=log,
                extract_dir=out / "extract", api_log=recorded,
            )
            if not pages:
                raise RuntimeError("No pages could be loaded. " + (str(skipped[0]) if skipped else ""))
            log(f"Mirroring {len(pages)} pages")
            saved, fetched, failures = mirror(pages, assets, site, log=log)
            localize(site, url)
            from perfectclone.apis import collect
            apis = collect(site, out / "apis", url, recorded, log=log)
            deep = None
            if deep_on:
                from perfectclone.deep import deep_extract
                try:
                    deep = deep_extract([p["url"] for p in pages], out / "deep", log=log)
                except Exception as e:  # noqa: BLE001
                    log(f"deep extraction failed: {e}")
            intel = None
            try:
                from perfectclone.intel import analyse
                intel = analyse(url, site, out / "deep", out / "intel", log=log)
            except Exception as e:  # noqa: BLE001
                log(f"intel failed: {e}")
            if strip_trackers:
                strip(site)
            job.update(
                status="done", pages=saved, assets=fetched, failures=len(failures),
                external_hosts=external, apis=apis, deep=deep, intel=intel, skipped=[str(s) for s in skipped][:20],
            )
        except BaseException as e:  # noqa: BLE001
            traceback.print_exc()
            job.update(status="error", error=f"{type(e).__name__}: {e}")
        save(jid)


def job_view(jid, base, full=False):
    j = dict(JOBS[jid])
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
        JOBS[jid] = {"status": "queued", "url": url, "log": [], "created": int(time.time())}
        save(jid)
        threading.Thread(
            target=run_job,
            args=(jid, url, max_pages, bool(data.get("strip_trackers")), bool(data.get("ignore_robots")), data.get("deep", True) is not False),
            daemon=True,
        ).start()
        self.send(202, {"id": jid, "status": "queued", "status_url": f"{self.base()}/api/jobs/{jid}"})

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))


if __name__ == "__main__":
    load_jobs()
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "8080"))), Handler).serve_forever()
