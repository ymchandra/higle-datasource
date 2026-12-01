import json
from datetime import date

import pytest

import extracts
import pipeline
import popularity as pop
import validate_data
from conftest import ROOT
from http_client import FetchError, RateLimitedError

TODAY = date(2026, 12, 1)
UA = "Test/1.0 (https://github.com/ymchandra/higle-datasource; test@example.org)"

QIDS = {"Doctor Who": "Q34316", "World War II": "Q362", "Obscure Town": "Q1"}
SITELINKS = {"Q34316": 100, "Q362": 300, "Q1": 3}
VIEWS = {"Doctor_Who": 160000, "World_War_II": 600000, "Obscure_Town": 120}
DOCTOR_WHO = (
    "Doctor Who is a British science fiction television series broadcast by the BBC since 1963. "
    "The series depicts the adventures of a Time Lord called the Doctor.\n"
    "Many actors have played the role. The show has a large cult following. "
    + "It has won many awards and inspired spin-offs, books and audio dramas. " * 20
)
INTROS = {
    "Doctor Who": {"extract": DOCTOR_WHO},
    "World War II": {"extract": "World War II was a global conflict between two coalitions. It lasted from 1939 to 1945."},
    "Obscure Town": {"extract": "Obscure Town may refer to:\n\nObscure Town, Ohio", "pageprops": {"disambiguation": ""}},
}


class FakeWeb:
    def __init__(self):
        self.calls = []
        self.extract_calls = []

    def __call__(self, url, *, user_agent, params=None):
        self.calls.append(url)
        assert user_agent == UA
        if "en.wikipedia.org/w/api.php" in url:
            titles = params["titles"].split("|")
            pages, redirects = [], []
            if params.get("prop") == "extracts|pageprops":
                self.extract_calls.append(titles)
                pages = [{"title": t.replace("_", " "), **INTROS.get(t.replace("_", " "), {"missing": True})} for t in titles]
                return {"query": {"normalized": [{"from": t, "to": t.replace("_", " ")} for t in titles if "_" in t], "pages": pages}}
            for t in titles:
                if t == "WWII":
                    redirects.append({"from": "WWII", "to": "World War II"})
                    t = "World War II"
                if t in QIDS:
                    pages.append({"title": t, "pageprops": {"wikibase_item": QIDS[t]}})
                else:
                    pages.append({"title": t, "missing": True})
            return {"query": {"redirects": redirects, "pages": pages}}
        if "wikidata.org" in url:
            ids = params["ids"].split("|")
            return {"entities": {i: {"sitelinks": {**{f"lang{n}wiki": {} for n in range(SITELINKS[i])}, "commonswiki": {}}} for i in ids}}
        if "pageviews" in url:
            title = url.split("/user/")[1].split("/monthly")[0]
            if title not in VIEWS:
                raise FetchError(f"HTTP 404 for {url}")
            return {"items": [{"views": VIEWS[title] * 12}]}
        raise AssertionError(url)


@pytest.fixture
def store(tmp_path):
    web = FakeWeb()
    s = pop.PopularityStore(tmp_path / "cache" / "popularity.json", user_agent=UA, fetch=web, sleep=lambda _: None, today=TODAY,
                            settings={"workers": 1, "window_months": 12, "views_source": "api"})
    s.web = web
    return s


# ---- helpers ---------------------------------------------------------------
def test_article_title_ignores_date_pages_and_namespaces():
    assert pop.article_title("https://en.wikipedia.org/wiki/Doctor_Who") == "Doctor_Who"
    assert pop.article_title("https://en.wikipedia.org/wiki/Mari,_Syria") == "Mari,_Syria"
    assert pop.article_title("https://en.wikipedia.org/wiki/Caf%C3%A9") == "Café"
    assert pop.article_title("https://en.wikipedia.org/wiki/Mission:_Impossible") == "Mission:_Impossible"
    for url in ("https://en.wikipedia.org/wiki/November_23", "https://en.wikipedia.org/wiki/File:X.jpg", "https://example.org/wiki/X", None):
        assert pop.article_title(url) is None


def test_window_is_the_last_complete_months():
    assert pop.window(date(2026, 12, 1), 12) == ("2025120100", "2026113000")
    assert pop.window(date(2027, 1, 15), 12) == ("2026010100", "2026123100")


def test_percentile_is_monotonic_and_clamped():
    bp = pop.quantile_breakpoints(list(range(1, 1001)))
    assert len(bp) == 101 and bp[0] == 1 and bp[-1] == 1000
    assert pop.percentile(0, bp) == 0 and pop.percentile(10**9, bp) == 100
    assert pop.percentile(500, bp) < pop.percentile(900, bp)


# ---- store -----------------------------------------------------------------
def test_ensure_resolves_redirects_counts_language_editions_and_caches(store):
    assert store.ensure(["Doctor_Who", "WWII", "Obscure_Town", "Nope_Page"]) == 4
    assert store.articles["Doctor_Who"] == {"q": "Q34316", "s": 100, "v": 160000}  # commonswiki is not a language edition
    assert store.articles["WWII"]["t"] == "World_War_II" and store.articles["WWII"]["v"] == 600000
    assert store.articles["Nope_Page"] == {"m": 1}
    assert store.score("Nope_Page") is None and store.score("unknown") is None
    assert store.canonical("WWII") == "World_War_II"

    calls = len(store.web.calls)
    assert store.ensure(["Doctor_Who", "WWII"]) == 0 and len(store.web.calls) == calls  # cached: no network


def test_score_uses_frozen_breakpoints_so_new_articles_do_not_move_it(store):
    store.ensure(["Doctor_Who", "World_War_II", "Obscure_Town"])
    store.rebuild_breakpoints()
    before = {t: store.score(t) for t in ("Doctor_Who", "World_War_II", "Obscure_Town")}
    assert before["World_War_II"] > before["Doctor_Who"] > before["Obscure_Town"]
    assert all(0 <= v <= 100 for v in before.values())

    store.articles["Brand_New"] = {"s": 500, "v": 10**7}
    assert {t: store.score(t) for t in before} == before


def test_cache_round_trip_is_deterministic(store, tmp_path):
    store.ensure(["World_War_II", "Doctor_Who", "Nope_Page"])
    store.save()
    first = store.path.read_text()
    reloaded = pop.PopularityStore(store.path, user_agent=UA, fetch=store.web, today=date(2027, 5, 5), offline=True)
    reloaded.dirty = True
    reloaded.save()
    assert store.path.read_text() == first
    data = json.loads(first)
    assert list(data["articles"]) == sorted(data["articles"]) and len(data["breakpoints"]["views"]) == 101
    assert reloaded.score("Doctor_Who") == store.score("Doctor_Who")


def test_rate_limit_stops_lookups_and_caches_nothing(tmp_path):
    def limited(url, *, user_agent, params=None):
        raise RateLimitedError("HTTP 429")

    s = pop.PopularityStore(tmp_path / "p.json", user_agent=UA, fetch=limited, sleep=lambda _: None, today=TODAY)
    assert s.ensure(["Doctor_Who"]) == 0 and s.disabled and not s.articles
    assert s.ensure(["Other"]) == 0


def test_refresh_drops_unused_articles_and_rebuilds_breakpoints(store):
    store.ensure(["Doctor_Who", "Obscure_Town"])
    store.refresh(["Doctor_Who", "World_War_II"])
    assert set(store.articles) == {"Doctor_Who", "World_War_II"}
    assert store.meta["refreshed"] == "2026-12-01" and store.meta["window"] == ["2025120100", "2026113000"]


# ---- extracts --------------------------------------------------------------
def test_clean_extract_keeps_whole_sentences_in_paragraphs_up_to_the_limits():
    out = extracts.clean_extract(DOCTOR_WHO)
    assert len(out) <= 1400 and out.endswith(".") and out.count("\n\n") == 1
    assert out.startswith("Doctor Who is a British science fiction television series broadcast by the BBC since 1963.")
    first, second = out.split("\n\n")
    assert first.endswith("called the Doctor.") and second.startswith("Many actors have played the role.")
    assert len(extracts.clean_extract(DOCTOR_WHO, max_chars=300)) <= 300
    assert extracts.clean_extract(DOCTOR_WHO, max_paragraphs=1) == first
    assert extracts.clean_extract("<p>Hello <b>there</b> friend, this is fine and long enough.</p>") == "Hello there friend, this is fine and long enough."
    assert extracts.clean_extract("") is None and extracts.clean_extract(None) is None


def test_clean_extract_never_cuts_mid_sentence():
    assert extracts.clean_extract("word " * 400) is None  # one endless unterminated sentence
    text = "A short first sentence that is complete. Long " + "long " * 100 + "second sentence ends here."
    assert extracts.clean_extract(text, max_chars=200) == "A short first sentence that is complete."
    assert extracts.clean_extract("This is a complete sentence that is long enough. And this one trails off without an end") == "This is a complete sentence that is long enough."


def test_clean_extract_drops_pronunciations_and_lists():
    text = "Vladimir Putin (/ˈpuːtɪn/; born 7 October 1952) is a Russian politician. He (listen) leads. See [1] refs."
    out = extracts.clean_extract(text)
    assert out == "Vladimir Putin (born 7 October 1952) is a Russian politician. He leads. See refs."
    assert extracts.clean_extract("Mercury may refer to:\n\nMercury (planet)\nMercury (element)") is None


def test_sentence_split_ignores_abbreviations_and_initials():
    parts = extracts.split_sentences("J. R. R. Tolkien wrote it. St. Paul is a city. Dr. Who is a show.")
    assert parts == ["J. R. R. Tolkien wrote it.", "St. Paul is a city.", "Dr. Who is a show."]


def test_adds_information_rejects_repeats():
    long = "Doctor Who is a British science fiction television series broadcast by the BBC since 1963."
    assert not extracts.adds_information(long, "Doctor Who is a British science fiction television series broadcast by the BBC.")
    assert not extracts.adds_information(long, long)
    assert extracts.adds_information(long, "The first episode is broadcast.")


def test_fetcher_batches_skips_disambiguation_and_memoises():
    web = FakeWeb()
    fetcher = extracts.ExtractFetcher(user_agent=UA, fetch=web, sleep=lambda _: None)
    out = fetcher.fetch_many(["Doctor_Who", "Obscure_Town", "Missing", "Doctor_Who"])
    assert out["Doctor_Who"].startswith("Doctor Who is") and out["Obscure_Town"] is None and out["Missing"] is None
    assert len(web.extract_calls) == 1  # one batched request
    fetcher.fetch_many(["Doctor_Who", "Missing"])
    assert len(web.extract_calls) == 1
    many = [f"Title {n}" for n in range(45)]
    fetcher.fetch_many(many)
    assert [len(c) for c in web.extract_calls[1:]] == [20, 20, 5]


def test_fetcher_stops_on_rate_limit_and_retries_failures_later():
    class Limited:
        calls = 0

        def __call__(self, *a, **k):
            self.calls += 1
            raise RateLimitedError("HTTP 429")

    web = Limited()
    fetcher = extracts.ExtractFetcher(user_agent=UA, fetch=web, sleep=lambda _: None)
    assert fetcher.fetch_many([f"T{n}" for n in range(60)]) == {f"T{n}": None for n in range(60)}
    assert web.calls == 1 and fetcher.disabled


def test_select_top_is_deterministic_and_skips_unscored():
    items = [
        {"id": "b", "popularity": 50, "category": "events"},
        {"id": "a", "popularity": 50, "category": "births"},
        {"id": "h", "popularity": 99, "category": "holidays"},
        {"id": "n", "popularity": None, "category": "events"},
        {"id": "z", "popularity": 80, "category": "deaths"},
    ]
    assert [i["id"] for i in extracts.select_top(items, 3)] == ["h", "z", "a"]


# ---- pipeline integration ---------------------------------------------------
def event_item(item_id, title, url, category="events", summary="Something happened."):
    return {"id": item_id, "year": 1963, "year_display": "1963", "category": category, "title": title, "summary": summary,
            "image_url": None, "image_credit": None, "source_url": url, "is_featured": False, "providers": ["wikimedia"]}


@pytest.fixture
def enriching(tmp_path, store):
    p = pipeline.build_pipeline(ROOT, data_dir=tmp_path, resolve_images=False)
    p.popularity = store
    p.extractor = extracts.ExtractFetcher(user_agent=UA, fetch=store.web, sleep=lambda _: None)
    p.enrichment = {}
    store.ensure(["Doctor_Who", "World_War_II", "Obscure_Town"])
    store.rebuild_breakpoints()
    return p


def test_enrich_items_sets_popularity_and_extracts_for_every_resolvable_item(enriching):
    items = [
        event_item("11-23-1963-aaaaaaaa", "Who", "https://en.wikipedia.org/wiki/Doctor_Who"),
        event_item("11-23-1939-bbbbbbbb", "War", "https://en.wikipedia.org/wiki/World_War_II"),
        event_item("11-23-1900-cccccccc", "Town", "https://en.wikipedia.org/wiki/Obscure_Town"),
        event_item("11-23-1800-dddddddd", "Day", "https://en.wikipedia.org/wiki/November_23"),
        event_item("11-23-1700-eeeeeeee", "Holiday", "https://en.wikipedia.org/wiki/Doctor_Who", category="holidays"),
    ]
    enriching.enrich_items(items, [])
    by_id = {i["id"][6:10]: i for i in items}
    assert by_id["1939"]["popularity"] > by_id["1963"]["popularity"] > by_id["1900"]["popularity"]
    assert by_id["1800"]["popularity"] is None  # date article: not resolvable
    assert [bool(i.get("extract")) for i in items] == [True, True, False, False, True]  # disambiguation and date article: none
    assert by_id["1963"]["extract"].startswith("Doctor Who is")

    doc = enriching.assemble(11, 23, ["wikimedia"], items, [])
    assert "popularity" not in doc["items"][3] and "extract" not in doc["items"][3]
    assert doc["items"][0]["popularity"] == by_id["1963"]["popularity"]


def test_enrich_items_reuses_previous_extracts_and_popularity_without_network(enriching):
    item = event_item("11-23-1963-aaaaaaaa", "Who", "https://en.wikipedia.org/wiki/Doctor_Who")
    previous = {**item, "popularity": 42, "extract": "Kept extract text from the previous file, long enough to matter here."}
    web_calls = len(enriching.popularity.web.calls)
    enriching.enrich_items([item], [previous])
    assert item["extract"] == previous["extract"]
    assert len(enriching.popularity.web.calls) == web_calls

    enriching.popularity.disabled = True  # unknown article while offline: previous score is kept
    new = event_item("11-23-1963-ffffffff", "New", "https://en.wikipedia.org/wiki/Brand_New_Article")
    enriching.enrich_items([new], [{**new, "popularity": 77}])
    assert new["popularity"] == 77


def test_popularity_day_enriches_an_existing_file_and_is_idempotent(enriching, tmp_path):
    items = [event_item("11-23-1963-aaaaaaaa", "Who", "https://en.wikipedia.org/wiki/Doctor_Who")]
    pipeline.write_json(tmp_path / "11-23.json", enriching.assemble(11, 23, ["wikimedia"], items, []))
    assert enriching.popularity_day(11, 23) == "popularity-updated"
    doc = json.loads((tmp_path / "11-23.json").read_text())
    assert 0 < doc["items"][0]["popularity"] <= 100 and doc["items"][0]["extract"].startswith("Doctor Who is")
    assert list(enriching.schema_validator.iter_errors(doc)) == []
    assert enriching.popularity_day(11, 23) == "unchanged"
    assert enriching.popularity_day(1, 1) == "popularity-skipped-no-file"


# ---- validator / schema ----------------------------------------------------
def test_schema_and_validator_enforce_extract_rules(enriching):
    base = {
        "date": "11-23", "display_date": "November 23", "last_updated": "2026-11-23T00:00:00Z", "sources_used": ["wikimedia"],
        "items": [event_item("11-23-1963-aaaaaaaa", "Who", "https://en.wikipedia.org/wiki/Doctor_Who")],
    }
    validator = enriching.schema_validator
    good = json.loads(json.dumps(base))
    good["items"][0].update(popularity=50, extract="Plain text. More plain text.")
    assert not list(validator.iter_errors(good))
    for field, value in (("popularity", 101), ("popularity", -1), ("popularity", 1.5), ("extract", "x" * 1501), ("extract", "<b>html</b>")):
        bad = json.loads(json.dumps(good))
        bad["items"][0][field] = value
        assert list(validator.iter_errors(bad)), (field, value)

    good["items"][0]["extract"] = good["items"][0]["summary"]
    assert any("extract equals summary" in e for e in validate_data.validate_enrichment(good))
    del good["items"][0]["popularity"]
    assert any("without popularity" in e for e in validate_data.validate_enrichment(good))


# ---- offline bundle ----------------------------------------------------------
def test_export_bundle_trims_extracts_to_the_most_popular_items(tmp_path):
    import zipfile

    import export_bundle

    items = [
        {**event_item(f"11-23-19{n:02d}-aaaaaaaa", "T", "https://en.wikipedia.org/wiki/X"), "popularity": n, "extract": f"Text {n}."}
        for n in (10, 90, 50)
    ]
    day = {"date": "11-23", "display_date": "November 23", "last_updated": "x", "sources_used": [], "items": items}
    data = tmp_path / "data"
    data.mkdir()
    (data / "11-23.json").write_text(json.dumps(day))
    (data / "manifest.json").write_text(json.dumps({"days": {"11-23": {"extract_count": 3}}}))
    out = tmp_path / "bundle.zip"
    assert export_bundle.main(["--data-dir", str(data), "--output", str(out), "--top-extracts", "2"]) == 0
    with zipfile.ZipFile(out) as z:
        trimmed = json.loads(z.read("11-23.json"))
        manifest = json.loads(z.read("manifest.json"))
    assert [bool(i.get("extract")) for i in trimmed["items"]] == [False, True, True]
    assert manifest["days"]["11-23"]["extract_count"] == 2
    assert export_bundle.main(["--data-dir", str(data), "--output", str(out)]) == 0
    with zipfile.ZipFile(out) as z:
        assert all(i.get("extract") for i in json.loads(z.read("11-23.json"))["items"])


# ---- pageview dumps --------------------------------------------------------
def test_dump_reader_streams_only_the_english_wikipedia_block(monkeypatch):
    import bz2
    import pageview_dumps as dumps

    text = (
        b"de.wikipedia Doctor_Who 1 desktop 5 A5\n"
        b"en.wikipedia Doctor_Who 1 desktop 100 A100\n"
        b"en.wikipedia Doctor_Who 1 mobile-web 50 A50\n"
        b"en.wikipedia Other 2 desktop 7 A7\n"
        b"fr.wikipedia Doctor_Who 1 desktop 9 A9\n"
    )

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def raise_for_status(self):
            pass

        def iter_content(self, size):
            yield bz2.compress(text)

    monkeypatch.setattr(dumps.requests, "get", lambda *a, **k: Response())
    assert dumps._read_month("https://x/m.bz2", frozenset({b"Doctor_Who"}), UA) == {"Doctor_Who": 150}


def test_average_monthly_views_counts_missing_months_as_zero():
    import pageview_dumps as dumps

    data = {"https://dumps.wikimedia.org/other/pageview_complete/monthly/2026/2026-09/pageviews-202609-user.bz2": {"A": 300},
            "https://dumps.wikimedia.org/other/pageview_complete/monthly/2026/2026-10/pageviews-202610-user.bz2": {"A": 100, "B": 40}}
    result = dumps.average_monthly_views(["A", "B", "C"], [(2026, 9), (2026, 10)], UA, reader=lambda url, wanted, ua: data[url])
    assert result == {"A": 200, "B": 20, "C": 0}


def test_refresh_uses_dump_views_and_moves_the_window(tmp_path):
    web = FakeWeb()
    seen = {}

    def loader(titles, months, ua):
        seen["titles"], seen["months"] = set(titles), months
        return {"Doctor_Who": 4200, "World_War_II": 9000}

    s = pop.PopularityStore(tmp_path / "p.json", user_agent=UA, fetch=web, sleep=lambda _: None, today=TODAY,
                            settings={"workers": 1, "window_months": 3, "views_source": "dumps"},
                            dump_loader=loader, dump_months_finder=lambda today, n, ua: [(2026, 8), (2026, 9), (2026, 10)])
    s.ensure(["Doctor_Who", "WWII", "Nope_Page"], refresh=True)
    assert seen["titles"] == {"Doctor_Who", "World_War_II"} and seen["months"] == [(2026, 8), (2026, 9), (2026, 10)]
    assert s.articles["Doctor_Who"]["v"] == 4200 and s.articles["WWII"]["v"] == 9000
    assert not any("/metrics/pageviews/" in c for c in web.calls)  # the REST API is not used
    assert s._window == ("2026080100", "2026103100")


def test_refresh_falls_back_to_the_api_when_dumps_fail(tmp_path):
    web = FakeWeb()

    def loader(*a):
        raise RuntimeError("down")

    s = pop.PopularityStore(tmp_path / "p.json", user_agent=UA, fetch=web, sleep=lambda _: None, today=TODAY,
                            settings={"workers": 1, "window_months": 3, "views_source": "dumps"},
                            dump_loader=loader, dump_months_finder=lambda today, n, ua: [(2026, 8), (2026, 9), (2026, 10)])
    s.ensure(["Doctor_Who"], refresh=True)
    assert s.articles["Doctor_Who"]["v"] > 0  # API fallback
