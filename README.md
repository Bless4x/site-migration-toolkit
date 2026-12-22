# Site Migration Toolkit

Small, dependable Python checks for **moving a website without losing search traffic**.

When a site is rebuilt or moved, most of the lost traffic comes from the same few problems: pages that were forgotten, redirects that point to the wrong place or chain through several hops, and new pages that go live without titles, descriptions, canonicals or structured data. This toolkit catches those problems before launch and gives you a baseline to compare against afterwards.

| Command | What it does | Use it… |
|---|---|---|
| `inventory` | Lists every URL on a site (from the XML sitemap, or by crawling links) with its status code | before launch: the URL inventory and baseline |
| `redirects` | Tests an `old_url → new_url` redirect map: final destination, hops, temporary redirects, 404s | on staging, before switching over |
| `audit` | On-page SEO checks for every page: title, meta description, H1, canonical, `noindex`, `html lang`, hreflang, JSON-LD types, duplicates | before and after launch |
| `llms` | Generates an [`llms.txt`](https://llmstxt.org) file from the sitemap, so AI assistants can read the site's structure | at launch |

Every command writes a CSV that opens cleanly in Excel or Google Sheets, or loads into Looker Studio as a reporting source.

---

## Install

```bash
git clone https://github.com/Bless4x/site-migration-toolkit.git
cd site-migration-toolkit
pip install -r requirements.txt
```

Requires Python 3.10+.

## Usage

### 1. Build the URL inventory
```bash
python smt.py inventory https://example.com -o inventory.csv
```
Reads `/sitemap.xml` (and any sitemaps listed in `robots.txt`, including sitemap indexes). If there is no sitemap it crawls internal links instead. Add `--crawl` to always crawl, which is useful for finding pages that are missing from the sitemap.

**Output columns:** `url, source, status, redirects_to, path_depth`

### 2. Test the redirect map
Create a CSV with two columns:
```csv
old_url,new_url
https://old-site.com/about-us,https://new-site.com/about
https://old-site.com/services/,https://new-site.com/services
```
```bash
python smt.py redirects redirect-map.csv -o redirect-report.csv
```
Each row is marked **PASS**, **WARN** or **FAIL**:
- **FAIL**: lands on the wrong page, ends on a 404/500, or has no redirect at all
- **WARN**: reaches the right page but through a chain of hops, or uses a temporary (302/307) instead of a permanent (301/308) redirect
- **PASS**: one permanent redirect straight to the right page that returns 200

### 3. Audit on-page SEO
```bash
python smt.py audit inventory.csv -o audit.csv
# or straight from a site:
python smt.py audit https://example.com -o audit.csv
```
Flags: missing or long titles (over 60 characters), missing or long meta descriptions (over 160), missing or multiple H1s, missing or mismatched canonicals, `noindex`, missing `html lang`, missing or invalid structured data, and duplicate titles and descriptions across the site.

### 4. Generate llms.txt
```bash
python smt.py llms https://example.com --name "Example Ltd" -o llms.txt
```
Groups pages by their first URL segment (for example `/services/...` and `/insights/...`) and lists each one with its page title.

---

## A migration workflow using this toolkit

1. **Week one:** run `inventory` and `audit` on the **current** site. Save both CSVs as the pre-launch baseline, along with rankings and traffic from Search Console and GA4.
2. **Map** every old URL to its new one in `redirect-map.csv`.
3. **On staging:** run `redirects` until every row is PASS, and run `audit` on the new site until the important pages show `OK`.
4. **At launch:** submit the new sitemap in Search Console, publish `llms.txt`, and run `redirects` again against production.
5. **For 8 weeks after launch:** re-run `audit` weekly and compare it with the baseline, alongside Search Console coverage and GA4 traffic.

## Example

The [`examples/`](examples) folder contains a real run against my portfolio site:
- `inventory.csv`: the URL inventory
- `audit.csv`: the on-page audit
- `redirect-map.csv` and `redirect-report.csv`: a redirect test including a deliberate failure (an old URL with no redirect)
- `llms-generated.txt`: the generated llms.txt

## Notes

- Requests are made one at a time with a short pause, so the toolkit is gentle on servers.
- It identifies itself with the user agent `SiteMigrationToolkit/1.0`.
- JavaScript-rendered content is not executed. Pages whose titles or links are added only by JavaScript will be reported as the server sends them, which is also how many crawlers see them first.

## License

MIT, see [LICENSE](LICENSE).

---
Built by **Blessed Masai**: [portfolio](https://blessed-masai-portfolio.vercel.app) · [LinkedIn](https://www.linkedin.com/in/blessed-masai-6603b4253/)
