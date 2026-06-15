# ByteSift

A polite, resumable website scraper. Crawls a site breadth-first from one or
more seed URLs and saves the raw HTML of each page into a directory that
mirrors the site's structure. Pure Python standard library — nothing to
install. Requires Python 3.8+.

## Quick start

```sh
python3 bytesift.py https://client-site.com/ -o scraped -d 5
```

Press **Ctrl-C** at any time to pause; progress is saved to the state file
after every page. Run the same command again to resume exactly where it
left off.

## Options

| Flag | Default | Purpose |
|------|---------|---------|
| `-o, --output-dir` | `scraped` | Where HTML files are saved |
| `-d, --delay` | `3.0` | Seconds to wait between requests (floats OK) |
| `-s, --state-file` | `bytesift-state.json` | Pause/resume progress file |
| `-i, --include REGEX` | — | Only crawl URLs matching the regex (repeatable) |
| `-x, --exclude REGEX` | — | Skip URLs matching the regex (repeatable) |
| `--allow-host HOST` | — | Crawl an extra hostname (e.g. the `www.` variant) |
| `--max-pages N` | unlimited | Pause after N pages this run |
| `--timeout SECS` | `30` | Per-request timeout |
| `--user-agent UA` | `ByteSift/1.0 …` | Identify the crawler |
| `--ignore-robots` | off | Skip robots.txt checks (not recommended) |

## Examples

Only the blog, skipping tag/archive pages, 5-second delay:

```sh
python3 bytesift.py https://client-site.com/blog/ \
  -i '/blog/' -x '/tag/' -x '/archive/' -d 5
```

Crawl both apex and www hostnames:

```sh
python3 bytesift.py https://client-site.com/ --allow-host www.client-site.com
```

Crawl in batches of 200 pages per run (rerun to continue):

```sh
python3 bytesift.py https://client-site.com/ --max-pages 200
```

## Behavior notes

- **Politeness:** honors robots.txt, sends one request at a time, waits
  `--delay` seconds between requests, and stays on the seed host(s).
- **File layout:** `https://site.com/a/b/` → `output/site.com/a/b/index.html`;
  query strings are folded into the filename so variants don't collide.
- **Non-HTML responses** (PDFs, images, etc.) are skipped, not saved.
- **Failures** (timeouts, 404s) are recorded in the state file under
  `"failed"` and not retried automatically; delete them from the file to
  retry on the next run.
- Seed URLs are always fetched even if they don't match an `--include`
  pattern; the regex filters apply to discovered links.
