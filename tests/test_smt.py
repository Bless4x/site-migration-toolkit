"""End-to-end tests for smt.py against a local fake website (no internet needed).

    python -m unittest discover -s tests -v
"""
import csv
import gzip
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import smt  # noqa: E402

smt.PAUSE = 0  # no politeness delay against localhost

PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>
    {title}
</title><meta NAME="Description" content="{desc}"><link rel="canonical" href="{canon}">
{extra}</head><body><h1>{h1}</h1>{body}</body></html>"""


def page(title="Home", desc="A page", canon="", h1="Heading", extra="", body=""):
    return PAGE.format(title=title, desc=desc, canon=canon, h1=h1, extra=extra, body=body)


SITEMAP = b"""\xef\xbb\xbf
<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:image="http://www.google.com/schemas/sitemap-image/1.1">
  <url><loc>{base}/</loc><image:image><image:loc>{base}/img.png</image:loc></image:image></url>
  <url><loc>{base}/about/</loc></url>
  <url><loc>{base}/about/</loc></url>
</urlset>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body=b"", ctype="text/html; charset=utf-8", headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def redirect(self, code, to):
        self.send(code, headers={"Location": to})

    def do_GET(self):
        base = f"http://{self.headers['Host']}"
        p = self.path
        routes = {
            # discovery
            "/robots.txt": lambda: self.send(200, b"\xef\xbb\xbf  Sitemap: /sitemap-main.xml.gz\n", "text/plain"),
            "/sitemap-main.xml.gz": lambda: self.send(200, gzip.compress(SITEMAP.replace(b"{base}", base.encode())), "application/gzip"),
            "/": lambda: self.send(200, page(canon=f"{base}/", extra='<script type="application/ld+json">{"@graph":[{"@type":"Organization"}]}</script>',
                                             body='<a href="/about/">About</a><a href="mailto:x@y.z">m</a><a href="/doc.pdf">pdf</a>').encode()),
            "/about/": lambda: self.send(200, page(title="About", canon=f"{base}/about/", extra='<script type="application/ld+json">null</script>').encode()),
            "/doc.pdf": lambda: self.send(200, b"%PDF-1.4", "application/pdf"),
            # audit edge cases
            "/latin": lambda: self.send(200, page(title="Caf\u00e9 cr\u00e8me", canon=f"{base}/latin").encode("utf-8"), "text/html"),
            "/noindex-header": lambda: self.send(200, page(canon=f"{base}/noindex-header").encode(), headers={"X-Robots-Tag": "noindex"}),
            "/dupe1": lambda: self.send(200, page(title="Same", canon=f"{base}/dupe1").encode()),
            "/dupe2": lambda: self.send(200, page(title="Same", canon=f"{base}/dupe2").encode()),
            "/dupe-noindex": lambda: self.send(200, page(title="Same", canon=f"{base}/dupe-noindex", extra='<meta name="robots" content="noindex">').encode()),
            "/missing": lambda: self.send(404, b"not found"),
            # redirects
            "/ok-old": lambda: self.redirect(301, "/ok-new"),
            "/ok-new": lambda: self.send(200, page().encode()),
            "/loop-a": lambda: self.redirect(301, "/loop-b"),
            "/loop-b": lambda: self.redirect(301, "/loop-a"),
            "/chain-temp": lambda: self.redirect(301, "/chain-mid"),
            "/chain-mid": lambda: self.redirect(302, "/ok-new"),
            "/to-slash": lambda: self.redirect(301, "/folder/"),
            "/folder/": lambda: self.send(200, page().encode()),
            "/to-unicode": lambda: self.redirect(301, "/caf%C3%A9"),
            "/caf%C3%A9": lambda: self.send(200, page().encode()),
            "/gone": lambda: self.send(410, b"gone"),
            "/gone-404": lambda: self.send(404, b"nope"),
            "/to-http-target": lambda: self.redirect(301, "/hop-target"),
            "/hop-target": lambda: self.redirect(301, "/ok-new"),
            "/wrong": lambda: self.redirect(301, "/folder/"),
        }
        if p.startswith("/endless"):
            n = int(p.rsplit("/", 1)[-1] or 0) if p.count("/") > 1 else 0
            return self.redirect(301, f"/endless/{n + 1}")
        (routes.get(p) or (lambda: self.send(404, b"nope")))()


class SmtTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.tmp = tempfile.mkdtemp()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def u(self, path):
        return self.base + path

    # ── norm ──
    def test_norm_case_ports_encoding(self):
        self.assertEqual(smt.norm("HTTPS://Example.COM:443/caf\u00e9/"), smt.norm("https://example.com/caf%C3%A9"))
        self.assertEqual(smt.norm("http://a.com:80/x#frag"), "http://a.com/x")

    # ── discovery ──
    def test_sitemap_gzip_bom_robots_relative(self):
        urls = smt.sitemap_urls(self.base)
        self.assertEqual(urls, [self.u("/"), self.u("/about/")])   # deduped, slash kept, image:loc skipped

    def test_crawl_includes_pdf_skips_mailto(self):
        urls = smt.crawl(self.u("/"), 50)
        self.assertIn(self.u("/doc.pdf"), urls)
        self.assertIn(self.u("/about/"), urls)
        self.assertFalse(any(u.startswith("mailto") for u in urls))

    def test_inventory_keeps_trailing_slash_status_200(self):
        out = os.path.join(self.tmp, "inv.csv")
        smt.cmd_inventory(SimpleNamespace(site=self.base, output=out, crawl=False, limit=500))
        rows = list(csv.DictReader(open(out, encoding="utf-8-sig")))
        self.assertEqual({r["status"] for r in rows}, {"200"})

    # ── redirects ──
    def check(self, old, new):
        return smt.check_redirect(self.u(old), self.u(new) if new.startswith("/") else new)

    def test_pass(self):
        r = self.check("/ok-old", "/ok-new")
        self.assertEqual((r.result, r.hops, r.final_status), ("PASS", 1, "200"))

    def test_loop_is_fail(self):
        r = self.check("/loop-a", "/ok-new")
        self.assertEqual(r.result, "FAIL")
        self.assertIn("redirect loop", r.notes)

    def test_too_many_hops(self):
        r = self.check("/endless/0", "/ok-new")
        self.assertEqual(r.result, "FAIL")
        self.assertIn("too many redirects", r.notes)

    def test_temp_redirect_mid_chain_is_warn(self):
        r = self.check("/chain-temp", "/ok-new")
        self.assertEqual(r.result, "WARN")
        self.assertIn("temporary redirect (302)", r.notes)
        self.assertIn("redirect chain (2 hops)", r.notes)

    def test_slash_and_unicode_match(self):
        self.assertEqual(self.check("/to-slash", "/folder").result, "PASS")
        self.assertEqual(self.check("/to-unicode", "/caf\u00e9").result, "PASS")

    def test_map_target_redirects_again_is_warn(self):
        r = self.check("/to-http-target", "/hop-target")
        self.assertEqual(r.result, "WARN")
        self.assertIn("map target redirects again", r.notes)

    def test_wrong_destination_fail(self):
        r = self.check("/wrong", "/ok-new")
        self.assertEqual(r.result, "FAIL")
        self.assertIn("lands on wrong URL", r.notes)

    def test_removed_pages(self):
        self.assertEqual(self.check("/gone", "").result, "PASS")
        self.assertEqual(self.check("/gone-404", "410").result, "WARN")
        self.assertEqual(self.check("/ok-old", "").result, "FAIL")

    def test_map_with_missing_new_url_and_semicolons(self):
        path = os.path.join(self.tmp, "map.csv")
        with open(path, "w", encoding="utf-8") as f:
            f.write(f" Old_URL ; new_url \n{self.u('/gone')}\n{self.u('/ok-old')};{self.u('/ok-new')}\n")
        self.assertEqual(smt.read_map(path), [(self.u("/gone"), ""), (self.u("/ok-old"), self.u("/ok-new"))])

    # ── audit ──
    def test_audit_charset_and_whitespace_title(self):
        row = smt.audit_page(self.u("/latin"))
        self.assertEqual(row["title"], "Caf\u00e9 cr\u00e8me")
        self.assertEqual(row["meta_description"], "A page")          # NAME="Description" matched

    def test_audit_x_robots_tag(self):
        self.assertIn("noindex", smt.audit_page(self.u("/noindex-header"))["issues"])

    def test_audit_jsonld_graph_and_null(self):
        self.assertIn("Organization", smt.audit_page(self.u("/"))["structured_data"])
        self.assertIn("no structured data", smt.audit_page(self.u("/about/"))["issues"])

    def test_audit_redirect_and_404_not_graded(self):
        self.assertIn("redirects (301)", smt.audit_page(self.u("/ok-old"))["issues"])
        self.assertEqual(smt.audit_page(self.u("/missing"))["issues"], "HTTP 404")

    def test_audit_csv_with_non_html_first_and_duplicates(self):
        src = os.path.join(self.tmp, "src.csv")
        with open(src, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["url"])
            for pth in ("/doc.pdf", "/dupe1", "/dupe2", "/dupe-noindex"):
                w.writerow([self.u(pth)])
        out = os.path.join(self.tmp, "audit.csv")
        smt.cmd_audit(SimpleNamespace(source=src, output=out, limit=500))   # must not crash on PDF first
        rows = {r["url"].rsplit("/", 1)[-1]: r for r in csv.DictReader(open(out, encoding="utf-8-sig"))}
        self.assertEqual(rows["doc.pdf"]["issues"], "not an HTML page")
        self.assertIn("duplicate title", rows["dupe1"]["issues"])
        self.assertNotIn("duplicate title", rows["dupe-noindex"]["issues"])  # noindex page excluded

    # ── llms ──
    def test_llms(self):
        out = os.path.join(self.tmp, "llms.txt")
        smt.cmd_llms(SimpleNamespace(site=self.base, output=out, name="Test Site", limit=200))
        text = open(out, encoding="utf-8").read()
        self.assertTrue(text.startswith("# Test Site"))
        self.assertIn("## About", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
