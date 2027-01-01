#!/usr/bin/env python3
"""
Site Migration Toolkit (smt)
============================

Small, dependable checks for moving a website without losing search traffic.

    python smt.py inventory  https://example.com            -o inventory.csv
    python smt.py redirects  redirect-map.csv                -o redirect-report.csv
    python smt.py audit      inventory.csv                   -o audit.csv
    python smt.py llms       https://example.com             -o llms.txt

Each command writes a CSV (or text file) you can open in Excel / Google Sheets
or load into Looker Studio as a baseline.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import io
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from collections import deque
from dataclasses import dataclass, asdict
from urllib.parse import urljoin, urlparse, urldefrag, quote, unquote, parse_qsl, urlencode

import requests
from bs4 import BeautifulSoup

__version__ = "1.1.0"
UA = f"SiteMigrationToolkit/{__version__} (+https://github.com/Bless4x/site-migration-toolkit)"
TIMEOUT = 20
PAUSE = 0.2                     # polite delay between requests
REDIRECT_CODES = (301, 302, 303, 307, 308)
TEMP_CODES = (302, 303, 307)
TRACKING = re.compile(r"^(utm_\w+|gclid|fbclid|msclkid|mc_cid|mc_eid|_ga|sessionid|phpsessid)$", re.I)
PATH_SAFE = "/:@!$&'()*+,;=-._~"

session = requests.Session()
session.headers["User-Agent"] = UA


# ───────────────────────────── helpers ─────────────────────────────
def clean(text: str | None) -> str:
    """Collapse whitespace/newlines (template indentation) into single spaces."""
    return " ".join((text or "").split())


def with_scheme(url: str) -> str:
    url = url.strip()
    return url if urlparse(url).scheme else "https://" + url


def host(url: str) -> str:
    return urlparse(url).netloc.lower().split("@")[-1].removeprefix("www.")


def norm(url: str) -> str:
    """Comparison / de-duplication KEY for a URL. Never fetch the result.

    Lower-cases scheme and host, drops default ports and #fragments, makes percent-encoding
    consistent (so /café and /caf%C3%A9 match) and ignores a trailing slash on non-root paths.
    """
    url, _ = urldefrag((url or "").strip())
    p = urlparse(url)
    scheme, netloc = p.scheme.lower(), p.netloc.lower()
    if (scheme, netloc.rsplit(":", 1)[-1]) in (("http", "80"), ("https", "443")):
        netloc = netloc.rsplit(":", 1)[0]
    path = quote(unquote(p.path or "/"), safe=PATH_SAFE)
    if path != "/" and path.endswith("/"):
        path = path[:-1]
    return p._replace(scheme=scheme, netloc=netloc, path=path, fragment="").geturl()


def join(base: str, href: str) -> str:
    """urljoin that returns "" for malformed addresses (e.g. http://[bad) instead of raising."""
    try:
        url = urljoin(base, href)
        urlparse(url)
        return url
    except ValueError:
        return ""


def strip_tracking(url: str) -> str:
    p = urlparse(url)
    if not p.query:
        return url
    q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if not TRACKING.match(k)]
    return p._replace(query=urlencode(sorted(q))).geturl()


def fetch(url: str, follow: bool = True, stream: bool = False) -> requests.Response | None:
    """GET with polite retries on 429/503 (honours Retry-After, capped at 30s)."""
    for attempt in range(3):
        try:
            r = session.get(url, timeout=TIMEOUT, allow_redirects=follow, stream=stream)
        except requests.RequestException as e:
            fetch.last_error = e.__class__.__name__
            print(f"  ! {url}: {fetch.last_error}", file=sys.stderr)
            return None
        if r.status_code in (429, 503) and attempt < 2:
            wait = r.headers.get("Retry-After", "5")
            time.sleep(min(int(wait) if wait.isdigit() else 5, 30))
            continue
        return r
    return r
fetch.last_error = ""


def location(r: requests.Response) -> str:
    """Redirect target, with requests' latin-1 -> UTF-8 repair for non-ASCII Location headers."""
    loc = session.get_redirect_target(r)
    return join(r.url, loc) if loc else ""


def is_html(r: requests.Response | None) -> bool:
    return r is not None and "html" in r.headers.get("Content-Type", "").lower()


def soup_of(r: requests.Response) -> BeautifulSoup:
    # Pass bytes so BeautifulSoup detects <meta charset> / BOM instead of guessing ISO-8859-1.
    return BeautifulSoup(r.content, "html.parser")


def meta_named(soup: BeautifulSoup, *names: str) -> list:
    pat = re.compile(r"^\s*(" + "|".join(map(re.escape, names)) + r")\s*$", re.I)
    return soup.find_all("meta", attrs={"name": pat})


def ensure_writable(path: str) -> None:
    """Fail fast (before any network work) if the output file can't be written, e.g. open in Excel."""
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    try:
        open(path, "a", encoding="utf-8").close()
    except OSError as e:
        sys.exit(f"Can't write {path}: {e.strerror}. Close it if it's open in Excel, or choose another -o name.")


def read_text(path: str) -> str:
    """Read a CSV saved as UTF-8, or as Windows-1252 (older Excel "CSV" exports)."""
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError as e:
        sys.exit(f"Can't read {path}: {e.strerror}.")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", "replace")


def write_csv(rows: list[dict], path: str) -> None:
    if not rows:
        print("Nothing to write.")
        return
    keys = list(dict.fromkeys(k for r in rows for k in r))   # union of columns, first-seen order
    with open(path, "w", newline="", encoding="utf-8-sig") as f:   # -sig: opens cleanly in Excel
        w = csv.DictWriter(f, fieldnames=keys, restval="", extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    print(f"Wrote {len(rows)} rows -> {path}")


# ───────────────────────────── discovery ─────────────────────────────
def sitemap_urls(start: str) -> list[str]:
    """URLs from /sitemap.xml and robots.txt Sitemap: lines. Follows sitemap indexes,
    reads .xml.gz, tolerates BOMs / leading whitespace / non-standard namespaces."""
    candidates = [urljoin(start, "/sitemap.xml")]
    r = fetch(urljoin(start, "/robots.txt"))
    if r is not None and r.ok:
        for ln in r.content.decode("utf-8", "replace").lstrip("\ufeff").splitlines():
            ln = ln.strip()
            if ln.lower().startswith("sitemap:"):
                candidates.append(urljoin(r.url, ln.split(":", 1)[1].strip()))
    seen, found, queue = set(), {}, deque(dict.fromkeys(candidates))
    while queue:
        sm = queue.popleft()
        if norm(sm) in seen:
            continue
        seen.add(norm(sm))
        r = fetch(sm)
        if r is None or not r.ok:
            continue
        data = r.content
        if data[:2] == b"\x1f\x8b":
            try:
                data = gzip.decompress(data)
            except OSError:
                print(f"  ! {sm}: bad gzip", file=sys.stderr)
                continue
        data = data.lstrip(b"\xef\xbb\xbf \t\r\n")
        if not data.startswith(b"<"):
            continue
        try:
            root = ET.fromstring(data)
        except ET.ParseError as e:
            print(f"  ! {sm}: not valid XML ({e})", file=sys.stderr)
            continue
        kind = root.tag.rsplit("}", 1)[-1]
        # only direct <url>/<sitemap> children's <loc> - skips image:loc / video:loc
        locs = [e.text.strip() for child in root for e in child
                if e.tag.rsplit("}", 1)[-1] == "loc" and e.text and join(sm, e.text.strip())]
        if kind == "sitemapindex":
            queue.extend(urljoin(sm, u) for u in locs)
        else:
            for u in locs:
                found.setdefault(norm(u), u)          # de-dupe by key, keep the URL as published
    return list(found.values())


def crawl(start: str, limit: int) -> list[str]:
    """Breadth-first crawl of same-site links (for sites without a sitemap).
    Records every same-site URL - including PDFs/images - but only parses HTML."""
    hosts = {host(start)}
    seen, out, queue = {norm(start)}, [], deque([start])
    while queue and len(out) < limit:
        url = queue.popleft()
        r = fetch(url, stream=True)
        out.append(url)
        if r is None:
            continue
        if len(out) == 1 and host(r.url) not in hosts:
            print(f"Start URL redirects to {r.url} - crawling that host too.", file=sys.stderr)
            hosts.add(host(r.url))
        if not is_html(r):
            r.close()
            continue
        soup = soup_of(r)
        b = soup.find("base", href=True)
        base = (join(r.url, b["href"]) if b else "") or r.url
        for a in soup.select("a[href]"):
            href = a["href"].strip()
            if href.lower().startswith(("mailto:", "tel:", "javascript:", "data:", "#")):
                continue
            link = strip_tracking(urldefrag(join(base, href))[0])
            if urlparse(link).scheme in ("http", "https") and host(link) in hosts and norm(link) not in seen:
                seen.add(norm(link))
                queue.append(link)
        time.sleep(PAUSE)
    if queue:
        print(f"Note: crawl stopped at {limit} URLs with more links left (raise --limit to check more).")
    return out


def discover(site: str, limit: int, force_crawl: bool = False) -> tuple[list[str], str]:
    urls = [] if force_crawl else sitemap_urls(site)
    source = "sitemap"
    if not urls:
        if not force_crawl:
            print("No sitemap found - crawling internal links instead.")
        urls, source = crawl(site, limit), "crawl"
    if len(urls) > limit:
        print(f"Note: {len(urls)} URLs found; checking the first {limit} (raise --limit to check more).")
        urls = urls[:limit]
    if not urls:
        sys.exit(f"No URLs found for {site}. Check the address is reachable.")
    return urls, source


# ──────────────────────────── inventory ────────────────────────────
def cmd_inventory(a: argparse.Namespace) -> None:
    ensure_writable(a.output)
    urls, source = discover(a.site, a.limit, a.crawl)
    print(f"Found {len(urls)} URLs from {source}. Checking each one...")
    rows = []
    for i, u in enumerate(urls, 1):
        r = fetch(u, follow=False, stream=True)
        status = r.status_code if r is not None else "error"
        rows.append({"url": u, "source": source, "status": status,
                     "redirects_to": location(r) if r is not None else "",
                     "content_type": r.headers.get("Content-Type", "").split(";")[0] if r is not None else "",
                     "path_depth": len([p for p in urlparse(u).path.split("/") if p])})
        if r is not None:
            r.close()
        print(f"  [{i}/{len(urls)}] {status} {u}")
        time.sleep(PAUSE)
    write_csv(rows, a.output)


# ──────────────────────────── redirects ────────────────────────────
@dataclass
class RedirectResult:
    old_url: str
    expected: str
    final_url: str = ""
    final_status: str = ""
    hops: int = 0
    chain: str = ""
    result: str = ""
    notes: str = ""


def check_redirect(old: str, expected: str, max_hops: int = 10) -> RedirectResult:
    """Follow redirects one hop at a time and grade the result.

    FAIL: wrong destination, final page not 200, no redirect, loop, too many hops, request error.
    WARN: right destination but via a chain, a temporary (302/303/307) hop, or a map target that
          itself redirects again.
    A blank / '404' / '410' expected value means the page was deliberately removed.
    """
    res = RedirectResult(old, expected)
    removal = expected.strip() in ("", "404", "410")
    url, statuses, visited, urls = old, [], set(), [old]
    fail, warn = [], []
    while True:
        if norm(url) in visited:
            fail.append("redirect loop")
            break
        visited.add(norm(url))
        r = fetch(url, follow=False)
        if r is None:
            fail.append(f"request error at hop {len(statuses) + 1} ({fetch.last_error})")
            break
        statuses.append(r.status_code)
        nxt = location(r) if r.status_code in REDIRECT_CODES else ""
        if not nxt:
            break
        if len(statuses) > max_hops:
            fail.append(f"too many redirects (>{max_hops})")
            break
        url = nxt
        urls.append(url)
        time.sleep(PAUSE)

    redirects = [s for s in statuses if s in REDIRECT_CODES]
    res.hops = len(redirects)
    res.chain = " > ".join(map(str, statuses))
    res.final_url = url
    ended = bool(statuses) and statuses[-1] not in REDIRECT_CODES
    res.final_status = str(statuses[-1]) if ended else ""

    if not fail:
        final = statuses[-1]
        if removal:
            if res.hops:
                fail.append("removed URL still redirects - should return 410/404")
            elif final == 410:
                pass
            elif final == 404:
                warn.append("removed URL returns 404 - 410 is clearer")
            else:
                fail.append(f"removed URL returns {final} - should return 410/404")
        else:
            if final in (429, 503):
                fail.append(f"server busy ({final}) - retest")
            elif final != 200:
                fail.append(f"final page returns {final}")
            if norm(url) != norm(expected):
                if norm(expected) in {norm(u) for u in urls[:-1]}:
                    warn.append(f"map target redirects again to {url} - point straight at the final URL")
                elif res.hops == 0:
                    fail.append("no redirect in place")
                else:
                    fail.append("lands on wrong URL")
            if res.hops > 1:
                warn.append(f"redirect chain ({res.hops} hops)")
        temps = [s for s in redirects if s in TEMP_CODES]
        if temps:
            warn.append(f"temporary redirect ({'/'.join(map(str, temps))}) - use 301/308")

    res.result = "FAIL" if fail else "WARN" if warn else "PASS"
    res.notes = "; ".join(fail + warn)
    return res


def read_map(path: str) -> list[tuple[str, str]]:
    with io.StringIO(read_text(path), newline="") as f:
        header = f.readline()
        f.seek(0)
        delim = max(",;\t", key=header.count)      # Excel in many locales saves ';' CSVs
        reader = csv.DictReader(f, delimiter=delim)
        reader.fieldnames = [clean(h).lower() for h in (reader.fieldnames or [])]
        if not {"old_url", "new_url"} <= set(reader.fieldnames):
            sys.exit(f"{path} needs a header row with old_url,new_url columns (found: {', '.join(reader.fieldnames) or 'none'}).")
        return [((row.get("old_url") or "").strip(), (row.get("new_url") or "").strip())
                for row in reader if (row.get("old_url") or "").strip()]


def cmd_redirects(a: argparse.Namespace) -> None:
    ensure_writable(a.output)
    pairs = read_map(a.map)
    print(f"Testing {len(pairs)} redirects...")
    rows = []
    for i, (old, new) in enumerate(pairs, 1):
        r = check_redirect(old, new)
        rows.append(asdict(r))
        print(f"  [{i}/{len(pairs)}] {r.result:4} {old} -> {r.final_url}  {r.notes}")
        time.sleep(PAUSE)
    write_csv(rows, a.output)
    summary = {k: sum(r["result"] == k for r in rows) for k in ("PASS", "WARN", "FAIL")}
    print("Summary:", summary)


# ────────────────────────────── audit ──────────────────────────────
def jsonld_types(soup: BeautifulSoup) -> tuple[list[str], bool]:
    types, invalid = [], False

    def walk(node):
        if isinstance(node, list):
            for x in node:
                walk(x)
        elif isinstance(node, dict):
            t = node.get("@type")
            if t:
                types.extend(t if isinstance(t, list) else [t])
            if "@graph" in node:
                walk(node["@graph"])

    scripts = soup.find_all("script", type=lambda t: bool(t) and t.split(";")[0].strip().lower() == "application/ld+json")
    for sc in scripts:
        try:
            walk(json.loads(sc.string or sc.get_text() or "", strict=False))
        except (json.JSONDecodeError, TypeError):
            invalid = True
    # Microdata / RDFa count as structured data too
    for e in soup.find_all(attrs={"itemtype": True}):
        types.extend(t.rstrip("/").rsplit("/", 1)[-1] for t in e["itemtype"].split()[:1])
    for e in soup.find_all(attrs={"typeof": True}):
        types.extend(e["typeof"].split())
    return [str(t) for t in dict.fromkeys(types)], invalid


def audit_page(url: str) -> dict:
    r = fetch(url)
    row = {"url": url, "status": "error", "final_url": "", "issues": ""}
    if r is None:
        return row | {"issues": f"request error ({fetch.last_error})"}
    first = r.history[0].status_code if r.history else r.status_code
    row |= {"status": first, "final_url": r.url}
    if r.history:
        return row | {"issues": f"redirects ({first}) to {r.url} - audit the destination instead"}
    if r.status_code >= 400:
        return row | {"issues": f"HTTP {r.status_code}"}
    if not is_html(r):
        return row | {"issues": "not an HTML page"}

    s = soup_of(r)
    t = s.head.title if s.head and s.head.title else s.title
    title = clean(t.get_text()) if t else ""
    md = meta_named(s, "description")
    desc = clean(md[0].get("content")) if md else ""
    h1s = [clean(h.get_text(" ")) for h in s.find_all("h1")]

    b = s.find("base", href=True)
    base = (join(r.url, b["href"]) if b else "") or r.url
    canons = s.find_all("link", rel=lambda v: bool(v) and "canonical" in [x.lower() for x in (v if isinstance(v, list) else v.split())])
    hrefs = list(dict.fromkeys((c.get("href") or "").strip() for c in canons))
    canonical = join(base, hrefs[0]) if hrefs and hrefs[0] else ""

    directives = ",".join([m.get("content") or "" for m in meta_named(s, "robots", "googlebot")]
                          + [r.headers.get("X-Robots-Tag", "")]).lower()
    tokens = set(re.split(r"[\s,:]+", directives))
    noindex = bool({"noindex", "none"} & tokens)

    hreflang = [l.get("hreflang") for l in s.find_all("link", hreflang=True)]
    html_lang = (s.html.get("lang") if s.html else "") or ""
    types, invalid_ld = jsonld_types(s)

    issues = []
    if not title: issues.append("missing title")
    elif len(title) > 60: issues.append(f"title long ({len(title)} chars)")
    if not desc: issues.append("missing meta description")
    elif len(desc) > 160: issues.append(f"description long ({len(desc)} chars)")
    if not h1s: issues.append("no H1")
    elif len(h1s) > 1: issues.append(f"{len(h1s)} H1s")
    if not canons: issues.append("no canonical")
    elif len(hrefs) > 1: issues.append("multiple canonicals")
    elif not canonical: issues.append("empty canonical")
    elif norm(canonical) != norm(r.url): issues.append(f"canonical points to {canonical}")
    if noindex: issues.append("noindex")
    if not html_lang: issues.append("no html lang")
    if invalid_ld: issues.append("invalid JSON-LD")
    if not types: issues.append("no structured data")

    indexable = not noindex and (not canonical or norm(canonical) == norm(r.url))
    return row | {
        "title": title, "title_len": len(title),
        "meta_description": desc, "desc_len": len(desc),
        "h1_count": len(h1s), "h1": h1s[0] if h1s else "",
        "canonical": canonical, "noindex": "yes" if noindex else "",
        "html_lang": html_lang, "hreflang": " ".join(hreflang),
        "structured_data": " ".join(types),
        "issues": "; ".join(issues) or "OK",
        "_indexable": indexable,
    }


def cmd_audit(a: argparse.Namespace) -> None:
    ensure_writable(a.output)
    if a.source.lower().endswith(".csv"):
        with io.StringIO(read_text(a.source), newline="") as f:
            reader = csv.DictReader(f)
            if "url" not in (reader.fieldnames or []):
                sys.exit(f"{a.source} needs a header row with a url column.")
            urls = [row["url"].strip() for row in reader if (row.get("url") or "").strip()]
        urls = list({norm(u): u for u in urls}.values())
        if len(urls) > a.limit:
            print(f"Note: {len(urls)} URLs in {a.source}; checking the first {a.limit} (raise --limit to check more).")
            urls = urls[: a.limit]
    else:
        urls, _ = discover(with_scheme(a.source), a.limit)
    print(f"Auditing {len(urls)} pages...")
    rows = []
    for i, u in enumerate(urls, 1):
        row = audit_page(u)
        rows.append(row)
        print(f"  [{i}/{len(urls)}] {row['issues']}  {u}")
        time.sleep(PAUSE)
    # Site-wide duplicates: only among live, indexable, self-canonical pages, each final URL once.
    for key, label in (("title", "duplicate title"), ("meta_description", "duplicate description")):
        groups: dict[str, set[str]] = {}
        for r in rows:
            if r.get("_indexable") and r.get(key):
                groups.setdefault(r[key].casefold(), set()).add(norm(r["final_url"]))
        for r in rows:
            if r.get("_indexable") and r.get(key) and len(groups[r[key].casefold()]) > 1:
                r["issues"] = label if r["issues"] == "OK" else r["issues"] + "; " + label
    for r in rows:
        r.pop("_indexable", None)
    write_csv(rows, a.output)
    ok = sum(r["issues"] == "OK" for r in rows)
    print(f"Summary: {ok}/{len(rows)} pages with no issues.")


# ────────────────────────────── llms.txt ───────────────────────────
def cmd_llms(a: argparse.Namespace) -> None:
    ensure_writable(a.output)
    site = with_scheme(a.site)
    urls, _ = discover(site, a.limit)
    home = fetch(site)
    soup = soup_of(home) if is_html(home) and home.ok else None
    name = clean(a.name) or (clean(soup.title.get_text()) if soup and soup.title else "") or urlparse(site).netloc
    md = meta_named(soup, "description") if soup else []
    summary = clean(md[0].get("content")) if md else ""
    groups: dict[str, list[tuple[str, str]]] = {}
    for u in urls:
        r = fetch(u)
        if r is None or not r.ok or r.history and norm(r.url) != norm(u):
            continue                                   # skip dead or redirected URLs
        t = ""
        if is_html(r):
            s = soup_of(r)
            t = clean(s.title.get_text()) if s.title else ""
        seg = [p for p in urlparse(u).path.split("/") if p]
        section = unquote(seg[0]).replace("-", " ").replace("_", " ").title() if seg else "Main"
        label = (t or u).replace("[", "(").replace("]", ")")
        groups.setdefault(section, []).append((label, u))
        time.sleep(PAUSE)
    lines = [f"# {name}", ""]
    if summary:
        lines += [f"> {summary}", ""]
    for section, items in groups.items():
        lines.append(f"## {section}")
        lines += [f"- [{title}]({url})" for title, url in items]
        lines.append("")
    with open(a.output, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines))
    print(f"Wrote llms.txt with {sum(map(len, groups.values()))} links -> {a.output}")


# ─────────────────────────────── CLI ───────────────────────────────
def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="backslashreplace")   # non-ASCII URLs on Windows consoles
        except AttributeError:
            pass

    p = argparse.ArgumentParser(prog="smt", description="Site Migration Toolkit")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("inventory", help="list every URL on a site with its status code")
    s.add_argument("site"); s.add_argument("-o", "--output", default="inventory.csv")
    s.add_argument("--crawl", action="store_true", help="ignore the sitemap and crawl links")
    s.add_argument("--limit", type=int, default=500)
    s.set_defaults(func=cmd_inventory)

    s = sub.add_parser("redirects", help="test an old_url,new_url redirect map")
    s.add_argument("map"); s.add_argument("-o", "--output", default="redirect-report.csv")
    s.set_defaults(func=cmd_redirects)

    s = sub.add_parser("audit", help="on-page SEO checks for every URL")
    s.add_argument("source", help="a site URL or an inventory CSV")
    s.add_argument("-o", "--output", default="audit.csv"); s.add_argument("--limit", type=int, default=500)
    s.set_defaults(func=cmd_audit)

    s = sub.add_parser("llms", help="generate an llms.txt from the sitemap")
    s.add_argument("site"); s.add_argument("-o", "--output", default="llms.txt")
    s.add_argument("--name", default=""); s.add_argument("--limit", type=int, default=200)
    s.set_defaults(func=cmd_llms)

    a = p.parse_args()
    if hasattr(a, "site"):
        a.site = with_scheme(a.site)
    a.func(a)


if __name__ == "__main__":
    main()
