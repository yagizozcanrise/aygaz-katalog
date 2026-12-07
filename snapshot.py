"""
Snapshots of www.aygaz.com.tr product data for the Aygaz chatbot's tool.

    python snapshot.py catalog OUT.json   # the whole catalog, from the /urunler page
    python snapshot.py details OUT_DIR    # every product's own page, one file per product

The /urunler page embeds the whole catalog in its __NEXT_DATA__ JSON but takes 5-10 s
to serve; each product page takes about 2 s. The tool (aygaz_products) reads these files
instead and falls back to the pages when a file is missing, stale or broken.

catalog: {"read_at": "2026-10-26T14:30:00+03:00",
          "products": [...],                 # props.pageProps.products, as the site sends them
          "paths": {"1002": "/urunler/..."}}   # each product's working page path from the page's links
          and paths.json next to it: {"1002": "/urunler/..."} for the chatbot's categories only,
          read by the page script to repair product links the bot mistypes
details: OUT_DIR/<product id>.json =
         {"read_at": ..., "path": "/urunler/...",
          "detail": {...}}                   # props.pageProps.detail, as the site sends it;
                                             # null when the product has no page of its own

Standard library only.
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import gzip
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

BASE = "https://www.aygaz.com.tr"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "tr-TR,tr;q=0.9",
    "Accept-Encoding": "gzip",
}
# The listing's own links are the reliable product URLs; the WebLink field in the data
# has its two category segments swapped for about half the products.
PRODUCT_LINK = re.compile(r'href="(/urunler/[^"]*-pid-(\d+))"')
NEXT_DATA_OPEN = '<script id="__NEXT_DATA__"'
# The site lists about 410 products; far fewer means a broken page, not a smaller catalog.
MIN_PRODUCTS = 200
# Only the main categories in the chatbot's scope have their pages read (barbecues, heaters,
# camping; the same list as _SCOPE_MAIN_CATEGORIES in the tool).
SCOPE_MAIN_CATEGORIES = {159, 160, 161, 784}
# A few product pages at a time, so the site isn't loaded more than by a few visitors.
# The site slows down and then times out a GitHub runner reading 4 pages at a time.
DETAIL_WORKERS = int(os.environ.get("DETAILS_WORKERS", "4"))
# Pause after each page, per worker.
DETAIL_DELAY_S = float(os.environ.get("DETAILS_DELAY_S", "0"))
# More failed product pages than this and nothing is published: the site is having trouble.
MAX_DETAIL_FAILURES = 0.2
PAGE_TIMEOUT = 30
# A details run stops starting new pages after this, and publishes what it has: the rest
# keep their files from earlier runs and come first next time.
DETAILS_BUDGET_S = float(os.environ.get("DETAILS_BUDGET_S", str(15 * 60)))
ISTANBUL = timezone(timedelta(hours=3))


def now() -> str:
    return datetime.now(ISTANBUL).isoformat(timespec="seconds")


MAX_PAGE_BYTES = 20 * 1024 * 1024
MAX_DECOMPRESSED_BYTES = 30 * 1024 * 1024


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, f"Redirect blocked ({code})", headers, fp)


_OPENER = urllib.request.build_opener(_NoRedirect)


def read_page(path: str, timeout: float = 90) -> str:
    request = urllib.request.Request(BASE + path, headers=HEADERS)
    with _OPENER.open(request, timeout=timeout) as response:
        body = response.read(MAX_PAGE_BYTES + 1)
        if len(body) > MAX_PAGE_BYTES:
            raise ValueError(f"{path}: response exceeded {MAX_PAGE_BYTES} bytes")
        if response.headers.get("Content-Encoding") == "gzip":
            import io
            with gzip.GzipFile(fileobj=io.BytesIO(body)) as gz:
                body = gz.read(MAX_DECOMPRESSED_BYTES + 1)
            if len(body) > MAX_DECOMPRESSED_BYTES:
                raise ValueError(f"{path}: decompressed body exceeded {MAX_DECOMPRESSED_BYTES} bytes")
    return body.decode("utf-8")


def next_data(page: str) -> tuple:
    """The page's __NEXT_DATA__ JSON and the HTML before it (the rendered markup)."""
    start = page.find(NEXT_DATA_OPEN)
    body_start = page.find(">", start) + 1
    end = page.find("</script>", body_start)
    if start < 0 or end < 0:
        raise ValueError("no __NEXT_DATA__ on the page (the site's structure may have changed)")
    return json.loads(page[body_start:end]), page[:start]


def catalog() -> dict:
    data, markup = next_data(read_page("/urunler"))
    products = data["props"]["pageProps"]["products"]
    if len(products) < MIN_PRODUCTS:
        raise ValueError(f"only {len(products)} products on the page")
    paths = {m.group(2): m.group(1) for m in PRODUCT_LINK.finditer(markup)}
    return {"read_at": now(), "products": products, "paths": paths}


def detail(path: str) -> dict:
    data, _ = next_data(read_page(path, PAGE_TIMEOUT))
    return {"read_at": now(), "path": path, "detail": data["props"]["pageProps"].get("detail")}


def write_json(path: str, data: dict) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))


def run_catalog(out: str) -> int:
    data = catalog()
    write_json(out, data)
    scope = {str(p["ProductID"]) for p in data["products"] if p.get("MainCategoryID") in SCOPE_MAIN_CATEGORIES}
    write_json(os.path.join(os.path.dirname(out) or ".", "paths.json"),
               {pid: path for pid, path in data["paths"].items() if pid in scope})
    print(f"{len(data['products'])} products, {len(data['paths'])} paths, read_at {data['read_at']}")
    return 0


def previous_read_at(out_dir: str, pid: str) -> str:
    """read_at of the product's file from an earlier run, "" when there is none."""
    try:
        with open(os.path.join(out_dir, pid + ".json"), encoding="utf-8") as f:
            return json.load(f).get("read_at") or ""
    except (OSError, ValueError):
        return ""


def run_details(out_dir: str) -> int:
    """Refresh the product files in out_dir (which may hold an earlier run's files):
    products without a file first, then the oldest."""
    cat = catalog()
    wanted = [(str(p["ProductID"]), cat["paths"].get(str(p["ProductID"])))
              for p in cat["products"] if p.get("MainCategoryID") in SCOPE_MAIN_CATEGORIES]
    os.makedirs(out_dir, exist_ok=True)
    wanted = sorted(((pid, path) for pid, path in wanted if path),
                    key=lambda item: previous_read_at(out_dir, item[0]))
    began = time.monotonic()
    seconds = []

    def one(item):
        pid, path = item
        if time.monotonic() - began > DETAILS_BUDGET_S:
            return "skipped"
        start = time.monotonic()
        try:
            write_json(os.path.join(out_dir, pid + ".json"), detail(path))
            outcome = None
        except Exception as e:  # one page failing doesn't stop the others
            outcome = f"{pid}: {e}"
        seconds.append(time.monotonic() - start)
        time.sleep(DETAIL_DELAY_S)
        if len(seconds) % 25 == 0:
            print(f"{len(seconds)} pages, {time.monotonic() - began:.0f} s", flush=True)
        return outcome

    with ThreadPoolExecutor(DETAIL_WORKERS) as pool:
        outcomes = list(pool.map(one, wanted))
    skipped = outcomes.count("skipped")
    failures = [o for o in outcomes if o and o != "skipped"]
    tried = len(wanted) - skipped
    seconds.sort()
    print(f"{tried - len(failures)}/{len(wanted)} product pages in {time.monotonic() - began:.0f} s; "
          f"{skipped} left for the next run; per page median {seconds[len(seconds) // 2] if seconds else 0:.1f} s, "
          f"slowest {seconds[-1] if seconds else 0:.1f} s")
    for f in failures[:10]:
        print("failed", f, file=sys.stderr)
    if len(failures) > MAX_DETAIL_FAILURES * max(tried, 1):
        print("too many failures: publishing nothing", file=sys.stderr)
        return 1
    return 0


def main() -> int:
    if len(sys.argv) != 3 or sys.argv[1] not in ("catalog", "details"):
        print(__doc__, file=sys.stderr)
        return 2
    try:
        return (run_catalog if sys.argv[1] == "catalog" else run_details)(sys.argv[2])
    except Exception as e:  # keep the last good files: the workflow fails and pushes nothing
        print(f"snapshot failed: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
