#!/usr/bin/env python3
"""ByteSift — a polite, resumable website scraper.

Crawls a site breadth-first starting from one or more seed URLs, saving the
raw HTML of every fetched page into an output directory that mirrors the
site's path structure. Designed to be interrupted at any time (Ctrl-C) and
resumed later: progress is persisted to a JSON state file after every page.

Politeness features:
  - configurable delay between requests (--delay, supports fractions)
  - respects robots.txt by default (disable with --ignore-robots)
  - identifies itself with a configurable User-Agent
  - stays on the seed host(s) unless --allow-host adds more

URL scoping:
  - --include REGEX : only crawl URLs matching the pattern (repeatable)
  - --exclude REGEX : skip URLs matching the pattern (repeatable)

Stdlib only; no third-party packages required. Python 3.8+.
"""

from __future__ import annotations

import argparse
import json
import re
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
from html.parser import HTMLParser
from pathlib import Path

DEFAULT_USER_AGENT = "ByteSift/1.0 (+contact site owner before large crawls)"


class LinkExtractor(HTMLParser):
    """Collects href targets from <a> and <area> tags."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in ("a", "area"):
            for name, value in attrs:
                if name == "href" and value:
                    self.links.append(value)


def normalize_url(url: str) -> str:
    """Strip fragments and normalize for the visited set."""
    url, _frag = urllib.parse.urldefrag(url)
    parts = urllib.parse.urlsplit(url)
    path = parts.path or "/"
    return urllib.parse.urlunsplit(
        (parts.scheme.lower(), parts.netloc.lower(), path, parts.query, "")
    )


def url_to_filepath(url: str, out_dir: Path) -> Path:
    """Map a URL to a file path under out_dir, mirroring the site layout.

    https://example.com/a/b/      -> out_dir/example.com/a/b/index.html
    https://example.com/a/b.html  -> out_dir/example.com/a/b.html
    https://example.com/p?q=1     -> out_dir/example.com/p__q=1.html
    """
    parts = urllib.parse.urlsplit(url)
    path = parts.path or "/"
    if path.endswith("/"):
        path += "index.html"
    segments = [seg for seg in path.split("/") if seg]
    if not segments:
        segments = ["index.html"]
    # Append query string into the filename so distinct queries don't collide.
    if parts.query:
        safe_query = re.sub(r"[^A-Za-z0-9=&._-]", "_", parts.query)
        segments[-1] = f"{segments[-1]}__{safe_query}"
    if not segments[-1].lower().endswith((".html", ".htm")):
        segments[-1] += ".html"
    # Guard against path traversal and overlong segment names.
    segments = [re.sub(r"[^A-Za-z0-9=&.,_~-]", "_", s)[:150] for s in segments]
    safe_host = re.sub(r"[^A-Za-z0-9._-]", "_", parts.netloc.lower())[:100]
    return out_dir.joinpath(safe_host, *segments)


class CrawlState:
    """Queue + visited set persisted to a JSON file for pause/resume."""

    def __init__(self, state_file: Path):
        self.state_file = state_file
        self.queue: list[str] = []
        self._queued: set[str] = set()  # O(1) membership check for the queue
        self.visited: set[str] = set()
        self.failed: dict[str, str] = {}
        self.skipped: set[str] = set()

    def load(self) -> bool:
        if not self.state_file.exists():
            return False
        try:
            data = json.loads(self.state_file.read_text())
        except (json.JSONDecodeError, OSError) as exc:
            print(f"Warning: could not read state file ({exc}); starting fresh.")
            return False
        self.queue = data.get("queue", [])
        self._queued = set(self.queue)
        self.visited = set(data.get("visited", []))
        self.failed = data.get("failed", {})
        self.skipped = set(data.get("skipped", []))
        return True

    def save(self) -> None:
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(
                {
                    "queue": self.queue,
                    "visited": sorted(self.visited),
                    "failed": self.failed,
                    "skipped": sorted(self.skipped),
                },
                indent=1,
            )
        )
        tmp.replace(self.state_file)

    def enqueue(self, url: str) -> None:
        if url not in self.visited and url not in self.skipped and url not in self._queued:
            self.queue.append(url)
            self._queued.add(url)

    def dequeue(self) -> str:
        url = self.queue.pop(0)
        self._queued.discard(url)
        return url


class Scraper:
    def __init__(self, args: argparse.Namespace):
        self.delay = args.delay
        self.out_dir = Path(args.output_dir)
        self.user_agent = args.user_agent
        self.timeout = args.timeout
        self.max_pages = args.max_pages
        self.includes = [re.compile(p) for p in args.include]
        self.excludes = [re.compile(p) for p in args.exclude]
        self.ignore_robots = args.ignore_robots
        seed_hosts = {urllib.parse.urlsplit(u).netloc.lower() for u in args.start_urls}
        seed_hosts.update(h.lower() for h in args.allow_host)
        # Treat www. and apex variants of each host as the same site.
        self.allowed_hosts = set(seed_hosts)
        for host in seed_hosts:
            if host.startswith("www."):
                self.allowed_hosts.add(host[4:])
            else:
                self.allowed_hosts.add("www." + host)
        self.state = CrawlState(Path(args.state_file))
        self.robots: dict[str, urllib.robotparser.RobotFileParser] = {}
        self.stop_requested = False

    # -- politeness ---------------------------------------------------------

    def robots_allows(self, url: str) -> bool:
        if self.ignore_robots:
            return True
        parts = urllib.parse.urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        rp = self.robots.get(origin)
        if rp is None:
            rp = urllib.robotparser.RobotFileParser()
            rp.set_url(origin + "/robots.txt")
            try:
                rp.read()
            except Exception:
                rp.parse([])  # unreachable robots.txt: empty rules → allow all
            self.robots[origin] = rp
        return rp.can_fetch(self.user_agent, url)

    # -- scoping ------------------------------------------------------------

    def in_scope(self, url: str) -> bool:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("http", "https"):
            return False
        if parts.netloc.lower() not in self.allowed_hosts:
            return False
        if self.includes and not any(p.search(url) for p in self.includes):
            return False
        if any(p.search(url) for p in self.excludes):
            return False
        return True

    # -- fetching -----------------------------------------------------------

    MAX_RESPONSE_BYTES = 10 * 1024 * 1024  # 10 MB per page

    def fetch(self, url: str) -> tuple[bytes, str] | None:
        req = urllib.request.Request(url, headers={"User-Agent": self.user_agent})
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            ctype = resp.headers.get("Content-Type", "")
            if "html" not in ctype.lower():
                return None  # only save HTML pages
            charset = resp.headers.get_content_charset() or "utf-8"
            body = resp.read(self.MAX_RESPONSE_BYTES)
            return body, charset

    # -- main loop ----------------------------------------------------------

    def run(self, start_urls: list[str]) -> None:
        resumed = self.state.load()
        if resumed:
            print(
                f"Resuming: {len(self.state.visited)} pages done, "
                f"{len(self.state.queue)} queued ({self.state.state_file})"
            )
        for url in start_urls:
            self.state.enqueue(normalize_url(url))

        signal.signal(signal.SIGINT, self._request_stop)
        signal.signal(signal.SIGTERM, self._request_stop)

        pages_this_run = 0
        while self.state.queue and not self.stop_requested:
            if self.max_pages and pages_this_run >= self.max_pages:
                print(f"Reached --max-pages limit ({self.max_pages}); pausing.")
                break
            url = self.state.dequeue()
            if url in self.state.visited:
                continue
            if not self.robots_allows(url):
                print(f"robots.txt disallows: {url}")
                self.state.skipped.add(url)
                self.state.save()
                continue

            try:
                result = self.fetch(url)
            except (urllib.error.URLError, urllib.error.HTTPError, OSError) as exc:
                print(f"FAIL  {url}  ({exc})")
                self.state.failed[url] = str(exc)
                self.state.visited.add(url)
                self.state.save()
                time.sleep(self.delay)
                continue

            self.state.visited.add(url)
            pages_this_run += 1

            if result is None:
                print(f"skip  {url}  (not HTML)")
            else:
                body, charset = result
                dest = url_to_filepath(url, self.out_dir)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(body)
                print(f"saved {url}  ->  {dest}")

                extractor = LinkExtractor()
                try:
                    extractor.feed(body.decode(charset, errors="replace"))
                except Exception:
                    pass
                for href in extractor.links:
                    absolute = normalize_url(urllib.parse.urljoin(url, href))
                    if self.in_scope(absolute):
                        self.state.enqueue(absolute)

            self.state.save()
            if self.state.queue and not self.stop_requested:
                time.sleep(self.delay)

        self.state.save()
        if self.stop_requested:
            print(f"\nPaused. State saved to {self.state.state_file} — rerun the same command to resume.")
        elif not self.state.queue:
            print(
                f"Done. {len(self.state.visited)} pages visited, "
                f"{len(self.state.failed)} failed, saved under {self.out_dir}/"
            )

    def _request_stop(self, _signum, _frame):
        if self.stop_requested:  # second Ctrl-C: exit immediately
            sys.exit(1)
        self.stop_requested = True
        print("\nStopping after current page... (Ctrl-C again to force quit)")


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="bytesift",
        description="ByteSift — polite, resumable website scraper (saves HTML files).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("start_urls", nargs="+", help="Seed URL(s) to start crawling from")
    parser.add_argument("-o", "--output-dir", default="scraped",
                        help="Directory to save HTML files into")
    parser.add_argument("-d", "--delay", type=float, default=3.0,
                        help="Seconds to wait between requests")
    parser.add_argument("-s", "--state-file", default="bytesift-state.json",
                        help="JSON file persisting crawl progress for pause/resume")
    parser.add_argument("-i", "--include", action="append", default=[], metavar="REGEX",
                        help="Only crawl URLs matching this regex (repeatable; "
                             "seed URLs are always fetched)")
    parser.add_argument("-x", "--exclude", action="append", default=[], metavar="REGEX",
                        help="Skip URLs matching this regex (repeatable)")
    parser.add_argument("--allow-host", action="append", default=[], metavar="HOST",
                        help="Additional hostname to crawl (e.g. www variant)")
    parser.add_argument("--max-pages", type=int, default=0,
                        help="Stop (pause) after fetching this many pages this run; 0 = unlimited")
    parser.add_argument("--timeout", type=float, default=30.0,
                        help="Per-request timeout in seconds")
    parser.add_argument("--user-agent", default=DEFAULT_USER_AGENT,
                        help="User-Agent header to send")
    parser.add_argument("--ignore-robots", action="store_true",
                        help="Do not honor robots.txt (not recommended)")
    args = parser.parse_args()

    if args.delay < 0:
        parser.error("--delay must be >= 0")

    Scraper(args).run([normalize_url(u) for u in args.start_urls])


if __name__ == "__main__":
    main()
