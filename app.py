try:  # first import: caps glibc malloc arenas before any threads start
    import memory_guard  # noqa: F401
except Exception:  # noqa: BLE001
    pass
from flask import Flask, render_template, request, jsonify, send_file
import pandas as pd
import csv
from io import BytesIO, StringIO
from datetime import datetime, date
import calendar
import re
import time
import uuid
import threading
import logging
import os

try:
    from metadata_fetcher import (fetch_metadata, fetch_metadata_by_tt,
                                  fetch_person, fetch_game, fetch_brand,
                                  warm_upcoming)
except Exception:  # keep the app running even if the module is missing
    def fetch_metadata(title, is_movie=True, year_hint=""):
        return {}

    def fetch_metadata_by_tt(tt, is_movie=True, title="", year_hint=""):
        return {}

    def fetch_person(name, qid=None, profession=""):
        return {}

    def fetch_game(name, qid=None, year_hint=""):
        return {}

    def fetch_brand(name):
        return {}

    def warm_upcoming():
        pass

try:
    from metadata_fetcher import title_candidates
except Exception:  # pragma: no cover
    def title_candidates(title, is_movie=True):
        return []

try:
    from metadata_fetcher import game_candidates, talent_candidates
except Exception:  # pragma: no cover
    def game_candidates(name):
        return []

    def talent_candidates(name):
        return []

import json
import base64

import types as _types

# Ops ingest templates (reference/*.xlsx) are the AUTHORITATIVE logic source
# for studios/networks/keywords/roll-ups; the inlined tables below remain as
# fallback when the template files are absent.
try:
    import reference_data as TREF
except Exception:
    TREF = None

# Four additional ingest schemas (Beauty / Beverages / Sports Teams / General)
# with category+sub-category auto-detection and dropdown validation rules.
# Fails soft: if the modules/JSON are missing the app behaves exactly as before.
try:
    import os as _os
    from titleforge_ingest_ext import (detect_schema as _tfx_detect,
                                       fill_category as _tfx_fill,
                                       build_branddef_row as _tfx_build,
                                       BRANDDEF_COLUMNS as _TFX_COLUMNS,
                                       SCHEMAS as _TFX_SCHEMAS,
                                       GENERAL_TITLE_CATEGORIES as _TFX_MASTER)
    from titleforge_validator import (load_rules as _tfx_load_rules,
                                      validate_row as _tfx_validate)
    _TFX_RULES = _tfx_load_rules(_os.path.join(
        _os.path.dirname(_os.path.abspath(__file__)),
        'titleforge_validation_rules.json'))
    TFX_OK = True
except Exception as _e:  # pragma: no cover
    logging.warning(f"titleforge ingest extension unavailable: {_e}")
    TFX_OK = False
    _TFX_MASTER = []
    _TFX_RULES = {}
    _TFX_COLUMNS = {}
    _TFX_SCHEMAS = {}


# Gemini-grounded handle resolution, used only for the side-by-side comparison
# columns. Optional in every sense: no SDK / no GEMINI_API_KEY simply means the
# comparison is unavailable and generation behaves exactly as before.
try:
    import gemini_resolver as GEMINI
    GEMINI_OK = True
except Exception as _e:  # pragma: no cover - import guard
    GEMINI = None
    GEMINI_OK = False
    logging.warning(f"gemini resolver unavailable: {_e}")


def _tref():
    return TREF if (TREF is not None and getattr(TREF, "LOADED", False)) else None

# ---- Reference tables (inlined so no separate file can be missed on deploy) ----
# distributor (raw from BOM/Wikipedia/Wikidata/IMDb/TMDB) -> LF network label
_NETWORK_LABEL = {
    "lionsgate": "Lionsgate / Summit", "summit entertainment": "Lionsgate / Summit",
    "lionsgate films": "Lionsgate / Summit", "lionsgate premiere": "Lionsgate / Summit",
    "columbia pictures": "Sony / Columbia",
    "sony pictures releasing": "Sony / Columbia", "sony pictures": "Sony / Columbia",
    "sony pictures entertainment": "Sony / Columbia", "sony pictures classics": "Sony Classics",
    "20th century fox": "20th Century Studios", "20th century studios": "20th Century Studios",
    "walt disney studios motion pictures": "Disney", "walt disney pictures": "Disney",
    "amazon mgm studios": "Amazon MGM Studios", "amazon studios": "Amazon MGM Studios",
    "warner bros.": "Warner Bros.", "warner bros. pictures": "Warner Bros.",
    "warner bros. discovery": "Warner Bros.",
    "neon rated": "Neon",
    "pbs": "PBS network", "public broadcasting service": "PBS network",
    "pbs distribution": "PBS network",
    "cineverse entertainment": "Cineverse", "cineverse corp.": "Cineverse",
}
_NETWORK_TO_COMPANIES = {
    "20th Century Studios": "Walt Disney Pictures", "Amazon MGM Studios": "Amazon Studios",
    "Disney": "Walt Disney Pictures", "Lionsgate / Summit": "Lionsgate", "Neon": "Neon",
    "Sony / Columbia": "Sony Pictures", "Sony Classics": "Sony Pictures",
    "Warner Bros.": "Warner Bros. Pictures",
}
_NETWORK_TO_YOUTUBE = {
    "20th Century Studios": "http://www.youtube.com/user/FoxMovies",
    "Amazon MGM Studios": "http://www.youtube.com/channel/UCf5CjDJvsFvtVIhkfmKAwAA",
    "Atlas Distribution": "http://www.youtube.com/channel/UCMLA_XtSbnfjXHL2An8zfGg",
    "Aura Entertainment": "http://www.youtube.com/@AuraEntFilms",
    "Big World Pictures": "http://www.youtube.com/channel/UCx1mHWMsCO96ungWSwS5Udg",
    "Blue Fox": "http://www.youtube.com/channel/UCmHYPCM_h8Tw9JkI3UnrCvA",
    "Cineverse": "http://www.youtube.com/@cineverse_ent",
    "Dark Sky Films": "http://www.youtube.com/user/dsf2006",
    "Disney": "http://www.youtube.com/@pixar",
    "Fathom Events": "http://www.youtube.com/user/FathomEvents",
    "Fin & Fur Films": "http://www.youtube.com/@finfurfilms/videos",
    "GKIDS": "http://www.youtube.com/user/GKIDStv",
    "Giant Pictures": "http://www.youtube.com/@GiantPictures",
    "Greenwich Entertainment": "http://www.youtube.com/channel/UCLFmfzQaJE_YlgXtnkr3e_Q",
    "IFC Films": "http://www.youtube.com/user/IFCFilmsTube",
    "Iconic Events": "http://www.youtube.com/@iconicreleasing",
    "Independent Film Company": "http://www.youtube.com/@IndependentFilmCompany",
    "Indican Pictures": "http://www.youtube.com/user/IndicanPictures",
    "Janus Films": "http://www.youtube.com/user/janusfilmsnyc",
    "Kani Releasing": "http://www.youtube.com/@kani-releasing",
    "Kino Lorber": "http://www.youtube.com/user/kinolorber",
    "Lionsgate / Summit": "http://www.youtube.com/user/LionsgateLIVE",
    "MUBI": "http://www.youtube.com/@mubi",
    "Magnolia": "http://www.youtube.com/user/MagnoliaPictures",
    "Neon": "http://www.youtube.com/channel/UCpy5dRhZd-JbZP4NsrnLt1w",
    "Oscilloscope Pictures": "http://www.youtube.com/user/oscopelabs",
    "PBS network": "http://www.youtube.com/@PBS",
    "Persimmon": "http://www.youtube.com/@persimmonpresents",
    "Roadside Attractions": "http://www.youtube.com/user/RoadsideFlix",
    "Row K Entertainment": "http://youtube.com/@rowkpresents",
    "Sandbox Films": "http://www.youtube.com/@sandboxdocs",
    "Sony / Columbia": "http://www.youtube.com/@sonypictures",
    "Sony Classics": "http://www.youtube.com/user/SonyPicturesClassics",
    "Strand Releasing": "http://www.youtube.com/user/StrandReleasing",
    "Sumerian Pictures": "http://www.youtube.com/@SumerianRecords",
    "Trafalgar Releasing": "http://www.youtube.com/channel/UC_0NZhyl9KH0aMWXRnAKM4g",
    "Warner Bros.": "http://www.youtube.com/@WarnerBros",
    "Watermelon Pictures": "http://www.youtube.com/@watermelonpicturesco",
    "Well Go USA": "http://www.youtube.com/user/wellgousa",
}
_NETWORK_TO_MANAGER = {
    "20th Century Studios": "Disney Insights & Analytics + Disney Theatrical Research + Disney Ad Sales",
    "Disney": "Disney Insights & Analytics + Disney Theatrical Research + Disney Ad Sales",
    "Amazon MGM Studios": "Amazon PV Enterprise", "Lionsgate / Summit": "Lionsgate",
    "Neon": "Neon", "Sony / Columbia": "Sony Enterprise", "Sony Classics": "Sony Enterprise",
    "Warner Bros.": "Warner Bros.",
}
_NETWORK_TO_SUBCATEGORY = {
    "Disney": "Release - Wide\nStudio - Major",
    "Warner Bros.": "Release - Wide\nStudio - Major",
    "Sony / Columbia": "Release - Wide\nStudio - Independent",
    "Amazon MGM Studios": "Release - Wide\nStudio - Independent",
    "AMC Network": "Release - Wide\nStudio - Independent",
    "Neon": "Release - Wide\nStudio - Independent",
    "Cineverse": "Release - Wide\nStudio - Independent",
}
# extra brand_set lines a DAR row carries when its network's parent company
# has corporate roll-ups (learned from the manual file)
_DAR_ROLLUPS = {
    "Walt Disney Pictures": ("The Walt Disney Company > Film Roll-up\n"
                             "The Walt Disney Company > Film + TV + Publishing Roll-up\n"
                             "The Walt Disney Company > Overall Roll-up"),
    "Warner Bros. Pictures": ("Warner Bros. Pictures Films\n"
                              "WarnerMedia > Film Roll-up\n"
                              "WarnerMedia > Film + TV + Publishing Roll-up\n"
                              "WarnerMedia > Overall Roll-up"),
}
_GENRE_FIX = {"Sci-Fi": "Sci Fi", "Science Fiction": "Sci Fi", "Film-Noir": "Film Noir", "Rom-Com": "Romance"}


def _ref_ci_get(mapping, key):
    if key is None:
        return None
    k = str(key).strip()
    if k in mapping:
        return mapping[k]
    kl = k.lower()
    for mk, mv in mapping.items():
        if mk.lower() == kl:
            return mv
    return None


try:
    import network_resolver as _NR
except Exception as _e:  # pragma: no cover - fail soft, old behaviour
    _NR = None
    logging.warning(f"network_resolver unavailable: {_e}")


def _db_network_labels(is_movie=True):
    """Every network/studio label our database (the Ops ingest templates +
    the inline fallback tables) knows, in its exact spelling."""
    if is_movie:
        extra = (list(_NETWORK_TO_YOUTUBE) + list(_NETWORK_TO_COMPANIES)
                 + list(_NETWORK_TO_SUBCATEGORY) + list(_NETWORK_LABEL.values()))
        return _NR.movie_labels(_tref(), extra) if (_NR and _tref()) else extra
    extra = list(_TV_NETWORK) if '_TV_NETWORK' in globals() else []
    return _NR.tv_labels(_tref(), extra) if (_NR and _tref()) else extra


def resolve_network(raw, is_movie=True):
    """(database label, matched) for a raw distributor/network spelling.
    'Paramount Pictures' -> ('Paramount', True). An unknown studio comes back
    unchanged with matched=False so the row can be flagged for review."""
    raw_s = str(raw or '').strip()
    if not raw_s:
        return '', True
    first = _ref_ci_get(_NETWORK_LABEL, raw_s) if is_movie else None
    if first:
        return first, True
    if _NR is None:
        return raw_s, True
    aliases = dict(_NR.ALIASES_MOVIE if is_movie else _NR.ALIASES_TV)
    if is_movie:
        aliases.update({k: v for k, v in _NETWORK_LABEL.items()})
    return _NR.canonical_network(raw_s, _db_network_labels(is_movie), aliases)


def _ref_normalize_network(raw, is_movie=True):
    if not raw:
        return raw
    return resolve_network(raw, is_movie)[0] or str(raw).strip()


def _ref_normalize_genres(genre_multiline):
    if not genre_multiline:
        return genre_multiline, ""
    parts = [p.strip() for p in str(genre_multiline).split("\n") if p.strip()]
    fixed = [_GENRE_FIX.get(p, p) for p in parts]
    try:
        # final guard: only IMDb / Box Office Mojo genres reach the export
        # (drops e.g. Wikidata's 'Horror Fiction')
        from metadata_fetcher import normalize_genres as _imdb_genres
        uniq = _imdb_genres(fixed)
    except Exception:  # pragma: no cover - fail soft, old behaviour
        seen = set()
        uniq = [g for g in fixed if not (g in seen or seen.add(g))]
    return "\n".join(uniq), (uniq[0] if uniq else "")


REF = _types.SimpleNamespace(
    NETWORK_TO_MANAGER=_NETWORK_TO_MANAGER,
    normalize_network=_ref_normalize_network,
    companies_for=lambda n: _ref_ci_get(_NETWORK_TO_COMPANIES, n) or "",
    youtube_for=lambda n: _ref_ci_get(_NETWORK_TO_YOUTUBE, n) or "",
    subcategory_for=lambda n: _ref_ci_get(_NETWORK_TO_SUBCATEGORY, n) or "",
    dar_rollup_for=lambda c: _ref_ci_get(_DAR_ROLLUPS, c) or "",
    normalize_genres=_ref_normalize_genres,
)

try:
    import network_youtube as _NYT
except Exception as _e:  # pragma: no cover - fail soft, old behaviour
    _NYT = None
    logging.warning(f"network_youtube unavailable: {_e}")


def _network_youtube(network, metadata, raw='', company='', fallback='',
                     scheme='http'):
    """The network's / studio's OWN YouTube channel, looked up live (Wikidata
    entity of that network, then a YouTube channel search) once a network is
    known for the title. The ingest-template value is only a last resort when
    the live lookup finds nothing (see network_youtube.py)."""
    network = str(network or '').strip()
    if not network or network.startswith('\u00ab'):   # «CONFIRM ...» placeholder
        return ''
    if _NYT is None:
        return fallback or ''
    return _NYT.channel_for(
        network, raw=raw, company=company,
        qid=str((metadata or {}).get('network_qid') or ''),
        fallback=fallback, scheme=scheme)

try:
    from validator import validate_workbook, DEFAULT_RULES
except Exception:  # validator is optional; page still loads
    validate_workbook = None
    DEFAULT_RULES = {"rules": []}

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024
logging.basicConfig(level=logging.INFO)

# Columns that the ingestion system generates itself (stakeholder request,
# Sep 2026): record_type, title_created_date and youtube_channel_company are
# stamped at ingest time, so the generator no longer exports them. Rows still
# carry the values internally (youtube_channel_company feeds the
# youtube_channel_username variants), they are just not written to the file.
INGEST_GENERATED_COLUMNS = ('record_type', 'title_created_date',
                            'youtube_channel_company')


def _export_cols(cols):
    return [c for c in cols if c not in INGEST_GENERATED_COLUMNS]


# Movie columns in EXACT order (Test_Run.xlsx order, minus the three
# ingest-generated columns above -> 39 columns)
COLUMNS = _export_cols([
    'record_type', 'brand_id', 'title', 'title_created_date', 'title_category',
    'title_sub_category', 'genre', 'primary_genre', 'iso_mic', 'stock_exchange',
    'ticker_symbol', 'companies', 'brand_set', 'composite_brand_set', 'active',
    'released_on', 'domestic_opening_weekend_box_office', 'domestic_opening_weekend_screens',
    'domestic_opening_weekend_rank', 'street_date', 'network', 'facebook_page',
    'facebook_verified', 'twitter_handle', 'twitter_verified', 'instagram_user',
    'youtube_channel_username', 'youtube_channel_company', 'tiktok_user', 'linkedin_page',
    'threads_page', 'pinterest_user_username', 'pinterest_board', 'wikipedia_page',
    'rottentomatoes', 'imdb_id', 'metacritic',
    'twitter_search_terms', 'instagram_business_hashtags', 'twitter_search_term_keywords',
    'url_managers', 'last_reviewed'
])

# Social-media / metadata columns that identify a "full schema" upload
SOCIAL_COLUMNS = [
    'facebook_page', 'facebook_verified', 'twitter_handle', 'twitter_verified',
    'instagram_user', 'youtube_channel_username', 'youtube_channel_company',
    'tiktok_user', 'linkedin_page', 'threads_page', 'pinterest_user_username',
    'pinterest_board',
]

# Fixed keyword tail used in twitter_search_term_keywords (derived from Test_Run)
_KEYWORDS = ('"all new" or episode or watch or tv or show or series or season or '
             'binge or stream or film or movie or premiere or screening or feature '
             'or trailer or teaser or theater or release')


def _alnum(s):
    """Lowercase and strip everything except letters/digits (for hashtags).
    Accented characters are transliterated (é -> e) rather than dropped, so
    brand names like L'Oréal hash to 'loreal' instead of 'loral'."""
    import unicodedata
    s = unicodedata.normalize("NFKD", str(s or "")).encode(
        "ascii", "ignore").decode("ascii")
    return re.sub(r'[^a-z0-9]', '', s.lower())


def _title_variants(clean_title):
    """Lowercase title variants used in youtube_channel_username lines.
    Titles with a colon get TWO lines: punctuation-stripped first, then the
    original (matches the manual Ops format, e.g. the PBS documentary case)."""
    tl = clean_title.lower()
    stripped = re.sub(r'\s*:\s*', ' ', tl)
    stripped = re.sub(r'\s+', ' ', stripped).strip()
    return [stripped, tl] if stripped != tl else [tl]


def build_youtube_username(company_channel, clean_title, own_channel=""):
    """youtube_channel_username lines:
      - the title's OWN channel URL(s) first, one per line
      - then '<network channel>|<title variant>' for each title variant

    A title may legitimately have more than one channel of its own (a franchise
    or regional channel alongside the main one), so ``own_channel`` accepts a
    newline-separated list: they share the one cell, one per row. Duplicates and
    the distributor's own channel are dropped.
    """
    lines = []
    company = (company_channel or "").strip()
    for own in str(own_channel or "").splitlines():
        own = own.strip()
        if own and own != company and own not in lines:
            lines.append(own)
    if company_channel:
        lines.extend(f"{company_channel}|{v}" for v in _title_variants(clean_title))
    return "\n".join(lines)


def generate_search_terms(clean_title, network, year, is_dar, twitter_handle="",
                          network_clause=""):
    """Generate twitter_search_terms (AL) and twitter_search_term_keywords (AN).
    When the title has its own @handle, it gets its own leading lines
    (matching the manual Ops pattern)."""
    label = "DAR" if is_dar else "Operations - Core Title"
    t_hash = _alnum(clean_title)
    n_hash = _alnum(network)

    # twitter_search_terms
    lines = []
    handle = (twitter_handle or "").strip().lstrip("@").lower()
    if handle:
        if is_dar:
            lines.append(f"@{handle}|DAR|DAR")
        else:
            lines.append(f"@{handle}|TV Ops|TV Ops")
            lines.append(f"@{handle}|Film Ops|Film Ops")
            lines.append(f"@{handle}|Operations - Core Title|Operations - Core Title")
    lines.append(f"#{t_hash}|{label}|{label}")
    if n_hash:
        lines.append(f"#{t_hash}{n_hash}|{label}|{label}")
    terms = "\n".join(lines)

    # twitter_search_term_keywords -- the per-studio clause from the ingest
    # template wins (lowercased, matching the export format); else generic
    inner = []
    if network_clause:
        inner.append(network_clause.lower())
    elif network:
        inner.append(f'"{network.lower()}" or @{n_hash} or #{n_hash}')
    if year:
        inner.append(f'"{year}"')
    inner.append(_KEYWORDS)
    clause = "(" + " or ".join(inner) + ")"
    kw = f'("{clean_title.lower()}") {clause}|{label}|{label}'
    if is_dar:
        kw += "|2021-01-01"
    return terms, kw


# network -> url_managers team (from reference_data, learned from the manual file).
URL_MANAGER_MAP = {}
if REF is not None:
    URL_MANAGER_MAP = {k.lower(): v for k, v in REF.NETWORK_TO_MANAGER.items()}


def _first_line(v):
    if not v:
        return ""
    return str(v).split("\n")[0].strip()


def _resolve_manager(row):
    for key in (row.get("network"), row.get("companies")):
        m = URL_MANAGER_MAP.get((str(key) or "").strip().lower())
        if m:
            return m
    return ""


# companies values for which url_managers is NOT generated
URL_MANAGER_SKIP_COMPANIES = {"unknown", "pristine brand"}


def generate_url_managers(row):
    """Build url_managers: one 'platform|value|manager' line per social present.
    Skips titles whose companies is 'Unknown' or 'Pristine Brand'.
    Returns '' if skipped or if no manager is resolvable.
    """
    companies = (str(row.get("companies")) or "").strip().lower()
    if companies in URL_MANAGER_SKIP_COMPANIES:
        return ""
    manager = _resolve_manager(row)
    if not manager:
        return ""
    entries = []
    fb = row.get("facebook_page"); ig = row.get("instagram_user")
    yt = _first_line(row.get("youtube_channel_company"))
    tk = row.get("tiktok_user"); tw = row.get("twitter_handle")
    if fb:
        entries.append(f"facebook|{fb}|{manager}")
    if ig:
        entries.append(f"instagram|{ig}|{manager}")
    if yt:
        entries.append(f"youtube|{yt}|{manager}")
    if tk:
        entries.append(f"tiktok|{tk}|{manager}")
    if tw:
        entries.append(f"twitter|http://twitter.com/{tw}|{manager}")
    return "\n".join(entries)


def _norm_bool(v):
    """Normalise a truthiness/string into the lowercase 'true'/'false' the feed expects."""
    if isinstance(v, bool):
        return "true" if v else "false"
    sv = str(v).strip().lower()
    if sv in ("false", "0", "no", "n", ""):
        return "false"
    return "true"


# ================= Attribution window (Movies, DAR rows) =================
# The rule itself lives in attribution_window.py so the Generator, the Review
# and the Validator share ONE implementation and cannot drift apart. See that
# module's docstring for the rule; the names below are the local aliases the
# rest of this file (and the tests) use.
#
# Applied LAST in create_row(), so url_managers and twitter_search_terms keep
# the bare handle.

import attribution_window as _aw
import movie_review_rules as MRR
# Oct 2026 Movies review rebuild (release-year anchor + precision gate).
# Set MOVIE_REVIEW_RULES=0 on Render to fall back to the previous behaviour.
MOVIE_RULES_ENABLED = os.environ.get('MOVIE_REVIEW_RULES', '1') != '0'


def _is_movies_cat(cat):
    """True for EVERY row whose title_category is Movies ('Movies', 'Movie',
    'Film', 'Films', any case/spacing). The Movies review rules are keyed on the
    category -- never on a title, network or brand -- so every Movies brand in a
    file (base and DAR rows alike) gets the same rules."""
    return bool(re.fullmatch(r'\s*(?:movies?|films?)\s*', str(cat or ''), re.I))

ATTRIBUTION_WINDOW_ENABLED = _aw.ENABLED
ATTRIBUTION_WINDOW_MONTHS = _aw.MONTHS
ATTRIBUTION_WINDOW_COLUMNS = _aw.COLUMNS
TRAILER_DATE_KEYS = _aw.TRAILER_DATE_KEYS

trailer_date_from = _aw.trailer_date_from
attribution_window_date = _aw.window_date
attribution_strip = _aw.strip_window
attribution_stamp = _aw.stamp
attribution_date_of = _aw.date_of
apply_attribution_window = _aw.apply_to_row
attribution_qualifies = _aw.qualifies
attribution_handle_key = _aw.handle_key
attribution_batch_qualification = _aw.batch_qualification


def attribution_window_for(metadata, is_movie, is_dar, qualified=None):
    """The window a row should carry, '' when the rule does not apply.

    The rule is NOT every Movies DAR row: it applies only where an earlier
    title already used these accounts (a franchise reusing its handles). See
    attribution_window.qualifies. Reads ATTRIBUTION_WINDOW_ENABLED from this
    module so tests (and an operator at a REPL) can flip the switch at runtime.
    """
    if not (ATTRIBUTION_WINDOW_ENABLED and is_movie and is_dar):
        return ''
    return _aw.window_for(metadata, is_movie, is_dar, qualified=qualified)


# ======================= TV Shows (BrandIngest schema) =======================
# TV rows export in the 39-column ApplyBrandDefinitionReport / BrandIngest
# format (learned from the manual Ops file), NOT the movie schema.
TV_COLUMNS = _export_cols([
    'record_type', 'brand_id', 'title', 'title_category', 'title_sub_category',
    'genre', 'primary_genre', 'rovi_id', 'ticker_symbol', 'title_content_windows',
    'companies', 'brand_set', 'active', 'released_on', 'box_office', 'street_date',
    'gross_screen', 'opening_weekend_box_office', 'network', 'brand_listing_hidden',
    'facebook_page', 'twitter_handle', 'instagram_user', 'youtube_channel_username',
    'tiktok_user', 'threads_page', 'tumblr_page', 'pinterest_user_username',
    'pinterest_board',
    'wikipedia_page', 'rottentomatoes', 'imdb_id', 'metacritic',
    'facebook_search_terms', 'twitter_search_terms', 'instagram_search_terms',
    'tumblr_search_terms', 'twitter_search_term_keywords', 'youtube_search_terms',
    'reddit_search_terms',
])

# corporate roll-up brand_set blocks (appended to DAR rows)
_DISNEY_TV = ("The Walt Disney Company > Overall Roll-up\n"
              "The Walt Disney Company > TV Roll-up\n"
              "The Walt Disney Company > TV {kind} Roll-up\n"
              "The Walt Disney Company > TV + Publishing Roll-up\n"
              "The Walt Disney Company > Film + TV + Publishing Roll-up")
_NBCU_TV = ("NBCUniversal > Overall Roll-up\nNBCUniversal > TV Roll-up\n"
            "NBCUniversal > TV {kind} Roll-up\nNBCUniversal > TV + Publishing Roll-up\n"
            "NBCUniversal > Film + TV + Publishing Roll-up")

# per-network reference: ticker, parent company, YouTube channel(s), network
# tier, twitter keyword clause, corporate roll-ups, extra DAR brand sets
_TV_NETWORK = {
    "Netflix": dict(
        ticker="NFLX", companies="Netflix",
        yt=["https://www.youtube.com/user/NewOnNetflix"], tier="Streaming",
        clause='"Netflix" OR @netflix OR #Netflix OR #NowonNetflix',
        extras="Netflix - Emerging Titles\nPV Monthly - Emerging Titles"),
    "Paramount+": dict(
        ticker="VIA", companies="Viacom",
        yt=["https://www.youtube.com/channel/UCrRttZIypNTA1Mrfwo745Sg"], tier="Streaming",
        clause='"Paramount+" OR "Paramount Plus" OR @paramountplus OR #ParamountPlus',
        extras="Paramount+ - Emerging Titles\nPV Monthly - Emerging Titles"),
    "Amazon Prime Video": dict(
        ticker="AMZN", companies="Amazon Prime Video",
        yt=["https://www.youtube.com/user/amazonstudios",
            "https://www.youtube.com/@AmazonMGMStudios"], tier="Streaming",
        clause=('"prime video" or "amazon studios" or "amazon mgm studios" or '
                '@primevideo or @amazonmgmstudio or @primemovies OR #primevideo '
                'or #amazonmgmstudios or #primemovies or #amazonstudios'),
        extras=("Amazon Prime Video TV Network\nAmazon Prime Video - Emerging Titles\n"
                "PV Monthly - Emerging Titles")),
    "NBC": dict(
        ticker="CMCSA", companies="NBCU Research - Entertainment Networks",
        yt=["https://www.youtube.com/user/NBC"], tier="Broadcast",
        clause='"NBC" OR @nbc OR #NBC OR #NBCNetwork',
        corp=_NBCU_TV.format(kind="Broadcast")),
    "ABC": dict(
        ticker="DIS", companies="American Broadcasting Company",
        yt=["https://www.youtube.com/user/ABCNetwork"], tier="Broadcast",
        clause='"ABC" OR @ABCNetwork OR #ABC OR #ABCNetwork',
        corp=_DISNEY_TV.format(kind="Broadcast")),
    "National Geographic": dict(
        ticker="DIS", companies="National Geographic",
        yt=["https://www.youtube.com/user/NationalGeographic"], tier="Ad Supported Cable",
        clause=('"National Geographic Channel" OR "Nat Geo" OR "NatGeo" OR @NatGeoTV '
                'OR #NationalGeographicChannel OR #NatGeoTV OR #NatGeo'),
        corp=_DISNEY_TV.format(kind="Cable")),
    "FX": dict(
        ticker="DIS", companies="FX Network",
        yt=["https://www.youtube.com/user/FXNetworks"], tier="Ad Supported Cable",
        clause='"FX" OR @FXNetworks OR #FX OR #FXNetwork',
        corp=_DISNEY_TV.format(kind="Cable"), extras="FX All Brands Roll-Up"),
    "Bravo": dict(
        ticker="CMCSA", companies="Bravo!",
        yt=["https://www.youtube.com/user/VideoByBravo"], tier="Ad Supported Cable",
        clause='"Bravo" OR @BravoTV OR #BravoTV OR #Bravo',
        corp=_NBCU_TV.format(kind="Cable")),
    "Adult Swim": dict(
        ticker="T", companies="Adult Swim",
        yt=["https://www.youtube.com/user/adultswim"], tier="Ad Supported Cable",
        daypart="Other",  # late-night network
        clause='"Adult Swim" OR @adultswim OR #AdultSwim',
        corp=("WarnerMedia > Overall Roll-up\nWarnerMedia > TV Roll-up\n"
              "WarnerMedia > TV Cable Roll-up\nWarnerMedia > TV + Publishing Roll-up\n"
              "WarnerMedia > Film + TV + Publishing Roll-up\nAT&T Overall Roll-Up")),
    "Food Network": dict(
        ticker="DISCB", companies="Unknown",
        yt=["https://www.youtube.com/user/FoodNetworkTV"], tier="Ad Supported Cable",
        clause='"Food Network" OR @FoodNetwork OR #foodnetwork',
        corp=("Discovery > TV Roll-up\nDiscovery > TV + Publishing Roll-up\n"
              "Discovery > Film + TV + Publishing Roll-up")),
    "History": dict(
        ticker="", companies="A&E Television Networks",
        yt=["https://www.youtube.com/user/historychannel"], tier="Ad Supported Cable",
        clause=('"History Channel" OR "History Network" OR @HISTORY OR '
                '#historychannel OR #historytv'),
        corp=("A+E > TV Roll-up\nA+E > TV + Publishing Roll-up\n"
              "A+E > Film + TV + Publishing Roll-up")),
    "BritBox": dict(
        ticker="", companies="Unknown",
        yt=["https://www.youtube.com/channel/UC0yD7rYO26CAbkOx4rJkCzg"], tier="Streaming",
        clause='"BritBox" OR #BritBox OR @BritBox_US'),
    "Tubi": dict(
        ticker="", companies="Unknown",
        yt=["https://www.youtube.com/channel/UCNDsk0uhSlG1-br1Ex2Rgfg"], tier="Streaming",
        clause='"Tubi" OR #Tubi OR @tubi'),
    "Shudder": dict(
        ticker="", companies="Unknown",
        yt=["https://www.youtube.com/channel/UCcCCIrXmIJOYamxWqeJzI2Q"], tier="Streaming",
        clause='"Shudder" OR @Shudder OR #Shudder', extras="Shudder TV Network"),
    "Starz": dict(
        ticker="LGF.A", companies="Starz Entertainment",
        yt=["https://www.youtube.com/user/Starz"], tier="Premium Cable",
        clause='"Starz" OR @STARZ OR #Starz OR #StarzNetwork OR #StarzTV'),
    "Great American Family": dict(
        ticker="", companies="Unknown",
        yt=["https://www.youtube.com/channel/UCjIRUzJ-6-4nyX3GIsfwOOg"],
        tier="Ad Supported Cable",
        clause=('"Great American Family" OR "on GAF" OR @GAfamilyTV OR '
                '#greatamericanfamilychannel OR #GAFTV')),
}

_TV_KEYWORD_TAIL = ('"All New" OR Episode OR Watch OR tv OR Show OR Series OR season '
                    'OR binge OR Stream OR Film OR Movie OR Premiere OR Screening OR '
                    'Feature OR Trailer OR Teaser OR theater OR release')

# unscripted genres win primary_genre, in this priority order; otherwise
# scripted shows are bucketed Drama unless they are Comedy-without-Drama
_TV_UNSCRIPTED_PRIORITY = ["Game Show", "Reality", "Sport", "Documentary",
                           "Talk Show", "News"]


def _tv_net(network):
    return _ref_ci_get(_TV_NETWORK, network) or {}


def _tv_primary_genre(genres):
    for g in _TV_UNSCRIPTED_PRIORITY:
        if g in genres:
            return g
    if "Comedy" in genres and "Drama" not in genres:
        return "Comedy"
    return "Drama" if genres else ""


def _camel(s):
    """Hashtag form: keep case, '+' -> 'plus', drop everything non-alnum."""
    return re.sub(r'[^A-Za-z0-9]', '', str(s or '').replace('+', 'plus'))


def _https(u):
    return re.sub(r'^http://', 'https://', str(u or ''))


def _strip_disambiguator(title):
    """'Steps (Netflix)' -> 'Steps' (used in YouTube username lines)."""
    return re.sub(r'\s*\([^)]*\)\s*$', '', title).strip()


def _tv_youtube_username(channels, clean_title):
    """One '<channel>|<Title>' line per network channel; titles containing a
    colon get a second pass with the colon removed (matches the manual file:
    colon variant lines come AFTER the original lines)."""
    t = _strip_disambiguator(clean_title)
    variants = [t]
    stripped = re.sub(r'\s*:\s*', ' ', t)
    stripped = re.sub(r'\s+', ' ', stripped).strip()
    if stripped != t:
        variants.append(stripped)
    return "\n".join(f"{ch}|{v}" for v in variants for ch in channels)


def _tv_search_terms(title, network, is_dar):
    label = "DAR" if is_dar else "TV Ops"
    # base rows hashtag the disambiguator-stripped title; DAR rows keep the
    # full title (both patterns are consistent in the manual Ops file)
    t = _camel(title if is_dar else _strip_disambiguator(title))
    n = _camel(network)
    lines = [f"#{t}|{label}"]
    if n:
        lines.append(f"#{t}{n}|{label}")
    return "\n".join(lines)


def _tv_keywords_and_reddit(title, network, year, program_type, is_dar,
                            clause="", reddit_clause=""):
    """twitter_search_term_keywords + reddit_search_terms.
    Base rows of Specials use the short 'tonight' pattern; DAR rows and
    everything else use the full pattern (per the manual Ops file).
    `clause`/`reddit_clause` come from the ingest template when available."""
    info = _tv_net(network)
    title = _strip_disambiguator(title)
    tail = "DAR|DAR|2021-01-01" if is_dar else "Operations - Core Title|Operations - Core Title"
    if program_type == "Special" and not is_dar:
        inner = f'tonight OR watch OR tv OR show OR program OR "{network}"'
        kw = f'("{title}")({inner})|{tail}'
        r_inner = re.sub(r'\s+(?:OR|or)\s+', ' | ', inner)
    else:
        clause = clause or info.get("clause")
        if not clause and network:
            clause = f'"{network}" OR @{_camel(network).lower()} OR #{_camel(network)}'
        parts = [p for p in (clause, f'"{year}"' if year else "", _TV_KEYWORD_TAIL) if p]
        inner = " OR ".join(parts)
        kw = f'("{title}") ({inner})|{tail}'
        # reddit: template's ready-made ' | ' clause when present, else transform
        r_clause = reddit_clause or re.sub(r'\s+(?:OR|or)\s+', ' | ', clause or '')
        r_parts = [p for p in (r_clause, f'"{year}"' if year else "",
                               re.sub(r'\s+(?:OR|or)\s+', ' | ', _TV_KEYWORD_TAIL)) if p]
        r_inner = " | ".join(r_parts)
    reddit = f'("{title.replace("+", " ")}") ({r_inner.replace("+", " ")})'
    if is_dar:
        reddit += "|2021-01-01"
    return kw, reddit


# --------------------------------------------------------------------------
# DAR suffix detection (single source of truth)
#
# The brand_set rule is: a title carrying a '- DAR' suffix is a DAR row and
# takes 'Pristine DAR Brands'; a title without it takes 'Competitive View'.
#
# Detection used to be the literal substring `" - DAR" in title`, which is
# case-sensitive and demands exactly one ASCII space either side of an ASCII
# hyphen. Real files carry '- DAR', ' -DAR', '  -  DAR', ' - Dar' and en/em
# dashes, all of which slipped through as NOT-DAR and were handed
# 'Competitive View'. The strip regex below was already lenient, so the two
# disagreed: the suffix was removed from the title while the row was still
# classified as a base row.
# the regex and both helpers now live in attribution_window.py, so the
# Validator classifies a DAR title exactly the way the Generator does
_DAR_SUFFIX_RE = _aw.DAR_SUFFIX_RE
_is_dar_title = _aw.is_dar_title
_strip_dar_suffix = _aw.strip_dar_suffix


def create_tv_row(title, network="", metadata=None):
    """Create a TV Shows row in the 39-column BrandIngest schema.
    Values present in `metadata` always win over computed defaults."""
    metadata = metadata or {}
    is_dar = _is_dar_title(title)
    clean_title = re.sub(r"\s*-\s*DAR\s*$", "", title, flags=re.IGNORECASE).strip()

    eff_network = (str(metadata.get('network') or network or '')).strip()
    _net_raw, _net_known = eff_network, True
    if eff_network:
        eff_network, _net_known = resolve_network(eff_network, is_movie=False)
    info = _tv_net(eff_network)
    # network record from the Ops ingest template (authoritative when present)
    tinfo = _tref().tv_network(eff_network) if (_tref() and eff_network) else None

    # ---- title_sub_category (4 lines) ----
    ptype = str(metadata.get('program_type') or '').strip() or "Series"
    tier = ""
    if tinfo and tinfo.get("network_type"):
        tier = re.sub(r'^Network - ', '', tinfo["network_type"]).strip()
    tier = tier or info.get("tier") or "Streaming"
    daypart = info.get("daypart") or (
        "Prime Time" if tier in ("Broadcast", "Ad Supported Cable") else "Other")
    lang = str(metadata.get('original_language') or 'en').strip().lower()
    lang_line = "English" if lang in ("en", "english", "") else "Other"
    _sub = (f"Daypart - {daypart}\nProgram Type - {ptype}\n"
            f"Language Type - {lang_line}\nNetwork - {tier}")

    # ---- companies / ticker / brand_set ----
    if is_dar:
        companies = "Pristine Brand"
        n = eff_network
        if ptype in ("Series", "Mini-Series"):
            brand_set = (f"{n} -- Episodic + Roll-Up\n{n}-- Episodic Network Roll-Up\n"
                         "LF // TV Universe\nLF // TV // Episodic\n"
                         "LF // TV // Episodic Plus\nPristine DAR Brands")
        else:  # Special / TV Movie
            film_line = "LF // Film - Majors + Independents\n" if ptype == "TV Movie" else ""
            brand_set = ("LF // TV Universe\nLF // TV // Episodic Plus\n"
                         f"{n} -- Episodic + Roll-Up\n{film_line}Pristine DAR Brands")
        # conglomerate roll-up block from the ingest template; inline fallback
        conglom = (_tref().tv_conglomerate(eff_network) if _tref() else "") or \
            "\n".join(x for x in (info.get("corp"), info.get("extras")) if x)
        if conglom:
            brand_set += "\n" + conglom
    else:
        companies = (tinfo.get("company") if tinfo else "") or \
            info.get("companies") or "Unknown"
        brand_set = "Competitive View"

    # ---- genre / primary ----
    _genre = metadata.get('genre', '')
    if REF is not None and _genre:
        _genre, _ = REF.normalize_genres(_genre)
    _primary = str(metadata.get('primary_genre') or '').strip()
    if not _primary:
        genres_list = [g for g in str(_genre).split("\n") if g]
        # the template's Order-of-Operations mapping is authoritative
        _primary = (_tref().tv_primary_genre(genres_list) if _tref() else "") or \
            _tv_primary_genre(genres_list)

    # ---- youtube / search terms ----
    channels = list(info.get("yt") or [])
    if tinfo and tinfo.get("youtube"):
        # template cell may hold several channels (newline-separated)
        channels = [c.strip() for c in str(tinfo["youtube"]).split("\n") if c.strip()]
    # (Oct 2026) the network's own channel is resolved LIVE once a network is
    # known; the template / inline channels are only the fallback
    if eff_network and _NYT is not None and _NYT.live_enabled():
        _live = _network_youtube(
            eff_network, metadata, raw=_net_raw,
            company=(tinfo.get("company") if tinfo else "") or info.get("companies") or "",
            fallback="", scheme="https")
        if _live:
            channels = [_live]
        elif not _NYT.template_fallback_enabled():
            channels = []
    _yt = str(metadata.get('youtube_channel_username') or '').strip()
    if not _yt and channels:
        _yt = _tv_youtube_username(channels, clean_title)
    rel = str(metadata.get('released_on') or '')
    year = rel[:4] if rel[:4].isdigit() else ''
    gen_terms = _tv_search_terms(clean_title, eff_network, is_dar)
    gen_kw, gen_reddit = _tv_keywords_and_reddit(
        clean_title, eff_network, year, ptype, is_dar,
        clause=(tinfo.get("twitter_clause") if tinfo else ""),
        reddit_clause=(tinfo.get("reddit_clause") if tinfo else ""))

    def mv(key, default=''):
        v = metadata.get(key, '')
        return v if v not in (None, '') else default

    row = {
        'record_type': mv('record_type', 'INGESTED'),
        'brand_id': metadata.get('brand_id', ''),
        'title': title,
        'title_category': 'TV Shows',
        'title_sub_category': mv('title_sub_category', _sub),
        'genre': _genre,
        'primary_genre': _primary,
        'rovi_id': metadata.get('rovi_id', ''),
        'ticker_symbol': mv('ticker_symbol',
                            (tinfo.get("ticker") if tinfo else "") or info.get("ticker", "")),
        'title_content_windows': metadata.get('title_content_windows', ''),
        'companies': mv('companies', companies),
        'brand_set': mv('brand_set', brand_set),
        'active': mv('active', 't'),
        'released_on': metadata.get('released_on', ''),
        'box_office': metadata.get('box_office', ''),
        'street_date': metadata.get('street_date', ''),
        'gross_screen': metadata.get('gross_screen', ''),
        'opening_weekend_box_office': metadata.get('opening_weekend_box_office', ''),
        'network': eff_network,
        'brand_listing_hidden': mv('brand_listing_hidden', 'f'),
        # per the manual file, per-title social handles stay blank for TV
        # (coverage runs through the network accounts)
        'facebook_page': metadata.get('facebook_page', ''),
        'twitter_handle': metadata.get('twitter_handle', ''),
        'instagram_user': metadata.get('instagram_user', ''),
        'youtube_channel_username': _yt,
        'tiktok_user': metadata.get('tiktok_user', ''),
        'threads_page': metadata.get('threads_page', ''),
        'tumblr_page': metadata.get('tumblr_page', ''),
        'pinterest_user_username': metadata.get('pinterest_user_username', ''),
        'pinterest_board': metadata.get('pinterest_board', ''),
        'wikipedia_page': _https(metadata.get('wikipedia_page', '')),
        'rottentomatoes': _https(metadata.get('rottentomatoes', '')),
        'imdb_id': _https(metadata.get('imdb_id', '')),
        'metacritic': _https(metadata.get('metacritic', '')),
        'facebook_search_terms': metadata.get('facebook_search_terms', ''),
        'twitter_search_terms': mv('twitter_search_terms', gen_terms),
        'instagram_search_terms': metadata.get('instagram_search_terms', ''),
        'tumblr_search_terms': metadata.get('tumblr_search_terms', ''),
        'twitter_search_term_keywords': mv('twitter_search_term_keywords', gen_kw),
        'youtube_search_terms': metadata.get('youtube_search_terms', ''),
        'reddit_search_terms': mv('reddit_search_terms', gen_reddit),
    }
    if eff_network and not _net_known:
        _add_review(row, f"Network '{_net_raw}' is not in the TV network database "
                         f"-- map it to an existing network before ingest")
    _surface_discovery_notes(row, metadata)
    return row


# ======================= Talent (BrandDef schema) =======================
# Talent rows export in the 38-column BrandDef format (from the Talent ingest
# template): ONE row per person, title suffixed ' - DAR', companies 'Pristine
# Brand', brand_set 'LF // Talent\nPristine DAR Brands', a single
# '#name|DAR|DAR' twitter search term, and a 3-line sub-category
# (Talent Subtype / Gender / Talent Type).
TALENT_COLUMNS = [
    'brand_id', 'title', 'title_category', 'title_sub_category', 'genre',
    'primary_genre', 'rovi_id', 'ticker_symbol', 'title_content_windows',
    'companies', 'brand_set', 'active', 'released_on', 'box_office',
    'street_date', 'gross_screen', 'opening_weekend_box_office', 'network',
    'facebook_page', 'twitter_handle', 'instagram_user',
    'youtube_channel_username', 'tiktok_user', 'linkedin_page', 'threads_page',
    'tumblr_page',
    'pinterest_user_username', 'pinterest_board', 'wikipedia_page',
    'rottentomatoes', 'imdb_id', 'metacritic', 'facebook_search_terms',
    'twitter_search_terms', 'instagram_search_terms', 'tumblr_search_terms',
    'twitter_search_term_keywords', 'youtube_search_terms', 'url_managers',
]

TALENT_DEFAULT_BRAND_SET = "LF // Talent\nPristine DAR Brands"
# a Talent row WITHOUT a '- DAR' suffix is a base row -> Competitive View
TALENT_BASE_BRAND_SET = "LF // Talent\nCompetitive View"

# discovered occupation keyword -> (Talent Type, subtype kind, subtype term)
# checked in order; 'Actor' becomes 'Actress' for Gender - Woman
_TALENT_OCC_MAP = [
    ('television presenter', 'Media Personality', 'Media Personality', 'TV'),
    ('television host', 'Media Personality', 'Media Personality', 'TV'),
    ('radio personality', 'Media Personality', 'Media Personality', 'Radio'),
    ('radio host', 'Media Personality', 'Media Personality', 'Radio'),
    ('podcaster', 'Media Personality', 'Media Personality', 'Podcaster'),
    ('youtuber', 'Internet Personality', 'Internet Personality', 'Content Creator'),
    ('internet celebrity', 'Internet Personality', 'Internet Personality', 'Influencer'),
    ('influencer', 'Internet Personality', 'Internet Personality', 'Influencer'),
    ('streamer', 'Internet Personality', 'Internet Personality', 'Streamer'),
    ('rapper', 'Musician', 'Musician', 'Rapper'),
    ('singer', 'Musician', 'Musician', 'Singer'),
    ('composer', 'Musician', 'Musician', 'Composer'),
    ('disc jockey', 'Musician', 'Musician', 'DJ / Producer'),
    ('record producer', 'Musician', 'Musician', 'DJ / Producer'),
    ('musician', 'Musician', '', ''),
    ('actor', 'Actor', '', ''),
    # Wikidata labels some women's P106 'actress' -- not a substring of 'actor',
    # so it used to fall through to Media Personality
    ('actress', 'Actor', '', ''),
    ('film director', 'Director', '', ''),
    ('director', 'Director', '', ''),
    ('comedian', 'Comedian', '', ''),
    ('politician', 'Politician', '', ''),
    ('journalist', 'Journalist', '', ''),
    ('chef', 'Chef', '', ''),
    ('model', 'Model', '', ''),
    ('dancer', 'Dancer', '', ''),
    ('choreographer', 'Dancer', '', ''),
    ('screenwriter', 'Writer', '', ''),
    ('author', 'Writer', '', ''),
    ('writer', 'Writer', '', ''),
    ('film producer', 'Producer', '', ''),
    ('producer', 'Producer', '', ''),
    ('activist', 'Activist', '', ''),
    ('entrepreneur', 'Entrepreneur', '', ''),
    ('businessperson', 'Entrepreneur', '', ''),
    ('scientist', 'Scientist', '', ''),
    ('photographer', 'Photographer', '', ''),
    ('fashion designer', 'Designer', '', ''),
    ('designer', 'Designer', '', ''),
    ('magician', 'Magician', '', ''),
    ('physician', 'Doctor', '', ''),
    ('teacher', 'Education', '', ''),
    ('professor', 'Education', '', ''),
    ('athlete', 'Athlete', '', ''),
]

# Talent Types that are usually a SECONDARY trade -- chosen only when the person
# has no primary performing/creative occupation. Keeps e.g. Dove Cameron
# (actor + singer + model) as Actress/Musician rather than Model.
_SECONDARY_TALENT_TYPES = {'Model'}

# discovered sport label -> template subtype term (rest matched literally)
_TALENT_SPORT_ALIAS = {
    'association football': 'Soccer', 'american football': 'Football',
    'track and field': 'Running / Track & Field',
    'athletics': 'Running / Track & Field',
    'mixed martial arts': 'MMA', 'auto racing': 'Racing',
    'motorsport': 'Motorsports', 'professional wrestling': 'Pro Wrestling',
    'ice hockey': 'Ice Hockey', 'basketball': 'Basketball',
    'baseball': 'Baseball', 'tennis': 'Tennis', 'golf': 'Golf',
    'boxing': 'Boxing', 'swimming': 'Swimming', 'gymnastics': 'Gymnastics',
    'cricket': 'Cricket', 'surfing': 'Surfer', 'skateboarding': 'Skateboarding',
}


# A hint can name a sport without describing an athlete. "basketball coach",
# "NFL commentator" and "golf writer" must not export as Talent Type - Athlete.
_NON_ATHLETE_ROLES = (
    'coach', 'manager', 'commentator', 'analyst', 'pundit', 'presenter',
    'anchor', 'host', 'journalist', 'reporter', 'writer', 'author',
    'broadcaster', 'promoter', 'agent', 'executive', 'owner', 'referee',
    'umpire', 'official', 'trainer', 'scout', 'physio', 'doctor',
    'announcer', 'blogger', 'podcaster', 'youtuber', 'influencer',
)


def _hint_terms_for(hint):
    """Expanded hint terms, via the resolver's expansion when importable."""
    try:
        from metadata_fetcher import _hint_terms
        return _hint_terms(hint)
    except Exception:
        return [w for w in str(hint or '').lower().replace('-', ' ').split()
                if w]


def _hint_sport(hint):
    """Template sport term named by an Ops profession hint, or ''.
    Runs the hint through the same expansion the resolver uses, so "NBA
    basketball" and "soccer player" land on 'Basketball' / 'Soccer'."""
    if not hint:
        return ''
    low = str(hint).lower()
    if any(r in low for r in _NON_ATHLETE_ROLES):
        return ''      # names a sport, but describes a non-playing role
    terms = _hint_terms_for(hint)
    tset = set(terms)
    # longest alias keys first so 'american football' beats bare 'football'
    for label in sorted(_TALENT_SPORT_ALIAS, key=len, reverse=True):
        if label in tset:
            return _TALENT_SPORT_ALIAS[label]
    for label in sorted(_TALENT_SPORT_ALIAS, key=len, reverse=True):
        if any(label in t for t in terms):
            return _TALENT_SPORT_ALIAS[label]
    # Bare "football" is deliberately NOT resolved here: it means soccer in most
    # of the world and gridiron in the US. Leave it to the resolved person's own
    # P641 sport claim rather than guessing a subtype we may have to unpick.
    return ''


def _occ_entry(occ):
    """First _TALENT_OCC_MAP entry matching one occupation label, or None."""
    o = str(occ).lower()
    for kw, typ, skind, sterm in _TALENT_OCC_MAP:
        if kw in o:
            return (typ, skind, sterm)
    return None


def _talent_classify(metadata):
    """(talent_type_line, subtype_line) from the Ops profession hint first,
    then discovered occupations/sports.

    Occupation priority used to be the position of a keyword in
    _TALENT_OCC_MAP, which is hand-ordered with 'rapper'/'singer' above
    'actor'. That silently misclassified anyone with a side career -- Mark
    Wahlberg came back "Musician - Rapper" because Wikidata lists rapper
    among his occupations at all. We now walk the occupations in the order
    WIKIDATA returns them (P106 is roughly prominence-ordered) and take the
    first that maps to a known type, so the person's primary trade wins.
    """
    occs = [str(o).lower() for o in (metadata.get('occupations') or [])]
    sports = [str(s).lower() for s in (metadata.get('sports') or [])]
    gender = str(metadata.get('gender') or '')
    hint = str(metadata.get('profession') or '').strip()
    if metadata.get('hint_rejected'):
        hint = ''   # every candidate contradicted it; do not classify from it
    ttype = subtype = ''

    # 1) the Ops-supplied professional details win when they name a type or a
    #    sport -- that is the entire point of collecting them.
    if hint:
        hsport = _hint_sport(hint)
        if hsport:
            ttype = 'Athlete'
            subtype = (_tref().talent_subtype_for('Athlete', hsport)
                       if _tref() else '') or \
                f"Talent Subtype - Athlete - {hsport}"
        else:
            # Match the EXPANDED terms, not the raw string: otherwise
            # "actress"/"DJ"/"TV host" never hit _TALENT_OCC_MAP and the whole
            # non-sport half of the alias table goes unused.
            hit = None
            for t in [hint] + _hint_terms_for(hint):
                hit = _occ_entry(t)
                if hit:
                    break
            if hit:
                ttype, skind, sterm = hit
                if skind and sterm:
                    subtype = (_tref().talent_subtype_for(skind, sterm)
                               if _tref() else '') or \
                        f"Talent Subtype - {skind} - {sterm}"

    # 2) otherwise fall back to what Wikidata discovered. A sport-adjacent hint
    #    ("basketball coach") suppresses the P641 shortcut too -- most coaches
    #    and commentators carry a sport claim, so without this the guard above
    #    would be bypassed one line later.
    hint_is_non_athlete = bool(hint) and any(
        r in hint.lower() for r in _NON_ATHLETE_ROLES)
    if not ttype and sports and not hint_is_non_athlete:
        ttype = 'Athlete'
        term = _TALENT_SPORT_ALIAS.get(sports[0], sports[0].title())
        if _tref():
            subtype = _tref().talent_subtype_for('Athlete', term)
        if not subtype:
            subtype = f"Talent Subtype - Athlete - {term}"
    elif not ttype:
        # Walk Wikidata's own order, but let a primary trade (Actor, Musician,
        # ...) outrank a secondary one (Model): a model who also acts or sings
        # is classified by the headline trade, not by 'model'.
        primary = secondary = None
        for o in occs:
            hit = _occ_entry(o)
            if not hit:
                continue
            if hit[0] in _SECONDARY_TALENT_TYPES:
                secondary = secondary or hit
            else:
                primary = hit
                break
        hit = primary or secondary
        if hit:
            ttype, skind, sterm = hit
            if skind and sterm:
                subtype = (_tref().talent_subtype_for(skind, sterm)
                           if _tref() else '') or \
                    f"Talent Subtype - {skind} - {sterm}"
    if ttype == 'Actor' and gender == 'Gender - Woman':
        ttype = 'Actress'
    if ttype == 'Politician':
        subtype = ('Talent Subtype - Politician - United States'
                   if metadata.get('us_citizen')
                   else 'Talent Subtype - Politician - International')
    return (f"Talent Type - {ttype}" if ttype else '', subtype)


def create_talent_row(title, metadata=None, respect_title_dar=False):
    """Create a Talent row in the 38-column BrandDef schema.
    Values present in `metadata` always win over computed defaults.

    respect_title_dar: when False (generation) talent brands are always
    emitted as DAR rows, which is the ingest template's behaviour. When True
    (Review) the uploaded title governs: a name WITHOUT a '- DAR' suffix is a
    base row and must be checked against 'Competitive View', not
    'Pristine DAR Brands'."""
    metadata = metadata or {}
    clean_name = _strip_dar_suffix(title)
    clean_name = _clean_title_text(clean_name)
    is_dar = _is_dar_title(title) if respect_title_dar else True
    out_title = f"{clean_name} - DAR" if is_dar else clean_name
    _review = bool(metadata.get('needs_review'))

    # sub-category: Subtype \n Gender \n Talent Type (template CONCAT order)
    _sub = str(metadata.get('title_sub_category') or '').strip()
    if not _sub:
        ttype_line, subtype_line = _talent_classify(metadata)
        if not ttype_line and not _review:
            # Template default. Deliberately NOT applied to unresolved rows:
            # stamping "Media Personality" on a person we could not identify
            # turns a visible gap into an invisible wrong answer.
            ttype_line = 'Talent Type - Media Personality'
        gender_line = str(metadata.get('gender') or '').strip()
        _sub = "\n".join(x for x in (subtype_line, gender_line, ttype_line) if x)

    # twitter_search_terms: same logic as Movies/TV Shows (talent = DAR row)
    gen_terms, _ = generate_search_terms(
        clean_name, '', None, is_dar,
        twitter_handle=str(metadata.get('twitter_handle') or ''))

    def mv(key, default=''):
        v = metadata.get(key, '')
        return v if v not in (None, '') else default

    row = {
        'brand_id': metadata.get('brand_id', ''),
        'title': out_title,
        'title_category': 'Talent',
        'title_sub_category': _sub,
        'genre': metadata.get('genre', ''),
        'primary_genre': metadata.get('primary_genre', ''),
        'rovi_id': metadata.get('rovi_id', ''),
        'ticker_symbol': metadata.get('ticker_symbol', ''),
        'title_content_windows': metadata.get('title_content_windows', ''),
        'companies': mv('companies', 'Pristine Brand'),
        'brand_set': mv('brand_set', TALENT_DEFAULT_BRAND_SET
                        if is_dar else TALENT_BASE_BRAND_SET),
        'active': mv('active', 't'),
        'released_on': metadata.get('released_on', ''),
        'box_office': metadata.get('box_office', ''),
        'street_date': metadata.get('street_date', ''),
        'gross_screen': metadata.get('gross_screen', ''),
        'opening_weekend_box_office': metadata.get('opening_weekend_box_office', ''),
        'network': metadata.get('network', ''),
        'facebook_page': metadata.get('facebook_page', ''),
        'twitter_handle': metadata.get('twitter_handle', ''),
        'instagram_user': str(metadata.get('instagram_user') or '').lower(),
        'youtube_channel_username': metadata.get('youtube_channel_username', ''),
        'tiktok_user': metadata.get('tiktok_user', ''),
        'threads_page': metadata.get('threads_page', ''),
        'linkedin_page': metadata.get('linkedin_page', ''),
        'tumblr_page': metadata.get('tumblr_page', ''),
        'pinterest_user_username': metadata.get('pinterest_user_username', ''),
        'pinterest_board': metadata.get('pinterest_board', ''),
        'wikipedia_page': metadata.get('wikipedia_page', ''),
        'rottentomatoes': metadata.get('rottentomatoes', ''),
        'imdb_id': metadata.get('imdb_id', ''),
        'metacritic': metadata.get('metacritic', ''),
        'facebook_search_terms': metadata.get('facebook_search_terms', ''),
        'twitter_search_terms': mv('twitter_search_terms', gen_terms),
        'instagram_search_terms': metadata.get('instagram_search_terms', ''),
        'tumblr_search_terms': metadata.get('tumblr_search_terms', ''),
        'twitter_search_term_keywords': metadata.get('twitter_search_term_keywords', ''),
        'youtube_search_terms': metadata.get('youtube_search_terms', ''),
        'url_managers': metadata.get('url_managers', ''),
    }
    if _review:
        # Underscore keys are stripped by the reindex(columns=...) in
        # _rows_to_workbook, so the 38-column BrandDef schema is untouched --
        # they only feed the separate 'Needs Review' sheet and the preview.
        row['_needs_review'] = True
        row['_review_reason'] = str(metadata.get('review_reason') or
                                    'Could not resolve this person.')
        row['_review_profession'] = str(metadata.get('profession') or '')
    return row


# ===================== Publishers (BrandDefinitionReport schema) =====================
# Publisher brands export in the 40-column BrandDefinitionReport / BrandIngest
# format (learned from the Brand Definition Report template): ONE ' - DAR' row
# per publication -- no regular twin, like Talent. title_category 'Publishers',
# companies 'Pristine Brand', brand_set 'LF // Publishing\nPristine DAR Brands',
# an optional 'Publication Type - X' sub-category, and '#name|DAR|DAR' twitter
# search terms. genre / box-office / ratings (RT, IMDb, Metacritic) stay blank --
# publishing brands are not rated titles. network carries the parent publisher.
PUBLISHER_COLUMNS = _export_cols([
    'brand_id', 'title', 'title_created_date', 'title_category',
    'title_sub_category', 'genre', 'primary_genre', 'iso_mic', 'stock_exchange',
    'ticker_symbol', 'companies', 'brand_set', 'composite_brand_set', 'active',
    'released_on', 'domestic_opening_weekend_box_office',
    'domestic_opening_weekend_screens', 'domestic_opening_weekend_rank',
    'street_date', 'network', 'facebook_page', 'facebook_verified',
    'twitter_handle', 'twitter_verified', 'instagram_user',
    'youtube_channel_username', 'youtube_channel_company', 'tiktok_user',
    'linkedin_page', 'threads_page', 'pinterest_user_username',
    'pinterest_board', 'wikipedia_page', 'rottentomatoes', 'imdb_id',
    'metacritic', 'twitter_search_terms', 'instagram_business_hashtags',
    'twitter_search_term_keywords', 'last_reviewed',
])

PUBLISHER_DEFAULT_BRAND_SET = "LF // Publishing\nPristine DAR Brands"
PUBLISHER_BASE_BRAND_SET = "LF // Publishing\nCompetitive View"


def create_publisher_row(title, metadata=None, respect_title_dar=False):
    """Create a Publisher row in the 40-column BrandDefinitionReport schema.

    Publisher brands are DAR rows: one ' - DAR' row per publication, no twin.
    Any value present in `metadata` (an uploaded/payload row or auto-discovered
    brand data) always wins over the computed default, matching the app's other
    row builders.
    """
    metadata = metadata or {}
    clean_name = _strip_dar_suffix(title)
    is_dar = _is_dar_title(title) if respect_title_dar else True
    out_title = f"{clean_name} - DAR" if is_dar else clean_name

    # sub-category: 'Publication Type - X' when known; blank is valid (some
    # template rows carry no publication type, e.g. iMore).
    _sub = str(metadata.get('title_sub_category') or '').strip()

    # twitter_search_terms: DAR row -> '@handle|DAR|DAR' + '#name|DAR|DAR'
    gen_terms, _ = generate_search_terms(
        clean_name, '', None, is_dar,
        twitter_handle=str(metadata.get('twitter_handle') or ''))

    def mv(key, default=''):
        v = metadata.get(key, '')
        return v if v not in (None, '') else default

    row = {
        'brand_id': metadata.get('brand_id', ''),
        'title': out_title,
        'title_created_date': mv('title_created_date',
                                 datetime.now().strftime('%Y-%m-%d')),
        'title_category': mv('title_category', 'Publishers'),
        'title_sub_category': _sub,
        'genre': metadata.get('genre', ''),
        'primary_genre': metadata.get('primary_genre', ''),
        'iso_mic': metadata.get('iso_mic', ''),
        'stock_exchange': metadata.get('stock_exchange', ''),
        'ticker_symbol': metadata.get('ticker_symbol', ''),
        'companies': mv('companies', 'Pristine Brand'),
        'brand_set': mv('brand_set', PUBLISHER_DEFAULT_BRAND_SET
                        if is_dar else PUBLISHER_BASE_BRAND_SET),
        'composite_brand_set': metadata.get('composite_brand_set', ''),
        'active': _norm_bool(metadata.get('active', True)),
        'released_on': metadata.get('released_on', ''),
        'domestic_opening_weekend_box_office': metadata.get('domestic_opening_weekend_box_office', ''),
        'domestic_opening_weekend_screens': metadata.get('domestic_opening_weekend_screens', ''),
        'domestic_opening_weekend_rank': metadata.get('domestic_opening_weekend_rank', ''),
        'street_date': metadata.get('street_date', ''),
        'network': metadata.get('network', ''),
        'facebook_page': metadata.get('facebook_page', ''),
        'facebook_verified': metadata.get('facebook_verified', ''),
        'twitter_handle': metadata.get('twitter_handle', ''),
        'twitter_verified': metadata.get('twitter_verified', ''),
        'instagram_user': str(metadata.get('instagram_user') or '').lower(),
        'youtube_channel_username': metadata.get('youtube_channel_username', ''),
        'youtube_channel_company': metadata.get('youtube_channel_company', ''),
        'tiktok_user': metadata.get('tiktok_user', ''),
        'linkedin_page': metadata.get('linkedin_page', ''),
        'threads_page': metadata.get('threads_page', ''),
        'pinterest_user_username': metadata.get('pinterest_user_username', ''),
        'pinterest_board': metadata.get('pinterest_board', ''),
        'wikipedia_page': metadata.get('wikipedia_page', ''),
        'rottentomatoes': metadata.get('rottentomatoes', ''),
        'imdb_id': metadata.get('imdb_id', ''),
        'metacritic': metadata.get('metacritic', ''),
        'twitter_search_terms': mv('twitter_search_terms', gen_terms),
        'instagram_business_hashtags': metadata.get('instagram_business_hashtags', ''),
        'twitter_search_term_keywords': metadata.get('twitter_search_term_keywords', ''),
        'last_reviewed': metadata.get('last_reviewed', ''),
    }
    return row


# ===================== Video Games (BDR schema) =====================
# Games export in the 39-column Video-Game BDR format. Like movies/TV they
# get a base row (Operations - Core Title, brand_set 'Competitive View') and
# a ' - DAR' twin (DAR labels, brand_set 'LF // Video Games // Games').
GAME_COLUMNS = [
    'brand_id', 'title', 'title_category', 'title_sub_category', 'genre',
    'primary_genre', 'rovi_id', 'ticker_symbol', 'title_content_windows',
    'companies', 'brand_set', 'active', 'released_on', 'box_office',
    'street_date', 'gross_screen', 'opening_weekend_box_office', 'network',
    'brand_listing_hidden', 'facebook_page', 'twitter_handle', 'instagram_user',
    'youtube_channel_username', 'tiktok_user', 'threads_page', 'tumblr_page',
    'pinterest_user_username', 'pinterest_board', 'wikipedia_page',
    'rottentomatoes', 'imdb_id', 'metacritic', 'facebook_search_terms',
    'twitter_search_terms', 'instagram_search_terms', 'tumblr_search_terms',
    'twitter_search_term_keywords', 'youtube_search_terms',
    'reddit_search_terms', 'url_managers',
]

GAME_DAR_BRAND_SET = "LF // Video Games // Games\nPristine DAR Brands"

# Placeholders for the Video Game fields that are mandatory. They are loud on
# purpose: a flagged cell gets fixed, a blank one ships.
GAME_CONFIRM_DEVELOPER = "«CONFIRM developer»"
GAME_CONFIRM_PLATFORMS = "«CONFIRM platforms»"
GAME_CONFIRM_NETWORK = "«CONFIRM network (publisher)»"
# fixed clause tails from the ingest template (incl. its 'Swtich 2' spelling)
_GAME_KW_TAIL = ('"Video Game" OR Playstation OR iOS OR PS4 OR PS5 OR Xbox OR '
                 'Switch OR Swtich 2 OR PC')
_GAME_RD_TAIL = ('"Video Game" | Playstation | iOS | PS4 | PS5 | Xbox | '
                 'Switch | Switch 2 | PC')

# discovered platform label -> template platform tail. Keys are lower-cased and
# cover the spellings Wikidata AND Metacritic use for the same platform, so a
# label like 'Xbox Series X and Series S' or 'PlayStation 5 Pro' normalises
# instead of being silently dropped from the sub-category cell.
_GAME_PLATFORM_ALIAS = {
    'playstation 5': 'PS5', 'playstation 5 pro': 'PS5', 'ps5': 'PS5',
    'playstation 4': 'PS4', 'playstation 4 pro': 'PS4', 'ps4': 'PS4',
    'playstation 2': 'PS2', 'playstation': 'PS5',
    'xbox series x': 'Xbox Series X', 'xbox series x/s': 'Xbox Series X',
    'xbox series x|s': 'Xbox Series X', 'xbox series s': 'Xbox Series X',
    'xbox series x and series s': 'Xbox Series X',
    'xbox series x and s': 'Xbox Series X', 'xbox series': 'Xbox Series X',
    'xbox one': 'Xbox One', 'xbox one x': 'Xbox One',
    'nintendo switch 2': 'Switch 2', 'switch 2': 'Switch 2',
    'nintendo switch': 'Switch', 'switch': 'Switch',
    'microsoft windows': 'PC', 'windows': 'PC', 'windows pc': 'PC',
    'pc': 'PC', 'macos': 'PC', 'mac os': 'PC', 'linux': 'PC',
    'ios': 'Mobile', 'ipados': 'Mobile', 'android': 'Mobile',
    'game boy': 'Game Boy',
}


def _game_hashtag(name):
    """Template hashtag cleaning: case preserved; '&'->'and', '+'->'plus';
    removes space : , - ! ' . \\ ( )"""
    s = str(name or '')
    for a, b in ((' ', ''), (':', ''), (',', ''), ('-', ''), ('!', ''),
                 ("'", ''), ('.', ''), ('&', 'and'), ('+', 'plus'),
                 ('\\', ''), ('(', ''), (')', '')):
        s = s.replace(a, b)
    return '#' + s


# The six platform values a Video Game title_sub_category may carry, in the
# order the 2026-07-31 ingest used them. Only the platforms a game actually
# releases on are emitted - the list is the vocabulary, not a checklist - so a
# PC-only indie gets one Platform line and a full multiplatform release gets six.
GAME_PLATFORM_VOCAB = ["PC", "PS5", "PS4", "Switch 2", "Xbox One", "Xbox Series X"]

# Anything outside the vocabulary is folded into its nearest member; a platform
# with no sensible equivalent (PS2, Game Boy, Mobile) is left out of
# title_sub_category rather than inventing a seventh value.
_GAME_PLATFORM_FOLD = {
    'Switch': 'Switch 2',
    'Xbox Series S': 'Xbox Series X',
}


def _game_platform_lines(platforms):
    """`Platform - X` lines for title_sub_category, vocabulary-ordered.

    Returns at most six lines, ordered by :data:`GAME_PLATFORM_VOCAB` rather than
    by the order the source listed them, so two games on the same platforms
    always produce byte-identical cells.
    """
    wanted = set()
    for p in (platforms or []):
        pl = str(p).strip()
        if not pl:
            continue
        name = _GAME_PLATFORM_ALIAS.get(pl.lower(), pl)
        name = _GAME_PLATFORM_FOLD.get(name, name)
        if name in GAME_PLATFORM_VOCAB:
            wanted.add(name)

    out = []
    for name in GAME_PLATFORM_VOCAB:
        if name not in wanted:
            continue
        line = (_tref().game_platform_for(name) if _tref() else '') or f"Platform - {name}"
        if line not in out:
            out.append(line)
    return out[:6]


def _game_title_variants(clean_title):
    """Title spellings used in a game's youtube_channel_username lines.

    Titles with a colon get TWO variants: the title as written first, then the
    punctuation-stripped form. (Note the order is the opposite of the Movies/TV
    `_title_variants` helper - the games ingest writes them this way round.)
    """
    stripped = re.sub(r'\s+', ' ', re.sub(r'\s*:\s*', ' ', clean_title)).strip()
    return [clean_title, stripped] if stripped != clean_title else [clean_title]


def _game_youtube_lines(channels, clean_title):
    """'<channel>|<title variant>' for every channel x title variant pair.

    Two or more channels therefore share the one cell, one per line - a game can
    legitimately have a franchise or regional channel besides its main one.
    """
    lines = []
    for ch in channels or []:
        ch = str(ch).strip()
        if not ch:
            continue
        for variant in _game_title_variants(clean_title):
            line = ch + variant if ch.endswith('|') else f"{ch}|{variant}"
            if line not in lines:
                lines.append(line)
    return "\n".join(lines)


def _game_search_terms(clean_title, is_dar):
    """twitter_search_terms for a Video Game.

    Deliberately NOT `generate_search_terms`: the games ingest preserves the
    title's capitalisation, appends the literal 'videoGame' rather than the
    publisher name, and carries a single '|DAR' label, e.g.

        #Akatori|DAR
        #AkatorivideoGame|DAR
    """
    label = "DAR" if is_dar else "Operations - Core Title"
    tag = _game_hashtag(clean_title)
    return f"{tag}|{label}\n{tag}videoGame|{label}"


def create_game_row(title, metadata=None):
    """Create a Video Game row in the 39-column BDR schema.
    Values present in `metadata` always win over computed defaults."""
    metadata = metadata or {}
    is_dar = _is_dar_title(title)
    clean_title = re.sub(r"\s*-\s*DAR\s*$", "", title, flags=re.IGNORECASE).strip()
    label = "DAR" if is_dar else "Operations - Core Title"

    developer = str(metadata.get('developer') or '').strip()
    dev_line = developer if developer.startswith('Developer - ') else \
        (f"Developer - {developer}" if developer else '')
    dev_name = dev_line.replace('Developer - ', '', 1)

    # network = the PUBLISHER, and it is mandatory for a Video Game. When it is
    # self-published the developer is the publisher, so fall back to that before
    # flagging the cell for Ops.
    publisher = str(metadata.get('network') or '').strip() or dev_name or GAME_CONFIRM_NETWORK

    # sub-category = Developer line + one Platform line per applicable platform.
    # Both parts are mandatory: a blank cell here silently breaks the ingest, so
    # a missing half is flagged instead of omitted.
    _sub = str(metadata.get('title_sub_category') or '').strip()
    if not _sub:
        _plat_lines = _game_platform_lines(metadata.get('platforms'))
        _sub = "\n".join([dev_line or GAME_CONFIRM_DEVELOPER]
                         + (_plat_lines or [GAME_CONFIRM_PLATFORMS]))

    # genre (single, per template) + mapped primary
    _genre = str(metadata.get('genre') or '').split('\n')[0].strip()
    _primary = str(metadata.get('primary_genre') or '').strip()
    if not _primary and _genre:
        _primary = (_tref().game_primary_genre(_genre) if _tref() else '') or _genre

    # youtube_channel_username: '<channel>|<title variant>' per line. The game's
    # OWN channel(s) win; the publisher's channel is the fallback. A title with a
    # colon gets two lines per channel - as written, then punctuation-stripped -
    # so both spellings are matched (as in the 2026-07-31 ingest).
    _yt = str(metadata.get('youtube_channel_username') or '').strip()
    if not _yt:
        _channels = [u.strip() for u in
                     str(metadata.get('youtube_own_channel') or '').splitlines() if u.strip()]
        if not _channels and publisher:
            # (Oct 2026) publisher channel resolved LIVE; template = fallback
            pinfo = _tref().game_publisher(publisher) if _tref() else None
            _pub_yt = _network_youtube(
                publisher, metadata,
                fallback=(pinfo.get('youtube') if pinfo else '') or '',
                scheme='https')
            if _pub_yt:
                _channels = [_pub_yt]
        _yt = _game_youtube_lines(_channels, clean_title)

    # developer keyword clauses (template tables; constructed fallback)
    dinfo = (_tref().game_developer(dev_name) if (_tref() and dev_name) else None) or {}
    tw_clause = dinfo.get('twitter_clause') or \
        (f'{_game_hashtag(dev_name)} OR "{dev_name}"' if dev_name else '"Video Game"')
    rd_clause = dinfo.get('reddit_clause') or \
        (f'{_game_hashtag(dev_name)} | "{dev_name}"' if dev_name else '"Video Game"')

    gen_terms = _game_search_terms(clean_title, is_dar)
    kw_tail = "|DAR|DAR|2021-01-01" if is_dar else \
        "|Operations - Core Title|Operations - Core Title"
    # no developer: the tail already carries "Video Game" -- don't repeat it
    gen_kw = (f'("{clean_title}") ({tw_clause} OR {_GAME_KW_TAIL}){kw_tail}' if dev_name
              else f'("{clean_title}") ({_GAME_KW_TAIL}){kw_tail}')
    gen_reddit = (f'("{clean_title}") ({rd_clause} | {_GAME_RD_TAIL})' if dev_name
                  else f'("{clean_title}") ({_GAME_RD_TAIL})') + \
        ("|2021-01-01" if is_dar else "")

    def mv(key, default=''):
        v = metadata.get(key, '')
        return v if v not in (None, '') else default

    row = {
        'brand_id': metadata.get('brand_id', ''),
        'title': title,
        'title_category': 'Video Game',
        'title_sub_category': _sub,
        'genre': _genre,
        'primary_genre': _primary,
        'rovi_id': metadata.get('rovi_id', ''),
        'ticker_symbol': metadata.get('ticker_symbol', ''),
        'title_content_windows': metadata.get('title_content_windows', ''),
        'companies': mv('companies', 'Pristine Brand' if is_dar else 'Unknown'),
        'brand_set': mv('brand_set',
                        GAME_DAR_BRAND_SET if is_dar else 'Competitive View'),
        'active': mv('active', 't'),
        'released_on': metadata.get('released_on', ''),
        'box_office': metadata.get('box_office', ''),
        'street_date': metadata.get('street_date', ''),
        'gross_screen': metadata.get('gross_screen', ''),
        'opening_weekend_box_office': metadata.get('opening_weekend_box_office', ''),
        'network': publisher,
        'brand_listing_hidden': mv('brand_listing_hidden', 'f'),
        'facebook_page': metadata.get('facebook_page', ''),
        'twitter_handle': metadata.get('twitter_handle', ''),
        'instagram_user': str(metadata.get('instagram_user') or '').lower(),
        'youtube_channel_username': _yt,
        'tiktok_user': metadata.get('tiktok_user', ''),
        'threads_page': metadata.get('threads_page', ''),
        'tumblr_page': metadata.get('tumblr_page', ''),
        'pinterest_user_username': metadata.get('pinterest_user_username', ''),
        'pinterest_board': metadata.get('pinterest_board', ''),
        'wikipedia_page': metadata.get('wikipedia_page', ''),
        'rottentomatoes': metadata.get('rottentomatoes', ''),
        'imdb_id': metadata.get('imdb_id', ''),
        'metacritic': metadata.get('metacritic', ''),
        'facebook_search_terms': metadata.get('facebook_search_terms', ''),
        'twitter_search_terms': mv('twitter_search_terms', gen_terms),
        'instagram_search_terms': metadata.get('instagram_search_terms', ''),
        'tumblr_search_terms': metadata.get('tumblr_search_terms', ''),
        'twitter_search_term_keywords': mv('twitter_search_term_keywords', gen_kw),
        'youtube_search_terms': metadata.get('youtube_search_terms', ''),
        'reddit_search_terms': mv('reddit_search_terms', gen_reddit),
        'url_managers': metadata.get('url_managers', ''),
    }
    return row


def make_row(title, is_movie, network="", metadata=None, talent=False, game=False,
             publisher=False, respect_title_dar=False):
    """Dispatch: movies (42-col), TV (39-col BrandIngest), Talent (38-col
    BrandDef), Video Games (39-col BDR), Publishers (40-col BrandDefinitionReport)."""
    if talent:
        return create_talent_row(title, metadata,
                                 respect_title_dar=respect_title_dar)
    if game:
        return create_game_row(title, metadata)
    if publisher:
        return create_publisher_row(title, metadata,
                                    respect_title_dar=respect_title_dar)
    if is_movie:
        return create_row(title, is_movie, network, metadata)
    return create_tv_row(title, network, metadata)


def _strip_language_subcategory(sub):
    """Drop any 'Language Type - ...' line from a title_sub_category value.

    Movies do not carry Language Type in their sub-category (it belongs to TV
    Shows), so it is removed regardless of source: an explicit upload, the
    per-network subcategory map, or a reference-template default.
    """
    lines = [ln for ln in str(sub or '').split('\n')
             if not ln.strip().lower().startswith('language type')]
    return '\n'.join(lines)


def create_row(title, is_movie, network="", metadata=None):
    """Create a data row for a title - every movie column populated.

    Any value present in `metadata` overrides the computed default, so an
    uploaded row's channels (and every other field) are preserved.
    """
    metadata = metadata or {}
    is_dar = _is_dar_title(title)
    clean_title = re.sub(r"\s*-\s*DAR\s*$", "", title, flags=re.IGNORECASE).strip()
    # a trailing '(2026)' / '(Studio)' disambiguator stays in the title column
    # but is ignored for social fields and search terms
    social_title = _strip_disambiguator(clean_title)
    title_category = "Movies" if is_movie else "TV Shows"

    # Effective network = discovered/explicit network, else the passed arg;
    # normalise raw distributor -> LF network label (e.g. "Lionsgate" -> "Lionsgate / Summit").
    eff_network = (str(metadata.get('network') or network or '')).strip()
    _net_raw = eff_network
    _net_known = True
    if REF is not None and eff_network:
        eff_network, _net_known = resolve_network(eff_network, is_movie=True)

    # studio record from the Ops ingest template (authoritative when present)
    sinfo = _tref().film_studio(eff_network) if (_tref() and eff_network) else None

    # sub-category is shared by the base title AND its DAR twin
    _sub_explicit = str(metadata.get('title_sub_category') or '').strip()
    _sub = _sub_explicit
    _scale = str(metadata.get('release_scale') or '').strip().title()
    if not _sub and sinfo:
        # template-driven: Release scale + Studio Type. Movies deliberately omit
        # Language Type from title_sub_category.
        stype = sinfo.get('studio_type') or 'Studio - Independent'
        # no source said Wide/Limited: a major studio's theatrical release is
        # Wide, everyone else defaults to Limited (as before)
        scale = _scale if _scale in ('Wide', 'Limited') else (
            'Wide' if stype.strip().lower() == 'studio - major' else 'Limited')
        _sub = f"Release - {scale}\n{stype}"
    if not _sub and REF is not None:
        _sub = REF.subcategory_for(eff_network)
    if not _sub:
        _sub = 'Release - Limited\nStudio - Independent'
    # the upcoming-release-movies calendar knows the actual Wide/Limited scale;
    # it overrides the per-network default (but never an explicit upload value)
    if _scale in ('Wide', 'Limited') and not _sub_explicit:
        _sub = re.sub(r'Release - (Wide|Limited)', 'Release - ' + _scale, _sub)
    # Movies never carry a Language Type line in title_sub_category; strip it from
    # whatever source produced _sub (network subcategory map, reference default,
    # or an explicit upload).
    if is_movie:
        _sub = _strip_language_subcategory(_sub)
    is_wide = 'release - wide' in _sub.lower()

    # curated PARENT company of the network (e.g. Warner Bros. -> Warner Bros. Pictures)
    parent = (sinfo.get('company') if sinfo else '') or \
        (REF.companies_for(eff_network) if (REF is not None and eff_network) else "")
    if parent == 'Unknown':
        parent = ''

    if is_dar:
        companies = "Pristine Brand"
        if is_movie:
            brand_set = "LF // Film - Majors + Independents\nPristine DAR Brands"
        else:
            brand_set = "Pristine DAR Brands"
        # major-studio DAR rows also carry the corporate roll-up brand sets
        # (per-studio block from the ingest template; inline map as fallback)
        rollup = ""
        if _tref():
            # the template's roll-up sheet may key by studio OR parent company
            rollup = _tref().film_rollup(eff_network) or _tref().film_rollup(parent)
        if not rollup and REF is not None and parent:
            rollup = REF.dar_rollup_for(parent)
        if rollup:
            brand_set += "\n" + rollup
    else:
        companies = parent or "Unknown"
        brand_set = "Competitive View"
        # Wide theatrical releases carry an extra brand_set line
        if is_wide:
            brand_set += "\n[Data Feed] Film - Wide Release + Custom Requests"

    # Release year for search-term generation
    rel = str(metadata.get('released_on') or metadata.get('title_created_date') or '')
    year = rel[:4] if rel[:4].isdigit() else ''

    gen_terms, gen_keywords = generate_search_terms(
        social_title, eff_network, year, is_dar,
        twitter_handle=str(metadata.get('twitter_handle') or ''),
        network_clause=(sinfo.get('twitter_clause') if sinfo else ''))

    # normalise genre tokens to the LF taxonomy (Sci-Fi -> Sci Fi, etc.)
    _genre = metadata.get('genre', '')
    _primary = metadata.get('primary_genre', '')
    if REF is not None and _genre:
        _genre, _primary_fix = REF.normalize_genres(_genre)
        if not _primary:            # keep a provided primary_genre; else derive
            _primary = _primary_fix
        else:
            # a provided primary that is not an IMDb genre ('Horror Fiction')
            # falls back to the first cleaned genre
            try:
                from metadata_fetcher import map_genre as _map_genre
                _pm = _map_genre(_primary)
                _primary = _pm[0] if _pm else _primary_fix
            except Exception:  # pragma: no cover
                pass

    # YouTube: company channel comes from the network; username lines combine
    # the title's own channel (if any) + '<network channel>|<title>' variants
    # (Oct 2026) the network/studio channel is resolved LIVE for the network
    # found for this title; the template's YouTube column is only a fallback.
    _yt_company = str(metadata.get('youtube_channel_company') or '').strip()
    if not _yt_company and eff_network:
        _tmpl_yt = ''
        if sinfo and sinfo.get('youtube'):
            # movie schema uses http:// URLs; take the first channel if several
            _tmpl_yt = str(sinfo['youtube']).split('\n')[0].strip()
        if not _tmpl_yt and REF is not None:
            _tmpl_yt = REF.youtube_for(eff_network)
        _yt_company = _network_youtube(eff_network, metadata, raw=_net_raw,
                                       company=parent, fallback=_tmpl_yt,
                                       scheme='http')
    _yt_username = str(metadata.get('youtube_channel_username') or '').strip()
    if not _yt_username:
        _yt_username = build_youtube_username(
            _yt_company, social_title,
            own_channel=str(metadata.get('youtube_own_channel') or ''))

    def mv(key, default=''):
        """metadata value, falling back to default when missing OR blank."""
        v = metadata.get(key, '')
        return v if v not in (None, '') else default

    row = {
        'record_type': mv('record_type', 'INGESTED'),
        'brand_id': metadata.get('brand_id', ''),
        'title': title,
        'title_created_date': mv('title_created_date', datetime.now().strftime('%Y-%m-%d')),
        'title_category': mv('title_category', title_category),
        'title_sub_category': _sub,
        'genre': _genre,
        'primary_genre': _primary,
        'iso_mic': metadata.get('iso_mic', ''),
        'stock_exchange': metadata.get('stock_exchange', ''),
        'ticker_symbol': metadata.get('ticker_symbol', ''),
        'companies': mv('companies', companies),
        'brand_set': mv('brand_set', brand_set),
        'composite_brand_set': metadata.get('composite_brand_set', ''),
        'active': _norm_bool(metadata.get('active', True)),
        'released_on': metadata.get('released_on', ''),
        'domestic_opening_weekend_box_office': metadata.get('domestic_opening_weekend_box_office', ''),
        'domestic_opening_weekend_screens': metadata.get('domestic_opening_weekend_screens', ''),
        'domestic_opening_weekend_rank': metadata.get('domestic_opening_weekend_rank', ''),
        'street_date': metadata.get('street_date', ''),
        'network': eff_network,
        'facebook_page': metadata.get('facebook_page', ''),
        'facebook_verified': metadata.get('facebook_verified', ''),
        'twitter_handle': metadata.get('twitter_handle', ''),
        'twitter_verified': metadata.get('twitter_verified', ''),
        'instagram_user': metadata.get('instagram_user', ''),
        'youtube_channel_username': _yt_username,
        'youtube_channel_company': _yt_company,
        'tiktok_user': metadata.get('tiktok_user', ''),
        'linkedin_page': metadata.get('linkedin_page', ''),
        'threads_page': metadata.get('threads_page', ''),
        'pinterest_user_username': metadata.get('pinterest_user_username', ''),
        'pinterest_board': metadata.get('pinterest_board', ''),
        'wikipedia_page': metadata.get('wikipedia_page', ''),
        'rottentomatoes': metadata.get('rottentomatoes', ''),
        'imdb_id': metadata.get('imdb_id', ''),
        'metacritic': metadata.get('metacritic', ''),
        'twitter_search_terms': mv('twitter_search_terms', gen_terms),
        'instagram_business_hashtags': metadata.get('instagram_business_hashtags', ''),
        'twitter_search_term_keywords': mv('twitter_search_term_keywords', gen_keywords),
        'url_managers': metadata.get('url_managers', ''),
        'last_reviewed': metadata.get('last_reviewed', ''),
    }

    if not row.get('url_managers'):
        row['url_managers'] = generate_url_managers(row)

    # Attribution window (Sep 2026) -- Movies DAR rows only. Stamped LAST, so
    # url_managers and twitter_search_terms above keep the bare handle.
    # the trailer date is not a schema column, so the built row would lose it --
    # apply_batch_attribution_windows() needs it to stamp a row that only the
    # batch can prove qualifies. Private key: dropped from every export.
    _trailer = trailer_date_from(metadata)
    if _trailer:
        row['_trailer_released_on'] = _trailer

    _attr_window = attribution_window_for(metadata, is_movie, is_dar)
    if _attr_window:
        apply_attribution_window(row, _attr_window)
        row['_attribution_window'] = _attr_window
    elif (ATTRIBUTION_WINDOW_ENABLED and is_movie and is_dar
            and attribution_qualifies(metadata) is True
            and any(str(row.get(c) or '').strip()
                    for c in ATTRIBUTION_WINDOW_COLUMNS)):
        # this row DOES need a window (an earlier title used these accounts)
        # but no trailer date was found -- say so rather than shipping it bare
        row['_needs_review'] = True
        _ar = ('No official trailer date found -- attribution window not '
               'applied. Add a trailer_release_date column to set it manually.')
        _prev_ar = str(row.get('_review_reason') or '').strip()
        row['_review_reason'] = (_prev_ar + '; ' + _ar) if _prev_ar else _ar

    # Rule 1 (Aug 2026): Movies & TV Shows must carry genre, primary_genre and
    # released_on. If auto-discovery could not fill one, surface the row in
    # "Needs Review" rather than shipping a blank mandatory column.
    _missing = [c for c in ('genre', 'primary_genre', 'released_on')
                if not str(row.get(c) or '').strip()]
    if metadata.get('needs_review'):
        row['_needs_review'] = True
        row['_review_reason'] = str(metadata.get('review_reason')
                                    or row.get('_review_reason') or '')
    if _missing:
        row['_needs_review'] = True
        _reason = (f"Missing mandatory {', '.join(_missing)} "
                   f"(required for {title_category})")
        _prev = str(row.get('_review_reason') or '').strip()
        row['_review_reason'] = (_prev + '; ' + _reason) if _prev else _reason

    # network must exist in our database (Sep 2026: 'Paramount Pictures' was
    # shipped for 'The Rescue' although the database label is 'Paramount')
    if eff_network and not _net_known:
        _add_review(row, f"Network '{_net_raw}' is not in the studio database "
                         f"-- map it to an existing network before ingest")
    _surface_discovery_notes(row, metadata)
    return row


def _add_review(row, reason):
    """Flag a row for the Needs Review sheet, appending (never replacing)."""
    reason = str(reason or '').strip()
    if not reason:
        return
    row['_needs_review'] = True
    prev = str(row.get('_review_reason') or '').strip()
    if reason in prev:
        return
    row['_review_reason'] = (prev + '; ' + reason) if prev else reason


def _surface_discovery_notes(row, metadata):
    """Carry auto-discovery warnings (release-year mismatches, conflicting
    release scale / network between sources, same-named titles, unconfirmed
    social handles) onto the Needs Review sheet so nothing is silent."""
    notes = []
    if metadata.get('_imdb_year_note'):
        notes.append(metadata['_imdb_year_note'])
    notes += list(metadata.get('_year_notes') or [])
    notes += list(metadata.get('_review_notes') or [])
    for n in notes:
        _add_review(row, n)


_NON_INGEST_SHEETS = ('needs review', 'summary', 'findings')


def _is_ingest_sheet(name, df):
    n = str(name or '').strip().lower()
    if n in _NON_INGEST_SHEETS or n.startswith('gemini') or n.startswith('reviewed'):
        return False
    return any(str(c).strip().lower() == 'title' for c in df.columns)


def _read_upload_frames(src):
    """[(sheet_name, DataFrame)] for every INGEST sheet of an upload.

    A mixed TitleForge export has one sheet per template (Movies, TV Shows,
    Talent, Video Games, ...). Only the first sheet used to be read, so every
    other template in the file was silently skipped by Review and by
    Generate-from-file. Helper sheets (Needs Review, Gemini *, a Review's own
    Summary / Findings / Reviewed) are ignored. A CSV is one frame."""
    if isinstance(src, tuple):
        data, filename = src
        stream = BytesIO(data)
    else:
        filename = src.filename
        stream = src
    fn = (filename or '').lower()
    if fn.endswith('.xls'):
        raise ValueError('Old Excel .xls files are not supported -- open the file in '
                         'Excel or Google Sheets and save it as .xlsx (or .csv), then '
                         'upload again.')
    if fn.endswith('.csv'):
        frames = [('Sheet1', pd.read_csv(stream))]
    else:
        book = pd.read_excel(stream, engine='openpyxl', sheet_name=None)
        frames = [(n, d) for n, d in book.items() if _is_ingest_sheet(n, d)] \
            or list(book.items())[:1]
    out = []
    for n, df in frames:
        df.columns = [str(c).strip() for c in df.columns]
        out.append((n, df.where(pd.notnull(df), '')))
    return out


def _read_upload(src):
    """Read an uploaded CSV/XLSX into ONE DataFrame (every ingest sheet,
    stacked; columns a sheet lacks are blank for its rows).
    `src` is a Werkzeug FileStorage OR a (bytes, filename) tuple (used by jobs)."""
    frames = _read_upload_frames(src)
    if len(frames) == 1:
        return frames[0][1]
    df = pd.concat([d for _n, d in frames], ignore_index=True, sort=False)
    return df.where(pd.notnull(df), '')


def _release_hint(src, lower_cols=None):
    """The release date on a row / metadata dict, as a year hint for discovery.
    Video games are as reboot-heavy as films ('Doom' 1993 vs 2016), so the same
    release-date-first rule the movie/TV path uses applies to them."""
    if not src:
        return ''
    for key in ('released_on', 'street_date'):
        col = (lower_cols or {}).get(key, key)
        v = str((src.get(col) if hasattr(src, 'get') else '') or '').strip()
        if v and v.lower() != 'nan':
            return v[:10]
    return ''


_YEAR_NOTE_COLUMNS = (
    ('Wikipedia', 'wikipedia_page'),
    ('Metacritic', 'metacritic'),
    ('Rotten Tomatoes', 'rottentomatoes'),
    ('IMDb', 'imdb_id'),
    ('Network', 'network'),
    ('Release scale', 'title_sub_category'),
    ('Social handles: Instagram', 'instagram_user'),
    ('Social handles: Facebook', 'facebook_page'),
    ('Social handles: X/Twitter', 'twitter_handle'),
    ('Social handles: TikTok', 'tiktok_user'),
    ('Social handles', 'instagram_user'),
)


def _YEAR_NOTE_COLUMN(note):
    """Which column a discovery warning belongs against."""
    for prefix, col in _YEAR_NOTE_COLUMNS:
        if str(note or '').startswith(prefix):
            return col
    return 'released_on'


def _merge_meta(base_meta, title, auto_fetch, is_movie=True):
    """Overlay auto-discovered metadata under any explicit metadata.
    Explicit values always win; auto-discovery only fills missing/blank fields.
    """
    if not auto_fetch:
        return base_meta or {}
    base = base_meta or {}
    # release date first: a known date makes IMDb resolution year-specific
    yr = str(base.get('released_on') or base.get('street_date') or '')
    tt = re.search(r"tt\d{5,}", str(base.get('imdb_id') or base.get('imdb_url') or ''))
    if tt:
        discovered = fetch_metadata_by_tt(tt.group(0), is_movie, title, year_hint=yr) or {}
    else:
        discovered = fetch_metadata(title, is_movie, year_hint=yr) or {}
    merged = dict(discovered)
    for k, v in base.items():
        if v not in (None, ''):
            merged[k] = v
    return merged


def _norm_kind(v, default='movie'):
    """'tvshow'/'TV Shows' -> 'tv'; 'Talent' -> 'talent'; 'Video Game(s)' ->
    'game'; Beauty/Beverages/Sports/General -> their tfx kind;
    else 'movie'. 'mixed' (or blank) falls back to the given default."""
    s = str(v or '').strip().lower()
    if 'talent' in s:
        return 'talent'
    if 'game' in s:
        return 'game'
    if 'publisher' in s:            # 'publisher', 'Publishers'
        return 'publisher'
    if 'beauty' in s:               # 'beauty', 'Health & Beauty'
        return 'beauty'
    if 'beverage' in s:             # 'beverages', 'Beverages'
        return 'beverages'
    if 'sport' in s:                # 'sports', 'Sports Franchise'
        return 'sports'
    if s == 'general':
        return 'general'
    if 'tv' in s:
        return 'tv'
    if s in ('', 'mixed', 'nan', 'none'):
        return default
    return 'movie'


# Idea 2: optional professional-details hint for Talent. Accepted upload column
# names (case-insensitive). Used only for talent -- it disambiguates the person
# lookup and seeds the occupation used for classification/social fetching.
PROFESSION_COLUMNS = (
    'profession', 'professional_details', 'professional details',
    'talent_profession', 'talent profession', 'profession_detail',
    'profession/category', 'profession / category', 'profession or category',
    'category_detail', 'category detail',
)


def _clean_title_text(s):
    """Strip stray leading/trailing punctuation from a pasted title line.
    "Bill Murray:" was exported verbatim as the brand title "Bill Murray: - DAR"
    and never matched anything upstream. A trailing period is kept ("... Jr.")
    and interior punctuation is untouched."""
    s = str(s or '').strip()
    s = re.sub(r"^[\s\-–—:;,.|/\\*#>\"']+", '', s)
    s = re.sub(r"[\s\-–—:;,|/\\*#\"']+$", '', s)
    return re.sub(r"\s{2,}", ' ', s).strip()


def _row_profession(r):
    """Return the professional-details hint from an uploaded record, or ''."""
    if not isinstance(r, dict):
        return ''
    low = {str(k).strip().lower(): k for k in r.keys()}
    for name in PROFESSION_COLUMNS:
        if name in low:
            v = r.get(low[name])
            if v not in (None, '') and str(v).strip().lower() not in ('nan', 'none'):
                return str(v).strip()
    return ''


def _apply_profession(meta, profession):
    """Overlay a profession hint onto a talent metadata dict so classification
    and social fetching can use it (never overrides discovered occupations)."""
    if not profession:
        return meta
    meta = dict(meta or {})
    if meta.get('hint_rejected'):
        # The resolver found same-name people and none matched this hint. Do
        # not re-seed it as an occupation here or it comes back in through the
        # side door and classifies a row we deliberately left unresolved.
        meta.setdefault('profession', profession)
        return meta
    meta.setdefault('profession', profession)
    if not meta.get('occupations'):
        meta['occupations'] = [profession]
    return meta


# kinds handled by the titleforge extension (Beauty/Beverages/Sports/General)
TFX_KINDS = {'beauty', 'beverages', 'sports', 'general'}
_TFX_SHEET_LABELS = {'beauty': 'Beauty', 'beverages': 'Beverages',
                     'sports': 'Sports Teams', 'general': 'General'}


def create_tfx_row(title, kind, seed=None):
    """Build a BrandDef row for one of the four new schemas via the template
    logic in titleforge_ingest_ext. Explicit values from an uploaded row (seed)
    always win over derived ones, matching the app's other row builders."""
    seed = dict(seed or {})
    # drop blank/nan values so they don't mask derivation
    seed = {k: v for k, v in seed.items()
            if v is not None and str(v).strip() not in ('', 'nan', 'none', 'None')}
    seed.setdefault('Title', title)
    row = _tfx_build(kind, seed)
    row['title'] = row.get('title') or title
    # uploaded explicit values win
    cols = set(_TFX_COLUMNS.get(kind, []))
    low = {c.lower(): c for c in cols}
    for k, v in seed.items():
        col = low.get(str(k).strip().lower())
        if col:
            row[col] = v
    # twitter_search_terms: same logic as Movies/TV Shows (an explicit value
    # from the upload/payload still wins -- only the derived default changes)
    if not any(str(k).strip().lower() == 'twitter_search_terms' for k in seed):
        out_title = str(row.get('title') or title)
        base_title = re.sub(r"\s*-\s*DAR\s*$", "", out_title,
                            flags=re.IGNORECASE).strip()
        handle = str(row.get('twitter_handle') or '').strip()
        if 'twitter.com' in handle or 'x.com' in handle:
            handle = handle.rstrip('/').rsplit('/', 1)[-1]  # URL -> handle
        terms, _ = generate_search_terms(base_title,
                                         str(row.get('network') or ''),
                                         None, _is_dar_title(out_title),
                                         twitter_handle=handle)
        if terms:
            row['twitter_search_terms'] = terms
    row['_tfx_schema'] = kind   # internal routing marker; stripped on output
    return row


# ---------------- parallel auto-discovery (large-file support) ----------------
# Lookups used to run one title at a time; a 5,000-title file at ~2-5s per
# title could never finish. Discovery is I/O-bound, so a small thread pool
# gives a near-linear speed-up. Tune with the FETCH_WORKERS env var.
FETCH_WORKERS = max(1, int(os.getenv('FETCH_WORKERS', '8') or 8))


def _parallel_rows(items, worker, progress=None, parallel=True):
    """Run worker(index, item) -> [row, ...] for every item, preserving input
    order in the output. One failing title never kills the batch -- it just
    yields no rows (and is logged). progress(done, total) is thread-safe."""
    total = len(items)
    if not total:
        return []
    results = [None] * total
    state = {'done': 0}
    lock = threading.Lock()

    def _safe(i, item):
        try:
            results[i] = worker(i, item) or []
        except Exception as e:  # noqa: BLE001 -- fail soft per title
            logging.warning(f"title #{i + 1} failed during generation: {e}")
            results[i] = []
        finally:
            with lock:
                state['done'] += 1
                d = state['done']
            if progress:
                progress(d, total)

    if not parallel or total == 1 or FETCH_WORKERS == 1:
        for i, item in enumerate(items):
            _safe(i, item)
    else:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(FETCH_WORKERS, total)) as ex:
            list(ex.map(lambda p: _safe(*p), enumerate(items)))

    out = []
    for r in results:
        out.extend(r or [])
    return out


def apply_batch_attribution_windows(rows):
    """Stamp the attribution window on Movies DAR rows whose accounts an
    EARLIER-RELEASED row in the same batch already used.

    Discovery answers this per title via the TMDB collection, but a file often
    carries the franchise itself -- Avengers 1..4 in one upload -- and that is
    the most direct evidence there is: the same handle, on a title that came
    out first. Rows already stamped (explicit column, or discovery) are left
    alone; rows we cannot order by release date are left unstamped, because
    unknown must never become a guessed date.
    """
    if not ATTRIBUTION_WINDOW_ENABLED:
        return rows
    movie_dar = [i for i, r in enumerate(rows)
                 if 'movie' in str(r.get('title_category') or '').lower()
                 and _is_dar_title(r.get('title'))]
    if not movie_dar:
        return rows
    qual = attribution_batch_qualification(rows)
    for i in movie_dar:
        if not qual.get(i):
            continue
        row = rows[i]
        if row.get('_attribution_window'):
            continue                      # already stamped upstream
        win = attribution_window_date(
            row.get('_trailer_released_on') or trailer_date_from(row))
        if win:
            apply_attribution_window(row, win)
            row['_attribution_window'] = win
        elif any(str(row.get(c) or '').strip() for c in ATTRIBUTION_WINDOW_COLUMNS):
            row['_needs_review'] = True
            _ar = ('Shares social accounts with an earlier title in this file, '
                   'so it needs an attribution window, but no trailer date was '
                   'found. Add a trailer_release_date column.')
            _prev = str(row.get('_review_reason') or '').strip()
            row['_review_reason'] = (_prev + '; ' + _ar) if _prev else _ar
    return rows


def build_rows_from_upload(src, include_dar, auto_fetch=False, max_titles=None,
                           progress=None, default_kind='movie',
                           default_profession=''):
    """Turn an uploaded file into fully-populated rows.

    max_titles caps titles processed BEFORE lookups (keeps Preview fast).
    progress(done, total) is called after each source title (for job progress).
    default_kind (movie/tv/talent) comes from the UI's Title-type selector and
    applies to rows that don't declare their own type/title_category.
    """
    df = _read_upload(src)
    lower_cols = {c.lower(): c for c in df.columns}
    has_full_schema = any(col in lower_cols for col in SOCIAL_COLUMNS + ['record_type', 'brand_id'])

    rows = []
    if has_full_schema:
        all_cols = list(dict.fromkeys(COLUMNS + TV_COLUMNS + TALENT_COLUMNS))
        rename_map = {lower_cols[c.lower()]: c for c in all_cols if c.lower() in lower_cols}
        df = df.rename(columns=rename_map)
        df = df.where(pd.notnull(df), '')
        records = df.to_dict('records')
        if max_titles:
            records = records[:max_titles]

        def _one_record(i, r):
            t = str(r.get('title', '')).strip()
            if not t:
                return []
            kind_r = _norm_kind(r.get('title_category'), default_kind)
            if kind_r in TFX_KINDS and TFX_OK:
                seed = r
                if auto_fetch:
                    # discovered socials/wikipedia fill blanks only --
                    # explicit values from the upload always win
                    seed = dict(fetch_brand(t) or {})
                    for k, v in r.items():
                        if v not in (None, ''):
                            seed[k] = v
                return [create_tfx_row(t, kind_r, seed)]
            if kind_r == 'publisher':
                # publisher brands enrich from brand discovery (like the tfx
                # schemas); explicit upload values always win
                if auto_fetch:
                    disc = dict(fetch_brand(t) or {})
                    for k, v in r.items():
                        if v not in (None, ''):
                            disc[k] = v
                    r = disc
                return [make_row(t, False, '', r, publisher=True)]
            if kind_r in ('talent', 'game'):
                prof = (_row_profession(r) or default_profession) if kind_r == 'talent' else ''
                if auto_fetch:
                    disc = dict((fetch_person(t, profession=prof) if kind_r == 'talent'
                                 else fetch_game(t, year_hint=_release_hint(r))) or {})
                    for k, v in r.items():
                        if v not in (None, ''):
                            disc[k] = v
                    r = disc
                if prof:
                    r = _apply_profession(r, prof)
                return [make_row(t, False, '', r,
                                 talent=(kind_r == 'talent'),
                                 game=(kind_r == 'game'))]
            is_movie_r = kind_r == 'movie'
            if auto_fetch:
                r = _merge_meta(r, t, True, is_movie=is_movie_r)
            # route through make_row so derived fields (network label, youtube
            # lines, brand sets, search terms) are computed consistently; explicit
            # values from the upload always win inside the row builders
            return [make_row(t, is_movie_r, str(r.get('network') or ''), r)]

        rows = _parallel_rows(records, _one_record, progress=progress,
                              parallel=auto_fetch)
        rows = apply_batch_attribution_windows(rows)
    else:
        title_col = lower_cols.get('title') or df.columns[0]
        type_col = lower_cols.get('type') or lower_cols.get('title_category')
        network_col = lower_cols.get('network')
        prof_col = next((lower_cols[c] for c in PROFESSION_COLUMNS
                         if c in lower_cols), None)
        specs = []
        for _, r in df.iterrows():
            title = str(r[title_col]).strip()
            if not title:
                continue
            if max_titles and len(specs) >= max_titles:
                break
            kind = _norm_kind(r[type_col] if type_col else '', default_kind)
            network = str(r[network_col]).strip() if network_col else ''
            profession = str(r[prof_col]).strip() if prof_col else ''
            if profession.lower() in ('nan', 'none'):
                profession = ''
            if not profession:
                profession = default_profession
            # a trailer_release_date column on a simple title list still drives
            # the attribution window, and still beats TMDB discovery
            trailer = trailer_date_from(r)
            specs.append((title, kind, network, profession, trailer))
        def _one_spec(i, spec):
            title, kind, network, profession, trailer = spec
            out = []
            if kind in TFX_KINDS and TFX_OK:
                seed = dict(fetch_brand(title) or {}) if auto_fetch else None
                out.append(create_tfx_row(title, kind, seed))
                if include_dar and ' - DAR' not in title:
                    out.append(create_tfx_row(f"{title} - DAR", kind, seed))
            elif kind == 'talent':
                meta = dict(fetch_person(title, profession=profession) or {}) if auto_fetch else {}
                meta = _apply_profession(meta, profession)
                out.append(make_row(title, False, '', meta, talent=True))
            elif kind == 'publisher':
                # publisher = a single DAR row per publication, no twin
                meta = dict(fetch_brand(title) or {}) if auto_fetch else {}
                out.append(make_row(title, False, '', meta, publisher=True))
            elif kind == 'game':
                meta = dict(fetch_game(title) or {}) if auto_fetch else {}
                out.append(make_row(title, False, '', meta, game=True))
                if include_dar and ' - DAR' not in title:
                    out.append(make_row(f"{title} - DAR", False, '', meta, game=True))
            else:
                is_movie = kind == 'movie'
                seed = {'trailer_released_on': trailer} if trailer else {}
                meta = _merge_meta(seed, title, auto_fetch, is_movie=is_movie)
                out.append(make_row(title, is_movie, network, meta))
                if include_dar and ' - DAR' not in title:
                    out.append(make_row(f"{title} - DAR", is_movie, network, meta))
            return out

        rows = _parallel_rows(specs, _one_spec, progress=progress,
                              parallel=auto_fetch)
        rows = apply_batch_attribution_windows(rows)
    return rows


def build_rows_from_titles(data, max_titles=None, progress=None):
    """Build rows from a manual titles payload (JSON)."""
    titles = [t.strip() for t in data.get('titles', []) if t and t.strip()]
    if max_titles:
        titles = titles[:max_titles]
    include_dar = data.get('includeDar', True)
    auto_fetch = bool(data.get('autoFetch', False))
    # exact ids chosen in the same-name picker: {title: {tt?, qid?}}
    picks = data.get('picks', {}) or {}
    def _one_title(i, title):
        kind = _norm_kind(data.get('titles_type', {}).get(title, 'movie'))
        network = data.get('networks', {}).get(title, '')
        base_meta = data.get('metadata', {}).get(title, {})
        pick = picks.get(title) or {}
        _pick_tt = str(pick.get('tt') or '').strip()
        _pick_qid = str(pick.get('qid') or '').strip()
        if not re.fullmatch(r"tt\d{5,}", _pick_tt):
            _pick_tt = ''
        if not re.fullmatch(r"Q\d+", _pick_qid):
            _pick_qid = ''
        out = []
        if kind in TFX_KINDS and TFX_OK:
            seed = base_meta
            if auto_fetch:
                # discovered socials/wikipedia fill blanks only --
                # explicit metadata from the payload always wins
                seed = dict(fetch_brand(title) or {})
                for k, v in (base_meta or {}).items():
                    if v not in (None, ''):
                        seed[k] = v
            out.append(create_tfx_row(title, kind, seed))
            if include_dar and ' - DAR' not in title:
                out.append(create_tfx_row(f"{title} - DAR", kind, seed))
        elif kind == 'talent':
            # profession hint: explicit per-title 'professions' map, else from
            # the title's metadata payload (any accepted profession column name)
            profession = str(data.get('professions', {}).get(title, '')
                             or _row_profession(base_meta or {})).strip()
            metadata = dict(fetch_person(title, qid=_pick_qid or None,
                                         profession=profession) or {}) if auto_fetch else {}
            for k, v in (base_meta or {}).items():
                if v not in (None, ''):
                    metadata[k] = v
            metadata = _apply_profession(metadata, profession)
            # talent = a single DAR row per person, no twin
            out.append(make_row(title, False, '', metadata, talent=True))
        elif kind == 'publisher':
            metadata = dict(fetch_brand(title) or {}) if auto_fetch else {}
            for k, v in (base_meta or {}).items():
                if v not in (None, ''):
                    metadata[k] = v
            # publisher = a single DAR row per publication, no twin
            out.append(make_row(title, False, '', metadata, publisher=True))
        elif kind == 'game':
            metadata = dict(fetch_game(
                title, qid=_pick_qid or None,
                year_hint=_release_hint(base_meta)) or {}) if auto_fetch else {}
            if auto_fetch and _pick_tt and not metadata.get('imdb_id'):
                metadata['imdb_id'] = 'https://www.imdb.com/title/' + _pick_tt
            for k, v in (base_meta or {}).items():
                if v not in (None, ''):
                    metadata[k] = v
            out.append(make_row(title, False, '', metadata, game=True))
            if include_dar and ' - DAR' not in title:
                out.append(make_row(f"{title} - DAR", False, '', metadata, game=True))
        else:
            is_movie = kind == 'movie'
            if _pick_tt and not (base_meta or {}).get('imdb_id'):
                # the picker's exact IMDb id -> resolution by tt, not by name
                base_meta = dict(base_meta or {}, imdb_id='http://www.imdb.com/title/' + _pick_tt)
            metadata = _merge_meta(base_meta, title, auto_fetch, is_movie=is_movie)
            out.append(make_row(title, is_movie, network, metadata))
            if include_dar and ' - DAR' not in title:
                out.append(make_row(f"{title} - DAR", is_movie, network, metadata))
        return out

    return _parallel_rows(titles, _one_title, progress=progress,
                          parallel=auto_fetch)


def _is_tv_row(r):
    return str(r.get('title_category', '')).lower() == 'tv shows'


def _is_talent_row(r):
    return str(r.get('title_category', '')).lower() == 'talent'


def _is_game_row(r):
    return 'game' in str(r.get('title_category', '')).lower()


def _is_publisher_row(r):
    return str(r.get('title_category', '')).lower() == 'publishers'


# ---------------------------------------------------------------------------
# Gemini side-by-side comparison
#
# The existing resolver (Wikidata / IMDb / RT / Metacritic) stays the single
# source of truth for the ingest sheets. When the comparison is switched on we
# additionally ask Gemini the *same question the Ops sheet asked* and write the
# answers to a separate "Gemini Compare" sheet as paired columns
# (instagram_user | instagram_user_gemini | instagram_user_match), so agreement
# is readable without a pivot. No ingest column is touched.
# ---------------------------------------------------------------------------

GEMINI_COMPARE_FIELDS = [
    'facebook_page', 'twitter_handle', 'instagram_user',
    'youtube_channel_username', 'tiktok_user', 'wikipedia_page', 'imdb_id',
]

_GEMINI_MATCH_LABELS = ('match', 'mismatch', 'existing only', 'gemini only',
                        'both blank', 'not in schema')


def _gemini_row_type(row):
    """The title type this row was built as -- the label of its ingest sheet.
    Lets a mixed run's comparison be read (and scored) per title type."""
    k = row.get('_tfx_schema')
    if k:
        return _TFX_SHEET_LABELS.get(k, str(k).title())
    if _is_talent_row(row):
        return 'Talent'
    if _is_game_row(row):
        return 'Video Games'
    if _is_publisher_row(row):
        return 'Publishers'
    if _is_tv_row(row):
        return 'TV Shows'
    return 'Movies'


def _gemini_row_schema_columns(row):
    """The ingest column set for this row's title type, so a field that type
    does not carry is reported as 'not in schema' rather than counted as a
    Gemini-only find (e.g. imdb_id on Beauty and Beverages)."""
    k = row.get('_tfx_schema')
    if k and TFX_OK and _TFX_COLUMNS.get(k):
        return _TFX_COLUMNS[k]
    return {'Talent': TALENT_COLUMNS, 'Video Games': GAME_COLUMNS,
            'Publishers': PUBLISHER_COLUMNS, 'TV Shows': TV_COLUMNS,
            'Movies': COLUMNS}.get(_gemini_row_type(row), COLUMNS)


def _gemini_context(row):
    """The 'Category/Context:' value the sheet prompt carried (column D)."""
    cat = str(row.get('title_category') or '').strip()
    sub = str(_first_line(row.get('title_sub_category') or '')).strip()
    if cat and sub and sub.lower() not in ('unknown', cat.lower()):
        return f"{cat} / {sub}"
    return cat or 'Unknown'


def _gemini_cmp_keys(field, value):
    """Canonical comparable forms of one cell (cells may hold several values,
    newline- or pipe-separated, e.g. multi-channel youtube_channel_username)."""
    keys = set()
    for part in re.split(r'[\n|]+', str(value or '')):
        part = part.strip()
        if not part:
            continue
        norm = GEMINI.sanitize(field, part) if GEMINI_OK else part
        if norm:
            keys.add(norm.casefold())
    return keys


def _gemini_match_label(field, existing, guess):
    have_e, have_g = bool(str(existing or '').strip()), bool(str(guess or '').strip())
    if not have_e and not have_g:
        return 'both blank'
    if have_e and not have_g:
        return 'existing only'
    if have_g and not have_e:
        return 'gemini only'
    ek, gk = _gemini_cmp_keys(field, existing), _gemini_cmp_keys(field, guess)
    return 'match' if (ek & gk) else 'mismatch'


def attach_gemini_comparison(rows, progress=None):
    """Resolve every distinct entity once and stash the answers on each row
    under '_gemini_<field>' keys. Underscore-prefixed keys are dropped by the
    ingest sheets' reindex, so this can never leak into an ingest column."""
    if not (GEMINI_OK and GEMINI.available()) or not rows:
        return rows
    # Start the counters at zero for this run. Without this they accumulate
    # for the life of the process, which makes GEMINI_MAX_REQUESTS a cap on
    # everything since the last restart rather than on this run: past the
    # limit, every further title is silently "capped" and comes back blank.
    # It also made every figure in the run notes -- requests, errors, cost --
    # describe the process instead of the run it is printed next to.
    # Deliberately does NOT clear the entity cache: that carries between runs
    # on purpose, and on a metered key it is the thing saving money.
    GEMINI.reset_stats()
    wanted = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        title = str(r.get('title') or '').strip()
        if title:
            wanted.append((_strip_dar_suffix(title), _gemini_context(r)))
    resolved = GEMINI.resolve_many(wanted, progress=progress)
    for r in rows:
        if not isinstance(r, dict):
            continue
        title = str(r.get('title') or '').strip()
        if not title:
            continue
        got = resolved.get((_strip_dar_suffix(title), _gemini_context(r))) or {}
        if not got:
            continue
        r['_gemini'] = True
        for f in GEMINI_COMPARE_FIELDS:
            r[f'_gemini_{f}'] = got.get(f, '')
    return rows


def _has_gemini(rows):
    return any(isinstance(r, dict) and r.get('_gemini') for r in rows)


def _gemini_compare_records(rows):
    """One record per row: title, context, then existing/gemini/match triples."""
    out = []
    for r in rows:
        if not (isinstance(r, dict) and r.get('_gemini')):
            continue
        schema_cols = _gemini_row_schema_columns(r)
        rec = {
            'title': r.get('title', ''),
            'title_type': _gemini_row_type(r),
            'title_category': r.get('title_category', ''),
            'context_sent_to_gemini': _gemini_context(r),
        }
        for f in GEMINI_COMPARE_FIELDS:
            existing = r.get(f) or ''
            guess = r.get(f'_gemini_{f}') or ''
            rec[f] = existing
            rec[f'{f}_gemini'] = guess
            rec[f'{f}_match'] = ('not in schema' if f not in schema_cols
                                 else _gemini_match_label(f, existing, guess))
        out.append(rec)
    return out


def _gemini_compare_columns():
    cols = ['title', 'title_type', 'title_category', 'context_sent_to_gemini']
    for f in GEMINI_COMPARE_FIELDS:
        cols += [f, f'{f}_gemini', f'{f}_match']
    return cols


def _gemini_summary_records(records):
    """Per-title-type, per-field tallies plus an agreement rate over the rows
    where both sources produced a value -- the number the comparison exists to
    answer. A mixed run also gets an '(all types)' block."""
    def _block(label, rows):
        block = []
        for f in GEMINI_COMPARE_FIELDS:
            counts = {lbl: 0 for lbl in _GEMINI_MATCH_LABELS}
            for rec in rows:
                lbl = rec.get(f'{f}_match')
                if lbl in counts:
                    counts[lbl] += 1
            both = counts['match'] + counts['mismatch']
            block.append({
                'title_type': label,
                'field': f,
                'rows': len(rows),
                'existing_filled': both + counts['existing only'],
                'gemini_filled': both + counts['gemini only'],
                'match': counts['match'],
                'mismatch': counts['mismatch'],
                'existing_only': counts['existing only'],
                'gemini_only': counts['gemini only'],
                'both_blank': counts['both blank'],
                'not_in_schema': counts['not in schema'],
                'agreement_when_both_filled': (f"{counts['match'] / both * 100:.1f}%"
                                               if both else ''),
            })
        return block

    groups = {}
    for rec in records:
        groups.setdefault(rec.get('title_type') or 'Movies', []).append(rec)
    out = []
    for label in sorted(groups):
        out.extend(_block(label, groups[label]))
    if len(groups) > 1:
        out.extend(_block('(all types)', records))
    return out


# ---------------------------------------------------------------------------
# comparison-sheet flow (GEMINI_SOURCE=sheet)
#
# =GEMINI() will not evaluate headlessly, so this source is deliberately three
# steps: push the batch as inert formula text, have someone activate it with
# the workbook open, then pull the computed values back and score them here
# with the same match logic the API path uses.
# ---------------------------------------------------------------------------

_TYPE_COLUMNS = {}


def _type_columns():
    if not _TYPE_COLUMNS:
        _TYPE_COLUMNS.update({
            'Movies': COLUMNS, 'TV Shows': TV_COLUMNS, 'Talent': TALENT_COLUMNS,
            'Video Games': GAME_COLUMNS, 'Publishers': PUBLISHER_COLUMNS,
        })
        if TFX_OK:
            for k, v in _TFX_COLUMNS.items():
                _TYPE_COLUMNS[_TFX_SHEET_LABELS.get(k, k.title())] = v
    return _TYPE_COLUMNS


def gemini_sheet_rows(rows):
    """TitleForge rows -> the payload the comparison sheet wants."""
    out = []
    for r in rows:
        if not isinstance(r, dict) or not str(r.get('title') or '').strip():
            continue
        out.append({
            'title': r.get('title', ''),
            'title_type': _gemini_row_type(r),
            'context': _gemini_context(r),
            'existing': {f: (r.get(f) or '') for f in GEMINI_COMPARE_FIELDS},
        })
    return out


def gemini_records_from_pull(pulled):
    """Scored comparison records built from what the sheet returned."""
    cols_by_type = _type_columns()
    out = []
    for row in pulled:
        ttype = row.get('title_type') or 'Movies'
        schema = cols_by_type.get(ttype, COLUMNS)
        existing = row.get('existing') or {}
        rec = {
            'title': row.get('title', ''),
            'title_type': ttype,
            'title_category': '',
            'context_sent_to_gemini': row.get('context', ''),
        }
        for f in GEMINI_COMPARE_FIELDS:
            have = existing.get(f) or ''
            guess = row.get(f) or ''
            rec[f] = have
            rec[f'{f}_gemini'] = guess
            rec[f'{f}_match'] = ('not in schema' if f not in schema
                                 else _gemini_match_label(f, have, guess))
        out.append(rec)
    return out


def gemini_run_notes(records):
    """Key/value rows explaining how the Gemini run actually went.

    Without this, a run in which EVERY request failed produces a comparison
    sheet full of 'existing only' and 'both blank' -- visually identical to a
    run where Gemini genuinely found nothing. That is the worst kind of quiet
    failure, so the workbook now states outright when the answers are missing
    because the calls did not succeed.
    """
    st = GEMINI.stats() if GEMINI_OK else {}
    filled = sum(1 for rec in records for f in GEMINI_COMPARE_FIELDS
                 if str(rec.get(f'{f}_gemini') or '').strip())
    scored = sum(1 for rec in records for f in GEMINI_COMPARE_FIELDS
                 if rec.get(f'{f}_match') not in (None, '', 'not in schema'))
    errors = int(st.get('errors') or 0)
    requests = int(st.get('requests') or 0)

    if requests and errors >= requests and not filled:
        verdict = 'FAILED'
        detail = ('Every Gemini request failed, so all *_gemini columns are '
                  'empty. This is NOT a "nothing found" result -- no answer '
                  'was ever received. Do not read the match columns as '
                  'findings.')
    elif errors:
        verdict = 'PARTIAL'
        detail = ('%d of %d requests failed. Rows for those titles have empty '
                  '*_gemini columns that mean "not attempted", not '
                  '"not found".' % (errors, requests))
    elif not filled and records:
        verdict = 'EMPTY'
        detail = ('Requests succeeded but returned no confirmable handles for '
                  'any title. This is a real "nothing found" result.')
    else:
        verdict = 'OK'
        detail = 'Requests succeeded. The match columns are meaningful.'

    rows = [
        ('status', verdict),
        ('what this means', detail),
        ('source', st.get('source', 'api')),
        ('model', st.get('model', '')),
        ('mode', st.get('mode', '')),
        ('rows compared', len(records)),
        ('gemini values returned', filled),
        ('cells scored', scored),
        ('requests made', requests),
        ('requests failed', errors),
        ('served from cache', int(st.get('cached') or 0)),
        ('capped (hit GEMINI_MAX_REQUESTS for this run)', int(st.get('capped') or 0)),
    ]
    if st.get('last_error'):
        rows.append(('last error from Google', st['last_error']))
    return [{'item': k, 'value': v} for k, v in rows]


def gemini_sheet_workbook(records):
    """Just the two comparison sheets, for the pulled-batch download."""
    out = BytesIO()
    with pd.ExcelWriter(out, engine='openpyxl') as xw:
        df = pd.DataFrame(records).reindex(columns=_gemini_compare_columns())
        df.where(pd.notnull(df), '').to_excel(xw, sheet_name='Gemini Compare', index=False)
        pd.DataFrame(_gemini_summary_records(records)).to_excel(
            xw, sheet_name='Gemini Summary', index=False)
        pd.DataFrame(gemini_run_notes(records)).to_excel(
            xw, sheet_name='Gemini Run Notes', index=False)
    out.seek(0)
    return out


def _rows_to_workbook(rows):
    """Write rows to an xlsx BytesIO. Movies use the 42-col schema, TV the
    39-col BrandIngest, Talent the 38-col BrandDef, Video Games the 39-col
    BDR; Beauty/Beverages/Sports/General use their template BrandDef layouts;
    mixed runs get one sheet per schema."""
    tfx = {}
    for r in rows:
        k = r.get('_tfx_schema')
        if k:
            tfx.setdefault(k, []).append(r)
    talent = [r for r in rows if not r.get('_tfx_schema') and _is_talent_row(r)]
    games = [r for r in rows if not r.get('_tfx_schema') and _is_game_row(r)]
    publishers = [r for r in rows if not r.get('_tfx_schema') and _is_publisher_row(r)]
    tv = [r for r in rows if not r.get('_tfx_schema') and _is_tv_row(r)]
    movies = [r for r in rows if not r.get('_tfx_schema')
              and not _is_tv_row(r) and not _is_talent_row(r)
              and not _is_game_row(r) and not _is_publisher_row(r)]
    groups = [g for g in (movies, tv, talent, games, publishers, *tfx.values()) if g]
    if len(groups) > 1:
        sheets = []
        if movies:
            sheets.append(('Movies', movies, COLUMNS))
        if tv:
            sheets.append(('TV Shows', tv, TV_COLUMNS))
        if talent:
            sheets.append(('Talent', talent, TALENT_COLUMNS))
        if games:
            sheets.append(('Video Games', games, GAME_COLUMNS))
        if publishers:
            sheets.append(('Publishers', publishers, PUBLISHER_COLUMNS))
        for k, rws in tfx.items():
            sheets.append((_TFX_SHEET_LABELS.get(k, k.title()), rws,
                           _TFX_COLUMNS[k]))
    elif tfx:
        k, rws = next(iter(tfx.items()))
        sheets = [('BrandDef', rws, _TFX_COLUMNS[k])]
    elif talent:
        sheets = [('BrandDef', talent, TALENT_COLUMNS)]
    elif games:
        sheets = [('BDR', games, GAME_COLUMNS)]
    elif publishers:
        sheets = [('BrandIngest', publishers, PUBLISHER_COLUMNS)]
    elif tv:
        sheets = [('BrandIngest', tv, TV_COLUMNS)]
    else:
        sheets = [('Sheet1', movies, COLUMNS)]
    out = BytesIO()
    # Rows the resolver could not confirm get their own sheet so Ops can see
    # them at a glance. The ingestion sheets keep their exact column sets.
    review = [r for r in rows if isinstance(r, dict) and r.get('_needs_review')]
    with pd.ExcelWriter(out, engine='openpyxl') as xw:
        for name, rws, cols in sheets:
            df = pd.DataFrame(rws).reindex(columns=cols)
            df = df.where(pd.notnull(df), '')
            df.to_excel(xw, sheet_name=name, index=False)
        if review:
            rdf = pd.DataFrame([{
                'title': r.get('title', ''),
                'title_category': r.get('title_category', ''),
                'professional_details': r.get('_review_profession', ''),
                'why_flagged': r.get('_review_reason', ''),
            } for r in review])
            rdf.to_excel(xw, sheet_name='Needs Review', index=False)
        # Side-by-side Gemini comparison. Its own sheets, so the ingest sheets
        # keep their exact column sets.
        gem = _gemini_compare_records(rows)
        if gem:
            gdf = pd.DataFrame(gem).reindex(columns=_gemini_compare_columns())
            gdf = gdf.where(pd.notnull(gdf), '')
            gdf.to_excel(xw, sheet_name='Gemini Compare', index=False)
            sdf = pd.DataFrame(_gemini_summary_records(gem))
            sdf.to_excel(xw, sheet_name='Gemini Summary', index=False)
            ndf = pd.DataFrame(gemini_run_notes(gem))
            ndf.to_excel(xw, sheet_name='Gemini Run Notes', index=False)
    out.seek(0)
    return out


# how many titles Preview samples (keeps auto-discovery fast on free tier)
PREVIEW_MAX_TITLES = 3


def collect_rows(preview=False):
    """Collect rows from either an uploaded file or a JSON titles payload.

    When preview=True only the first PREVIEW_MAX_TITLES titles are processed,
    BEFORE any auto-discovery, so the preview stays responsive.
    """
    max_titles = PREVIEW_MAX_TITLES if preview else None
    if request.files.get('file'):
        include_dar = request.form.get('includeDar', 'true').lower() != 'false'
        auto_fetch = request.form.get('autoFetch', 'false').lower() == 'true'
        default_kind = _norm_kind(request.form.get('titleType'))
        gemini = request.form.get('geminiCompare', 'false').lower() == 'true'
        rows = build_rows_from_upload(request.files['file'], include_dar, auto_fetch,
                                      max_titles=max_titles,
                                      default_kind=default_kind,
                                      default_profession=request.form.get('talentProfession', ''))
    else:
        data = request.get_json(silent=True) or {}
        gemini = bool(data.get('geminiCompare'))
        rows = build_rows_from_titles(data, max_titles=max_titles)
    if gemini:
        rows = attach_gemini_comparison(rows)
    return rows


@app.route('/')
def index():
    # wake the (free-tier) upcoming-release-movies service in the background
    # so the calendar index is ready by the time the user hits Generate
    warm_upcoming()
    return render_template('index.html')


@app.route('/api/lookup')
def api_lookup():
    """Debug helper: /api/lookup?title=Animal+Friends&type=movie[&tt=tt1234567]
    Shows exactly what auto-discovery finds for one title, plus the row that
    would be generated from it. Use this to verify enrichment after a deploy."""
    title = request.args.get('title', '').strip()
    tt = request.args.get('tt', '').strip()
    kind = request.args.get('type', 'movie').lower()
    if not (title or tt):
        return jsonify({'error': 'pass ?title= or ?tt='}), 400
    kind_n = _norm_kind(kind)
    if kind_n in TFX_KINDS and TFX_OK:
        meta = fetch_brand(title)
        row = create_tfx_row(title, kind_n, dict(meta))
        row.pop('_tfx_schema', None)
        return jsonify({'discovered': meta, 'row': row})
    if 'publisher' in kind:
        meta = fetch_brand(title)
        row = make_row(title, False, '', dict(meta), publisher=True)
        return jsonify({'discovered': meta, 'row': row})
    if 'talent' in kind:
        meta = fetch_person(title)
        row = make_row(title, False, '', dict(meta), talent=True)
        return jsonify({'discovered': meta, 'row': row})
    if 'game' in kind:
        meta = fetch_game(title, year_hint=(request.args.get('released_on', '')
                                            or request.args.get('year', '')))
        row = make_row(title, False, '', dict(meta), game=True)
        return jsonify({'discovered': meta, 'row': row})
    is_movie = 'tv' not in kind
    yr = request.args.get('released_on', '') or request.args.get('year', '')
    if tt:
        meta = fetch_metadata_by_tt(tt, is_movie, title, year_hint=yr)
    else:
        meta = fetch_metadata(title, is_movie, year_hint=yr)
    row = make_row(title or tt, is_movie, '', dict(meta))
    return jsonify({'discovered': meta, 'row': row})


def _picker_items(kind, cands):
    """Uniform picker rows for the UI, whatever the template.

    headline/detail/link are what the user sees; `suffix` is appended to the
    typed title for the chosen entry ('The Rescue' -> 'The Rescue (2027)');
    `pick` is the exact id the backend pins ({tt} for Movies/TV, {qid, tt} for
    Video Games, {qid} for Talent)."""
    out = []
    for c in cands:
        if kind == 'talent':
            bits = [c.get('description') or '']
            if c.get('born'):
                bits.append('born %s' % c['born'])
            if c.get('occupations'):
                bits.append(', '.join(c['occupations']))
            out.append({'headline': c.get('title') or '',
                        'detail': ' · '.join(b for b in bits if b),
                        'link': c.get('imdb_url') or c.get('wikidata_url') or '',
                        'link_text': c.get('nm') or c.get('qid') or '',
                        'suffix': '', 'year': c.get('born'),
                        'pick': {'qid': c.get('qid')}})
            continue
        y = c.get('year')
        out.append({'headline': str(y) if y else 'undated',
                    'detail': ' · '.join(b for b in (c.get('kind') or '', c.get('stars') or '') if b),
                    'link': c.get('imdb_url') or c.get('wikidata_url') or '',
                    'link_text': c.get('tt') or c.get('qid') or '',
                    'suffix': (' (%s)' % y) if y else '', 'year': y,
                    'pick': {k: c.get(k) for k in ('tt', 'qid') if c.get(k)},
                    # legacy fields (Movies/TV picker, tests)
                    'tt': c.get('tt'), 'kind': c.get('kind'), 'stars': c.get('stars'),
                    'imdb_url': c.get('imdb_url')})
    return out


@app.route('/api/candidates', methods=['POST'])
def api_candidates():
    """Same-named titles for each Movie / TV / Video Game / Talent line in the
    payload, so the user can pick the one they mean before generating.

    Body: {"titles": [...], "titles_type": {title: kind}, "professions": {...}}
    Returns {"candidates": {title: [item, ...]}, "modes": {title: "multi"|"single"}}
    -- only titles with MORE than one match. Skipped when the user already
    disambiguated: a '(YYYY)' on a movie/show/game, a {profession} on talent.
    Talent is single-choice (one person per line); the others allow several."""
    data = request.get_json(silent=True) or {}
    titles = [str(t).strip() for t in data.get('titles', []) if str(t or '').strip()]
    types = data.get('titles_type', {}) or {}
    professions = data.get('professions', {}) or {}
    out, modes = {}, {}

    def one(t):
        kind = _norm_kind(types.get(t, 'movie'))
        if kind not in ('movie', 'tv', 'game', 'talent'):
            return t, kind, []
        clean = re.sub(r"\s*-\s*DAR\s*$", "", t, flags=re.IGNORECASE).strip()
        if kind != 'talent' and re.search(r"\((?:19|20)\d{2}\)\s*$", clean):
            return t, kind, []          # the user already said which year
        if kind == 'talent' and str(professions.get(t) or '').strip():
            return t, kind, []          # the profession hint disambiguates
        try:
            if kind == 'game':
                cands = game_candidates(clean)
            elif kind == 'talent':
                cands = talent_candidates(clean)
            else:
                cands = title_candidates(clean, kind == 'movie')
        except Exception as e:  # noqa: BLE001
            logging.warning(f"candidates failed for {t!r}: {e}")
            cands = []
        return t, kind, _picker_items(kind, cands)

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=6) as ex:
        for t, kind, items in ex.map(one, titles[:200]):
            if len(items) > 1:
                out[t] = items
                modes[t] = 'single' if kind == 'talent' else 'multi'
    return jsonify({'candidates': out, 'modes': modes})


def _preview_payload(rows, preview_limited):
    """Shape enriched rows into the JSON the preview panel renders."""
    # preview shows the schema of the first title's category
    def _kind(r):
        return (r.get('_tfx_schema') or
                ('talent' if _is_talent_row(r) else
                 'game' if _is_game_row(r) else
                 'publisher' if _is_publisher_row(r) else
                 'tv' if _is_tv_row(r) else 'movie'))
    first = _kind(rows[0])
    cols = {'talent': TALENT_COLUMNS, 'game': GAME_COLUMNS,
            'publisher': PUBLISHER_COLUMNS,
            'tv': TV_COLUMNS, 'movie': COLUMNS,
            **({k: v for k, v in _TFX_COLUMNS.items()} if TFX_OK else {})}[first]
    same = [r for r in rows if _kind(r) == first]
    df = pd.DataFrame(same)
    df = df.reindex(columns=cols).where(lambda x: pd.notnull(x), '')
    return {
        'total_rows': len(df),
        'preview': df.head(4).to_dict('records'),
        'columns': list(df.columns),
        'preview_limited': preview_limited,
        # rows whose professional-details hint matched nobody -- surfaced here
        # so Ops see it in Preview rather than discovering it after ingestion
        'needs_review': [{'title': r.get('title', ''),
                          'profession': r.get('_review_profession', ''),
                          'reason': r.get('_review_reason', '')}
                         for r in rows
                         if isinstance(r, dict) and r.get('_needs_review')],
        # side-by-side Gemini comparison, when it was requested
        'gemini': ({'columns': _gemini_compare_columns(),
                    'rows': _gemini_compare_records(rows),
                    'summary': _gemini_summary_records(_gemini_compare_records(rows)),
                    'notes': gemini_run_notes(_gemini_compare_records(rows)),
                    'stats': GEMINI.stats() if GEMINI_OK else {}}
                   if _has_gemini(rows) else None),
    }


@app.route('/api/preview', methods=['POST'])
def preview_data():
    """Synchronous preview. Kept for backwards compatibility, but with
    Auto-discover ON the enrichment can outlive the HTTP request timeout
    (worker killed -> 502), so the UI uses /api/preview_async instead."""
    try:
        rows = collect_rows(preview=True)
        if not rows:
            return jsonify({'error': 'No titles provided'}), 400
        # figure out whether the source had more titles than we sampled
        if request.files.get('file'):
            preview_limited = True
        else:
            src = len((request.get_json(silent=True) or {}).get('titles', []))
            preview_limited = src > PREVIEW_MAX_TITLES
        return jsonify(_preview_payload(rows, preview_limited))
    except Exception as e:
        logging.error(f"Error previewing data: {str(e)}")
        return jsonify({'error': f"Error: {str(e)}"}), 500


@app.route('/api/generate', methods=['POST'])
def generate_excel():
    try:
        rows = collect_rows()
        if not rows:
            return jsonify({'error': 'No titles provided'}), 400
        output = _rows_to_workbook(rows)
        return send_file(
            output,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            as_attachment=True,
            download_name=f'Titles_Export_{datetime.now().strftime("%Y%m%d_%H%M%S")}.xlsx'
        )
    except Exception as e:
        logging.error(f"Error generating Excel: {str(e)}")
        return jsonify({'error': f"Error: {str(e)}"}), 500


@app.route('/api/gemini_status')
def gemini_status():
    """Whether the Gemini comparison can run, so the UI can disable the
    toggle with a reason instead of failing silently mid-run."""
    if not GEMINI_OK:
        return jsonify({'available': False, 'sdk_installed': False,
                        'api_key_set': False,
                        'reason': 'gemini_resolver module not importable'})
    st = GEMINI.status()
    if not st['available']:
        st['reason'] = ('google-genai not installed' if not st['sdk_installed']
                        else 'GEMINI_API_KEY not set on the server')
    return jsonify(st)


# ---------------------------------------------------------------------------
# Gemini comparison, the file round-trip (no API key, no quota, no deploy)
# ---------------------------------------------------------------------------
# Verified against a live Workspace: a CSV whose *_gemini cells hold
# =GEMINI(...) text, uploaded to Drive and opened as a Sheet, arrives as live
# AI cells. Selecting them and clicking "Generate and fill" computes them --
# no Apps Script involved. That is the whole mechanism this pair of endpoints
# wraps: export the questions, let a person press the one button no script can
# press, then read the answers back and score them.

GEMINI_SHEET_HEADERS = (['title', 'title_type', 'title_category',
                         'title_sub_category', 'context_sent_to_gemini']
                        + [c for f in GEMINI_COMPARE_FIELDS
                           for c in (f, f + '_gemini')])


def gemini_sheet_export_rows(rows):
    """Rows for the export: existing values, plus a formula per empty answer.

    A field outside the row's own schema gets no formula -- asking Gemini for
    a talent's video-game publisher wastes an AI cell and pollutes the score
    with a value that cannot be compared to anything.
    """
    out = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        schema = _gemini_row_schema_columns(r)
        ctx = _gemini_context(r)
        rec = {
            'title': r.get('title', ''),
            'title_type': _gemini_row_type(r),
            'title_category': r.get('title_category', ''),
            'title_sub_category': str(r.get('title_sub_category', '') or '').split('\n')[0],
            'context_sent_to_gemini': ctx,
        }
        for f in GEMINI_COMPARE_FIELDS:
            rec[f] = r.get(f) or ''
            rec[f + '_gemini'] = (GEMINI.sheet_formula(f, rec['title'], ctx)
                                  if (GEMINI_OK and f in schema) else '')
        out.append(rec)
    return out


def gemini_sheet_export_csv(rows):
    """The export as CSV bytes.

    CSV rather than xlsx on purpose: it is the format the formula round-trip
    was actually verified with, and it carries no cell types or cached values
    that could disagree with the formula text.
    """
    recs = gemini_sheet_export_rows(rows)
    buf = StringIO()
    w = csv.DictWriter(buf, fieldnames=GEMINI_SHEET_HEADERS,
                       extrasaction='ignore', lineterminator='\n')
    w.writeheader()
    for rec in recs:
        w.writerow(rec)
    return buf.getvalue().encode('utf-8-sig'), len(recs)


def _gemini_read_uploaded(fs):
    """Read a completed comparison sheet (csv or xlsx) into dict rows."""
    name = (getattr(fs, 'filename', '') or '').lower()
    if name.endswith(('.xlsx', '.xlsm')):
        df = pd.read_excel(fs, dtype=str)
    else:
        raw = fs.read()
        if isinstance(raw, bytes):
            raw = raw.decode('utf-8-sig', errors='replace')
        df = pd.read_csv(StringIO(raw), dtype=str)
    df = df.where(pd.notnull(df), '')
    df.columns = [str(c).strip() for c in df.columns]
    return df.to_dict('records')


def gemini_score_uploaded(raw_rows):
    """Score a completed sheet: existing vs *_gemini, per field.

    Anything still holding a formula counts as NOT generated rather than as
    'Gemini found nothing' -- those are opposite conclusions, and conflating
    them is exactly the quiet failure the run notes exist to prevent.
    """
    cols_by_type = _type_columns()
    records, pending = [], 0
    for row in raw_rows:
        ttype = str(row.get('title_type') or '').strip() or 'Movies'
        schema = cols_by_type.get(ttype, COLUMNS)
        rec = {
            'title': str(row.get('title', '') or '').strip(),
            'title_type': ttype,
            'title_category': str(row.get('title_category', '') or '').strip(),
            'context_sent_to_gemini': str(row.get('context_sent_to_gemini', '') or '').strip(),
        }
        for f in GEMINI_COMPARE_FIELDS:
            have = str(row.get(f, '') or '').strip()
            guess = str(row.get(f + '_gemini', '') or '').strip()
            if guess.startswith('=GEMINI(') or guess.startswith('#'):
                pending += 1
                guess = ''
                label = 'not generated'
            elif f not in schema:
                label = 'not in schema'
            else:
                label = _gemini_match_label(f, have, guess)
            rec[f] = have
            rec[f + '_gemini'] = guess
            rec[f + '_match'] = label
        records.append(rec)
    return records, pending


def gemini_upload_notes(records, pending):
    """What this scored file actually tells you, stated plainly."""
    filled = sum(1 for r in records for f in GEMINI_COMPARE_FIELDS
                 if str(r.get(f + '_gemini') or '').strip())
    if pending and not filled:
        verdict, detail = 'NOT GENERATED', (
            'Every Gemini cell still held a formula, so nothing was answered. '
            'Select the *_gemini columns in Sheets and click "Generate and '
            'fill", wait for them to fill, then export and upload again.')
    elif pending:
        verdict, detail = 'PARTIAL', (
            '%d cell(s) still held a formula and were scored "not generated". '
            'Those are not "nothing found" -- they were never answered.' % pending)
    elif not filled and records:
        verdict, detail = 'EMPTY', (
            'Every cell was generated and every answer came back empty. This '
            'is a real "nothing found" result.')
    else:
        verdict, detail = 'OK', 'Generated and scored. The match columns are meaningful.'
    return [
        {'item': 'status', 'value': verdict},
        {'item': 'what this means', 'value': detail},
        {'item': 'source', 'value': 'google sheets =GEMINI() (no API key)'},
        {'item': 'rows scored', 'value': len(records)},
        {'item': 'gemini values returned', 'value': filled},
        {'item': 'cells not generated', 'value': pending},
    ]


def gemini_scored_workbook(records, pending):
    out = BytesIO()
    with pd.ExcelWriter(out, engine='openpyxl') as xw:
        df = pd.DataFrame(records).reindex(columns=_gemini_compare_columns())
        df.where(pd.notnull(df), '').to_excel(
            xw, sheet_name='Gemini Compare', index=False)
        pd.DataFrame(_gemini_summary_records(records)).to_excel(
            xw, sheet_name='Gemini Summary', index=False)
        pd.DataFrame(gemini_upload_notes(records, pending)).to_excel(
            xw, sheet_name='Gemini Run Notes', index=False)
    out.seek(0)
    return out


@app.route('/api/gemini_probe')
def gemini_probe():
    """Ask Google what this key is actually allowed to do. Two tiny requests."""
    if not GEMINI_OK:
        return jsonify({'ok': False, 'reason': 'gemini resolver not available'}), 200
    try:
        return jsonify(GEMINI.probe())
    except Exception as e:  # noqa: BLE001
        logging.error('gemini probe failed: %s', e)
        return jsonify({'ok': False, 'reason': str(e)[:400]}), 200


@app.route('/api/gemini_sheet/export', methods=['POST'])
def gemini_sheet_export():
    """Step 1 of the round-trip: the questions, as a CSV of =GEMINI formulas.

    Needs no API key and makes no Gemini call, so it works on a deployment
    where the metered path is refused -- which is the entire reason it exists.
    """
    try:
        rows = collect_rows()
        if not rows:
            return jsonify({'error': 'No titles provided'}), 400
        data, n = gemini_sheet_export_csv(rows)
        stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        resp = send_file(BytesIO(data), mimetype='text/csv', as_attachment=True,
                         download_name='Gemini_Compare_%s.csv' % stamp)
        resp.headers['X-Gemini-Rows'] = str(n)
        return resp
    except Exception as e:  # noqa: BLE001
        logging.error('gemini sheet export failed: %s', e)
        return jsonify({'error': 'Error: %s' % e}), 500


@app.route('/api/gemini_sheet/score', methods=['POST'])
def gemini_sheet_score():
    """Step 2: score a sheet that has been through "Generate and fill"."""
    fs = request.files.get('file')
    if not fs:
        return jsonify({'error': 'Upload the completed comparison sheet '
                                 '(csv or xlsx) as "file".'}), 400
    try:
        raw = _gemini_read_uploaded(fs)
    except Exception as e:  # noqa: BLE001
        return jsonify({'error': 'Could not read that file: %s' % e}), 400
    if not raw:
        return jsonify({'error': 'That file has no data rows.'}), 400
    missing = [f + '_gemini' for f in GEMINI_COMPARE_FIELDS
               if f + '_gemini' not in raw[0]]
    if len(missing) == len(GEMINI_COMPARE_FIELDS):
        return jsonify({'error': 'No *_gemini columns in that file. Upload the '
                                 'sheet produced by "Download comparison '
                                 'sheet", after generating it.'}), 400
    records, pending = gemini_score_uploaded(raw)
    if request.form.get('format') == 'json':
        return jsonify({'rows': records, 'pending': pending,
                        'summary': _gemini_summary_records(records),
                        'notes': gemini_upload_notes(records, pending)})
    stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    return send_file(gemini_scored_workbook(records, pending),
                     mimetype='application/vnd.openxmlformats-officedocument'
                              '.spreadsheetml.sheet',
                     as_attachment=True,
                     download_name='Gemini_Scored_%s.xlsx' % stamp)


@app.route('/api/gemini_sheet/push', methods=['POST'])
def gemini_sheet_push():
    """Step 1: build the rows as usual, then write them to a new tab in the
    comparison workbook with the GEMINI formulas stored as text."""
    if not (GEMINI_OK and GEMINI.available()):
        return jsonify({'error': 'comparison sheet is not configured'}), 400
    try:
        rows = collect_rows()
        if not rows:
            return jsonify({'error': 'No titles provided'}), 400
        payload = gemini_sheet_rows(rows)
        if not payload:
            return jsonify({'error': 'nothing to compare'}), 400
        res = GEMINI.sheet_push(payload)
        res['next'] = ('Open the link, leave the tab open, then click '
                       'Activate formulas.')
        return jsonify(res)
    except GEMINI.ScriptError as e:
        return jsonify({'error': str(e)}), 502
    except Exception as e:  # noqa: BLE001
        logging.error(f"gemini sheet push failed: {e}")
        return jsonify({'error': f"Error: {e}"}), 500


@app.route('/api/gemini_sheet/activate', methods=['POST'])
def gemini_sheet_activate():
    """Step 2: text -> live formulas. Only works while a person has the
    workbook open; that open session is what evaluates =GEMINI()."""
    batch = (request.get_json(silent=True) or {}).get('batch', '')
    if not batch:
        return jsonify({'error': 'batch is required'}), 400
    try:
        return jsonify(GEMINI.sheet_activate(batch))
    except GEMINI.ScriptError as e:
        return jsonify({'error': str(e)}), 502


@app.route('/api/gemini_sheet/status')
def gemini_sheet_status():
    batch = request.args.get('batch', '')
    if not batch:
        return jsonify({'error': 'batch is required'}), 400
    try:
        return jsonify({'status': GEMINI.sheet_status(batch)})
    except GEMINI.ScriptError as e:
        return jsonify({'error': str(e)}), 502


@app.route('/api/gemini_sheet/pull', methods=['POST'])
def gemini_sheet_pull():
    """Step 3: read the computed values back and score them."""
    batch = (request.get_json(silent=True) or {}).get('batch', '')
    if not batch:
        return jsonify({'error': 'batch is required'}), 400
    try:
        status, pulled = GEMINI.sheet_pull(batch)
    except GEMINI.ScriptError as e:
        return jsonify({'error': str(e)}), 502
    records = gemini_records_from_pull(pulled)
    return jsonify({
        'batch': batch,
        'status': status,
        'columns': _gemini_compare_columns(),
        'rows': records,
        'summary': _gemini_summary_records(records),
    })


@app.route('/api/gemini_sheet/download')
def gemini_sheet_download():
    batch = request.args.get('batch', '')
    if not batch:
        return jsonify({'error': 'batch is required'}), 400
    try:
        _status, pulled = GEMINI.sheet_pull(batch)
    except GEMINI.ScriptError as e:
        return jsonify({'error': str(e)}), 502
    out = gemini_sheet_workbook(gemini_records_from_pull(pulled))
    return send_file(
        out,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=f'Gemini_Comparison_{batch}.xlsx')


@app.route('/validator')
def validator_page():
    return render_template('validator.html',
                           default_rules=json.dumps(DEFAULT_RULES, indent=2))


@app.route('/api/validate', methods=['POST'])
def api_validate():
    try:
        if not request.files.get('file'):
            return jsonify({'error': 'Please upload a workbook (.xlsx or .csv).'}), 400
        if validate_workbook is None:
            return jsonify({'error': 'Validator module unavailable.'}), 500

        raw = request.form.get('rules')
        if request.files.get('rulesFile'):
            raw = request.files['rulesFile'].read().decode('utf-8', errors='replace')
        rules = None
        if raw and raw.strip():
            try:
                rules = json.loads(raw)
            except Exception as e:
                return jsonify({'error': f'Invalid rules JSON: {e}'}), 400

        xlsx_bytes, summary = validate_workbook(request.files['file'], rules)
        return jsonify({
            'summary': summary,
            'file_b64': base64.b64encode(xlsx_bytes).decode('ascii'),
            'filename': f"Validated_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx",
        })
    except Exception as e:
        logging.error(f"Error validating workbook: {str(e)}")
        return jsonify({'error': f"Error: {str(e)}"}), 500


# ========================= manual-file review ============================
# The deterministic ingest rules the Review shares with the Validator live in
# ingest_rules.py, so both sections enforce one implementation (the Validator
# used to have no Publisher rules at all). The names below are local aliases;
# everything in this file uses them exactly as before.
import ingest_rules as _ir

_review_norm = _ir._review_norm
_url_equiv_key = _ir._url_equiv_key
_cat_is_publisher = _ir._cat_is_publisher
_row_is_publisher = _ir._row_is_publisher
_PUB_SUB_RE = _ir._PUB_SUB_RE
_PUB_BRAND_SET_RE = _ir._PUB_BRAND_SET_RE
_merge_brand_set = _ir._merge_brand_set
_BAD_FB_MANUAL_RE = _ir._BAD_FB_MANUAL_RE
_FANPAGE_RE = _ir._FANPAGE_RE
_pub_lines = _ir._pub_lines
_pub_val = _ir._pub_val
_pub_handle = _ir._pub_handle
_pub_dar_label = _ir._pub_dar_label
_pub_search_term_pair = _ir._pub_search_term_pair
publisher_review_findings = _ir.publisher_review_findings
PUBLICATION_TYPES = _ir.PUBLICATION_TYPES
PUBLISHER_REQUIRED_BRAND_SETS = _ir.PUBLISHER_REQUIRED_BRAND_SETS
PUBLISHER_BLANK_COLS = _ir.PUBLISHER_BLANK_COLS
PUB_LEAVE_BLANK = _ir.PUB_LEAVE_BLANK
PUB_CONFIRM_TYPE = _ir.PUB_CONFIRM_TYPE
_PUB_TYPE_PREFIX = _ir._PUB_TYPE_PREFIX
_PUB_TYPES_LOWER = _ir._PUB_TYPES_LOWER
_PUB_LI_URL_RE = _ir._PUB_LI_URL_RE
_PUB_VERIFIED_RE = _ir._PUB_VERIFIED_RE
_PUB_YT_RE = _ir._PUB_YT_RE
_PUB_WIKI_RE = _ir._PUB_WIKI_RE
_PUB_FB_URL_RE = _ir._PUB_FB_URL_RE


# Reviews a manually prepared workbook against what the tool would generate
# (ingest-template logic + auto-discovery) and returns a highlighted copy
# with a Findings sheet (gaps + mismatches + suggested values) and a Summary.

# columns that are inherently manual / not derivable -> never flagged
REVIEW_SKIP_COLS = {
    'record_type', 'brand_id', 'title', 'title_created_date',
    'brand_listing_hidden', 'last_reviewed', 'rovi_id',
    'title_content_windows', 'composite_brand_set', 'iso_mic', 'stock_exchange',
    'box_office', 'street_date', 'gross_screen', 'opening_weekend_box_office',
    'domestic_opening_weekend_box_office', 'domestic_opening_weekend_screens',
    'domestic_opening_weekend_rank', 'facebook_verified', 'twitter_verified',
}



def _sub_parts(sub):
    return {l.split(' - ', 1)[0].strip(): l.split(' - ', 1)[1].strip()
            for l in str(sub or '').split('\n') if ' - ' in l}


# ============ column-aware review rules (reviewer feedback, Jul 2026) ============
# Encodes the reviewed-file comments so curated values that are valid
# alternatives are no longer flagged as Mismatch.

# additionally never offered as a suggestion (unhelpful discovered URLs)
_BAD_FB_SUGG_RE = re.compile(
    r'facebook\.com/(?:p|php|people|pages)/|facebook\.com/profile\.php|facebook\.com/\d+/*$',
    re.I)


def _review_lines_ci(v):
    """Case-folded set of lines; internal whitespace collapsed and any
    '||suffix' (added-date etc.) stripped, so two values that differ only in
    line order, spacing or capitalisation compare equal."""
    out = set()
    for ln in str(v or '').split('\n'):
        ln = re.sub(r'\s+', ' ', ln.split('||', 1)[0]).strip().lower()
        if ln:
            out.add(ln)
    return out


def _review_slug(s):
    return re.sub(r'[^a-z0-9]+', '', str(s or '').lower())


def _tw_handle_key(v):
    """Normalised Twitter/X handle for case-insensitive comparison: URL prefix
    and a leading '@' removed, lower-cased -- so 'OfficialLivePD',
    'officiallivepd' and 'http://twitter.com/OfficialLivePD' all match."""
    s = str(v or '').strip().lower()
    m = re.search(r'(?:twitter|x)\.com/@?([^/?#\s]+)', s)
    if m:
        s = m.group(1)
    return s.lstrip('@').strip('/')


def _kw_terms(v):
    """Case-, representation- and structure-insensitive fingerprint of a
    twitter_search_term_keywords value.

    Every term is reduced to an alphanumeric slug and collected into ONE set, so
    the same term written as a quoted "phrase", a #hashtag or an @handle all
    collapse to a single token -- e.g. "Foghorn Features", #FoghornFeatures and
    @foghornfeatures every one -> 'foghornfeatures'. Capitalisation, the OR/or
    connector, parentheses, pipes, internal spacing and punctuation are ignored.

    This is what lets the tool-generated clause (lowercased, and emitting BOTH an
    @handle and a #hashtag for a network) compare EQUAL to a curator's clause
    that carries the same terms in a different case, or with only the #hashtag
    and the quoted name -- so those cosmetic/format differences are no longer
    flagged as a Mismatch. A clause that carries a genuinely different term (a
    different distributor or a different year) still differs and is still flagged."""
    s = str(v or '').lower()
    terms = set()
    # quoted phrases first (they may contain spaces): "foghorn features" -> foghornfeatures
    for p in re.findall(r'"([^"]*)"', s):
        slug = re.sub(r'[^a-z0-9]+', '', p)
        if slug:
            terms.add(slug)
    # then bare words / @handles / #hashtags -- drop the leading @ or # so a
    # handle and a hashtag for the same name are the same token
    s = re.sub(r'"[^"]*"', ' ', s)
    for w in re.findall(r'[@#]?[a-z0-9]+', s):
        w = w.lstrip('@#')
        if w and w != 'or':
            terms.add(w)
    return terms


def _normalize_url_protocol(url):
    """Normalize http:// and https:// to https:// for comparison."""
    if not url:
        return url
    return str(url).replace('http://', 'https://')



def _cat_is_movie_or_tv(cat):
    """True when a title_category is Movies or TV Shows (used for the Movies/TV
    mandatory-column rule). Talent / Video Game / Publisher / Beauty / Beverages
    / Sports categories are excluded even though some contain the substring."""
    s = str(cat or '').strip().lower()
    if any(x in s for x in ('talent', 'game', 'publish', 'beauty', 'beverage', 'sport')):
        return False
    return ('movie' in s) or ('film' in s) or ('tv' in s)







# ======================= Publishers: ingest rules =======================
# Learned from the 41-column BrandDefinitionReport / BrandIngest export
# (180-brand publishing file, Aug 2026). Every rule below holds for 100% of
# that file, so a violation is a real finding rather than a style difference.
#
#   title                        always '<publication> - DAR'
#   companies                    always 'Pristine Brand'
#   brand_set                    always contains 'LF // Publishing' AND
#                                'Pristine DAR Brands' (plus any curated sets)
#   title_sub_category           one or more 'Publication Type - X' lines,
#                                X from the 27-value dropdown below
#   twitter_search_terms         every line 'term|LABEL|LABEL'; a DAR row
#                                carries '@handle|DAR|DAR' + '#name|DAR|DAR'
#   twitter_search_term_keywords same 'term|LABEL|LABEL' shape (so a
#                                '#hashtag|DAR|DAR' keyword is NOT an error
#                                here, unlike the Movies/TV rule)
#   linkedin_page                'slug|LABEL' -- a slug, never a URL
#   pinterest_user_username      'slug|LABEL|LABEL'
#   pinterest_board              'Board Name|LABEL|LABEL' lines
#   facebook_verified            'TRUE|<url>' / 'FALSE|<url>', url matching
#   twitter_verified             facebook_page / twitter_handle
#   handles                      bare (no '@', no URL); instagram lowercase
#   youtube_channel_username     full youtube.com URL (@handle / user / channel)
#   wikipedia_page               en.wikipedia.org/wiki/... line(s)
#   genre / primary_genre /      always blank: a publication is not a rated
#   released_on / box office /   title and has no theatrical run
#   street_date / rottentomatoes
#   imdb_id / metacritic

# columns whose rules live in publisher_review_findings(); the discovery pass
# must not second-guess them
_PUB_RULE_COLS = set(PUBLISHER_BLANK_COLS) | {
    'title', 'title_category', 'title_sub_category', 'companies', 'brand_set',
    'twitter_search_terms', 'twitter_search_term_keywords', 'linkedin_page',
    'pinterest_user_username', 'pinterest_board', 'facebook_verified',
    'twitter_verified', 'twitter_handle', 'instagram_user', 'tiktok_user',
    'youtube_channel_username', 'youtube_channel_company', 'wikipedia_page',
    'facebook_page',
}
# columns the discovery pass may fill when the cell is empty (never a mismatch:
# for a publishing brand a curated value always wins)
_PUB_DISCOVERY_COLS = (
    'facebook_page', 'twitter_handle', 'instagram_user', 'tiktok_user',
    'youtube_channel_username', 'wikipedia_page', 'linkedin_page', 'network',
)
_PUB_HANDLE_BAD_RE = re.compile(r'https?://|\bwww\.|[/@]', re.I)









# ================= review reliability rules (Nov 2026 audit) =================
# Each helper below closes a gap found by the column-by-column mutation audit:
# a real error the Review used to wave through, or a suggestion that would have
# written wrong data into the INGESTED row.

_ISO_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}')


def _review_kind(cat):
    """'movie' | 'tv' | 'talent' | 'game' from a row's title_category."""
    s = str(cat or '').lower()
    if 'talent' in s:
        return 'talent'
    if 'game' in s:
        return 'game'
    if 'tv' in s:
        return 'tv'
    return 'movie'


def _iso_from_any(v):
    """Best-effort ISO 'YYYY-MM-DD' for a date written another way
    ('17/07/2026', 'July 17, 2026'); '' when it cannot be read."""
    s = str(v or '').strip()
    if not s:
        return ''
    try:
        d = pd.to_datetime(s, dayfirst=True, errors='coerce')
        return '' if pd.isna(d) else d.strftime('%Y-%m-%d')
    except Exception:  # noqa: BLE001
        return ''


def _year_of(v):
    m = re.match(r'\s*((?:19|20)\d{2})-\d{2}-\d{2}', str(v or ''))
    return int(m.group(1)) if m else None


def release_dispute(manual, discovered, strong=False):
    """(status, suggestion, reason) when the file's released_on disagrees with
    the discovered date by year, else None.

    The file's date stays the anchor (Oct 2026 rule), so a disagreement is
    never silently 'fixed' downstream -- it is raised on released_on itself.
    A gap of more than one year on a row whose identity is pinned by its IMDb
    id ('strong') is a Mismatch; otherwise (festival vs release, or a lookup
    that may have hit a same-named title) it is a Verify."""
    my, dy = _year_of(manual), _year_of(discovered)
    if not my or not dy or my == dy:
        return None
    if strong and abs(my - dy) > 1:
        return ('Mismatch', str(discovered)[:10],
                f'Sources date this title {str(discovered)[:10]}; the file says '
                f'{str(manual)[:10]}.')
    return ('Verify',
            f'A source dates this title {str(discovered)[:10]} but the file says '
            f'{str(manual)[:10]} -- confirm the release date (keywords follow it).',
            'release date disagreement')


_YEAR_TOKEN_RE = re.compile(r'(?<!\d)(?:19|20)\d{2}(?!\d)')


def _same_but_year(a, b):
    """True when two search-term strings differ only by their year tokens."""
    return _kw_terms(_YEAR_TOKEN_RE.sub('YEAR', str(a or ''))) == \
        _kw_terms(_YEAR_TOKEN_RE.sub('YEAR', str(b or '')))


# valid IMDb / RT / Metacritic URL shapes per row kind
_URL_SHAPES = {
    'imdb_id': {'movie': r'imdb\.com/title/tt\d+', 'tv': r'imdb\.com/title/tt\d+',
                'game': r'imdb\.com/title/tt\d+', 'talent': r'imdb\.com/name/nm\d+'},
    'rottentomatoes': {'movie': r'rottentomatoes\.com/m/', 'tv': r'rottentomatoes\.com/tv/',
                       'talent': r'rottentomatoes\.com/celebrity/', 'game': None},
    'metacritic': {'movie': r'metacritic\.com/movie/', 'tv': r'metacritic\.com/tv/',
                   'game': r'metacritic\.com/game/', 'talent': r'metacritic\.com/person/'},
}
_URL_SHAPE_HELP = {
    'imdb_id': {'talent': 'a person page (imdb.com/name/nm...)',
                '*': 'a title page (imdb.com/title/tt...)'},
    'rottentomatoes': {'movie': 'a /m/ film page', 'tv': 'a /tv/ series page',
                       'talent': 'a /celebrity/ page',
                       'game': 'blank -- Rotten Tomatoes does not cover video games'},
    'metacritic': {'movie': 'a /movie/ page', 'tv': 'a /tv/ page',
                   'game': 'a /game/ page', 'talent': 'a /person/ page'},
}


def url_shape_problem(col, value, kind):
    """Reason string when an IMDb / RT / Metacritic value has the wrong shape
    for the row's kind (a tt code on a Talent row, a /m/ page on a TV row, any
    RT link on a game), else ''. Runs with or without auto-discovery."""
    shapes = _URL_SHAPES.get(col)
    if not shapes or not str(value or '').strip():
        return ''
    pat = shapes.get(kind, shapes.get('movie'))
    help_ = _URL_SHAPE_HELP[col].get(kind) or _URL_SHAPE_HELP[col].get('*', '')
    for ln in str(value).split('\n'):
        ln = ln.strip()
        if not ln:
            continue
        if pat is None or not re.search(pat, ln, re.I):
            return f'{col} for a {kind} row must be {help_}.'
    return ''


def _genre_slugs(v):
    return {re.sub(r'[^a-z0-9]', '', l.lower())
            for l in str(v or '').split('\n') if l.strip()}


def genre_problem(manual, expected):
    """Reason when the file's genre is not usable: a label outside the IMDb
    vocabulary (Oct 2026 rule), or no genre in common with the sources."""
    try:
        from metadata_fetcher import map_genre as _mg
    except Exception:  # pragma: no cover
        _mg = None
    if _mg is not None:
        bad = [l.strip() for l in str(manual or '').split('\n')
               if l.strip() and not _mg(l.strip())]
        if bad:
            return 'Not an IMDb genre: ' + ', '.join(bad)
    exp = _genre_slugs(expected)
    if exp and not (_genre_slugs(manual) & exp):
        return 'No genre in common with IMDb / Box Office Mojo'
    return ''


# brand sets that cannot sit on a DAR row, and the one that cannot sit on a base row
_DAR_ONLY_SET = 'pristine dar brands'
_BASE_ONLY_SETS = ('competitive view',)


def brand_set_conflicts(manual_raw, is_dar):
    """Lines in the file's brand_set that contradict the row type."""
    out = []
    for ln in str(manual_raw or '').split('\n'):
        k = re.sub(r'\s+', ' ', ln.split('||', 1)[0]).strip().lower()
        if not k:
            continue
        if is_dar and (k in _BASE_ONLY_SETS or k.startswith('[data feed]')):
            out.append(ln.strip())
        if not is_dar and k == _DAR_ONLY_SET:
            out.append(ln.strip())
    return out


def _yt_channel_key(line):
    """Channel identity of a youtube_channel_username line, independent of the
    URL form: '/user/WarnerBrosPictures', '/@warnerbrospictures' and
    '/c/WarnerBrosPictures' all -> 'warnerbrospictures'."""
    base = str(line or '').split('|', 1)[0].strip()
    m = re.search(r'youtube\.com/(?:@|user/|c/|channel/)?([^/?#\s]+)', base, re.I)
    return re.sub(r'[^a-z0-9]', '', m.group(1).lower()) if m else ''


def youtube_problem(manual, expected):
    """(reason, suggestion) when youtube_channel_username is malformed or is
    missing the network/studio channel the template requires (Oct 2026 rule:
    when a network is found, its own channel is added). ('', '') when fine."""
    lines = [l.strip() for l in str(manual or '').split('\n') if l.strip()]
    bad = [l for l in lines if 'youtube.com/' not in l.lower()]
    if bad:
        keep = [l for l in lines if l not in bad]
        return ('Not a YouTube URL: ' + '; '.join(bad), '\n'.join(keep))
    have = {_yt_channel_key(l) for l in lines}
    need = [l.strip() for l in str(expected or '').split('\n')
            if '|' in l and l.strip()]
    missing = [l for l in need if _yt_channel_key(l) and _yt_channel_key(l) not in have]
    if missing:
        return ("Missing the network/studio channel: "
                + '; '.join(l.split('|', 1)[0] for l in missing),
                '\n'.join(lines + missing))
    return ('', '')


_TERM_LINE_RE = re.compile(r'^([@#][^|\s]+)\|([^|]+)(?:\|([^|]+))?$')


def search_terms_problem(manual, expected, is_dar, row_ctx=None):
    """(reason, suggestion) for twitter_search_terms: every line must be
    'term|LABEL[|LABEL]', DAR rows carry DAR labels (and base rows never do),
    and an @handle must be an account on this row (its twitter_handle, or a
    handle the template itself generates). Curated #hashtags stay valid
    alternatives (reviewer rule: 'both values are correct')."""
    lines = [l.strip() for l in str(manual or '').split('\n') if l.strip()]
    row_ctx = row_ctx or {}
    allowed = {_tw_handle_key(h) for h in str(row_ctx.get('twitter_handle') or '')
               .split('\n') if h.strip()}
    allowed = {re.sub(r'\|\d{4}-\d{2}-\d{2}$', '', a) for a in allowed}
    for ln in str(expected or '').split('\n'):
        m = _TERM_LINE_RE.match(ln.strip())
        if m and m.group(1).startswith('@'):
            allowed.add(m.group(1)[1:].lower())
    for h in re.findall(r'@([A-Za-z0-9_]+)', str(row_ctx.get('twitter_search_term_keywords') or '')):
        allowed.add(h.lower())
    bad, reasons = [], []
    for ln in lines:
        m = _TERM_LINE_RE.match(ln)
        if not m:
            bad.append(ln); reasons.append(f"'{ln}' is not term|LABEL|LABEL")
            continue
        labels = {x.strip().upper() for x in (m.group(2), m.group(3)) if x}
        if is_dar and labels != {'DAR'}:
            bad.append(ln); reasons.append(f"'{ln}' must use the DAR label on a DAR row")
            continue
        if not is_dar and 'DAR' in labels:
            bad.append(ln); reasons.append(f"'{ln}' carries a DAR label on a base row")
            continue
        if m.group(1).startswith('@') and allowed and m.group(1)[1:].lower() not in allowed:
            bad.append(ln); reasons.append(f"{m.group(1)} is not an account on this row")
    if not bad:
        return ('', '')
    keep = [l for l in lines if l not in bad]
    have = {l.lower() for l in keep}
    for ln in str(expected or '').split('\n'):
        if ln.strip() and ln.strip().lower() not in have:
            keep.append(ln.strip())
    return ('; '.join(reasons), '\n'.join(keep))


def _kw_network_hint(kw, is_movie=True):
    """Known network named by the distributor clause of a keyword string
    ('("Title") ("HBO" OR @HBO ...)' -> 'HBO'), else ''."""
    m = re.match(r'\s*\([^)]*\)\s*\(\s*"([^"]+)"', str(kw or ''))
    if not m:
        return ''
    term = m.group(1).strip()
    if re.fullmatch(r'(?:19|20)\d{2}', term):
        return ''
    try:
        label, known = resolve_network(term, is_movie=is_movie)
    except Exception:  # noqa: BLE001
        return ''
    return label if known else ''


def _social_key(col, v):
    """Account identity of one facebook_page / instagram_user line."""
    x = re.sub(r'\|\d{4}-\d{2}-\d{2}\s*$', '', str(v or '').strip())
    x = re.sub(r'^https?://(?:www\.|m\.|web\.)?(?:facebook|instagram)\.com/', '', x, flags=re.I)
    return x.split('?')[0].strip('/').lstrip('@').lower()


_BOOL_OK = {'true', 'false', 't', 'f', '1', '0', 'yes', 'no', '1.0', '0.0'}

# TV 'Program Type' dropdown (tv_ingest_template.xlsx, DropdownLists)
TV_PROGRAM_TYPES = ('Series', 'Mini-Series', 'Special', 'TV Movie', 'Live Event', 'Block')


def _review_compare(col, manual_raw, expected_raw, title='', cat='',
                    manual_genre='', sub_raw='', attr_window='', row_ctx=None):
    """Column-aware comparison. Returns (ok, suggested_str).

    Rules from the reviewed-file feedback:
      * title_sub_category / brand_set  - extra values are fine; only flag
        when an expected value is missing (order-insensitive subset check).
      * twitter_search_terms / youtube_channel_username / -company - curated
        terms and channels are valid alternatives ("both values are
        correct"); never flag as Mismatch (gap only).
      * genre                           - must not be blank for Movies / TV /
        video games; any curated non-blank set is fine; suggestions trimmed
        to the top 3.
      * primary_genre                   - valid if it is any one of the values
        in the row's own genre column.
      * released_on                     - discovery may pick a same-named
        title; a well-formed manual date wins.
      * wikipedia_page                  - page slug must match the title and
        must not conflict with the title/sub-category (e.g. an
        '(American_football)' page for an Actor is still an error).
      * facebook_page                   - /p/, /php/, /people/ and profile.php
        URLs are never valid (always flagged in the manual value, even when no
        value was discovered); 'Fanpage', /pages/ and bare numeric-id URLs are
        additionally never offered as a suggestion.
      * instagram_user                  - 'Fanpage' handles are ignored.
      * imdb_id / metacritic /          - compared by identifier, not exact
        rottentomatoes                    string: http vs https and a trailing
        '/' are ignored, so those variants are not a mismatch (Rule 2).
    """
    c = str(col or '').strip().lower()
    mval = _review_norm(manual_raw)
    eval_ = _review_norm(expected_raw)
    sugg = str(expected_raw if expected_raw is not None else '')

    if c == 'genre' and sugg:          # top-3 genres only in suggestions
        sugg = '\n'.join([l.strip() for l in sugg.split('\n') if l.strip()][:3])

    # a primary_genre suggestion must be one of the row's OWN genres -- the
    # discovered primary ('Action') is useless advice for a row whose genre
    # cell says 'Horror'.
    if c == 'primary_genre':
        _own = [l.strip() for l in str(manual_genre or '').split('\n')
                if l.strip() and l.strip().lower() != 'nan']
        if _own and sugg.strip().lower() not in {o.lower() for o in _own}:
            sugg = _own[0]

    # Facebook hygiene (Rule 5) applies regardless of any discovered value: a
    # /p/, /php/, /people/ or profile.php URL is never usable data and is always
    # flagged, even when discovery found nothing to compare against (so the
    # "expected empty -> pass" short-circuit below can't let it through).
    if c == 'facebook_page' and mval and _BAD_FB_MANUAL_RE.search(mval):
        good = [l for l in sorted(_review_lines_ci(eval_))
                if not _BAD_FB_SUGG_RE.search(l) and not _FANPAGE_RE.search(l)]
        return False, ('\n'.join(good) if good else sugg)

    # twitter_search_term_keywords: a bare #hashtag/@handle is never a keyword --
    # it belongs in twitter_search_terms. Flag it even when discovery found no
    # expected value to compare against (mirrors the ingest platform rule).
    if c == 'twitter_search_term_keywords' and mval and any(
            ln.strip().startswith(('#', '@'))
            for ln in str(manual_raw or '').split('\n') if ln.strip()):
        return False, sugg

    # Rule 1 (Aug 2026): for Movies and TV Shows, genre, primary_genre and
    # released_on are MANDATORY. Flag a blank cell (as a Gap) even when
    # auto-discovery found nothing to compare against, so the "expected empty ->
    # pass" short-circuit below can never let a blank mandatory column through.
    if c in ('genre', 'primary_genre', 'released_on') and not mval \
            and _cat_is_movie_or_tv(cat):
        return False, sugg
    if c == 'genre' and not mval and 'game' in str(cat or '').lower():
        return False, sugg      # genre is mandatory for Video Games too

    # Attribution window (Sep 2026): on a Movies DAR row the four social cells
    # carry a '|YYYY-MM-DD' suffix -- one calendar month before the official
    # trailer. Checked BEFORE the generic short-circuits below, because the
    # facebook_page / instagram_user rules accept any non-blank curated value
    # and would otherwise wave a missing window through. The suggestion keeps
    # the reviewer's own handles and only fixes the date.
    if c in ATTRIBUTION_WINDOW_COLUMNS:
        # `attr_window` is the window the row should carry, computed by the
        # caller from the trailer date. Falling back to the expected value's
        # own suffix keeps the rule working when it is not supplied -- but the
        # caller's value is what catches a manual row whose accounts discovery
        # never found (expected cell blank, manual cell populated).
        _want = attr_window or attribution_date_of(expected_raw)
        if _want and mval and attribution_date_of(manual_raw) != _want:
            return False, attribution_stamp(manual_raw, _want)

    # primary_genre must be one of the values in the row's OWN genre cell.
    # This used to sit below the "expected empty -> pass" short-circuit, so it
    # only ran when discovery happened to return a genre -- with auto-discovery
    # off, or when discovery found none, a primary_genre that contradicts the
    # row's own genre column sailed through. It depends on nothing but the row,
    # so it is checked here (the Validator enforces the same rule offline).
    if c == 'primary_genre' and mval and _review_lines_ci(manual_genre) \
            and mval.strip().lower() not in _review_lines_ci(manual_genre):
        return False, sugg

    # ---- Nov 2026 audit: rules that depend only on the row itself. They used
    # to sit below the "expected empty -> pass" short-circuit, so with
    # auto-discovery off (or when a lookup failed) none of them ever ran, and a
    # malformed value that equalled its own hint ('17/07/2026') always passed.
    kind = _review_kind(cat)
    is_dar_row = str(title).strip().lower().endswith('- dar')

    if c == 'released_on' and mval and not _ISO_DATE_RE.match(mval):
        return False, (_iso_from_any(manual_raw) or sugg)

    if c in _URL_SHAPES and mval and str(cat or '').strip() \
            and url_shape_problem(c, mval, kind):
        good = sugg if (eval_ and not url_shape_problem(c, eval_, kind)) else ''
        return False, good

    if c == 'genre' and kind == 'talent' and mval:
        return False, ''          # a person carries no genre

    if c == 'genre' and mval and kind in ('movie', 'tv', 'game') \
            and genre_problem(mval, eval_):
        return False, sugg

    if c == 'brand_set' and mval and str(title or '').strip() \
            and brand_set_conflicts(manual_raw, is_dar_row):
        bad = {b.lower() for b in brand_set_conflicts(manual_raw, is_dar_row)}
        merged = _merge_brand_set(manual_raw, expected_raw)
        return False, '\n'.join(l for l in merged.split('\n')
                                if l.strip().lower() not in bad)

    if c == 'twitter_search_terms' and mval:
        reason, fix = search_terms_problem(manual_raw, expected_raw, is_dar_row, row_ctx)
        if reason:
            return False, fix

    if c == 'youtube_channel_username' and mval:
        reason, fix = youtube_problem(manual_raw, expected_raw)
        if reason:
            return False, fix

    if c == 'title_category' and eval_:
        # the database category exactly ('Movies', 'TV Shows', 'Talent',
        # 'Video Game'); only the game category has an accepted plural
        _cat_ok = {eval_.strip().lower()}
        if eval_.strip().lower() == 'video game':
            _cat_ok.add('video games')
        return (mval.strip().lower() in _cat_ok), sugg

    if c == 'active':
        # any boolean spelling is fine (TRUE / true / t / 1); blank defaults on
        return (not mval or mval.strip().lower() in _BOOL_OK), 'TRUE'

    if c == 'title_sub_category' and kind == 'tv' and mval:
        pt = _sub_parts(manual_raw).get('Program Type')
        if pt and pt not in TV_PROGRAM_TYPES:
            fixed = re.sub(r'Program Type - [^\n]*',
                           'Program Type - ' + (
                               _sub_parts(expected_raw).get('Program Type')
                               if _sub_parts(expected_raw).get('Program Type') in TV_PROGRAM_TYPES
                               else 'Series'), str(manual_raw))
            return False, fixed

    if c == 'wikipedia_page' and mval and not eval_:
        # the slug / context check below needs no discovered value
        expected_raw, eval_ = manual_raw, mval
        sugg = ''
        _wiki_offline = True
    else:
        _wiki_offline = False

    if (not eval_ or mval == eval_) and not _wiki_offline:
        return True, sugg

    man_lines, exp_lines = _review_lines_ci(mval), _review_lines_ci(eval_)

    if c == 'brand_set':
        # Never remove the brand sets already present in the uploaded file. Only
        # verify that the brand set(s) required by the ingest template are there;
        # any extra / curated brand sets are always kept. When a required brand
        # set is missing, flag it (Gap when the cell is empty, else Mismatch) and
        # suggest the MERGED value -- the file's own brand sets with the missing
        # required line(s) appended -- so nothing already in the file is dropped.
        if exp_lines <= man_lines:
            return True, sugg
        return False, _merge_brand_set(manual_raw, expected_raw)

    if c == 'title_sub_category':
        return exp_lines <= man_lines, sugg

    # imdb_id / metacritic / rottentomatoes: compared by identifier, not exact
    # string (Rule 2). http vs https and a trailing '/' are not meaningful, so a
    # curated URL differing only in scheme or trailing slash is NOT a mismatch
    # (e.g. http://www.imdb.com/title/tt14125350/ == https://www.imdb.com/title/tt14125350).
    if c in ('imdb_id', 'metacritic', 'rottentomatoes'):
        return _url_equiv_key(mval) == _url_equiv_key(eval_), sugg

    if c in ('twitter_search_terms', 'youtube_channel_username',
             'youtube_channel_company'):
        # reviewer: "both values are correct" -- curated terms/channels are
        # valid alternatives; only flag when the cell is empty (gap)
        return bool(mval), sugg

    if c == 'twitter_handle':
        # capitalisation is not meaningful: OfficialLivePD == officiallivepd
        return _tw_handle_key(mval) == _tw_handle_key(eval_), sugg

    if c == 'twitter_search_term_keywords':
        # same terms in any case or grouping are equivalent ("both correct");
        # only a genuinely different term set (or an empty cell) is flagged
        return bool(mval) and _kw_terms(mval) == _kw_terms(eval_), sugg

    if c == 'network':
        # network blank is allowed (Box Office Mojo may list no distributor).
        # Accept a manual value that normalises to the same LF label as the
        # discovered one (e.g. "Walt Disney Studios Motion Pictures" -> "Disney").
        # A parent/umbrella that cannot resolve to the expected label stays flagged.
        if not mval:
            # blank is allowed only when no source names a network (Box Office
            # Mojo may list no distributor); a discovered one is a Gap
            return (not eval_), sugg
        _is_tv = 'tv' in str(cat or '').lower()
        raw_net = str(manual_raw or '').strip()
        mlabel = _review_norm(_ref_normalize_network(raw_net, is_movie=not _is_tv))
        if mlabel.lower() != eval_.lower():
            return False, sugg
        # Sep 2026: the value must be the database's OWN spelling -- 'Paramount
        # Pictures' resolves to the same studio as 'Paramount', but only
        # 'Paramount' exists in the database, so the file has to carry that.
        db_label, known = resolve_network(raw_net, is_movie=not _is_tv)
        if known and db_label and db_label.strip().lower() != raw_net.lower():
            return False, db_label
        return True, sugg

    if c == 'companies':
        # DAR rows must be "Pristine Brand"; regular rows accept any non-blank
        # company (a real distributor name or the literal "Unknown").
        if str(title).strip().lower().endswith('- dar'):
            return mval.strip().lower() == 'pristine brand', 'Pristine Brand'
        if not mval:
            return False, sugg
        # a base row's company is the network's curated parent; only judged
        # when the template knows that parent. The literal 'Unknown' stays a
        # valid curated value (reviewer rule, Jul 2026).
        if eval_.strip().lower() in ('', 'unknown') or mval.strip().lower() == 'unknown':
            return True, sugg
        return _review_slug(mval) == _review_slug(eval_), sugg

    if c == 'genre':
        return bool(mval), sugg

    if c == 'primary_genre':
        return bool(mval) and mval.strip().lower() in _review_lines_ci(manual_genre), sugg

    if c == 'released_on':
        return bool(re.match(r'^\d{4}-\d{2}-\d{2}', mval)), sugg

    if c == 'wikipedia_page':
        if not mval:
            return False, sugg
        base = title[:-6].strip() if str(title).endswith(' - DAR') else str(title)
        tslug = _review_slug(base)
        ttoks = set(re.findall(r'[a-z0-9]+', base.lower()))
        ctx = set(re.findall(r'[a-z0-9]+', (str(cat) + ' ' + str(sub_raw)).lower()))
        # Nov 2026: the slug check now also runs without discovery, so the
        # standard disambiguators for the row's kind must count as context
        # ('(film)' / '(2026_film)' on a Movies row, '(TV_series)' on TV)
        ctx |= {'movie': {'film', 'movie'},
                'tv': {'tv', 'series', 'miniseries', 'show', 'programme', 'program'},
                'game': {'video', 'game'},
                'talent': set()}.get(_review_kind(cat), set())
        if _review_kind(cat) == 'talent':
            ctx |= set(re.findall(r'[a-z]+', str(sub_raw).lower()))
        for ln in mval.split('\n'):
            slug = ln.rsplit('/', 1)[-1]
            if 'disambiguation' in slug.lower():
                continue
            # slug matches the title, or is a name-variant of it
            # (e.g. Kelsey_Asbille for 'Kelsey Asbille Chow')
            stoks = set(re.findall(r'[a-z0-9]+', re.sub(r'\([^)]*\)', '', slug).lower()))
            if not ((tslug and tslug in _review_slug(slug))
                    or (stoks and stoks <= ttoks)):
                continue
            par = re.search(r'\(([^)]*)\)', slug)
            if not par:
                return True, sugg
            ptoks = set(re.findall(r'[a-z0-9]+', par.group(1).lower()))
            if not ctx or (ptoks & ctx):
                return True, sugg
        return False, sugg

    if c == 'facebook_page':
        good = [l for l in sorted(exp_lines)
                if not _BAD_FB_SUGG_RE.search(l) and not _FANPAGE_RE.search(l)]
        if not mval:
            return (not good), ('\n'.join(good) if good else sugg)
        if any(_BAD_FB_MANUAL_RE.search(l) for l in man_lines):
            return False, '\n'.join(good)
        # Nov 2026: a curated page used to pass whatever it was. Compare the
        # account itself (scheme, case, trailing '/', window date ignored), the
        # same way twitter_handle and tiktok_user are judged.
        if good and not ({_social_key(c, l) for l in man_lines}
                         & {_social_key(c, l) for l in good}):
            return False, '\n'.join(good)
        return True, sugg

    if c == 'instagram_user':
        good = [l for l in sorted(exp_lines) if not _FANPAGE_RE.search(l)]
        if not mval:
            return (not good), ('\n'.join(good) if good else sugg)
        if _FANPAGE_RE.search(mval):
            return False, '\n'.join(good)
        if good and not ({_social_key(c, l) for l in man_lines}
                         & {_social_key(c, l) for l in good}):
            return False, '\n'.join(good)
        return True, sugg

    return False, sugg
# ==================================================================================


# categories handled by the original four review branches
_TFX_LEGACY_CATS = {'movies', 'tv shows', 'talent', 'video game'}


def _tfx_schema_for_row(r, cat):
    """Return 'beauty'/'beverages'/'sports'/'general' when the row belongs to one
    of the four NEW ingest schemas, else None (row keeps its legacy handling).
    Works even when title_category is blank, via sub_category/brand_set signals."""
    if not TFX_OK:
        return None
    c = str(cat or '').strip()
    if c.lower() in _TFX_LEGACY_CATS or 'game' in c.lower() or _is_movies_cat(c):
        return None
    # 'Publishers' is in the General master category list, but Publisher brands
    # have their OWN 40-column BrandDefinitionReport schema (create_publisher_row)
    # and must not be reviewed against the General brand rules.
    if _cat_is_publisher(c):
        return None
    key = _tfx_detect(r)
    if key:
        return key
    # category is present and belongs to the General master list
    if c and c in _TFX_MASTER:
        return 'general'
    return None


def _review_lookup_call(r, lower_cols):
    """The exact discovery call build_review makes for a row, as
    (fn, args, kwargs) -- or None for rows that need no lookup."""
    t = str(r.get(lower_cols.get('title', 'title'), '') or '').strip()
    if not t:
        return None
    cat = str(r.get(lower_cols.get('title_category', ''), '') or '')
    if not _is_movies_cat(cat) and _row_is_publisher(r, cat, lower_cols):
        return (fetch_brand, (t,), {})
    if _tfx_schema_for_row(r, cat):
        return None
    lc = cat.lower()
    if 'game' in lc:
        return (fetch_game, (t,), {'year_hint': _release_hint(r, lower_cols)})
    if 'talent' in lc:
        return (fetch_person, (t,), {})
    is_movie = 'tv' not in lc
    rel = str(r.get(lower_cols.get('released_on', ''), '') or '').strip()
    rel = rel[:10] if rel and rel.lower() != 'nan' else ''
    tt = re.search(r'tt\d{5,}', str(r.get(lower_cols.get('imdb_id', ''), '') or ''))
    if tt:
        return (fetch_metadata_by_tt, (tt.group(0), is_movie, t), {'year_hint': rel})
    return (fetch_metadata, (t, is_movie), {'year_hint': rel})


def _review_prefetch(records, lower_cols, progress=None):
    calls, seen = [], set()
    for r in records:
        c = _review_lookup_call(r, lower_cols)
        if not c:
            continue
        k = (id(c[0]), c[1], tuple(sorted(c[2].items())))
        if k not in seen:
            seen.add(k)
            calls.append(c)
    if not calls:
        return
    total = len(records)
    state = {'n': 0}
    lock = threading.Lock()

    def run(c):
        try:
            c[0](*c[1], **c[2])
        except Exception as e:  # noqa: BLE001 -- the compare loop retries it
            logging.warning(f"review prefetch failed: {e}")
        finally:
            if progress:
                with lock:
                    state['n'] += 1
                    # report lookups as ~90% of the job; compare is the rest
                    progress(int(state['n'] * 0.9 * total / len(calls)), total)

    if FETCH_WORKERS == 1 or len(calls) == 1:
        for c in calls:
            run(c)
        return
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=min(FETCH_WORKERS, len(calls))) as ex:
        list(ex.map(run, calls))


def _review_frame(df, auto_fetch=True, progress=None):
    """Review ONE ingest sheet. Returns its records, findings and cell fills."""
    lower_cols = {c.lower(): c for c in df.columns}
    records = df.to_dict('records')
    # Attribution window: which rows in THIS file share an account with an
    # earlier-released row. Computed once, offline, before any lookups -- it is
    # the most direct evidence the rule has (see apply_batch_attribution_windows).
    _batch_qual = attribution_batch_qualification(
        [{str(k).lower(): v for k, v in r.items()} for r in records])
    findings, fills = [], {}
    rows_reviewed = cells_checked = cells_unverified = 0
    total = len(records)
    # Speed (Sep 2026): the per-row lookups used to run one row after another.
    # Warm the discovery cache for EVERY row concurrently first (same calls,
    # same arguments), so the compare loop below reads cached results.
    if auto_fetch:
        _review_prefetch(records, lower_cols, progress=progress)

    for i, r in enumerate(records):
        t = str(r.get(lower_cols.get('title', 'title'), '') or '').strip()
        if not t:
            if progress:
                progress(i + 1, total)
            continue
        rows_reviewed += 1
        cat = str(r.get(lower_cols.get('title_category', ''), '') or '')
        _rctx = {str(k).lower(): v for k, v in r.items()}

        # ---- PUBLISHERS (40-col BrandDefinitionReport schema) ----
        # Publications are reviewed against the Publishers ingest RULES
        # (publisher_review_findings): DAR title, 'Pristine Brand' companies,
        # the LF // Publishing + Pristine DAR Brands sets, a
        # 'Publication Type - X' sub-category from the dropdown, '|DAR|DAR'
        # search terms / Pinterest / LinkedIn shapes, 'TRUE|url' verified
        # cells, and the columns a publication never carries (genre, box
        # office, RT / IMDb / Metacritic). Those rules do not need
        # auto-discovery; discovery only fills blank socials afterwards.
        if not _is_movies_cat(cat) and _row_is_publisher(r, cat, lower_cols):
            meta = dict(fetch_brand(t) or {}) if auto_fetch else {}
            # LinkedIn / Pinterest suggestions must follow the publisher shape
            if meta.get('linkedin_page'):
                meta['linkedin_page'] = _pub_dar_label(
                    _pub_handle(meta['linkedin_page']))
            if meta.get('pinterest_user_username'):
                meta['pinterest_user_username'] = _pub_dar_label(
                    _pub_handle(meta['pinterest_user_username']), 2)

            rule_findings = publisher_review_findings(
                r, lower_cols, t, cat, meta)
            # every rule counts as a checked cell, plus the discovery columns
            cells_checked += len(_PUB_RULE_COLS & set(lower_cols)) \
                + len([c for c in _PUB_DISCOVERY_COLS if c in lower_cols])
            for fd in rule_findings:
                if fills.get((i, fd['column'])):
                    continue
                findings.append(dict(row=i + 2, title=t, column=fd['column'],
                                     status=fd['status'], current=fd['current'],
                                     suggested=fd['suggested']))
                fills[(i, fd['column'])] = fd['status']

            # discovery pass: fill EMPTY socials only -- for a publishing brand
            # a curated value always wins, so this never raises a Mismatch
            if meta:
                for col in _PUB_DISCOVERY_COLS:
                    src_col = lower_cols.get(col)
                    if src_col is None or fills.get((i, src_col)):
                        continue
                    if _review_norm(r.get(src_col)):
                        continue
                    sugg = str(meta.get(col) or '').strip()
                    if col == 'facebook_page' and sugg and (
                            _BAD_FB_SUGG_RE.search(sugg) or _FANPAGE_RE.search(sugg)):
                        sugg = ''
                    if not sugg:
                        continue
                    findings.append(dict(row=i + 2, title=t, column=src_col,
                                         status='Gap', current='',
                                         suggested=sugg))
                    fills[(i, src_col)] = 'Gap'
            if progress:
                progress(i + 1, total)
            continue

        # ---- NEW SCHEMAS: Beauty / Beverages / Sports Teams / General ----
        tfx_key = _tfx_schema_for_row(r, cat)
        if tfx_key:
            fcat, fsub = _tfx_fill(r)
            cat_col = lower_cols.get('title_category')
            sub_col = lower_cols.get('title_sub_category')
            # backfill a MISSING category (auto-understood from the row) as a Gap
            if cat_col is not None:
                cells_checked += 1
                if not str(r.get(cat_col) or '').strip() and fcat:
                    findings.append(dict(row=i + 2, title=t, column=cat_col,
                                         status='Gap', current='', suggested=fcat))
                    fills[(i, cat_col)] = 'Gap'
                    r[cat_col] = fcat   # validate the rest against the filled value
            # backfill a MISSING sub-category the same way
            if sub_col is not None:
                cells_checked += 1
                if not str(r.get(sub_col) or '').strip() and fsub:
                    findings.append(dict(row=i + 2, title=t, column=sub_col,
                                         status='Gap', current='', suggested=fsub))
                    fills[(i, sub_col)] = 'Gap'
                    r[sub_col] = fsub
            # dropdown / template-logic validation
            try:
                tfx_findings = _tfx_validate(r, tfx_key, _TFX_RULES)
            except Exception as _e:
                logging.warning(f"tfx validate failed on row {i + 2}: {_e}")
                tfx_findings = []
            n_rules = len(_TFX_RULES.get('schemas', {}).get(tfx_key, {}).get('rules', []))
            cells_checked += max(n_rules - 2, 0)  # category+sub already counted
            for fd in tfx_findings:
                src_col = lower_cols.get(str(fd.get('field', '')).lower())
                if not src_col:
                    continue
                if fills.get((i, src_col)):
                    continue  # already flagged by the backfill above
                status = 'Gap' if fd.get('status') == 'gap' else 'Mismatch'
                findings.append(dict(
                    row=i + 2, title=t, column=src_col, status=status,
                    current=str(r.get(src_col) if r.get(src_col) is not None else ''),
                    suggested=str(fd.get('expected') or '')))
                fills[(i, src_col)] = status
            if progress:
                progress(i + 1, total)
            continue
        # -------------------------------------------------------------------

        is_talent = 'talent' in cat.lower()
        is_game = 'game' in cat.lower()
        is_movie = (not is_talent) and (not is_game) and 'tv' not in cat.lower()
        sub = _sub_parts(r.get(lower_cols.get('title_sub_category', '')))

        if is_game:
            meta = dict(fetch_game(
                t, year_hint=_release_hint(r, lower_cols)) or {}) if auto_fetch else {}
            # manual sub lines fill discovery gaps (developer / platforms)
            if not meta.get('developer') and sub.get('Developer'):
                meta['developer'] = sub['Developer']
            if not meta.get('platforms'):
                plats = [l.split(' - ', 1)[1] for l in
                         str(r.get(lower_cols.get('title_sub_category', ''), '') or '').split('\n')
                         if l.startswith('Platform - ')]
                if plats:
                    meta['platforms'] = plats
            if not meta.get('network'):
                meta['network'] = str(r.get(lower_cols.get('network', ''), '') or '').strip()
            g = str(r.get(lower_cols.get('genre', ''), '') or '').strip()
            if not meta.get('genre') and g:
                meta['genre'] = g
            expected = make_row(t, False, '', meta, game=True)
            # Nov 2026: a release year that disagrees with the sources is raised
            _grc = lower_cols.get('released_on')
            if auto_fetch and _grc:
                _gd = release_dispute(_iso_from_any(r.get(_grc)) or str(r.get(_grc) or ''),
                                      str(meta.get('released_on') or ''), strong=False)
                if _gd:
                    findings.append(dict(row=i + 2, title=t, column=_grc, status=_gd[0],
                                         current=str(r.get(_grc) or ''), suggested=_gd[1],
                                         reason=_gd[2]))
                    if _gd[0] == 'Mismatch':
                        fills[(i, _grc)] = 'Mismatch'
            _dev_known = bool(str(meta.get('developer') or '').strip())
            for col in GAME_COLUMNS:
                if col in REVIEW_SKIP_COLS or col.lower() not in lower_cols:
                    continue
                if not _dev_known and col in ('twitter_search_term_keywords',
                                              'reddit_search_terms') \
                        and _review_norm(r.get(lower_cols[col])):
                    # the clause names the developer; with none known there is
                    # nothing to judge it against (it used to suggest deleting it)
                    cells_checked += 1
                    cells_unverified += 1
                    continue
                src_col = lower_cols[col.lower()]
                mval = _review_norm(r.get(src_col))
                cells_checked += 1
                ok, sugg = _review_compare(
                    col, r.get(src_col), expected.get(col), title=t, cat=cat,
                    manual_genre=r.get(lower_cols.get('genre', ''), ''),
                    sub_raw=r.get(lower_cols.get('title_sub_category', ''), ''),
                    row_ctx=_rctx)
                if ok:
                    if not _review_norm(expected.get(col)):
                        cells_unverified += 1
                    continue
                status = 'Gap' if not mval else 'Mismatch'
                findings.append(dict(
                    row=i + 2, title=t, column=src_col, status=status,
                    current=str(r.get(src_col) if r.get(src_col) is not None else ''),
                    suggested=sugg))
                fills[(i, src_col)] = status
            if progress:
                progress(i + 1, total)
            continue

        if is_talent:
            meta = dict(fetch_person(t) or {}) if auto_fetch else {}
            # manual sub-category lines fill classification gaps
            if not meta.get('gender') and sub.get('Gender'):
                meta['gender'] = 'Gender - ' + sub['Gender']
            if sub.get('Talent Type') or sub.get('Talent Subtype'):
                lines = [x for x in (
                    ('Talent Subtype - ' + sub['Talent Subtype']) if sub.get('Talent Subtype') else '',
                    ('Gender - ' + sub['Gender']) if sub.get('Gender') else '',
                    ('Talent Type - ' + sub['Talent Type']) if sub.get('Talent Type') else '') if x]
                if not (meta.get('occupations') or meta.get('sports')):
                    meta['title_sub_category'] = '\n'.join(lines)
            expected = make_row(t, False, '', meta, talent=True,
                            respect_title_dar=True)
            for col in TALENT_COLUMNS:
                if col in REVIEW_SKIP_COLS or col.lower() not in lower_cols:
                    continue
                src_col = lower_cols[col.lower()]
                mval = _review_norm(r.get(src_col))
                cells_checked += 1
                ok, sugg = _review_compare(
                    col, r.get(src_col), expected.get(col), title=t, cat=cat,
                    manual_genre=r.get(lower_cols.get('genre', ''), ''),
                    sub_raw=r.get(lower_cols.get('title_sub_category', ''), ''),
                    row_ctx=_rctx)
                if ok:
                    if not _review_norm(expected.get(col)):
                        cells_unverified += 1
                    continue
                status = 'Gap' if not mval else 'Mismatch'
                findings.append(dict(
                    row=i + 2, title=t, column=src_col, status=status,
                    current=str(r.get(src_col) if r.get(src_col) is not None else ''),
                    suggested=sugg))
                fills[(i, src_col)] = status
            if progress:
                progress(i + 1, total)
            continue

        # soft hints from the manual row: fill discovery gaps, never override
        hints = {}
        if is_movie:
            if sub.get('Release'):
                hints['release_scale'] = sub['Release']
        else:
            if sub.get('Program Type'):
                hints['program_type'] = sub['Program Type']
        if sub.get('Language Type'):
            hints['original_language'] = 'en' if sub['Language Type'] == 'English' else 'xx'
        rel = str(r.get(lower_cols.get('released_on', ''), '') or '').strip()
        if rel and rel.lower() != 'nan':
            hints['released_on'] = rel[:10]
        # an explicit trailer_release_date column always beats discovery
        _sheet_trailer = trailer_date_from(r)

        meta = {}
        if auto_fetch:
            rel_year = hints.get('released_on', '')  # check the release date first
            tt = re.search(r'tt\d{5,}', str(r.get(lower_cols.get('imdb_id', ''), '') or ''))
            if tt:
                meta = dict(fetch_metadata_by_tt(tt.group(0), is_movie, t, year_hint=rel_year) or {})
            else:
                meta = dict(fetch_metadata(t, is_movie, year_hint=rel_year) or {})
        _disc_date = str(meta.get('released_on') or '').strip()
        _disc_network = str(meta.get('network') or '').strip()
        _strong_id = bool(re.search(r'tt\d{5,}', str(r.get(lower_cols.get('imdb_id', ''), '') or '')))
        for k, v in hints.items():
            if meta.get(k) in (None, ''):
                meta[k] = v
        # Oct 2026: the file's release date is the review's anchor. Discovery's
        # own date (a festival / RT year) must not override it -- that is what
        # turned a correct '"2026"' keyword term into a '2025' Mismatch.
        if hints.get('released_on'):
            meta['released_on'] = hints['released_on']
        if _sheet_trailer:
            meta['trailer_released_on'] = _sheet_trailer
        # date-first IMDb: surface the resolver's year note as a review finding
        # Discovery warnings (date-first IMDb / Wikipedia / RT / Metacritic,
        # same-named titles, network or Wide/Limited disagreements between
        # sources, unconfirmed social handles) are 'Verify' findings: they
        # tell the reviewer what to double-check but never replace a value on
        # the INGESTED row -- the note is prose, not data.
        _fstart = len(findings)   # this row's findings start here (Movies gate)
        # Nov 2026: a release date that disagrees with the sources is raised on
        # released_on itself. It used to be silently 'fixed' downstream: the
        # file's wrong year was pushed into the keyword / reddit year terms.
        _date_dispute = None
        _rel_col = lower_cols.get('released_on')
        if _rel_col and hints.get('released_on') and _disc_date:
            _date_dispute = release_dispute(hints['released_on'], _disc_date,
                                            strong=_strong_id)
        if _date_dispute:
            _st, _sg, _why = _date_dispute
            findings.append(dict(row=i + 2, title=t, column=_rel_col, status=_st,
                                 current=str(r.get(_rel_col) or ''), suggested=_sg,
                                 reason=_why))
            if _st == 'Mismatch':
                fills[(i, _rel_col)] = 'Mismatch'
            _rctx['_date_disputed'] = True
        # With auto-discovery OFF the user asked for template rules only, and the
        # Oct 2026 anchor rule (released_on is the truth) applies as before. With
        # discovery ON, the anchor is trusted only once a source agrees with it.
        _date_confirmed = (not auto_fetch) or bool(
            hints.get('released_on') and _disc_date
            and _year_of(hints['released_on']) == _year_of(_disc_date))
        _rctx['_date_confirmed'] = _date_confirmed
        _notes = []
        _imdb_note = meta.pop('_imdb_year_note', '')
        if _imdb_note:
            _notes.append(('imdb_id', _imdb_note))
        for _note_txt in meta.pop('_year_notes', []) or []:
            _notes.append((_YEAR_NOTE_COLUMN(_note_txt), _note_txt))
        for _col, _note_txt in _notes:
            findings.append(dict(
                row=i + 2, title=t, column=lower_cols.get(_col, _col),
                status='Verify',
                current=str(r.get(lower_cols.get(_col, ''), '') or ''),
                suggested=_note_txt))

        exp_net = str(meta.get('network') or
                      r.get(lower_cols.get('network', ''), '') or '').strip()
        if exp_net and not meta.get('network'):
            meta['network'] = exp_net
        # Nov 2026: url_managers is derived from the row's social accounts.
        # When discovery returned none (toggle off, a timeout, a rate limit)
        # the expected url_managers lost every social line, so a correct row
        # was flagged and the suggestion DELETED its facebook / instagram /
        # tiktok / twitter lines. The row's own accounts stand in for missing
        # discovery when building the expected row (social cells themselves
        # still only compare against discovered values).
        _exp_meta = dict(meta)
        for _sc in ('facebook_page', 'twitter_handle', 'instagram_user', 'tiktok_user',
                    'linkedin_page', 'threads_page', 'pinterest_user_username'):
            _mv = str(r.get(lower_cols.get(_sc, ''), '') or '').strip()
            if _mv and _mv.lower() != 'nan' and not str(_exp_meta.get(_sc) or '').strip():
                _exp_meta[_sc] = '\n'.join(
                    re.sub(r'\|\d{4}-\d{2}-\d{2}\s*$', '', l.strip())
                    for l in _mv.split('\n') if l.strip())
        expected = make_row(t, is_movie, exp_net, _exp_meta)
        # expected social cells must still reflect DISCOVERY only
        for _sc in ('facebook_page', 'twitter_handle', 'instagram_user', 'tiktok_user',
                    'linkedin_page', 'threads_page', 'pinterest_user_username'):
            if not str(meta.get(_sc) or '').strip():
                expected[_sc] = ''

        # Attribution window for this row. It applies ONLY where an earlier
        # title already used these accounts, so qualification is settled first:
        # the sheet's own column, then discovery, then this file's own rows.
        # Unknown stays unknown -- the Review never asks for a window it cannot
        # justify. Computed here rather than read off `expected`, because
        # discovery may not have found the accounts the manual file carries.
        _row_meta = dict(meta)
        _row_meta.update({str(k).lower(): v for k, v in r.items()
                          if str(v or '').strip()})
        _qual = attribution_qualifies(_row_meta)
        if _qual is None and _batch_qual.get(i):
            _qual = True
        _attr_win = attribution_window_for(meta, is_movie, _is_dar_title(t),
                                           qualified=_qual)

        # A row that DOES need a window but has no trailer date: say so rather
        # than passing it silently.
        if (ATTRIBUTION_WINDOW_ENABLED and is_movie and _is_dar_title(t)
                and _qual is True and not _attr_win):
            _acc_col = next(
                (lower_cols[c] for c in ATTRIBUTION_WINDOW_COLUMNS
                 if c in lower_cols and _review_norm(r.get(lower_cols[c]))), '')
            if _acc_col:
                findings.append(dict(
                    row=i + 2, title=t, column=_acc_col, status='Mismatch',
                    current=str(r.get(_acc_col) if r.get(_acc_col) is not None else ''),
                    suggested='No official trailer date found -- attribution '
                              'window (one month before the trailer) could not be '
                              'checked. Add a trailer_release_date column to set it.'))
                fills[(i, _acc_col)] = 'Mismatch'

        for col in (COLUMNS if is_movie else TV_COLUMNS):
            if col in REVIEW_SKIP_COLS or col.lower() not in lower_cols:
                continue
            src_col = lower_cols[col.lower()]
            mval = _review_norm(r.get(src_col))
            cells_checked += 1
            if fills.get((i, src_col)):
                continue            # already flagged above (attribution note)
            ok, sugg = _review_compare(
                col, r.get(src_col), expected.get(col), title=t, cat=cat,
                manual_genre=r.get(lower_cols.get('genre', ''), ''),
                sub_raw=r.get(lower_cols.get('title_sub_category', ''), ''),
                attr_window=_attr_win, row_ctx=_rctx)
            if ok:
                if not _review_norm(expected.get(col)):
                    cells_unverified += 1
                continue
            if col in ('twitter_search_term_keywords', 'reddit_search_terms') \
                    and _review_norm(r.get(src_col)) \
                    and _same_but_year(r.get(src_col), expected.get(col)):
                if _date_dispute:
                    continue   # the year conflict is reported once, on released_on
                if not _date_confirmed:
                    # no source confirms the file's date, so it is unknown which
                    # of the two years is wrong -- ask, never rewrite
                    findings.append(dict(
                        row=i + 2, title=t, column=src_col, status='Verify',
                        current=str(r.get(src_col) or ''),
                        suggested=f"The year in {col} does not match released_on "
                                  f"({hints.get('released_on', '')}) -- confirm which is right.",
                        reason='year term vs released_on'))
                    continue
            status = 'Gap' if not mval else 'Mismatch'
            findings.append(dict(
                row=i + 2, title=t, column=src_col, status=status,
                current=str(r.get(src_col) if r.get(src_col) is not None else ''),
                suggested=sugg))
            fills[(i, src_col)] = status

        # Nov 2026: a wrong network used to be judged correct (nothing to compare
        # it with when discovery is off or found none) while every column
        # derived from it -- sub-category, ticker, companies, keywords, reddit
        # terms -- was 'corrected' to match the wrong network. When the row's
        # own keyword clause names a different known network, the network is the
        # suspect: raise one Verify on it instead of rewriting the rest.
        _net_col = lower_cols.get('network')
        if _net_col and not _disc_network:
            _kw_net = _kw_network_hint(r.get(lower_cols.get('twitter_search_term_keywords', ''), ''),
                                       is_movie)
            _file_net = str(r.get(_net_col) or '').strip()
            if _file_net.lower() == 'nan':
                _file_net = ''
            if _kw_net and not _file_net and not fills.get((i, _net_col)):
                findings.append(dict(
                    row=i + 2, title=t, column=_net_col, status='Gap', current='',
                    suggested=_kw_net,
                    reason="network is blank; the row's keyword clause names this network"))
                fills[(i, _net_col)] = 'Gap'
            if _kw_net and _file_net and \
                    _kw_net.lower() != resolve_network(_file_net, is_movie=is_movie)[0].lower():
                _derived = {'title_sub_category', 'ticker_symbol', 'companies', 'brand_set',
                            'twitter_search_term_keywords', 'reddit_search_terms',
                            'twitter_search_terms', 'youtube_channel_username', 'url_managers'}
                _keep = []
                for _f in findings[_fstart:]:
                    if str(_f['column']).lower() in _derived and _f['status'] == 'Mismatch':
                        fills.pop((i, _f['column']), None)
                        continue
                    _keep.append(_f)
                findings[_fstart:] = _keep
                findings.append(dict(
                    row=i + 2, title=t, column=_net_col, status='Verify',
                    current=_file_net,
                    suggested=f"This row's keywords and other derived columns point to "
                              f"'{_kw_net}', not '{_file_net}' -- confirm the network before "
                              f"changing the columns that follow from it.",
                    reason='network disagrees with the rest of the row'))

        # ---- Movies (Oct 2026 rebuild): LF-row-anchored rules + precision gate
        if MOVIE_RULES_ENABLED and _is_movies_cat(cat):
            _lrow = dict(_rctx)
            _disc = findings[_fstart:]
            del findings[_fstart:]
            for _c in [c for (ri, c) in list(fills) if ri == i]:
                fills.pop((i, _c), None)
            _gated = MRR.gate_discovery_findings(
                [dict(f, column=str(f['column']).lower()) for f in _disc], _lrow)
            for f in MRR.merge_findings(MRR.movie_rule_findings(_lrow), _gated):
                src_col = lower_cols.get(f['column'], f['column'])
                findings.append(dict(
                    row=i + 2, title=t, column=src_col, status=f['status'],
                    current=str(f.get('current') or ''),
                    suggested=str(f.get('suggested') or ''),
                    reason=f.get('reason', '')))
                if f['status'] in ('Mismatch', 'Gap'):
                    fills[(i, src_col)] = f['status']
        if progress:
            progress(i + 1, total)

    return dict(df=df, lower_cols=lower_cols, records=records, findings=findings,
                fills=fills, rows_reviewed=rows_reviewed, cells_checked=cells_checked,
                cells_unverified=cells_unverified)


def build_review(src, auto_fetch=True, progress=None):
    """Review an uploaded manual workbook -- EVERY ingest sheet in it (a mixed
    TitleForge export carries Movies, TV Shows, Talent, Video Games, ... on
    separate sheets). Returns (xlsx_bytes, summary)."""
    frames_in = _read_upload_frames(src)
    grand = sum(len(d) for _n, d in frames_in) or 1
    frames, base = [], 0
    for name, df in frames_in:
        n = len(df)

        def _prog(done, total, _b=base):
            if progress:
                progress(min(grand, _b + done), grand)
        fr = _review_frame(df, auto_fetch=auto_fetch, progress=_prog)
        fr['name'] = name
        for f in fr['findings']:
            f['sheet'] = name
        frames.append(fr)
        base += n
    multi = len(frames) > 1
    findings = [f for fr in frames for f in fr['findings']]
    rows_reviewed = sum(fr['rows_reviewed'] for fr in frames)
    cells_checked = sum(fr['cells_checked'] for fr in frames)
    cells_unverified = sum(fr.get('cells_unverified', 0) for fr in frames)

    # ---------------- build the output workbook ----------------
    import openpyxl as _oxl
    from openpyxl.styles import PatternFill, Font, Alignment
    from openpyxl.utils import get_column_letter

    RED = PatternFill('solid', start_color='FFFFC7CE')      # mismatch
    AMBER = PatternFill('solid', start_color='FFFFEB9C')    # gap
    BLUE = PatternFill('solid', start_color='FFDDEBF7')     # verify
    HDR = PatternFill('solid', start_color='FF1F2A44')
    HDR_FONT = Font(color='FFFFFFFF', bold=True)

    wb = _oxl.Workbook()

    # Summary
    ws = wb.active
    ws.title = 'Summary'
    gaps = sum(1 for f in findings if f['status'] == 'Gap')
    verify = sum(1 for f in findings if f['status'] == 'Verify')
    mism = len(findings) - gaps - verify
    value_findings = [f for f in findings if f['status'] != 'Verify']
    ws.append(['Manual File Review — Findings Summary'])
    ws['A1'].font = Font(bold=True, size=14)
    ws.append([])
    for k, v in [('Reviewed at', datetime.now().strftime('%Y-%m-%d %H:%M')),
                 ('Auto-discovery', 'ON' if auto_fetch else 'OFF'),
                 ('Sheets reviewed', ', '.join(str(fr['name']) for fr in frames)),
                 ('Rows reviewed', rows_reviewed),
                 ('Cells checked', cells_checked),
                 ('Cells OK (confirmed against a source or rule)',
                  max(cells_checked - len(value_findings) - cells_unverified, 0)),
                 ('Cells not verifiable (no source value to compare)', cells_unverified),
                 ('Gaps (empty, value suggested)', gaps),
                 ('Mismatches (differs from expected)', mism),
                 ('To verify (sources disagree / unconfirmed)', verify)]:
        ws.append([k, v])
        ws.cell(ws.max_row, 1).font = Font(bold=True)
    ws.append([])
    ws.append(['Legend'])
    ws.cell(ws.max_row, 1).font = Font(bold=True)
    ws.append(['Amber cell', 'Gap — the tool found a value your file is missing'])
    ws.cell(ws.max_row, 1).fill = AMBER
    ws.append(['Red cell', 'Mismatch — differs from template/discovered value (see Findings)'])
    ws.cell(ws.max_row, 1).fill = RED
    ws.append(['Blue cell', 'Verify — value kept, but a source disagrees or it could not be confirmed (see Findings)'])
    ws.cell(ws.max_row, 1).fill = BLUE
    ws.append(['Reviewed sheet', "Each record has two rows: 'INGESTED' (suggested corrections applied) "
               "and 'FROM DB' (original file values) for side-by-side comparison"])
    ws.cell(ws.max_row, 1).font = Font(bold=True)
    from collections import Counter as _Counter
    by_col = _Counter(f['column'] for f in findings)
    if by_col:
        ws.append([])
        ws.append(['Findings by column'])
        ws.cell(ws.max_row, 1).font = Font(bold=True)
        for col, n in by_col.most_common():
            ws.append([col, n])
    ws.column_dimensions['A'].width = 36
    ws.column_dimensions['B'].width = 64

    # Reviewed copy with highlights.
    # For every reviewed record we now emit TWO adjacent rows so the suggested
    # (to-be-ingested) data and the original data can be compared in one sheet:
    #   record_type = 'INGESTED' -> the record with all suggested changes
    #                               applied (correct value where flagged,
    #                               otherwise the original file value)
    #   record_type = 'FROM DB'  -> the exact values from the uploaded file
    # INGESTED is written first, FROM DB directly below it. Existing red/amber
    # color coding is kept, applied to the flagged cells on both rows so the
    # difference is easy to spot.
    for fr in frames:
        df, lower_cols, records, fills = fr['df'], fr['lower_cols'], fr['records'], fr['fills']
        ws2 = wb.create_sheet(('Reviewed - ' + str(fr['name']))[:31] if multi else 'Reviewed')
        cols = list(df.columns)

        # Per-cell original + suggested values, captured at compare time. Using the
        # findings list (rather than the possibly-mutated `records`) guarantees the
        # 'FROM DB' row shows the true original value even for backfilled gaps.
        currents_by_cell, suggs_by_cell = {}, {}
        verify_cells = {(f['row'] - 2, f['column']) for f in findings
                        if f['status'] == 'Verify' and f.get('sheet') == fr['name']}
        for f in [x for x in value_findings if x.get('sheet') == fr['name']]:
            key = (f['row'] - 2, f['column'])
            currents_by_cell[key] = f['current']
            suggs_by_cell[key] = f['suggested']

        # Ensure there is a record_type column to label the two rows.
        rt_col = lower_cols.get('record_type')
        if rt_col is None:
            rt_col = 'record_type'
            cols = [rt_col] + cols

        def _clean(v):
            return '' if (v is None or str(v) == 'nan') else v

        ws2.append(cols)
        for c in range(1, len(cols) + 1):
            cell = ws2.cell(1, c)
            cell.fill, cell.font = HDR, HDR_FONT

        out_row = 1
        for i, r in enumerate(records):
            # --- INGESTED row (first): original values + suggested corrections ---
            out_row += 1
            ing_vals = []
            for c in cols:
                if c == rt_col:
                    ing_vals.append('INGESTED')
                elif (i, c) in suggs_by_cell and str(suggs_by_cell[(i, c)]) != '':
                    ing_vals.append(_clean(suggs_by_cell[(i, c)]))
                elif (i, c) in currents_by_cell:
                    ing_vals.append(_clean(currents_by_cell[(i, c)]))
                else:
                    ing_vals.append(_clean(r.get(c)))
            ws2.append(ing_vals)
            for j, c in enumerate(cols, start=1):
                st = fills.get((i, c))
                if st:
                    ws2.cell(out_row, j).fill = RED if st == 'Mismatch' else AMBER
                elif (i, c) in verify_cells:
                    ws2.cell(out_row, j).fill = BLUE

            # --- FROM DB row (second): exact original file values ---
            out_row += 1
            db_vals = []
            for c in cols:
                if c == rt_col:
                    db_vals.append('FROM DB')
                elif (i, c) in currents_by_cell:
                    db_vals.append(_clean(currents_by_cell[(i, c)]))
                else:
                    db_vals.append(_clean(r.get(c)))
            ws2.append(db_vals)
            for j, c in enumerate(cols, start=1):
                st = fills.get((i, c))
                if st:
                    ws2.cell(out_row, j).fill = RED if st == 'Mismatch' else AMBER
                elif (i, c) in verify_cells:
                    ws2.cell(out_row, j).fill = BLUE
        ws2.freeze_panes = 'A2'

    # Findings detail
    ws3 = wb.create_sheet('Findings')
    # 'Row' is the row in the uploaded sheet. The Reviewed sheet carries TWO
    # rows per record (INGESTED, then FROM DB), so the record's INGESTED row
    # there is 2 x (Row - 2) + 2 -- added as the last column (existing column
    # positions are unchanged for anything that reads this sheet).
    hdr = (['Sheet'] if multi else []) + ['Row', 'Title', 'Column', 'Type',
                                          'Current Value', 'Suggested Value', 'Why',
                                          'Reviewed Row']
    ws3.append(hdr)
    off = 1 if multi else 0
    for c in range(1, len(hdr) + 1):
        cell = ws3.cell(1, c)
        cell.fill, cell.font = HDR, HDR_FONT
    for f in findings:
        ws3.append(([f.get('sheet', '')] if multi else [])
                   + [f['row'], f['title'], f['column'], f['status'],
                      f['current'], f['suggested'], f.get('reason', ''),
                      2 * (f['row'] - 2) + 2])
        ws3.cell(ws3.max_row, 4 + off).fill = {'Mismatch': RED, 'Verify': BLUE}.get(f['status'], AMBER)
        for c in (5 + off, 6 + off, 7 + off):
            ws3.cell(ws3.max_row, c).alignment = Alignment(wrap_text=True, vertical='top')
    widths = ([16] if multi else []) + [6, 34, 26, 11, 60, 60, 60, 13]
    for c, w in enumerate(widths, start=1):
        ws3.column_dimensions[get_column_letter(c)].width = w
    ws3.freeze_panes = 'A2'
    ws3.auto_filter.ref = f"A1:{get_column_letter(len(hdr))}{max(ws3.max_row, 1)}"

    out = BytesIO()
    wb.save(out)
    summary = {'rows': rows_reviewed, 'cells_checked': cells_checked,
               'gaps': gaps, 'mismatches': mism, 'verify': verify,
               'unverified': cells_unverified,
               'ok': max(cells_checked - len(value_findings) - cells_unverified, 0)}
    return out.getvalue(), summary


@app.route('/review')
def review_page():
    warm_upcoming()
    return render_template('review.html')


@app.route('/api/review_async', methods=['POST'])
def review_async():
    """Kick off a manual-file review in the background; returns a job id."""
    _prune_jobs()
    if not request.files.get('file'):
        return jsonify({'error': 'Please upload the manually prepared .xlsx or .csv file.'}), 400
    f = request.files['file']
    payload = {
        'bytes': f.read(), 'filename': f.filename,
        'auto_fetch': request.form.get('autoFetch', 'true').lower() != 'false',
    }
    jid = uuid.uuid4().hex[:12]
    with _JOBS_LOCK:
        _JOBS[jid] = {'status': 'running', 'done': 0, 'total': 0, 'error': None,
                      'file': None, 'filename': None, 'rows': None,
                      'summary': None, 'created': time.time()}
    threading.Thread(target=_run_generation, args=(jid, 'review', payload),
                     daemon=True).start()
    return jsonify({'job_id': jid})


# ============================ background jobs =============================
# In-memory job store for full-file generation. Runs in a daemon thread so long
# auto-discovery runs don't hit the request timeout. IMPORTANT: run gunicorn with
# a SINGLE worker + threads so this store is shared, e.g.:
#   web: gunicorn app:app --workers 1 --threads 8 --timeout 120
_JOBS = {}
_JOBS_LOCK = threading.Lock()
try:
    import memory_guard as _MG   # Render 512 MB: cap malloc arenas + watchdog
except Exception:  # noqa: BLE001
    _MG = None
_JOB_TTL = 1800  # seconds to keep a finished job's file in memory


def _job_set(jid, **kw):
    if kw.get('status') in ('done', 'error'):
        kw.setdefault('finished', time.time())
    with _JOBS_LOCK:
        if jid in _JOBS:
            _JOBS[jid].update(kw)


def _prune_jobs():
    """Drop FINISHED jobs older than _JOB_TTL. A job that is still running is
    never pruned -- a long review used to be deleted mid-run after 30 min and
    the page then showed 'Unknown or expired job'."""
    now = time.time()
    with _JOBS_LOCK:
        for k in [k for k, v in _JOBS.items()
                  if v.get('status') != 'running'
                  and now - v.get('finished', v.get('created', now)) > _JOB_TTL]:
            _JOBS.pop(k, None)


# ---- keep-alive while a job runs (Nov 2026) ---------------------------------
# Render's free tier stops an instance after 15 minutes without INBOUND HTTP
# traffic. A background review is not traffic, and Chrome throttles / freezes
# the polling of a tab in the background -- so a long review was shut down
# mid-run ("Handling signal: term" exactly 15 min after the last request), the
# in-memory job vanished and the page said "The server restarted during the
# review". While any job is running, ping our own PUBLIC URL every few minutes:
# it comes back in through Render's proxy, so it counts as inbound traffic.
# Nothing is sent when no job runs, so idle spin-down still happens.
_KEEPALIVE_URL = (os.getenv('KEEPALIVE_URL')
                  or os.getenv('RENDER_EXTERNAL_URL', '')).rstrip('/')
_KEEPALIVE_EVERY = int(os.getenv('KEEPALIVE_EVERY_S', '240'))
_keepalive_lock = threading.Lock()
_keepalive_running = False


def _jobs_running():
    with _JOBS_LOCK:
        return any(v.get('status') == 'running' for v in _JOBS.values())


def _keepalive_loop():
    global _keepalive_running
    import requests as _rq
    try:
        while True:
            time.sleep(_KEEPALIVE_EVERY)
            if not _jobs_running():
                return
            try:
                _rq.get(_KEEPALIVE_URL + '/api/ping', timeout=15)
            except Exception as e:  # noqa: BLE001 - a missed ping is harmless
                logging.warning('keep-alive ping failed: %s', e)
    finally:
        with _keepalive_lock:
            _keepalive_running = False


def _ensure_keepalive():
    """Start the keep-alive thread if a public URL is known and none runs."""
    global _keepalive_running
    if not _KEEPALIVE_URL:
        return False
    with _keepalive_lock:
        if _keepalive_running:
            return True
        _keepalive_running = True
    threading.Thread(target=_keepalive_loop, name='keepalive', daemon=True).start()
    return True


@app.route('/api/ping')
def api_ping():
    return ('', 204)


# ---- latest ingest templates from Google Drive (Nov 2026) --------------------
# The Generator and Review read their studio / network / talent / game tables
# from the newest template per category in the Ops Drive folder (see
# template_sync.py); the bundled reference/ copies are the fallback.
try:
    import template_sync as TSYNC
    TSYNC.start()
except Exception as _e:  # pragma: no cover - never block startup
    TSYNC = None
    logging.warning(f"template sync unavailable: {_e}")

_TSYNC_LAST_MANUAL = [0.0]


@app.route('/api/templates/status')
def templates_status():
    if TSYNC is None:
        return jsonify({'enabled': False, 'last_error': 'template sync unavailable'})
    return jsonify(TSYNC.status())


@app.route('/api/templates/refresh', methods=['POST'])
def templates_refresh():
    """Check the Drive folder now (at most once a minute)."""
    if TSYNC is None:
        return jsonify({'enabled': False, 'last_error': 'template sync unavailable'}), 503
    if time.time() - _TSYNC_LAST_MANUAL[0] < 60:
        return jsonify(dict(TSYNC.status(), note='checked less than a minute ago')), 429
    _TSYNC_LAST_MANUAL[0] = time.time()
    TSYNC.sync(force=request.args.get('force') == '1')
    return jsonify(TSYNC.status())


def _run_generation(jid, kind, payload):
    _ensure_keepalive()
    try:
        _run_generation_inner(jid, kind, payload)
    finally:
        payload.clear()          # drop the uploaded bytes now, not at GC time
        if _MG is not None:
            _MG.trim()           # hand freed memory back to the OS


def _run_generation_inner(jid, kind, payload):
    try:
        def prog(done, total):
            _job_set(jid, done=done, total=total)

        if kind == 'review':
            data, summary = build_review((payload['bytes'], payload['filename']),
                                         payload['auto_fetch'], progress=prog)
            _job_set(jid, status='done', file=data, rows=summary['rows'],
                     summary=summary,
                     filename=f"Reviewed_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx")
            return
        max_titles = PREVIEW_MAX_TITLES if payload.get('preview') else None
        if kind == 'file':
            rows = build_rows_from_upload(
                (payload['bytes'], payload['filename']),
                payload['include_dar'], payload['auto_fetch'], progress=prog,
                max_titles=max_titles,
                default_kind=payload.get('title_type', 'movie'),
                default_profession=payload.get('talent_profession', ''))
        else:
            rows = build_rows_from_titles(payload['data'], max_titles=max_titles,
                                          progress=prog)

        if not rows:
            _job_set(jid, status='error', error='No titles provided')
            return
        if payload.get('gemini'):
            # second pass: same titles, asked the way the Ops sheet asked
            _job_set(jid, stage='gemini', done=0, total=len(rows))
            rows = attach_gemini_comparison(rows, progress=prog)
            _job_set(jid, gemini_stats=GEMINI.stats() if GEMINI_OK else None)
        if payload.get('preview'):
            _job_set(jid, status='done',
                     preview=_preview_payload(rows, payload.get('preview_limited', False)),
                     rows=len(rows))
            return
        # how many rows actually got social/discovery data -- surfaces
        # rate-limit problems instead of silently exporting blank socials
        _soc = ('twitter_handle', 'instagram_user', 'facebook_page',
                'youtube_channel_username', 'wikipedia_page', 'tiktok_user')
        enriched = sum(1 for r in rows
                       if any(str(r.get(c) or '').strip() for c in _soc))
        out = _rows_to_workbook(rows)
        _job_set(jid, status='done', file=out.getvalue(), rows=len(rows),
                 enriched=enriched,
                 filename=f"Titles_Export_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx")
    except Exception as e:  # noqa: BLE001
        logging.error(f"generation job {jid} failed: {e}")
        _job_set(jid, status='error', error=str(e))


@app.route('/api/generate_async', methods=['POST'])
def generate_async():
    """Kick off full-file generation in the background; returns a job id."""
    _prune_jobs()
    jid = uuid.uuid4().hex[:12]
    if request.files.get('file'):
        f = request.files['file']
        payload = {
            'bytes': f.read(), 'filename': f.filename,
            'include_dar': request.form.get('includeDar', 'true').lower() != 'false',
            'auto_fetch': request.form.get('autoFetch', 'false').lower() == 'true',
            'title_type': _norm_kind(request.form.get('titleType')),
            'talent_profession': request.form.get('talentProfession', ''),
            'gemini': request.form.get('geminiCompare', 'false').lower() == 'true',
        }
        kind = 'file'
    else:
        _d = request.get_json(silent=True) or {}
        payload = {'data': _d, 'gemini': bool(_d.get('geminiCompare'))}
        kind = 'titles'
    with _JOBS_LOCK:
        _JOBS[jid] = {'status': 'running', 'done': 0, 'total': 0, 'error': None,
                      'file': None, 'filename': None, 'rows': None, 'created': time.time()}
    threading.Thread(target=_run_generation, args=(jid, kind, payload), daemon=True).start()
    return jsonify({'job_id': jid})


@app.route('/api/preview_async', methods=['POST'])
def preview_async():
    """Kick off a preview (first PREVIEW_MAX_TITLES titles, incl. auto-discover
    enrichment) in the background; returns a job id. Poll /api/job/<jid> --
    when done the job carries a 'preview' payload. This keeps long
    auto-discovery lookups out of the HTTP request, which the platform
    kills after ~30s (the old 502 'server timed out' error)."""
    _prune_jobs()
    jid = uuid.uuid4().hex[:12]
    if request.files.get('file'):
        f = request.files['file']
        payload = {
            'bytes': f.read(), 'filename': f.filename,
            'include_dar': request.form.get('includeDar', 'true').lower() != 'false',
            'auto_fetch': request.form.get('autoFetch', 'false').lower() == 'true',
            'title_type': _norm_kind(request.form.get('titleType')),
            'talent_profession': request.form.get('talentProfession', ''),
            'preview': True, 'preview_limited': True,
            'gemini': request.form.get('geminiCompare', 'false').lower() == 'true',
        }
        kind = 'file'
    else:
        data = request.get_json(silent=True) or {}
        n_src = len([t for t in data.get('titles', []) if t and t.strip()])
        payload = {'data': data, 'preview': True,
                   'preview_limited': n_src > PREVIEW_MAX_TITLES,
                   'gemini': bool(data.get('geminiCompare'))}
        kind = 'titles'
    with _JOBS_LOCK:
        _JOBS[jid] = {'status': 'running', 'done': 0, 'total': 0, 'error': None,
                      'file': None, 'filename': None, 'rows': None, 'created': time.time()}
    threading.Thread(target=_run_generation, args=(jid, kind, payload), daemon=True).start()
    return jsonify({'job_id': jid})


@app.route('/api/job/<jid>')
def job_status(jid):
    with _JOBS_LOCK:
        j = _JOBS.get(jid)
        if not j:
            return jsonify({'error': 'Unknown or expired job', 'lost': True,
                            'hint': ('The server restarted while this job was running, so '
                                     'its progress was lost. Please run it again.')}), 404
        eta = None
        if j['status'] == 'running' and j.get('done') and j.get('total'):
            elapsed = time.time() - j.get('created', time.time())
            eta = max(0, int(elapsed / j['done'] * (j['total'] - j['done'])))
        return jsonify({'status': j['status'], 'done': j['done'], 'total': j['total'],
                        'error': j['error'], 'rows': j.get('rows'),
                        'summary': j.get('summary'), 'eta_seconds': eta,
                        'preview': j.get('preview'),
                        'enriched': j.get('enriched')})


@app.route('/api/job/<jid>/download')
def job_download(jid):
    with _JOBS_LOCK:
        j = _JOBS.get(jid)
        if not j or j['status'] != 'done' or not j['file']:
            return jsonify({'error': 'File not ready'}), 404
        data, fn = j['file'], j['filename']
    return send_file(BytesIO(data),
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                     as_attachment=True, download_name=fn)


if __name__ == '__main__':
    app.run(debug=True)
