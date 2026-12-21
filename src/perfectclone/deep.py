"""Exhaustive capture of everything a page loads and does.

Per page: every response from every host (scripts, styles, fonts, images, API calls), the
rendered DOM, inline scripts and styles, storage, WebSocket URLs, and what appears after
clicking the page's buttons. Source maps are fetched and unpacked into the original sources.

Safety: only GET requests leave the browser. Any POST/PUT/PATCH/DELETE the page tries is
blocked and recorded, so extracting a site never changes anything on it.
"""
import json
import re
import time
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

from playwright.sync_api import sync_playwright

from .crawl import SCROLL_JS, launch
from .util import UA

MAX_BODY = 25_000_000
MAX_TOTAL = 400_000_000
DANGEROUS = re.compile(r"log\s*out|sign\s*out|delete|remove|cancel|pay|buy|purchase|checkout|subscribe|submit|unlink|deactivate", re.I)
MAP_REF = re.compile(r"[#@]\s*sourceMappingURL=(\S+)")

CLICKABLES = """() => {
  const sel = 'button, [role=button], [role=tab], summary, [data-toggle], [data-bs-toggle], .tab, .accordion, [aria-expanded], [onclick], [class*=btn], [class*=card], [class*=toggle]';
  return [...document.querySelectorAll(sel)].filter(e => {
    const r = e.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && e.type !== 'submit' && !e.disabled && !e.closest('form[method=post i]');
  }).map((e, i) => { e.setAttribute('data-pc-i', i); return (e.innerText || e.getAttribute('aria-label') || e.title || '').trim().slice(0, 60); });
}"""

STORAGE_JS = """() => ({
  localStorage: Object.fromEntries(Object.entries(localStorage)),
  sessionStorage: Object.fromEntries(Object.entries(sessionStorage)),
  globals: Object.keys(window).filter(k => /^(__|_)?[A-Z_]{3,}|config|CONFIG|firebase|env|ENV/.test(k) && typeof window[k] !== 'function').slice(0, 80),
})"""

INLINE_JS = """() => ({
  scripts: [...document.querySelectorAll('script:not([src])')].map(s => ({type: s.type, text: s.textContent})),
  styles: [...document.querySelectorAll('style')].map(s => s.textContent),
})"""


def res_path(root, url):
    p = urlparse(url)
    path = unquote(p.path).lstrip("/") or "index"
    if path.endswith("/"):
        path += "index"
    if p.query:
        path += "__" + re.sub(r"[^\w.-]", "_", p.query)[:60]
    safe = Path(root, p.netloc.replace(":", "_"), *[s for s in path.split("/") if s not in ("", ".", "..")])
    return safe if Path(root).resolve() in safe.resolve().parents else None


def unpack_map(text, base_url, out_root):
    try:
        m = json.loads(text)
    except ValueError:
        return 0
    n = 0
    contents = m.get("sourcesContent") or []
    for i, src in enumerate(m.get("sources", [])):
        if i >= len(contents) or contents[i] is None:
            continue
        clean = re.sub(r"^(webpack:|file:)?/*", "", src)
        clean = "/".join(s for s in clean.split("/") if s not in ("", ".", ".."))
        dest = Path(out_root, urlparse(base_url).netloc.replace(":", "_"), clean)
        if Path(out_root).resolve() not in dest.resolve().parents:
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(contents[i], errors="ignore")
        n += 1
    return n


def deep_extract(urls, out_dir, max_pages=15, clicks=30, log=print):
    out = Path(out_dir)
    res_root, src_root, pages_root = out / "resources", out / "sources", out / "pages"
    for d in (res_root, src_root, pages_root):
        d.mkdir(parents=True, exist_ok=True)
    # Chunked runs call this several times on the same folder: continue from what is saved.
    def prev(name, default):
        try:
            return json.loads((out / name).read_text())
        except (OSError, ValueError):
            return default

    index, blocked = prev("index.json", {}), prev("blocked_writes.json", [])
    sockets, maps_done = set(prev("websockets.json", [])), set()
    old = prev("summary.json", {})
    total = [int(old.get("bytes", 0))]
    summary = {"resources": 0, "source_files": old.get("source_files", 0), "pages": old.get("pages", 0),
               "clicked": old.get("clicked", 0), "blocked_writes": 0}
    har = out / f"network-{int(time.time())}.har"

    with sync_playwright() as pw:
        browser = launch(pw, log)
        ctx = browser.new_context(viewport={"width": 1440, "height": 900}, user_agent=UA,
                                  record_har_path=str(har), record_har_content="omit")

        def guard(route, request):
            if request.method in ("GET", "HEAD", "OPTIONS"):
                return route.continue_()
            blocked.append({"method": request.method, "url": request.url, "body": request.post_data})
            route.abort()

        ctx.route("**/*", guard)
        saved_text = []

        def on_response(resp):
            url = resp.url
            if not url.startswith("http") or url in index:
                return
            try:
                if resp.request.method != "GET" or resp.status in (204, 301, 302, 303, 307, 308):
                    return
                body = resp.body()
            except Exception:
                return
            if len(body) > MAX_BODY or total[0] + len(body) > MAX_TOTAL:
                index[url] = {"status": resp.status, "skipped": "too large"}
                return
            dest = res_path(res_root, url)
            if dest is None:
                return
            ct = resp.headers.get("content-type", "")
            if dest.is_dir():
                dest = dest / "index"
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(body)
            except OSError:
                return
            total[0] += len(body)
            index[url] = {"status": resp.status, "type": resp.request.resource_type, "content_type": ct,
                          "bytes": len(body), "file": str(dest.relative_to(out))}
            if resp.request.resource_type in ("script", "stylesheet"):
                saved_text.append((url, body.decode("utf-8", "ignore")))

        ctx.on("response", on_response)

        for n, url in enumerate(urls[:max_pages]):
            log(f"  deep [{n + 1}/{min(len(urls), max_pages)}] {url}")
            page = ctx.new_page()
            page.on("websocket", lambda ws: sockets.add(ws.url))
            page.on("dialog", lambda d: d.dismiss())
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=45000)
                for state, ms in (("load", 15000), ("networkidle", 8000)):
                    try:
                        page.wait_for_load_state(state, timeout=ms)
                    except Exception:
                        pass
                page.evaluate(SCROLL_JS)
                page.wait_for_timeout(500)
                name = re.sub(r"[^\w.-]+", "_", urlparse(url).path.strip("/") or "index")[:80]
                d = pages_root / name
                (d / "states").mkdir(parents=True, exist_ok=True)
                body_text = lambda: page.evaluate("document.body ? document.body.innerText : ''")  # noqa: E731
                base_text = body_text()
                links_seen = set(page.eval_on_selector_all("a[href]", "as => as.map(a => a.href)"))
                new_links = set()
                labels = page.evaluate(CLICKABLES)
                clicked, states = [], []
                for i, label in enumerate(labels[:clicks]):
                    if DANGEROUS.search(label):
                        continue
                    try:
                        before = body_text()
                        page.locator(f'[data-pc-i="{i}"]').first.click(timeout=1500, no_wait_after=True)
                        page.wait_for_timeout(450)
                        clicked.append(label)
                        after = body_text()
                        if after != before and page.url.split("#")[0] == url.split("#")[0]:
                            tag = f"{len(states):02d}-{re.sub(chr(92) + 'W+', '_', label)[:30] or 'item'}"
                            added = [ln for ln in after.splitlines() if ln.strip() and ln not in before]
                            (d / "states" / f"{tag}.txt").write_text("\n".join(added))
                            page.screenshot(path=str(d / "states" / f"{tag}.png"))
                            states.append({"clicked": label, "new_text_lines": len(added), "file": f"states/{tag}.txt"})
                        new_links |= set(page.eval_on_selector_all("a[href]", "as => as.map(a => a.href)")) - links_seen
                        if urlparse(page.url).netloc != urlparse(url).netloc or page.url.split("#")[0] != url.split("#")[0]:
                            page.goto(url, wait_until="domcontentloaded", timeout=30000)
                            page.evaluate(CLICKABLES)
                        else:
                            page.keyboard.press("Escape")
                    except Exception:
                        continue
                # Dropdowns (language, region): record what each option shows.
                for si in range(min(page.locator("select:visible").count(), 5)):
                    sel = page.locator("select:visible").nth(si)
                    try:
                        opts = sel.evaluate("e => [...e.options].map(o => o.value)")
                        for v in opts[:12]:
                            sel.select_option(v, timeout=1500)
                            page.wait_for_timeout(500)
                            tag = f"select{si}-{re.sub(chr(92) + 'W+', '_', v)[:20]}"
                            (d / "states" / f"{tag}.txt").write_text(body_text())
                            states.append({"select": si, "value": v, "file": f"states/{tag}.txt"})
                    except Exception:
                        continue
                summary["clicked"] += len(clicked)
                page.wait_for_timeout(500)
                info = {
                    "url": url, "final_url": page.url, "title": page.title(), "clicked": clicked, "states": states,
                    "links_after_interaction": sorted(new_links)[:200],
                    "storage": page.evaluate(STORAGE_JS),
                    "cookies": [{k: c[k] for k in ("name", "domain", "path", "httpOnly", "secure")} for c in ctx.cookies()],
                }
                inline = page.evaluate(INLINE_JS)
                (d / "rendered.html").write_text(page.content())
                (d / "info.json").write_text(json.dumps(info, indent=2, ensure_ascii=False))
                for i, s in enumerate(inline["scripts"]):
                    (d / f"inline-{i}.{'json' if 'json' in s['type'] else 'js'}").write_text(s["text"])
                for i, s in enumerate(inline["styles"]):
                    (d / f"inline-{i}.css").write_text(s)
                saved_text.extend((f"inline:{name}:{i}", s["text"]) for i, s in enumerate(inline["scripts"]))
                page.screenshot(path=str(d / "screenshot.png"), full_page=True)
                for label, w, h in (("tablet", 768, 1024), ("mobile", 390, 844)):
                    page.set_viewport_size({"width": w, "height": h})
                    page.wait_for_timeout(400)
                    page.screenshot(path=str(d / f"screenshot-{label}.png"), full_page=True)
                page.set_viewport_size({"width": 1440, "height": 900})
                try:
                    page.pdf(path=str(d / "page.pdf"))
                except Exception:
                    pass
                summary["pages"] += 1
            except Exception as e:
                log(f"  deep failed on {url}: {str(e).splitlines()[0]}")
            finally:
                page.close()

        # Source maps: from sourceMappingURL comments, and <file>.map for every script/style.
        for url, text in list(saved_text):
            if url.startswith("inline:"):
                continue
            ref = MAP_REF.search(text[-2000:])
            cands = [urljoin(url, ref.group(1))] if ref and not ref.group(1).startswith("data:") else []
            cands.append(url.split("?")[0] + ".map")
            for cand in cands:
                if cand in maps_done:
                    continue
                maps_done.add(cand)
                try:
                    r = ctx.request.get(cand, timeout=15000)
                    if r.ok and "html" not in r.headers.get("content-type", ""):
                        body = r.text()
                        dest = res_path(res_root, cand)
                        if dest and not dest.is_dir():
                            dest.parent.mkdir(parents=True, exist_ok=True)
                            dest.write_text(body)
                        summary["source_files"] += unpack_map(body, cand, src_root)
                        break
                except Exception:
                    pass
        ctx.close()
        browser.close()

    (out / "index.json").write_text(json.dumps(index, indent=2))
    (out / "blocked_writes.json").write_text(json.dumps(blocked, indent=2, ensure_ascii=False))
    (out / "websockets.json").write_text(json.dumps(sorted(sockets), indent=2))
    summary.update(resources=len(index), blocked_writes=len(blocked), websockets=len(sockets),
                   hosts=sorted({urlparse(u).netloc for u in index}), bytes=total[0])
    (out / "summary.json").write_text(json.dumps(summary, indent=2))
    log(f"  deep: {summary['resources']} resources from {len(summary['hosts'])} hosts, "
        f"{summary['source_files']} source files, {summary['clicked']} clicks")
    return summary
