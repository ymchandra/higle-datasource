"""Longer plain-text ``extract`` (Wikipedia lead text) for every item that links to a Wikipedia article.

Source: the English Wikipedia TextExtracts API (``prop=extracts&exintro&explaintext``, 20 titles per request).
That text is Wikipedia content under CC BY-SA 4.0 (credited in the day file's ``attribution``/``sources``;
``source_url`` links to the article). It is shortened to complete sentences (at most ``max_paragraphs`` paragraphs,
``max_chars`` characters, paragraphs separated by a blank line) and only added when it says something the item
``summary`` does not.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any, Callable, Iterable

from rapidfuzz import fuzz

from adapters.base_adapter import normalize_title, strip_html
from http_client import FetchError, RateLimitedError, get_json

log = logging.getLogger(__name__)

API_URL = "https://en.wikipedia.org/w/api.php"
BATCH_SIZE = 20  # exlimit maximum for intro extracts
DEFAULTS: dict[str, Any] = {"max_chars": 1400, "max_paragraphs": 3, "min_chars": 40, "extract_delay_sec": 1.0}
MAX_SIMILARITY = 85  # rapidfuzz ratio (not token_set_ratio: a subset would score 100)

_BOUNDARY = re.compile(r"(?<=[.!?])[\"')\]”’]*\s+(?=[\"'(“‘]*[A-Z0-9])")
_ABBREVIATIONS = {
    "mr", "mrs", "ms", "dr", "st", "jr", "sr", "vs", "no", "c", "ca", "approx", "inc", "ltd", "co", "mt", "gen",
    "col", "capt", "lt", "sgt", "rev", "hon", "prof", "fig", "vol", "u.s", "u.k", "e.g", "i.e", "etc", "al", "b", "d", "r",
}
_PARENTHETICAL = re.compile(r"\s*\(([^()]*)\)")
_PRONUNCIATION = re.compile(r"[ˈˌəɪʊɛɔɑæʃʒθðŋːɒʌɜɐ]|/[^/\s][^/]*/|\blisten\b|\bIPA\b|\bpronounced\b", re.IGNORECASE)
_TERMINAL = ('.', '!', '?', '."', '.”', '.’', '.)', ".'")


def _drop_pronunciation(match: re.Match[str]) -> str:
    """Remove pronunciation/audio notes from a parenthetical, keeping dates or other parts such as '(born 1952)'."""
    kept = [part.strip() for part in match.group(1).split(";") if part.strip() and not _PRONUNCIATION.search(part)]
    return f" ({'; '.join(kept)})" if kept else ""


def split_sentences(text: str) -> list[str]:
    """Sentence split that does not break after common abbreviations or single initials ('J. R. R. Tolkien')."""
    sentences: list[str] = []
    start = 0
    for match in _BOUNDARY.finditer(text):
        head = text[start : match.start()]
        last_word = head.rsplit(" ", 1)[-1].rstrip(".!?\"')]”’").lower()
        if text[match.start() - 1] == "." and (last_word in _ABBREVIATIONS or (len(last_word) == 1 and last_word.isalpha())):
            continue
        sentences.append(text[start : match.end()].strip())
        start = match.end()
    rest = text[start:].strip()
    if rest:
        sentences.append(rest)
    return sentences


def clean_extract(raw: Any, *, max_chars: int = 1400, max_paragraphs: int = 3, min_chars: int = 40) -> str | None:
    """Complete sentences only: up to ``max_paragraphs`` paragraphs (joined by a blank line) within ``max_chars``.

    None when nothing usable is left (empty, list-like intro, or the first sentence alone is too long).
    """
    if not isinstance(raw, str):
        return None
    paragraphs: list[str] = []
    total = 0
    for block in re.split(r"\n+", raw):
        text = _PARENTHETICAL.sub(_drop_pronunciation, strip_html(block))
        text = re.sub(r"\[(?:\d+|[a-z]|citation needed)\]", "", text)
        text = re.sub(r"\s+", " ", text).replace("<", "").replace(">", "").replace(" ,", ",").strip()
        if not text:
            continue
        if len(paragraphs) >= max_paragraphs:
            break
        kept: list[str] = []
        used = total + (2 if paragraphs else 0)
        complete = True
        for sentence in split_sentences(text):
            if not sentence.endswith(_TERMINAL):
                complete = False
                break
            if used + len(sentence) + (1 if kept else 0) > max_chars:
                complete = False
                break
            used += len(sentence) + (1 if kept else 0)
            kept.append(sentence)
        if kept:
            paragraphs.append(" ".join(kept))
            total = used
        if not complete or not kept:
            break
    result = "\n\n".join(paragraphs)
    if len(result) < min_chars or re.search(r"(?:may|can) (?:also )?(?:refer|mean)\b|:\s*$", result.split("\n")[0]):
        return None
    return result


def adds_information(extract: str, summary: str) -> bool:
    """False when the extract just repeats (or is contained in) the item summary."""
    e, s = normalize_title(extract), normalize_title(summary)
    if not e:
        return False
    if e in s or (s in e and len(s) >= 0.8 * len(e)):
        return False
    return fuzz.ratio(e, s) < MAX_SIMILARITY


def select_top(items: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """The ``limit`` most popular items (ties broken by id so the choice is deterministic)."""
    ranked = [i for i in items if i.get("popularity") is not None]
    ranked.sort(key=lambda i: (-i["popularity"], i["id"]))
    return ranked[:limit]


class ExtractFetcher:
    """Fetches and memoises article intros in batches; failures return None and stop the run only on HTTP 429."""

    def __init__(
        self,
        *,
        user_agent: str,
        settings: dict[str, Any] | None = None,
        fetch: Callable[..., Any] = get_json,
        sleep: Callable[[float], None] = time.sleep,
        delay_sec: float | None = None,
        offline: bool = False,
    ):
        self.user_agent = user_agent
        self.settings = {**DEFAULTS, **(settings or {})}
        self._fetch = fetch
        self._sleep = sleep
        self.delay_sec = self.settings["extract_delay_sec"] if delay_sec is None else delay_sec
        self.disabled = offline
        self._memo: dict[str, str | None] = {}

    def forget(self) -> None:
        self._memo.clear()

    def _batch(self, titles: list[str]) -> dict[str, str | None]:
        payload = self._fetch(
            API_URL,
            user_agent=self.user_agent,
            params={
                "action": "query", "format": "json", "formatversion": 2, "prop": "extracts|pageprops",
                "ppprop": "disambiguation", "exintro": 1, "explaintext": 1, "exlimit": BATCH_SIZE, "redirects": 1,
                "titles": "|".join(t.replace("_", " ") for t in titles),
            },
        )
        query = payload["query"]
        hops = {e["from"]: e["to"] for e in (query.get("normalized") or []) + (query.get("redirects") or [])}
        pages = {p["title"]: p for p in query.get("pages", [])}
        out: dict[str, str | None] = {}
        for title in titles:
            name = title.replace("_", " ")
            for _ in range(5):
                if hops.get(name, name) != name:
                    name = hops[name]
                else:
                    break
            page = pages.get(name) or {}
            extract = None
            if page.get("extract") and "disambiguation" not in (page.get("pageprops") or {}):
                extract = clean_extract(
                    page["extract"],
                    max_chars=self.settings["max_chars"],
                    max_paragraphs=self.settings["max_paragraphs"],
                    min_chars=self.settings["min_chars"],
                )
            out[title] = extract
        return out

    def fetch_many(self, titles: Iterable[str]) -> dict[str, str | None]:
        """{title: extract or None}. Titles that could not be fetched are left out of the memo and retried next time."""
        wanted = list(dict.fromkeys(t for t in titles if t))
        todo = [t for t in wanted if t not in self._memo]
        for start in range(0, len(todo), BATCH_SIZE):
            if self.disabled:
                break
            batch = todo[start : start + BATCH_SIZE]
            try:
                self._memo.update(self._batch(batch))
            except RateLimitedError as exc:
                log.warning("extracts: %s; stopping lookups for this run", exc)
                self.disabled = True
            except (FetchError, KeyError, TypeError, ValueError, AttributeError) as exc:
                log.warning("extracts: could not fetch %d intros: %s", len(batch), exc)
            finally:
                self._sleep(self.delay_sec)
        return {t: self._memo.get(t) for t in wanted}
