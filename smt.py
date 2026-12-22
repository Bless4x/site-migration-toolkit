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
import json
import sys
import time
import xml.etree.ElementTree as ET
from collections import deque
from dataclasses import dataclass, asdict, field
from urllib.parse import urljoin, urlparse, urldefrag

import requests
from bs4 import BeautifulSoup

UA = "SiteMigrationToolkit/1.0 (+https://github.com/Bless4x)"
TIMEOUT = 20
SM_NS = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}

session = requests.Session()
session.headers["User-Agent"] = UA


# ───────────────────────────── helpers ─────────────────────────────
def norm(url: str) -> str:
    """Drop #fragments and a trailing slash on non-root paths so duplicates collapse."""
    url, _ = urldefrag(url.strip())
    p = urlparse(url)
    path = p.path or "/"
    if path != "/" and path.endswith("/"):
        path = path[:-1]
    return p._replace(path=path, fragment="").geturl()


def same_site(a: str, b: str) -> bool:
    ha, hb = urlparse(a).netloc.lower(), urlparse(b).netloc.lower()
    return ha.removeprefix("www.") == hb.removeprefix("www.")


def fetch(url: str, follow: bool = True) -> requests.Response | None:
    try:
        return session.get(url, timeout=TIMEOUT, allow_redirects=follow)
    except requests.RequestException as e:
        print(f"  ! {url}: {e.__class__.__name__}", file=sys.stderr)
        return None


def write_csv(rows: list[dict], path: str) -> None:
    if not rows:
        print("Nothing to write.")
        return
    keys = list(rows[0].keys())
    with open(path, "w", newline="", encoding="utf-8-sig") as f:  # -sig: opens cleanly in Excel
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        w.writerows(rows)
    print(f"Wrote {len(rows)} rows -> {path}")


# ──────────────────────────── inventory ────────────────────────────
def sitemap_urls(start: str) -> list[str]:
    """Read /sitemap.xml (following sitemap indexes). Falls back to robots.txt Sitemap: lines."""
    candidates = [urljoin(start, "/sitemap.xml")]
    r = fetch(urljoin(start, "/robots.txt"))
    if r is not None and r.ok:
        candidates += [ln.split(":", 1)[1].strip() for ln in r.text.splitlines()
                       if ln.lower().startswith("sitemap:")]
    seen, urls, queue = set(), [], deque(dict.fromkeys(candidates))
    while queue:
        sm = queue.popleft()
        if sm in seen:
            continue
        seen.add(sm)
        r = fetch(sm)
        if r is None or not r.ok or b"<" not in r.content[:200]:
            continue
        try:
            root = ET.fromstring(r.content)
        except ET.ParseError:
            continue
        tag = root.tag.split("}")[-1]
        locs = [e.text.strip() for e in root.iterfind(".//sm:loc", SM_NS) if e.text]
        if tag == "sitemapindex":
            queue.extend(locs)
        else:
            urls.extend(locs)
    return list(dict.fromkeys(norm(u) for u in urls))


def crawl(start: str, limit: int) -> list[str]:
    """Breadth-first crawl of internal links, for sites without a sitemap."""
    start = norm(start)
    seen, out, queue = {start}, [], deque([start])
    while queue and len(out) < limit:
        url = queue.popleft()
        r = fetch(url)
        if r is None or "text/html" not in r.headers.get("Content-Type", ""):
            continue
        out.append(url)
        for a in BeautifulSoup(r.text, "html.parser").select("a[href]"):
            link = norm(urljoin(r.url, a["href"]))
            if link.startswith("http") and same_site(start, link) and link not in seen:
                seen.add(link)
                queue.append(link)
        time.sleep(0.2)  # be polite
    return out


def cmd_inventory(a: argparse.Namespace) -> None:
    urls = [] if a.crawl else sitemap_urls(a.site)
    source = "sitemap"
    if not urls:
        print("No sitemap found - crawling internal links instead.")
        urls, source = crawl(a.site, a.limit), "crawl"
    print(f"Found {len(urls)} URLs from {source}. Checking each one...")
    rows = []
    for i, u in enumerate(urls, 1):
        r = fetch(u, follow=False)
        status = r.status_code if r is not None else "error"
        loc = r.headers.get("Location", "") if r is not None else ""
        rows.append({"url": u, "source": source, "status": status,
                     "redirects_to": urljoin(u, loc) if loc else "",
                     "path_depth": len([p for p in urlparse(u).path.split("/") if p])})
        print(f"  [{i}/{len(urls)}] {status} {u}")
    write_csv(rows, a.output)


# ──────────────────────────── redirects ────────────────────────────
@dataclass
class RedirectResult:
    old_url: str
    expected: str
    final_url: str = ""
    final_status: str = ""
    hops: int = 0
    first_status: str = ""
    result: str = ""
    notes: str = ""


def check_redirect(old: str, expected: str, max_hops: int = 10) -> RedirectResult:
    res = RedirectResult(old, expected)
    url, chain = old, []
    for _ in range(max_hops):
        r = fetch(url, follow=False)
        if r is None:
            res.result, res.notes = "FAIL", "request error"
            return res
        chain.append(r.status_code)
        if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("Location"):
            url = urljoin(url, r.headers["Location"])
            continue
        break
    res.final_url, res.final_status = url, str(chain[-1])
    res.hops, res.first_status = len(chain) - 1, str(chain[0])
    problems = []
    if norm(url) != norm(expected):
        problems.append("lands on wrong URL")
    if chain[-1] != 200:
        problems.append(f"final page returns {chain[-1]}")
    if res.hops == 0 and norm(old) != norm(expected):
        problems.append("no redirect in place")
    if res.hops > 1:
        problems.append(f"redirect chain ({res.hops} hops)")
    if chain[0] in (302, 303, 307):
        problems.append("temporary redirect - use 301")
    res.result = "PASS" if not problems else ("WARN" if problems in (["temporary redirect - use 301"],)
                                              or all(p.startswith("redirect chain") for p in problems) else "FAIL")
    res.notes = "; ".join(problems)
    return res


def cmd_redirects(a: argparse.Namespace) -> None:
    with open(a.map, newline="", encoding="utf-8-sig") as f:
        pairs = [(row["old_url"].strip(), row["new_url"].strip()) for row in csv.DictReader(f) if row.get("old_url")]
    print(f"Testing {len(pairs)} redirects...")
    rows = []
    for i, (old, new) in enumerate(pairs, 1):
        r = check_redirect(old, new)
        rows.append(asdict(r))
        print(f"  [{i}/{len(pairs)}] {r.result:4} {old} -> {r.final_url} {r.notes}")
    write_csv(rows, a.output)
    summary = {k: sum(r["result"] == k for r in rows) for k in ("PASS", "WARN", "FAIL")}
    print("Summary:", summary)


# ────────────────────────────── audit ──────────────────────────────
def audit_page(url: str) -> dict:
    r = fetch(url)
    row = {"url": url, "status": r.status_code if r is not None else "error"}
    if r is None or "text/html" not in r.headers.get("Content-Type", ""):
        return row | {"issues": "not an HTML page"}
    s = BeautifulSoup(r.text, "html.parser")
    title = (s.title.get_text(strip=True) if s.title else "")
    md = s.find("meta", attrs={"name": "description"})
    desc = (md.get("content") or "").strip() if md else ""
    h1s = [h.get_text(" ", strip=True) for h in s.find_all("h1")]
    canon = s.find("link", rel="canonical")
    robots = s.find("meta", attrs={"name": "robots"})
    hreflang = [l.get("hreflang") for l in s.find_all("link", rel="alternate") if l.get("hreflang")]
    types = []
    for sc in s.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(sc.string or "")
        except (json.JSONDecodeError, TypeError):
            types.append("INVALID_JSON")
            continue
        for item in data if isinstance(data, list) else data.get("@graph", [data]):
            if isinstance(item, dict) and item.get("@type"):
                t = item["@type"]
                types.extend(t if isinstance(t, list) else [t])
    html_lang = (s.html.get("lang") if s.html else "") or ""
    issues = []
    if not title: issues.append("missing title")
    elif len(title) > 60: issues.append(f"title long ({len(title)} chars)")
    if not desc: issues.append("missing meta description")
    elif len(desc) > 160: issues.append(f"description long ({len(desc)} chars)")
    if len(h1s) == 0: issues.append("no H1")
    elif len(h1s) > 1: issues.append(f"{len(h1s)} H1s")
    if not canon: issues.append("no canonical")
    elif norm(urljoin(url, canon.get("href", ""))) != norm(r.url): issues.append("canonical points elsewhere")
    if robots and "noindex" in (robots.get("content") or "").lower(): issues.append("noindex")
    if not html_lang: issues.append("no html lang")
    if not types: issues.append("no structured data")
    if "INVALID_JSON" in types: issues.append("invalid JSON-LD")
    return row | {
        "title": title, "title_len": len(title),
        "meta_description": desc, "desc_len": len(desc),
        "h1_count": len(h1s), "h1": h1s[0] if h1s else "",
        "canonical": canon.get("href", "") if canon else "",
        "html_lang": html_lang, "hreflang": " ".join(hreflang),
        "structured_data": " ".join(dict.fromkeys(types)),
        "issues": "; ".join(issues) or "OK",
    }


def cmd_audit(a: argparse.Namespace) -> None:
    if a.source.lower().endswith(".csv"):
        with open(a.source, newline="", encoding="utf-8-sig") as f:
            urls = [row["url"] for row in csv.DictReader(f) if row.get("url")]
    else:
        urls = sitemap_urls(a.source) or crawl(a.source, a.limit)
    print(f"Auditing {len(urls)} pages...")
    rows = []
    for i, u in enumerate(urls, 1):
        row = audit_page(u)
        rows.append(row)
        print(f"  [{i}/{len(urls)}] {row['issues']}  {u}")
        time.sleep(0.2)
    # site-wide duplicate checks
    for key, label in (("title", "duplicate title"), ("meta_description", "duplicate description")):
        counts: dict[str, int] = {}
        for r in rows:
            if r.get(key):
                counts[r[key]] = counts.get(r[key], 0) + 1
        for r in rows:
            if r.get(key) and counts[r[key]] > 1:
                r["issues"] = label if r["issues"] == "OK" else r["issues"] + "; " + label
    write_csv(rows, a.output)
    ok = sum(r["issues"] == "OK" for r in rows)
    print(f"Summary: {ok}/{len(rows)} pages with no issues.")


# ────────────────────────────── llms.txt ───────────────────────────
def cmd_llms(a: argparse.Namespace) -> None:
    urls = sitemap_urls(a.site) or crawl(a.site, a.limit)
    home = fetch(a.site)
    soup = BeautifulSoup(home.text, "html.parser") if home is not None and home.ok else None
    name = a.name or (soup.title.get_text(strip=True) if soup and soup.title else urlparse(a.site).netloc)
    md = soup.find("meta", attrs={"name": "description"}) if soup else None
    summary = (md.get("content") or "").strip() if md else ""
    groups: dict[str, list[tuple[str, str]]] = {}
    for u in urls:
        r = fetch(u)
        t = ""
        if r is not None and r.ok and "text/html" in r.headers.get("Content-Type", ""):
            s = BeautifulSoup(r.text, "html.parser")
            t = s.title.get_text(strip=True) if s.title else ""
        seg = [p for p in urlparse(u).path.split("/") if p]
        section = seg[0].replace("-", " ").title() if seg else "Main"
        groups.setdefault(section, []).append((t or u, u))
        time.sleep(0.2)
    lines = [f"# {name}", ""]
    if summary:
        lines += [f"> {summary}", ""]
    for section, items in groups.items():
        lines.append(f"## {section}")
        lines += [f"- [{title}]({url})" for title, url in items]
        lines.append("")
    with open(a.output, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines))
    print(f"Wrote llms.txt with {len(urls)} links -> {a.output}")


# ─────────────────────────────── CLI ───────────────────────────────
def main() -> None:
    p = argparse.ArgumentParser(prog="smt", description="Site Migration Toolkit")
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
    a.func(a)


if __name__ == "__main__":
    main()
