"""Article popularity (0-100) for every item, from public Wikimedia data.

Proxy for how well known a topic is on the web, combining for the item's English Wikipedia article

* the average monthly pageviews over the last 3 complete months (Wikimedia pageview dumps; REST API for articles added later, ``user`` agents), and
* the number of Wikipedia language editions that have the article (Wikidata sitelinks).

Both are turned into a percentile (0-100) against *frozen* breakpoints computed over every article in the dataset,
then blended (default 70 % pageviews, 30 % sitelinks) and rounded. Percentiles make scores comparable across days;
freezing the breakpoints and caching the raw numbers in ``cache/popularity.json`` makes the output deterministic:
a score only changes when the cache is refreshed (``pipeline.py --mode popularity --refresh``, monthly) so daily
runs never produce popularity jitter and do not need the network for already known articles.
"""

from __future__ import annotations

import bisect
import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import quote, unquote, urlparse

import pageview_dumps
from http_client import FetchError, RateLimitedError, get_json

log = logging.getLogger(__name__)

CACHE_VERSION = 1
BATCH_SIZE = 50
DEFAULT_SETTINGS: dict[str, Any] = {
    "enabled": True,
    "cache_path": "cache/popularity.json",
    "wikipedia_api_url": "https://en.wikipedia.org/w/api.php",
    "wikidata_api_url": "https://www.wikidata.org/w/api.php",
    "pageviews_url": (
        "https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/en.wikipedia/all-access/user/"
        "{title}/monthly/{start}/{end}"
    ),
    "window_months": 3,
    "weights": {"views": 0.7, "sitelinks": 0.3},
    "rate_limit_delay_sec": 1.0,
    "workers": 1,
    "views_source": "dumps",  # monthly refresh reads the pageview dumps; articles added later use the REST API
}

_ARTICLE_URL = re.compile(r"^https://en\.wikipedia\.org/wiki/([^?#]+)$")
_DATE_ARTICLE = re.compile(
    r"^(January|February|March|April|May|June|July|August|September|October|November|December)_\d{1,2}$"
)
# Wikidata sitelink keys ending in "wiki" that are not Wikipedia language editions.
_NOT_LANGUAGE_EDITIONS = {
    "commonswiki", "specieswiki", "metawiki", "wikidatawiki", "mediawikiwiki", "incubatorwiki", "outreachwiki",
    "foundationwiki", "strategywiki", "usabilitywiki", "wikimaniawiki", "sourceswiki", "nostalgiawiki", "labswiki",
}
_NAMESPACES = {"File", "Category", "Template", "Help", "Portal", "Special", "Talk", "User", "Draft", "Wikipedia"}
_LANGUAGE_EDITION = re.compile(r"^[a-z0-9_]+wiki$")


def article_title(source_url: str | None) -> str | None:
    """'https://en.wikipedia.org/wiki/Doctor_Who' -> 'Doctor_Who'. None for non-article links and date pages."""
    match = _ARTICLE_URL.match(source_url or "")
    if not match:
        return None
    title = unquote(match.group(1)).replace(" ", "_")
    namespace = title.split(":", 1)[0] if ":" in title else ""
    if "|" in title or _DATE_ARTICLE.match(title) or namespace in _NAMESPACES:
        return None
    return title


def count_language_editions(sitelinks: dict[str, Any]) -> int:
    return sum(1 for key in sitelinks if _LANGUAGE_EDITION.match(key) and key not in _NOT_LANGUAGE_EDITIONS)


def window(today: date, months: int) -> tuple[str, str]:
    """(start, end) timestamps for the last ``months`` complete calendar months, e.g. ('2025120100', '2026113000')."""
    index = today.year * 12 + today.month - 1  # months since year 0
    start_year, start_month = divmod(index - months, 12)
    end_year, end_month = divmod(index - 1, 12)
    start = date(start_year, start_month + 1, 1)
    next_first = date(end_year + (end_month + 1) // 12, (end_month + 1) % 12 + 1, 1)
    end = date.fromordinal(next_first.toordinal() - 1)
    return start.strftime("%Y%m%d00"), end.strftime("%Y%m%d00")


def quantile_breakpoints(values: list[int]) -> list[int]:
    """101 integer breakpoints (min ... max) of the sorted values; deterministic."""
    ordered = sorted(values)
    if not ordered:
        return [0] * 101
    return [ordered[(i * (len(ordered) - 1)) // 100] for i in range(101)]


def percentile(value: float, breakpoints: list[int]) -> float:
    """Percentile 0-100 of ``value`` against 101 breakpoints; ties get the middle of their range."""
    left = bisect.bisect_left(breakpoints, value)
    right = bisect.bisect_right(breakpoints, value)
    return max(0.0, min(100.0, (left + right - 1) / 2))


class PopularityStore:
    """Cache of per-article raw numbers plus frozen breakpoints; fetches missing articles on demand."""

    def __init__(
        self,
        path: Path,
        *,
        user_agent: str,
        settings: dict[str, Any] | None = None,
        fetch: Callable[..., Any] = get_json,
        sleep: Callable[[float], None] = time.sleep,
        today: date | None = None,
        offline: bool = False,
        dump_loader: Callable[..., dict[str, int]] = pageview_dumps.average_monthly_views,
        dump_months_finder: Callable[..., list[tuple[int, int]]] = pageview_dumps.available_months,
    ):
        self.dump_loader = dump_loader
        self.dump_months_finder = dump_months_finder
        self.path = Path(path)
        self.user_agent = user_agent
        self.settings = {**DEFAULT_SETTINGS, **(settings or {})}
        self._fetch = fetch
        self._sleep = sleep
        self.today = today or date.today()
        self.disabled = offline  # no network at all (also set after HTTP 429 exhausted its retries)
        self.articles: dict[str, dict[str, Any]] = {}
        self.breakpoints: dict[str, list[int]] = {}
        self.meta: dict[str, Any] = {}
        self.dirty = False
        self._window = window(self.today, self.settings["window_months"])
        self.load()

    # ---- persistence -------------------------------------------------------
    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.articles = dict(data.get("articles", {}))
            self.breakpoints = dict(data.get("breakpoints", {}))
            self.meta = {k: v for k, v in data.items() if k not in ("articles", "breakpoints")}
            if len(self.meta.get("window") or []) == 2:
                self._window = tuple(self.meta["window"])  # new articles use the same window as the cached ones
        except (OSError, ValueError, AttributeError):
            log.warning("%s is unreadable; starting with an empty popularity cache", self.path)

    def save(self) -> None:
        """Write the cache with one article per line and sorted keys so diffs stay small."""
        if not self.dirty:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        header = {"version": CACHE_VERSION, **{k: v for k, v in self.meta.items() if k != "version"}}
        header["breakpoints"] = self.breakpoints
        lines = [f"{json.dumps(k, ensure_ascii=False)}:{json.dumps(v, separators=(',', ':'), sort_keys=True)}"
                 for k, v in sorted(self.articles.items())]
        body = ",\n".join(lines)
        head = json.dumps(header, separators=(",", ":"), sort_keys=True, ensure_ascii=False)[:-1]
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(f'{head},"articles":{{\n{body}\n}}}}\n', encoding="utf-8")
        tmp.replace(self.path)
        self.dirty = False

    # ---- scoring -----------------------------------------------------------
    def known(self, title: str) -> bool:
        return title in self.articles

    def canonical(self, title: str) -> str:
        """The article title after redirects (``title`` itself when it is not a redirect or not cached)."""
        return self.articles.get(title, {}).get("t", title)

    def score(self, title: str | None) -> int | None:
        """0-100, or None when the article is unknown, missing or no breakpoints exist yet."""
        entry = self.articles.get(title or "")
        if not entry or entry.get("m") or not self.breakpoints:
            return None
        weights = self.settings["weights"]
        views = percentile(entry["v"], self.breakpoints["views"])
        links = percentile(entry["s"], self.breakpoints["sitelinks"])
        total = weights["views"] + weights["sitelinks"]
        return int((weights["views"] * views + weights["sitelinks"] * links) / total + 0.5)

    def rebuild_breakpoints(self) -> None:
        live = [e for e in self.articles.values() if not e.get("m")]
        self.breakpoints = {
            "views": quantile_breakpoints([e["v"] for e in live]),
            "sitelinks": quantile_breakpoints([e["s"] for e in live]),
        }
        self.meta.update({"refreshed": self.today.isoformat(), "window": list(self._window), "weights": self.settings["weights"]})
        self.dirty = True

    # ---- fetching ----------------------------------------------------------
    def _api(self, url: str, params: dict[str, Any]) -> Any:
        try:
            return self._fetch(url, user_agent=self.user_agent, params=params)
        finally:
            self._sleep(self.settings["rate_limit_delay_sec"])

    def _resolve_batch(self, titles: list[str]) -> dict[str, dict[str, Any]]:
        """{title: {"t": canonical title (redirects followed), "q": wikidata id} or {"m": 1} when the page is missing}."""
        payload = self._api(
            self.settings["wikipedia_api_url"],
            {
                "action": "query", "format": "json", "formatversion": 2, "prop": "pageprops",
                "ppprop": "wikibase_item", "redirects": 1, "titles": "|".join(t.replace("_", " ") for t in titles),
            },
        )
        query = payload["query"]
        hops: dict[str, str] = {}
        for entry in (query.get("normalized") or []) + (query.get("redirects") or []):
            hops[entry["from"]] = entry["to"]
        pages = {p["title"]: p for p in query.get("pages", [])}
        out: dict[str, dict[str, Any]] = {}
        for title in titles:
            name = title.replace("_", " ")
            for _ in range(5):  # normalisation then redirect chain
                if name in hops and hops[name] != name:
                    name = hops[name]
                else:
                    break
            page = pages.get(name)
            if not page or page.get("missing") or page.get("invalid"):
                out[title] = {"m": 1}
            else:
                qid = (page.get("pageprops") or {}).get("wikibase_item")
                entry = {"q": qid} if qid else {}
                if page["title"].replace(" ", "_") != title:
                    entry["t"] = page["title"].replace(" ", "_")
                out[title] = entry
        return out

    def _sitelinks(self, qids: list[str]) -> dict[str, int]:
        payload = self._api(
            self.settings["wikidata_api_url"],
            {"action": "wbgetentities", "format": "json", "props": "sitelinks", "ids": "|".join(qids)},
        )
        return {
            qid: count_language_editions((entity or {}).get("sitelinks") or {})
            for qid, entity in (payload.get("entities") or {}).items()
            if "missing" not in (entity or {})
        }

    def _monthly_views(self, title: str) -> int:
        """Average monthly pageviews over the window (months without data count as 0)."""
        start, end = self._window
        url = self.settings["pageviews_url"].format(title=quote(title, safe=""), start=start, end=end)
        try:
            payload = self._api(url, {})
        except RateLimitedError:
            raise
        except FetchError as exc:
            if "HTTP 404" in str(exc):  # no views recorded in the window
                return 0
            raise
        total = sum(int(item.get("views", 0)) for item in payload.get("items", []))
        return int(total / self.settings["window_months"] + 0.5)

    def dump_months(self) -> list[tuple[int, int]]:
        """Months to read from the dumps; also moves the window (used by the REST API fallback) onto them."""
        months = self.dump_months_finder(self.today, self.settings["window_months"], self.user_agent)
        if not months:
            return []
        (y0, m0), (y1, m1) = months[0], months[-1]
        last_day = date.fromordinal(date(y1 + m1 // 12, m1 % 12 + 1, 1).toordinal() - 1)
        self._window = (f"{y0}{m0:02d}0100", last_day.strftime("%Y%m%d00"))
        self.settings["window_months"] = len(months)
        return months

    def ensure(self, titles: Iterable[str], *, refresh: bool = False) -> int:
        """Fetch what is not cached yet (or everything when ``refresh``). Returns the number of articles updated.

        Failures leave the article uncached so a later run retries it; HTTP 429 (after retries) stops all fetching
        for the rest of the run.
        """
        wanted = [t for t in dict.fromkeys(titles) if t and (refresh or t not in self.articles)]
        if not wanted or self.disabled:
            return 0
        months: list[tuple[int, int]] = []
        if refresh:
            self._window = window(self.today, self.settings["window_months"])
            if self.settings.get("views_source") == "dumps":
                months = self.dump_months()
        log.info("popularity: fetching %d articles", len(wanted))
        updated = 0
        resolved: dict[str, dict[str, Any]] = {}
        for start in range(0, len(wanted), BATCH_SIZE):
            batch = wanted[start : start + BATCH_SIZE]
            try:
                resolved.update(self._resolve_batch(batch))
            except RateLimitedError as exc:
                log.warning("popularity: %s; stopping lookups for this run", exc)
                self.disabled = True
                break
            except (FetchError, KeyError, TypeError, ValueError) as exc:
                log.warning("popularity: could not resolve %d titles: %s", len(batch), exc)

        qids = sorted({e["q"] for e in resolved.values() if e.get("q")})
        links: dict[str, int] = {}
        for start in range(0, len(qids), BATCH_SIZE):
            if self.disabled:
                break
            try:
                links.update(self._sitelinks(qids[start : start + BATCH_SIZE]))
            except RateLimitedError as exc:
                log.warning("popularity: %s; stopping lookups for this run", exc)
                self.disabled = True
            except (FetchError, KeyError, TypeError, ValueError, AttributeError) as exc:
                log.warning("popularity: could not fetch sitelinks: %s", exc)

        live = [t for t, e in resolved.items() if not e.get("m")]
        dump_views: dict[str, int] | None = None
        if months and live:
            try:
                dump_views = self.dump_loader({resolved[t].get("t", t) for t in live}, months, self.user_agent)
            except Exception as exc:  # noqa: BLE001 - any failure falls back to the REST API
                log.warning("popularity: pageview dumps unavailable (%s); using the REST API", exc)

        def views_for(title: str) -> tuple[str, int | None]:
            entry = resolved[title]
            if dump_views is not None:
                return title, dump_views.get(entry.get("t", title), 0)
            if self.disabled:
                return title, None
            try:
                return title, self._monthly_views(entry.get("t", title))
            except RateLimitedError as exc:
                log.warning("popularity: %s; stopping lookups for this run", exc)
                self.disabled = True
            except (FetchError, KeyError, TypeError, ValueError, AttributeError) as exc:
                log.warning("popularity: no pageviews for %s: %s", title, exc)
            return title, None

        with ThreadPoolExecutor(max_workers=max(1, self.settings["workers"])) as pool:
            views = dict(pool.map(views_for, live))

        for title, entry in resolved.items():
            if entry.get("m"):
                self.articles[title] = {"m": 1}
            elif views.get(title) is not None and (not entry.get("q") or entry["q"] in links):
                self.articles[title] = {**entry, "s": links.get(entry.get("q"), 0), "v": views[title]}
            else:
                continue  # incomplete: retry next time
            updated += 1
        if updated:
            self.dirty = True
            if not self.breakpoints:
                self.rebuild_breakpoints()
        return updated

    def refresh(self, titles: Iterable[str]) -> int:
        """Refetch the given articles (failures keep their old numbers), drop unused ones, recompute breakpoints."""
        titles = list(dict.fromkeys(titles))
        updated = self.ensure(titles, refresh=True)
        if updated < len(titles):
            log.warning("popularity: refreshed %d of %d articles; the rest keep their previous numbers", updated, len(titles))
        keep = set(titles)
        self.articles = {t: e for t, e in self.articles.items() if t in keep}
        self.rebuild_breakpoints()
        return updated
