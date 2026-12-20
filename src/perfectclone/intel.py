"""Analyse what was captured: stack, endpoints, public keys, hosts, contact links, docs files.

Reads only files already downloaded, plus GET requests for well-known public files
(robots, sitemap, OpenAPI docs, manifests, security.txt).
"""
import json
import re
from collections import defaultdict
from pathlib import Path
from urllib.parse import urljoin, urlparse

from playwright.sync_api import sync_playwright

from .util import UA

URL_RX = re.compile(r"""(?:https?|wss?)://[^\s"'`<>\\)}\]]{4,300}""")
EMAIL_RX = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
ROUTE_RX = re.compile(r"""["'`](/(?:api|v\d+|auth|admin|user|users|account|login|logout|register|payment|webhook|graphql|ws|socket\.io|oauth|callback|upload|download|search|config|health|status)[\w\-./:]*)["'`]""")
KEYS = {
    "firebase_api_key": r"AIza[0-9A-Za-z_\-]{35}",
    "google_analytics": r"\b(?:G-[A-Z0-9]{8,12}|UA-\d{4,10}-\d+|GTM-[A-Z0-9]{5,8})\b",
    "stripe_publishable": r"pk_(?:live|test)_[0-9A-Za-z]{20,}",
    "stripe_SECRET_exposed": r"sk_(?:live|test)_[0-9A-Za-z]{20,}",
    "aws_access_key": r"\bAKIA[0-9A-Z]{16}\b",
    "sentry_dsn": r"https://[0-9a-f]{20,}@[\w.]+/\d+",
    "mapbox_token": r"pk\.eyJ[\w\-.]{30,}",
    "jwt": r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}",
    "telegram_bot_token": r"\b\d{8,10}:AA[0-9A-Za-z_-]{33}\b",
    "recaptcha_site_key": r"\b6L[0-9A-Za-z_-]{38}\b",
    "supabase_url": r"https://[a-z0-9]{15,25}\.supabase\.co",
    "firebase_db": r"https://[\w-]+\.firebaseio\.com",
}
TECH = {
    "React": r"react(?:-dom)?\.(?:production|development)|__REACT_DEVTOOLS|_reactRoot|__reactFiber", "Vue": r"\bVue\b|__VUE__", "Angular": r"ng-version|angular(?:\.min)?\.js",
    "jQuery": r"jquery[-.\d]*(?:\.min)?\.js|jQuery v?[\d.]+", "Bootstrap": r"bootstrap(?:\.min)?\.(?:css|js)", "Tailwind": r"tailwind",
    "Firebase": r"firebase(?:js|app|\.initializeApp)", "Next.js": r"/_next/|__NEXT_DATA__", "Nuxt": r"/_nuxt/|__NUXT__",
    "Svelte": r"svelte", "Socket.IO": r"socket\.io", "Font Awesome": r"font-?awesome", "Google Fonts": r"fonts\.googleapis\.com",
    "Cloudflare": r"cdn-cgi|cf-ray", "FastAPI/uvicorn": r"uvicorn|fastapi", "Express": r"express", "WordPress": r"wp-content|wp-json",
}
WELL_KNOWN = ["/robots.txt", "/sitemap.xml", "/sitemap_index.xml", "/humans.txt", "/ads.txt", "/security.txt", "/.well-known/security.txt",
              "/manifest.json", "/site.webmanifest", "/browserconfig.xml", "/openapi.json", "/swagger.json", "/api/openapi.json",
              "/api/docs", "/docs", "/redoc", "/api-docs", "/v1/openapi.json", "/.well-known/assetlinks.json",
              "/.well-known/apple-app-site-association", "/feed", "/rss.xml", "/atom.xml", "/api", "/api/health", "/health",
              "/api/status", "/api/version", "/version.json", "/sw.js", "/service-worker.js", "/favicon.ico"]
TEXT = {".js", ".mjs", ".css", ".html", ".htm", ".json", ".map", ".txt", ".xml", ".webmanifest", ""}


def text_files(*roots):
    for root in roots:
        for p in Path(root).rglob("*"):
            if p.is_file() and p.suffix.lower() in TEXT and p.stat().st_size < 8_000_000 and p.name not in ("index.json", "apis.json"):
                yield p


def analyse(origin, site, deep_dir, out_dir, log=print):
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    host = urlparse(origin).netloc
    urls, emails, routes, keys, tech = defaultdict(set), set(), defaultdict(set), defaultdict(set), defaultdict(set)
    scanned = 0
    for p in text_files(site, deep_dir):
        try:
            t = p.read_text(errors="ignore")
        except OSError:
            continue
        scanned += 1
        rel = str(p)
        for u in URL_RX.findall(t):
            nl = urlparse(u).netloc
            if re.fullmatch(r"[\w.-]+(?::\d+)?", nl):
                urls[nl].add(u.rstrip(".,;"))
        emails.update(e for e in EMAIL_RX.findall(t) if not e.endswith((".png", ".jpg", ".svg", ".js", ".css")))
        for r in ROUTE_RX.findall(t):
            routes[r].add(p.name)
        for k, rx in KEYS.items():
            for m in re.findall(rx, t):
                keys[k].add(m)
        for name, rx in TECH.items():
            if re.search(rx, t, re.I) and p.suffix in (".js", ".html", ".css", ".htm"):
                tech[name].add(p.name)

    wk, headers = {}, {}
    with sync_playwright() as pw:
        req = pw.request.new_context(user_agent=UA)
        try:
            r = req.get(origin, timeout=20000)
            headers = dict(r.headers)
        except Exception as e:
            headers = {"error": str(e).splitlines()[0]}
        for path in WELL_KNOWN:
            try:
                r = req.get(urljoin(origin, path), timeout=10000)
            except Exception:
                continue
            ct = r.headers.get("content-type", "")
            if r.ok and "text/html" not in ct and r.body():
                d = out / "wellknown" / (path.strip("/").replace("/", "_") or "root")
                d.parent.mkdir(parents=True, exist_ok=True)
                d.write_bytes(r.body())
                wk[path] = {"status": r.status, "content_type": ct, "bytes": len(r.body())}
        req.dispose()

    spec_paths = []
    for name in ("openapi.json", "swagger.json", "api_openapi.json", "v1_openapi.json"):
        f = out / "wellknown" / name
        if f.exists():
            try:
                spec_paths += list(json.loads(f.read_text()).get("paths", {}))
            except ValueError:
                pass
    for h in ("server", "x-powered-by", "via", "x-render-origin-server", "cf-ray"):
        if h in headers:
            tech["Server header: " + h].add(headers[h])
    other_hosts = {h: sorted(u)[:50] for h, u in urls.items() if h != host}
    report = {
        "origin": origin, "files_scanned": scanned, "main_document_headers": headers,
        "technologies": {k: sorted(v)[:5] for k, v in tech.items()},
        "hosts_referenced": sorted(urls),
        "external_urls": other_hosts, "own_urls": sorted(urls.get(host, []))[:500],
        "websockets": sorted(u for us in urls.values() for u in us if u.startswith(("ws://", "wss://"))),
        "emails": sorted(emails),
        "route_strings_in_code": {r: sorted(v)[:3] for r, v in sorted(routes.items())},
        "public_keys_and_ids": {k: sorted(v)[:10] for k, v in keys.items()},
        "possible_secrets_exposed": sorted(k for k in keys if k.endswith("exposed") or k in ("aws_access_key", "telegram_bot_token")),
        "wellknown_files": wk, "openapi_paths": spec_paths,
    }
    (out / "intel.json").write_text(json.dumps(report, indent=2, ensure_ascii=False))
    log(f"  intel: {len(tech)} technologies, {len(urls)} hosts, {len(routes)} route strings, {sum(len(v) for v in keys.values())} keys/ids")
    return {k: report[k] for k in ("technologies", "hosts_referenced", "emails", "public_keys_and_ids", "possible_secrets_exposed", "websockets", "openapi_paths")} | {
        "route_strings": len(routes), "wellknown_files": sorted(wk)}
