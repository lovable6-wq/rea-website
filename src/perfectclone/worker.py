"""One phase of a clone job, run as its own process so a supervisor can stop it if it eats the machine.

    python -m perfectclone.worker crawl <jobdir> <pages-per-run>
    python -m perfectclone.worker mirror <jobdir>
    python -m perfectclone.worker deep  <jobdir> <start> <count>
    python -m perfectclone.worker intel <jobdir>

Everything a phase needs is in <jobdir>/params.json; results go to files, so a phase that is
killed can simply be run again (deep extraction continues from what is already saved).
"""
import functools
import json
import sys
from pathlib import Path

log = functools.partial(print, flush=True)


def read(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def crawl_phase(job, params, budget):
    """Crawl up to `budget` more pages, saving progress; repeat until crawl_state.json says finished."""
    from .crawl import crawl

    state = job / "crawl_state.json"
    crawl(
        params["url"], max_pages=params["max_pages"], respect_robots=not params.get("ignore_robots"), log=log,
        extract_dir=job / "extract", api_log=[], state_path=state, budget=budget,
    )
    if not read(state, {}).get("pages"):
        st = read(state, {})
        raise SystemExit("No pages could be loaded. " + (str(st["skipped"][0]) if st.get("skipped") else ""))


def mirror_phase(job, params):
    from .apis import collect
    from .edit import localize
    from .mirror import mirror
    from .trackers import strip

    url, site = params["url"], job / "site"
    st = read(job / "crawl_state.json")
    pages, assets = st["pages"], set(st["assets"])
    log(f"Mirroring {len(pages)} pages")
    saved, fetched, failures = mirror(pages, assets, site, log=log)
    localize(site, url)
    apis = collect(site, job / "apis", url, st.get("api", []), log=log)
    if params.get("strip_trackers"):
        strip(site)
    (job / "pages.json").write_text(json.dumps([p["url"] for p in pages]))
    (job / "result.json").write_text(json.dumps({
        "pages": saved, "assets": fetched, "failures": len(failures), "external_hosts": st["external"],
        "apis": apis, "skipped": [str(x) for x in st["skipped"]][:20],
    }))


def deep_phase(job, start, count):
    from .deep import deep_extract

    urls = read(job / "pages.json", [])[start:start + count]
    deep_extract(urls, job / "deep", max_pages=len(urls), log=log)


def intel_phase(job, params):
    from .intel import analyse

    summary = analyse(params["url"], job / "site", job / "deep", job / "intel", log=log)
    (job / "intel_summary.json").write_text(json.dumps(summary))


def main():
    phase, job = sys.argv[1], Path(sys.argv[2])
    params = read(job / "params.json", {})
    if phase == "crawl":
        crawl_phase(job, params, int(sys.argv[3]) if len(sys.argv) > 3 else None)
    elif phase == "mirror":
        mirror_phase(job, params)
    elif phase == "deep":
        deep_phase(job, int(sys.argv[3]), int(sys.argv[4]))
    elif phase == "intel":
        intel_phase(job, params)
    else:
        raise SystemExit(f"unknown phase {phase}")


if __name__ == "__main__":
    main()
