"""Social enrichment v4 (Dec 2026): threads_page, TMDB TikTok/YouTube ids,
exact Wikidata lookup by IMDb id, and Talent / Video Game gap-fill from TMDB,
official websites and cross-platform confirmation. All network is mocked."""
import unittest
from unittest import mock

import metadata_fetcher as mf
import source_pages as sp


def _claim(v):
    return {"mainsnak": {"snaktype": "value", "datavalue": {"value": v}}}


def _ent(label, p31=("Q5",), enwiki=None, **props):
    claims = {"P31": [_claim({"id": q}) for q in p31]}
    for p, vals in props.items():
        claims[p] = [_claim(v) for v in (vals if isinstance(vals, list) else [vals])]
    ent = {"labels": {"en": {"value": label}}, "aliases": {}, "claims": claims,
           "sitelinks": {}}
    if enwiki:
        ent["sitelinks"]["enwiki"] = {"title": enwiki}
    return ent


class Base(unittest.TestCase):
    def setUp(self):
        self._saved = (mf.VALIDATE_URLS, mf.SOCIAL_ENRICH_V4, mf.THREADS_FROM_INSTAGRAM,
                       mf.SOCIAL_GUESSING, mf.SOCIAL_DISCOVERY, mf.TMDB_API_KEY)
        mf.VALIDATE_URLS = mf.SOCIAL_ENRICH_V4 = mf.THREADS_FROM_INSTAGRAM = True
        mf.SOCIAL_GUESSING = mf.SOCIAL_DISCOVERY = True
        mf._PROBE_CACHE.clear()
        mf._INFO_CACHE.clear()

    def tearDown(self):
        (mf.VALIDATE_URLS, mf.SOCIAL_ENRICH_V4, mf.THREADS_FROM_INSTAGRAM,
         mf.SOCIAL_GUESSING, mf.SOCIAL_DISCOVERY, mf.TMDB_API_KEY) = self._saved
        mf._PROBE_CACHE.clear()


class YouTubeLinkExtraction(unittest.TestCase):
    def test_handle_and_channel_id_links_are_extracted(self):
        text = ("Subscribe: https://www.youtube.com/@DuneMovie and "
                "youtube.com/channel/UC1234567890abcdefghijAB watch?v=x "
                "https://www.youtube.com/watch?v=abc")
        links = sp.extract_social_links(text)
        self.assertEqual(links["youtube"],
                         ["@DuneMovie", "channel/UC1234567890abcdefghijAB"])

    def test_title_filter_keeps_own_channel_drops_studio(self):
        links = {"youtube": ["@WarnerBrosPictures", "@DuneMovie"]}
        self.assertEqual(sp.pick_title_handles(links, "Dune", 2026)["youtube"], "@DuneMovie")


class ThreadsHelpers(Base):
    def test_threads_value_normalises(self):
        self.assertEqual(mf._threads_value("https://www.threads.net/@DuneMovie"), "dunemovie")
        self.assertEqual(mf._threads_value("@netflix"), "netflix")
        self.assertEqual(mf._threads_value("threads.com/@a.b_c?x=1"), "a.b_c")

    def test_probe_threads(self):
        live = '<meta property="og:title" content="Dune (@dunemovie) &#x2022; Threads" />'
        with mock.patch.object(mf, "_fetch", return_value=(200, live)):
            self.assertEqual(mf._probe_threads("dunemovie"), (True, "Dune"))
        # real Threads markup (Dec 2026): the @ is HTML-encoded in og:title
        real = ('<meta property="og:title" content="Netflix US (&#064;netflix) '
                '&#x2022; Threads, say more" />')
        with mock.patch.object(mf, "_fetch", return_value=(200, real)):
            self.assertEqual(mf._probe_threads("netflix"), (True, "Netflix US"))
        # a non-existent user gets the logged-out shell -> unknown, never shipped
        with mock.patch.object(mf, "_fetch", return_value=(200, "<title>Threads &#x2022; Log in</title>")):
            self.assertIsNone(mf._probe_threads("zzqqxxnotarealuser98765")[0])
        with mock.patch.object(mf, "_fetch", return_value=(404, "")):
            self.assertEqual(mf._probe_threads("nobody")[0], False)
        with mock.patch.object(mf, "_fetch", return_value=(200, "<title>Threads</title>")):
            self.assertIsNone(mf._probe_threads("walled")[0])

    def test_threads_filled_from_instagram_only_when_confirmed(self):
        meta, notes = {"instagram_user": "dunemovie"}, []
        with mock.patch.object(mf, "probe_handle", return_value=(True, "Dune")):
            mf._fill_threads(meta, notes)
        self.assertEqual(meta["threads_page"], "dunemovie")
        self.assertEqual(notes, [])

    def test_unconfirmed_threads_not_shipped_but_noted(self):
        meta, notes = {"instagram_user": "dunemovie"}, []
        with mock.patch.object(mf, "probe_handle", return_value=(None, "")):
            mf._fill_threads(meta, notes)
        self.assertNotIn("threads_page", meta)
        self.assertTrue(any("Threads @dunemovie is likely" in n for n in notes))

    def test_missing_threads_profile_left_blank_silently(self):
        meta, notes = {"instagram_user": "dunemovie"}, []
        with mock.patch.object(mf, "probe_handle", return_value=(False, "")):
            mf._fill_threads(meta, notes)
        self.assertNotIn("threads_page", meta)
        self.assertEqual(notes, [])

    def test_existing_threads_never_overwritten(self):
        meta = {"instagram_user": "a", "threads_page": "curated"}
        with mock.patch.object(mf, "probe_handle") as probe:
            mf._fill_threads(meta, [])
        probe.assert_not_called()
        self.assertEqual(meta["threads_page"], "curated")

    def test_flag_off(self):
        mf.THREADS_FROM_INSTAGRAM = False
        meta = {"instagram_user": "a"}
        with mock.patch.object(mf, "probe_handle") as probe:
            mf._fill_threads(meta, [])
        probe.assert_not_called()

    def test_wikidata_threads_property_reaches_title_row(self):
        film = _ent("Dune", p31=("Q11424",), P11892="dunemovie")
        with mock.patch.object(mf, "_entity", return_value=film), \
                mock.patch.object(mf, "entity_is_wanted_work", return_value=True), \
                mock.patch.object(mf, "_labels", return_value={}):
            meta = mf.wikidata_meta("Dune", qid="Q1", verify=False)
        self.assertEqual(meta["threads_page"], "dunemovie")


class TmdbExternalIds(Base):
    def test_tiktok_and_youtube_ids_used(self):
        meta, _ = mf._tmdb_details_meta(
            {"external_ids": {"tiktok_id": "dunemovie", "youtube_id": "DuneMovie"}}, "movie")
        self.assertEqual(meta["tiktok_user"], "dunemovie")
        self.assertEqual(meta["_tmdb_youtube"], "DuneMovie")
        self.assertIn("_tmdb_youtube", mf._PRIVATE_KEYS)

    def test_person_socials(self):
        mf.TMDB_API_KEY = "k"
        calls = {"/find/nm123": {"person_results": [{"id": 9}]},
                 "/person/9/external_ids": {"instagram_id": "ZendayA", "twitter_id": "Zendaya",
                                            "tiktok_id": "zendaya", "youtube_id": "UC1234567890abcdefghijAB"}}

        def gj(url, params=None, headers=None):
            return next(v for k, v in calls.items() if url.endswith(k))
        with mock.patch.object(mf, "_get_json", side_effect=gj):
            out = mf.tmdb_person_socials("nm123")
        self.assertEqual(out["instagram_user"], "zendaya")
        self.assertEqual(out["twitter_handle"], "Zendaya")
        self.assertEqual(out["tiktok_user"], "zendaya")
        self.assertEqual(out["_youtube"], "UC1234567890abcdefghijAB")

    def test_person_socials_need_unique_match(self):
        mf.TMDB_API_KEY = "k"
        with mock.patch.object(mf, "_get_json",
                               return_value={"person_results": [{"id": 1}, {"id": 2}]}):
            self.assertEqual(mf.tmdb_person_socials("nm1"), {})


class ExactWikidataLookup(Base):
    def test_single_hit(self):
        with mock.patch.object(mf, "_get_json",
                               return_value={"query": {"search": [{"title": "Q42"}]}}) as gj:
            self.assertEqual(mf.wikidata_qid_by_external_id("P345", "tt0000001"), "Q42")
        self.assertIn("haswbstatement:P345=tt0000001", gj.call_args[0][1]["srsearch"])

    def test_conflicting_items_trusted_by_neither(self):
        with mock.patch.object(mf, "_get_json", return_value={
                "query": {"search": [{"title": "Q1"}, {"title": "Q2"}]}}):
            self.assertIsNone(mf.wikidata_qid_by_external_id("P345", "tt1"))


class PersonHandleMatching(unittest.TestCase):
    def test_matches(self):
        f = mf.person_handle_matches
        self.assertTrue(f("tomholland2013", "Tom Holland"))
        self.assertTrue(f("zendaya", "Zendaya"))
        self.assertTrue(f("@TomHollandOfficial", "Tom Holland"))
        self.assertTrue(f("tom.holland.fan", "Tom Holland"))  # name match only; liveness decides
        self.assertFalse(f("sonypictures", "Tom Holland"))
        self.assertFalse(f("hollandtunnel", "Tom Holland"))
        self.assertFalse(f("jlo", "Jennifer Lopez"))


class TalentEnrichment(Base):
    def test_wikidata_by_nm_and_tmdb_gap_fill_without_overwrite(self):
        mf.TMDB_API_KEY = "k"
        person = _ent("Jane Roe", enwiki="Jane Roe (actress)", P2003="janeroe",
                      P11892="janeroe")
        meta = {"imdb_id": "https://www.imdb.com/name/nm7654321"}
        with mock.patch.object(mf, "wikidata_qid_by_external_id", return_value="Q9"), \
                mock.patch.object(mf, "_entity", return_value=person), \
                mock.patch.object(mf, "tmdb_person_socials",
                                  return_value={"instagram_user": "other", "twitter_handle": "JaneRoe"}), \
                mock.patch.object(mf, "home_info", return_value={}), \
                mock.patch.object(mf, "probe_handle", return_value=(None, "")):
            mf._enrich_person(meta, None, "Jane Roe")
        self.assertEqual(meta["wikipedia_page"], "https://en.wikipedia.org/wiki/Jane_Roe_(actress)")
        self.assertEqual(meta["instagram_user"], "janeroe")   # Wikidata kept
        self.assertEqual(meta["twitter_handle"], "JaneRoe")   # TMDB gap-fill
        self.assertEqual(meta["threads_page"], "janeroe")
        self.assertEqual(meta["_social_src"]["twitter"], "tmdb")

    def test_nm_item_with_other_name_is_ignored(self):
        other = _ent("Somebody Else", P2003="else")
        meta = {"imdb_id": "https://www.imdb.com/name/nm1"}
        with mock.patch.object(mf, "wikidata_qid_by_external_id", return_value="Q9"), \
                mock.patch.object(mf, "_entity", return_value=other), \
                mock.patch.object(mf, "tmdb_person_socials", return_value={}), \
                mock.patch.object(mf, "probe_handle", return_value=(None, "")):
            mf._enrich_person(meta, None, "Jane Roe")
        self.assertNotIn("instagram_user", meta)

    def test_cross_platform_confirmation(self):
        meta, notes = {"instagram_user": "janeroe"}, []

        def probe(plat, h):
            return {"twitter": (True, "Jane Roe"), "tiktok": (True, "Totally Unrelated"),
                    "threads": (True, "Jane Roe")}.get(plat, (None, ""))
        with mock.patch.object(mf, "probe_handle", side_effect=probe):
            mf._discover_extras(meta, "Jane Roe", notes, kind="talent",
                                yt_key="youtube_channel_username")
        self.assertEqual(meta["twitter_handle"], "janeroe")
        self.assertNotIn("tiktok_user", meta)        # display name does not fit
        self.assertEqual(meta["threads_page"], "janeroe")
        self.assertEqual(meta["_social_src"]["twitter"], "guess")

    def test_unconfirmed_probe_never_ships(self):
        meta = {"instagram_user": "janeroe"}
        with mock.patch.object(mf, "probe_handle", return_value=(None, "")):
            mf._discover_extras(meta, "Jane Roe", [], kind="talent",
                                yt_key="youtube_channel_username")
        self.assertEqual(set(k for k in meta if not k.startswith("_")), {"instagram_user"})

    def test_tmdb_youtube_fills_empty_talent_channel_only(self):
        meta = {"_tmdb_youtube": "@janeroe"}
        with mock.patch.object(mf, "probe_handle", return_value=(True, "Jane Roe")):
            mf._discover_extras(meta, "Jane Roe", [], kind="talent",
                                yt_key="youtube_channel_username")
        self.assertEqual(meta["youtube_channel_username"], "https://www.youtube.com/@janeroe")
        meta = {"_tmdb_youtube": "@janeroe",
                "youtube_channel_username": "https://www.youtube.com/@curated"}
        with mock.patch.object(mf, "probe_handle", return_value=(True, "Jane Roe")):
            mf._discover_extras(meta, "Jane Roe", [], kind="talent",
                                yt_key="youtube_channel_username")
        self.assertEqual(meta["youtube_channel_username"], "https://www.youtube.com/@curated")


class GameEnrichment(Base):
    def test_official_site_handles_name_filtered(self):
        game = _ent("Hollow Knight", p31=("Q7889",), P856="https://hollowknight.com")
        links = {"twitter": ["TeamCherryGames", "HollowKnight"],
                 "instagram": ["hollowknightgame"], "youtube": ["@TeamCherry"]}
        meta, notes = {}, []
        with mock.patch.object(mf, "home_info", return_value={"links": links}), \
                mock.patch.object(mf, "probe_handle", return_value=(None, "")):
            mf._discover_extras(meta, "Hollow Knight", notes, kind="game", entity=game)
        self.assertEqual(meta["twitter_handle"], "HollowKnight")      # studio handle skipped
        self.assertEqual(meta["instagram_user"], "hollowknightgame")
        self.assertEqual(meta["_social_src"]["twitter"], "official site")
        self.assertNotIn("youtube_own_channel", meta)                  # studio channel skipped


class TitleExtras(Base):
    def test_threads_and_youtube_kept_from_trailer_description(self):
        desc = ("Follow #TheRescueMovie\nInstagram: instagram.com/therescuemovie\n"
                "Threads: threads.net/@therescuemovie\nYouTube: youtube.com/@TheRescueMovie\n"
                "Studio: youtube.com/@BigStudio")
        meta = {"_trailer_keys": ["v1"]}
        with mock.patch.object(mf, "youtube_descriptions", return_value=[("v1", "t", desc)]), \
                mock.patch.object(mf, "home_info", return_value={}), \
                mock.patch.object(mf, "probe_handle", return_value=(True, "The Rescue")):
            mf._discover_socials(meta, "The Rescue", 2027, [], network="BigStudio")
        self.assertEqual(meta["threads_page"], "therescuemovie")
        self.assertEqual(meta["youtube_own_channel"], "http://www.youtube.com/@TheRescueMovie")

    def test_youtube_dedupes_against_existing(self):
        meta = {"youtube_own_channel": "http://www.youtube.com/@TheRescueMovie",
                "_tmdb_youtube": "therescuemovie"}
        with mock.patch.object(mf, "probe_handle", return_value=(True, "The Rescue")):
            mf._discover_extras(meta, "The Rescue", [], kind="title", scheme="http")
        self.assertEqual(meta["youtube_own_channel"], "http://www.youtube.com/@TheRescueMovie")

    def test_dead_tmdb_youtube_not_added(self):
        meta = {"_tmdb_youtube": "gone"}
        with mock.patch.object(mf, "probe_handle", return_value=(False, "")):
            mf._discover_extras(meta, "The Rescue", [], kind="title", scheme="http")
        self.assertNotIn("youtube_own_channel", meta)

    def test_master_switch_off(self):
        mf.SOCIAL_ENRICH_V4 = False
        meta = {"instagram_user": "x"}
        with mock.patch.object(mf, "_discover_socials_core", side_effect=lambda m, *a, **k: m), \
                mock.patch.object(mf, "_discover_extras") as extras:
            mf._discover_socials(meta, "X", None, [])
        extras.assert_not_called()


class YouTubePaths(unittest.TestCase):
    def test_paths(self):
        self.assertEqual(mf._yt_path("https://www.youtube.com/@Dune/videos"), "@Dune")
        self.assertEqual(mf._yt_path("UC1234567890abcdefghijAB"), "channel/UC1234567890abcdefghijAB")
        self.assertEqual(mf._yt_path("youtube.com/user/marvel"), "user/marvel")
        self.assertEqual(mf._yt_path("DuneMovie"), "@DuneMovie")


if __name__ == "__main__":
    unittest.main()


class GameExactIdFirst(Base):
    """Live cases (Dec 2026): Elden Ring's item was the 8th search hit and
    Hollow Knight 2017's item has no English label -- both were missed."""
    def test_imdb_tt_item_wins_over_name_search(self):
        game = _ent("", p31=("Q7889",), enwiki="Hollow Knight",
                    P577={"time": "+2017-02-24T00:00:00Z"}, P2002="TeamCherryGames")
        game["labels"] = {}
        with mock.patch.object(mf, "imdb_suggest_game",
                               return_value=({"id": "tt7791150", "y": 2017}, True)), \
                mock.patch.object(mf, "wikidata_qid_by_external_id", return_value="Q29300592"), \
                mock.patch.object(mf, "_entity", return_value=game), \
                mock.patch.object(mf, "_search_candidates") as search, \
                mock.patch.object(mf, "_labels", return_value={}), \
                mock.patch.object(mf, "_resolve_metacritic_game", return_value=""), \
                mock.patch.object(mf, "youtube_channel", return_value={}), \
                mock.patch.object(mf, "_discover_extras", side_effect=lambda m, *a, **k: m), \
                mock.patch.object(mf, "verify_socials", side_effect=lambda m, *a, **k: m):
            mf._CACHE.clear()
            meta = mf.fetch_game("Hollow Knight", year_hint="2017")
        search.assert_not_called()
        self.assertEqual(meta["wikipedia_page"], "https://en.wikipedia.org/wiki/Hollow_Knight")
        self.assertEqual(meta["twitter_handle"], "TeamCherryGames")

    def test_wrong_year_imdb_item_not_forced(self):
        with mock.patch.object(mf, "imdb_suggest_game",
                               return_value=({"id": "tt1", "y": 1993}, False)), \
                mock.patch.object(mf, "wikidata_qid_by_external_id", return_value=None), \
                mock.patch.object(mf, "_search_candidates", return_value=[]) as search, \
                mock.patch.object(mf, "_resolve_metacritic_game", return_value=""), \
                mock.patch.object(mf, "youtube_channel", return_value={}), \
                mock.patch.object(mf, "wiki_lookup_game", return_value=(None, None, None, True)), \
                mock.patch.object(mf, "_discover_extras", side_effect=lambda m, *a, **k: m), \
                mock.patch.object(mf, "verify_socials", side_effect=lambda m, *a, **k: m):
            mf._CACHE.clear()
            mf.fetch_game("Doom", year_hint="2016")
        search.assert_called()   # the wrong-year IMDb hit did not short-circuit the search


class ThreadsCrawlerUA(Base):
    def test_crawler_ua_tried_before_browser(self):
        live = '<meta property="og:title" content="Zendaya (&#064;zendaya) &#x2022; Threads" />'
        seen = []

        def fetch(url, params=None, headers=None):
            seen.append(headers)
            return (200, live) if headers is mf._FB_CRAWLER_HEADERS else (200, "<title>Threads &#x2022; Log in</title>")
        with mock.patch.object(mf, "_fetch", side_effect=fetch):
            self.assertEqual(mf._probe_threads("zendaya"), (True, "Zendaya"))
        self.assertIs(seen[0], mf._FB_CRAWLER_HEADERS)

    def test_login_shell_both_ways_is_unknown(self):
        with mock.patch.object(mf, "_fetch", return_value=(200, "<title>Threads &#x2022; Log in</title>")):
            self.assertIsNone(mf._probe_threads("someone")[0])


class ThreadsColumnOnEveryExport(unittest.TestCase):
    """Dec 2026 (Ops): threads_page is exported for TV, Talent and Video Games
    too, as the bare handle ('dunemovie'), never a URL."""
    def test_columns_and_rows(self):
        import app as A
        for cols in (A.COLUMNS, A.TV_COLUMNS, A.TALENT_COLUMNS, A.GAME_COLUMNS):
            self.assertIn("threads_page", cols)
        meta = {"threads_page": "dunemovie", "instagram_user": "dunemovie"}
        for kw in ({"talent": True}, {"game": True}, {}):
            row = A.make_row("Dune", False, "", dict(meta), **kw)
            self.assertEqual(row["threads_page"], "dunemovie")
        self.assertEqual(mf._threads_value("https://www.threads.com/@DuneMovie"), "dunemovie")
