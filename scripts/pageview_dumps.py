"""Monthly English Wikipedia pageviews from the Wikimedia ``pageview_complete`` dumps (public statistics, CC0).

The per-article REST API throttles aggressively (HTTP 429 after a handful of uncached requests), so the monthly
refresh of ~26,000 articles reads the dump files instead: one sequential download per month, stream-decompressed,
reading only the ``en.wikipedia`` block (the file is sorted by project) and keeping only the wanted titles.
"""

from __future__ import annotations

import bz2
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Iterable

import requests

log = logging.getLogger(__name__)

DUMP_URL = "https://dumps.wikimedia.org/other/pageview_complete/monthly/{year}/{year}-{month:02d}/pageviews-{year}{month:02d}-user.bz2"
PROJECT = b"en.wikipedia"
CHUNK = 1 << 20
ATTEMPTS = 3


def month_url(year: int, month: int) -> str:
    return DUMP_URL.format(year=year, month=month)


def available_months(today, count: int, user_agent: str, head=requests.head) -> list[tuple[int, int]]:
    """The ``count`` most recent complete months whose dump exists (a month is published a few weeks after it ends)."""
    found: list[tuple[int, int]] = []
    index = today.year * 12 + today.month - 1
    for back in range(1, count + 4):
        year, month0 = divmod(index - back, 12)
        month = month0 + 1
        try:
            ok = head(month_url(year, month), headers={"User-Agent": user_agent}, timeout=30, allow_redirects=True).status_code == 200
        except requests.RequestException:
            ok = False
        if ok:
            found.append((year, month))
        if len(found) == count:
            break
    return sorted(found)


def _read_month(url: str, wanted: frozenset[bytes], user_agent: str) -> dict[str, int]:
    totals: dict[bytes, int] = {}
    seen_project = False
    started = time.monotonic()
    downloaded = 0
    with requests.get(url, headers={"User-Agent": user_agent}, stream=True, timeout=60) as response:
        response.raise_for_status()
        decoder = bz2.BZ2Decompressor()
        tail = b""
        for chunk in response.iter_content(CHUNK):
            downloaded += len(chunk)
            data = tail + decoder.decompress(chunk)
            lines = data.split(b"\n")
            tail = lines.pop()
            for line in lines:
                parts = line.split(b" ", 4)
                if parts[0] == PROJECT:
                    seen_project = True
                    title = parts[1]
                    if title in wanted and len(parts) > 4:
                        try:
                            totals[title] = totals.get(title, 0) + int(parts[4].split(b" ", 1)[0])
                        except ValueError:
                            pass
                elif seen_project:
                    return {t.decode("utf-8"): n for t, n in totals.items()}  # sorted file: the block is over
            if decoder.eof:
                break
            if downloaded // (500 << 20) != (downloaded - len(chunk)) // (500 << 20):
                log.info("pageview dump %s: %d MB read, %d s", url.rsplit("/", 1)[1], downloaded >> 20, time.monotonic() - started)
    return {t.decode("utf-8"): n for t, n in totals.items()}


def read_month(url: str, wanted: frozenset[bytes], user_agent: str) -> dict[str, int]:
    for attempt in range(1, ATTEMPTS + 1):
        try:
            return _read_month(url, wanted, user_agent)
        except (requests.RequestException, OSError, EOFError, ValueError) as exc:
            log.warning("pageview dump %s failed (attempt %d/%d): %s", url.rsplit("/", 1)[1], attempt, ATTEMPTS, exc)
            time.sleep(5 * attempt)
    raise RuntimeError(f"could not read {url}")


def average_monthly_views(
    titles: Iterable[str], months: list[tuple[int, int]], user_agent: str, reader=read_month
) -> dict[str, int]:
    """{title: average monthly views over ``months``}; titles absent from a month count as 0 views for it."""
    wanted = frozenset(t.encode("utf-8") for t in titles)
    if not months:
        return {}
    with ThreadPoolExecutor(max_workers=len(months)) as pool:
        per_month = list(pool.map(lambda ym: reader(month_url(*ym), wanted, user_agent), months))
    return {
        title.decode("utf-8"): int(sum(m.get(title.decode("utf-8"), 0) for m in per_month) / len(months) + 0.5)
        for title in wanted
    }
