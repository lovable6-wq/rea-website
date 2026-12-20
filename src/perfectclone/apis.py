"""Find and save the APIs a site talks to.

Two sources: requests the page made while the crawler loaded it (any method, any host), and
endpoint paths written as string literals in the site's own scripts and pages. Discovered
GET endpoints are fetched once; POST/PUT/DELETE endpoints are only listed, never called.
"""
import json
import re
from pathlib import Path
from urllib.parse import urljoin, urlparse

from playwright.sync_api import sync_playwright

from .util import UA, host_of

LITERAL = re.compile(r"""["'`]((?:https?:)?(?://[\w.-]+)?/(?:api|v\d|graphql|rest|ajax|wp-json|_api)(?:/[\w\-./~%:@!$&+,;=]*)?)["'`]""")
SKIP = re.compile(r"[{}$<>\s]")


def scan_literals(site, origin):
    """Endpoint URLs written as strings in the cloned text files."""
    found = {}
    for f in Path(site).rglob("*"):
        if not f.is_file() or f.suffix.lower() not in (".js", ".mjs", ".html", ".htm", ".json"):
            continue
        text = f.read_text(errors="ignore")
        for m in LITERAL.finditer(text):
            raw = m.group(1)
            if SKIP.search(raw):
                continue
            url = urljoin(origin, raw)
            found.setdefault(url, str(f.relative_to(site)))
    return found


def collect(site, out_dir, origin, recorded, log=print):
    """Write <out_dir>/apis.json and response bodies. Returns the endpoint summary."""
    out = Path(out_dir)
    (out / "responses").mkdir(parents=True, exist_ok=True)
    seen = {}
    for r in recorded:
        key = (r["method"], r["url"].split("#")[0])
        seen.setdefault(key, r)
    literals = scan_literals(site, origin)
    host = host_of(origin)

    probed = {}
    with sync_playwright() as pw:
        req = pw.request.new_context(user_agent=UA)
        for url, src in literals.items():
            if ("GET", url) in seen or host_of(url) != host:
                continue
            try:
                r = req.get(url, timeout=15000)
                ct = r.headers.get("content-type", "")
                if r.ok and "text/html" not in ct:
                    dest = Path(site, urlparse(url).path.lstrip("/"))
                    if not dest.exists() and not dest.is_dir() and Path(site).resolve() in dest.resolve().parents:
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        dest.write_bytes(r.body())  # so the preview can answer this call
                    probed[url] = {"method": "GET", "url": url, "status": r.status, "content_type": ct,
                                   "response": r.text()[:200000], "found_in": src}
                else:
                    probed[url] = {"method": "GET", "url": url, "status": r.status, "found_in": src, "note": ("POST/other method only" if r.status == 405 else "not a JSON GET endpoint")}
            except Exception as e:
                probed[url] = {"method": "GET", "url": url, "error": str(e).splitlines()[0], "found_in": src}
        req.dispose()

    endpoints = list(seen.values()) + list(probed.values())
    listed = {u for _, u in seen} | set(probed)
    endpoints += [{"url": u, "found_in": src, "note": "found in code, method unknown, not called"}
                  for u, src in literals.items() if u not in listed]
    for i, e in enumerate(endpoints):
        body = e.get("response")
        if body is not None:
            name = f"{i:03d}-{urlparse(e['url']).path.strip('/').replace('/', '_') or 'root'}"[:90]
            ext = ".json" if "json" in e.get("content_type", "") else ".txt"
            (out / "responses" / (name + ext)).write_text(body)
            e["saved_as"] = f"responses/{name}{ext}"
    (out / "apis.json").write_text(json.dumps(endpoints, indent=2, ensure_ascii=False))
    log(f"  APIs: {len(endpoints)} endpoints ({len(seen)} seen live, {len(probed)} probed)")
    return [{k: e.get(k) for k in ("method", "url", "status", "found_in", "saved_as", "note")} for e in endpoints]
