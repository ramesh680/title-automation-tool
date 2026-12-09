"""
metadata_fetcher.py (v3.1)
--------------------------
Auto-discover title metadata by layering several sources.

v3.1 CHANGE -- OFFICIAL YOUTUBE CHANNELS ONLY:
  youtube_channel() previously accepted any channel whose NAME looked like the
  title, which let fan / clip / reaction channels reach the
  youtube_channel_username column. Every candidate is now additionally scored by
  youtube_validator.YouTubeChannelValidator (verification badge, "official"
  wording, subscriber count, fan/clip/reaction disqualifiers) and only channels
  that clear the official threshold are returned. Set YOUTUBE_OFFICIAL_ONLY=0 to
  restore the old behaviour; if youtube_validator.py is missing the module still
  imports and simply skips the extra filtering.

RESOLUTION (finding the right title):
  * IMDb suggestion API (keyless) -> exact tt id; handles apostrophes, colons
    and UNRELEASED titles far better than TMDB text search
  * TMDB search / OMDb title search as fallbacks

ENRICHMENT priority (per field, first non-blank wins):
  network (US distributor):
      Box Office Mojo "Domestic Distributor"  (released titles)
    > Wikipedia infobox "Distributed by"      (works for upcoming titles)
    > Wikidata P750 distributor (US-qualified preferred)
    > IMDb page production company            (last resort only)
    > TMDB production company                 (last resort only)
  wikipedia_page / rottentomatoes / metacritic / socials / own YouTube:
      verified Wikipedia article (IMDb-id cross-checked) + its Wikidata item
  genre / released_on:
      TMDB US *theatrical* release date > OMDb > IMDb datePublished (often a
      festival date) > Wikidata

The film's OWN YouTube channel (if any) is returned as `youtube_own_channel`;
the app builds youtube_channel_username / youtube_channel_company from the
network's channel + the title (matching the manual Ops format).

API keys are read from ENVIRONMENT VARIABLES (never hard-coded):
  TMDB_API_KEY, OMDB_API_KEY, YOUTUBE_API_KEY, WIKIMEDIA_CONTACT,
  REQUEST_TIMEOUT_SECONDS
Every network call is defensive: on failure it returns what it has, never raises.
"""

import json
import logging
import os
import re
import threading
import time
import urllib.parse
from datetime import date, timedelta

try:
    import requests
    _SESSION = requests.Session()
    try:
        from requests.adapters import HTTPAdapter
        # parallel auto-discovery runs many lookups at once; grow the
        # connection pool so worker threads don't queue on free sockets
        _ADAPTER = HTTPAdapter(pool_connections=32, pool_maxsize=64,
                               max_retries=1)
        _SESSION.mount("https://", _ADAPTER)
        _SESSION.mount("http://", _ADAPTER)
    except Exception:
        pass
except Exception:
    requests = None
    _SESSION = None

log = logging.getLogger(__name__)

# ---- cross-source page parsing (Sep 2026) ----------------------------------
# Rotten Tomatoes / Metacritic / distributor-site / trailer-description parsing
# lives in source_pages.py (network-free, unit-tested). Imported defensively so
# a partial deploy never takes the tool down.
try:
    import source_pages as SP
except Exception as _e:  # noqa: BLE001
    SP = None
    logging.getLogger(__name__).warning("source_pages unavailable (%s)", _e)

# ---- official-YouTube-channel filter (v3.1) --------------------------------
# Imported defensively: if youtube_validator.py has not been deployed yet the
# module still loads and the extra filtering is simply skipped, so a partial
# deploy can never take the tool down.
try:
    from youtube_validator import YouTubeChannelValidator
    _YT_VALIDATOR = YouTubeChannelValidator()
except Exception as _e:  # noqa: BLE001
    _YT_VALIDATOR = None
    logging.getLogger(__name__).warning(
        "youtube_validator unavailable (%s) - official-channel filtering is OFF", _e)

TMDB_API_KEY = os.getenv("TMDB_API_KEY", "")
OMDB_API_KEY = os.getenv("OMDB_API_KEY", "")
YOUTUBE_API_KEY = (os.getenv("YOUTUBE_API_KEY", "") or "").strip('"')
WIKIMEDIA_CONTACT = os.getenv("WIKIMEDIA_CONTACT", "contact@listenfirstmedia.com")
try:
    TIMEOUT = int(os.getenv("REQUEST_TIMEOUT_SECONDS", "10"))
except ValueError:
    TIMEOUT = 10

#: Drop YouTube channels that do not look like the title's OFFICIAL channel.
#: Set YOUTUBE_OFFICIAL_ONLY=0 to return every name-matching channel (the
#: pre-v3.1 behaviour) without redeploying any code.
YOUTUBE_OFFICIAL_ONLY = os.getenv("YOUTUBE_OFFICIAL_ONLY", "1").strip().lower() \
    not in ("0", "false", "no", "off")

TMDB = "https://api.themoviedb.org/3"
OMDB = "https://www.omdbapi.com/"
YT_SEARCH = "https://www.googleapis.com/youtube/v3/search"
YT_CHANNELS = "https://www.googleapis.com/youtube/v3/channels"
WIKIDATA_API = "https://www.wikidata.org/w/api.php"
WIKIPEDIA_API = "https://en.wikipedia.org/w/api.php"
ENTITYDATA = "https://www.wikidata.org/wiki/Special:EntityData/{qid}.json"
IMDB_TITLE = "https://www.imdb.com/title/{tt}/"
IMDB_SUGGEST = "https://v3.sg.media-imdb.com/suggestion/x/{q}.json"
BOM_TITLE = "https://www.boxofficemojo.com/title/{tt}/"
# Our own upcoming-release-movies service (BOM calendar data): authoritative
# for tt code, US distributor, genres, release date and Wide/Limited scale.
UPCOMING_API = os.getenv(
    "UPCOMING_MOVIES_API",
    "https://upcoming-release-movies.onrender.com/api/upcoming-release-movies")
try:
    UPCOMING_TIMEOUT = int(os.getenv("UPCOMING_TIMEOUT_SECONDS", "45"))
except ValueError:
    UPCOMING_TIMEOUT = 45

HEADERS = {"User-Agent": "ListenFirstTitleTool/1.0 (" + WIKIMEDIA_CONTACT + ")"}
HTML_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/122.0 Safari/537.36"),
    "Accept-Language": "en-US,en;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

FILM_TV_TYPES = {
    "Q11424", "Q202866", "Q24856", "Q93204", "Q506240", "Q5398426",
    "Q1259759", "Q15416", "Q21191270", "Q3464665", "Q580850", "Q1054574",
    "Q7725310", "Q1261214", "Q1366112",
}
PROPERTY_MAP = {
    "P345": "imdb", "P1258": "rottentomatoes", "P1712": "metacritic",
    "P2002": "twitter", "P2003": "instagram", "P2013": "facebook",
    "P2397": "youtube_id", "P11245": "youtube_handle", "P7085": "tiktok",
    "P4264": "linkedin_co", "P3836": "pinterest", "P11892": "threads",
}
# distributor first for films; original broadcaster first for TV
NETWORK_PROPS_MOVIE = ["P750", "P272"]
NETWORK_PROPS_TV = ["P449", "P750", "P272"]
US_QID = "Q30"
_MONTHS = {m: i for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1)}
_MONTHS_FULL = {"january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
                "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12}


# ---------------- polite parallel fetching ----------------
# With parallel generation many lookups hit the same APIs at once; without
# throttling, Wikidata/Wikipedia answer 429 and discovery silently comes
# back empty (rows generate but socials are blank). Cap concurrent requests
# per host and retry rate-limited calls with backoff.
try:
    MAX_PER_HOST = max(1, int(os.getenv("MAX_CONCURRENT_PER_HOST", "4")))
except ValueError:
    MAX_PER_HOST = 4
_RETRY_STATUS = (429, 502, 503, 504)
_MAX_RETRIES = 4
_HOST_SEMS = {}
_HOST_SEMS_LOCK = threading.Lock()

# MEMORY (Oct 2026): the per-host cap alone still let ~40 pages download at
# once (a dozen hosts x 4) on top of 8 row workers -- the 512 MB Render
# instance was OOM-killed mid-review. Cap downloads in flight across ALL
# hosts and wait for memory headroom before starting a new one.
try:
    MAX_INFLIGHT = max(1, int(os.getenv("MAX_INFLIGHT_REQUESTS", "10")))
except ValueError:
    MAX_INFLIGHT = 10
_INFLIGHT = threading.BoundedSemaphore(MAX_INFLIGHT)
try:
    import memory_guard as _MG
except Exception:  # noqa: BLE001
    _MG = None

# YouTube Data API breaker: once Google answers 429/403 (rate limit / daily
# quota) every further call would also fail after 4 back-off retries, tying
# up row workers for minutes. Skip YouTube calls for a cool-down instead.
_YT_COOLDOWN_SECONDS = 300
_YT_BLOCKED_UNTIL = {"t": 0.0}


def _is_youtube_api(url):
    return "googleapis.com/youtube/" in str(url)


def _redact(url):
    """Never write the API key into the logs."""
    return re.sub(r"([?&]key=)[^&\s]+", r"\1***", str(url))


def _host_sem(url):
    host = urllib.parse.urlsplit(url).netloc.lower()
    with _HOST_SEMS_LOCK:
        s = _HOST_SEMS.get(host)
        if s is None:
            s = _HOST_SEMS[host] = threading.BoundedSemaphore(MAX_PER_HOST)
        return s


def _polite_get(url, **kw):
    """Session.get with a per-host concurrency cap and retry/backoff on
    rate-limit / transient statuses (honours Retry-After). Raises like
    Session.get on final failure."""
    if _is_youtube_api(url) and time.time() < _YT_BLOCKED_UNTIL["t"]:
        raise requests.exceptions.HTTPError(
            "YouTube API rate-limited -- skipped during cool-down")
    sem = _host_sem(url)
    delay = 0.5
    for attempt in range(_MAX_RETRIES + 1):
        if _MG is not None:
            _MG.wait_for_headroom()
        with sem, _INFLIGHT:
            try:
                r = _SESSION.get(url, **kw)
            except requests.exceptions.RequestException:
                if attempt >= _MAX_RETRIES:
                    raise
                time.sleep(delay)
                delay *= 2
                continue
        if _is_youtube_api(url) and r.status_code in (403, 429):
            # quota / rate limit: retrying only burns minutes per row
            if r.status_code == 429 or "quota" in (r.text or "").lower():
                _YT_BLOCKED_UNTIL["t"] = time.time() + _YT_COOLDOWN_SECONDS
                log.warning("YouTube API answered %s -- pausing YouTube "
                            "lookups for %ss", r.status_code, _YT_COOLDOWN_SECONDS)
            return r
        if r.status_code in _RETRY_STATUS and attempt < _MAX_RETRIES:
            ra = r.headers.get("Retry-After")
            try:
                wait = min(30.0, float(ra)) if ra else delay
            except ValueError:
                wait = delay
            r.close()
            log.info("HTTP %s from %s -- retrying in %.1fs",
                     r.status_code, url.split('?')[0], wait)
            time.sleep(wait)
            delay *= 2
            continue
        return r
    return r


# ---------------- low level ----------------
def _get_json(url, params=None, headers=None):
    if _SESSION is None:
        return None
    try:
        r = _polite_get(url, params=params, headers=headers or HEADERS, timeout=TIMEOUT)
        r.raise_for_status()
        return r.json()
    except Exception as e:  # noqa: BLE001
        log.warning("json request failed (%s): %s", _redact(url), _redact(e))
        return None


def _get_html(url):
    if _SESSION is None:
        return None
    try:
        r = _polite_get(url, headers=HTML_HEADERS, timeout=TIMEOUT)
        r.raise_for_status()
        return r.text
    except Exception as e:  # noqa: BLE001
        log.warning("html request failed (%s): %s", _redact(url), _redact(e))
        return None


# Set VALIDATE_URLS=0 to skip the live URL/account checks (faster, less strict)
VALIDATE_URLS = os.getenv("VALIDATE_URLS", "1").strip().lower() not in ("0", "false", "no")
try:
    VALIDATE_TIMEOUT = int(os.getenv("VALIDATE_TIMEOUT_SECONDS", "6"))
except ValueError:
    VALIDATE_TIMEOUT = 6

_URL_STATUS_CACHE = {}


def _url_status(url):
    """Final HTTP status code for a URL (browser headers, redirects followed).
    None on network failure/timeout. Cached for the process lifetime."""
    if not url or _SESSION is None:
        return None
    if url in _URL_STATUS_CACHE:
        return _URL_STATUS_CACHE[url]
    status = None
    try:
        r = _polite_get(url, headers=HTML_HEADERS, timeout=VALIDATE_TIMEOUT,
                        allow_redirects=True, stream=True)
        status = r.status_code
        r.close()
    except Exception as e:  # noqa: BLE001
        log.warning("url status check failed (%s): %s", url, e)
    _URL_STATUS_CACHE[url] = status
    return status


def _tt(imdb_url_or_id):
    m = re.search(r"tt\d{5,}", str(imdb_url_or_id or ""))
    return m.group(0) if m else None


def _strip_tags(s):
    return re.sub(r"<[^>]+>", "", s or "")


def _norm(s):
    """lowercase, letters+digits only — for title comparisons."""
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _split_disambiguator(title):
    """Titles may carry a trailing '(...)' disambiguator that is NOT part of
    the real name — a year or a network/studio, e.g. 'Buddy (2026)' or
    'Steps (Netflix)'. Returns (lookup_title, hint): the bracket value is
    ignored for all lookups, but a 4-digit year is kept as a hint to pick
    the right same-named title."""
    m = re.search(r"\s*\(([^)]*)\)\s*$", title or "")
    if not m:
        return (title or "").strip(), ""
    return title[:m.start()].strip(), m.group(1).strip()


IMDB_YEAR_TOLERANCE = 1  # festival vs wide / regional gaps: allow +/-1 year


def _year_from(value):
    """First 4-digit release year in a date string ('2026-08-05'), a bare year
    ('2026'), or any text containing one. Returns int or None."""
    m = re.search(r"(?:19|20)\d{2}", str(value or ""))
    return int(m.group(0)) if m else None


def _slug_year(url):
    """The 4-digit year a Metacritic / Rotten Tomatoes slug carries
    ('/m/superman_2025', '/movie/superman-2025'), or None. Only the last path
    segment is inspected, so a year elsewhere in the URL is never mistaken for
    the slug's year."""
    tail = str(url or "").rstrip("/").rsplit("/", 1)[-1]
    m = re.search(r"[-_]((?:19|20)\d{2})$", tail)
    return int(m.group(1)) if m else None


def _note(notes, msg):
    """Collect a reviewer-facing note without changing a function's return
    type (callers pass a list; None means 'nobody is listening')."""
    if notes is not None and msg and msg not in notes:
        notes.append(msg)


# ---------------- Metacritic URL validation ----------------
def _mc_slug(title):
    """Slug the way Metacritic builds movie/tv paths (best-effort guess)."""
    import unicodedata
    s = unicodedata.normalize("NFKD", title or "").encode("ascii", "ignore").decode("ascii")
    s = s.replace("&", " and ").replace("'", "")
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def _mc_alive(url):
    """True (page exists), False (definitive 404/410) or None (can't tell:
    blocked, throttled, network error)."""
    status = _url_status(url.replace("http://", "https://"))
    if status is None:
        return None
    if status == 200:
        return True
    if status in (404, 410):
        return False
    return None  # 403/429/5xx: fail open, we can't tell


def resolve_metacritic(title, is_movie=True, candidate=None, curated=False, year=None,
                       notes=None):
    """Return a Metacritic URL that is known (or safely presumed) valid, or ''.

    Release-date first (same rule as IMDb): when a release year is known, the
    year-suffixed slug -- '.../movie/superman-2025/' -- is tried before the bare
    slug (which is usually the oldest same-named title), so a colliding title
    resolves to the right year's page.

    * curated candidate (Wikidata P1712): trusted -- dropped ONLY on a
      definitive 404/410.
    * guessed candidate (slugged title, e.g. from the BOM calendar service):
      kept ONLY when the page verifiably returns 200.
    * fallback: slug the title (year-suffixed first) and try /movie/ then /tv/
      per the title type; again only a verified 200 is accepted.
    """
    if not VALIDATE_URLS:
        return candidate or ""
    cyear = _slug_year(candidate)
    candidate_fits_year = (not year) or (cyear is not None
                                         and abs(cyear - year) <= IMDB_YEAR_TOLERANCE)
    if candidate and candidate_fits_year:
        alive = _mc_alive(candidate)
        if (alive or (curated and alive is None)) \
                and not _page_year_conflict(candidate, year, "mc"):
            return candidate
    slug = _mc_slug(title)
    slugs = ([f"{slug}-{year}", slug] if year else [slug]) if slug else []
    # Oct 2026: a Movies title is never matched to a /tv/ page (that is how
    # the movie "Human" got metacritic.com/tv/human/).
    sections = ("movie",) if is_movie else ("tv",)
    for sec in sections:
        for sl in slugs:
            url = "https://www.metacritic.com/%s/%s/" % (sec, sl)
            if candidate and url.rstrip("/") == str(candidate).replace(
                    "http://", "https://").rstrip("/"):
                continue  # already tried above
            if _mc_alive(url) and _slug_ok_for_year(url, sl, year, "mc", notes):
                return "http://www.metacritic.com/%s/%s/" % (sec, sl)
    # No page for the known release year. A curated candidate is still the best
    # value we have -- keep it, but tell the reviewer it is unverified for the
    # year in the release-date column rather than shipping it silently.
    if candidate and not candidate_fits_year \
            and not _page_year_conflict(candidate, year, "mc"):
        alive = _mc_alive(candidate)
        if alive or (curated and alive is None):
            _note(notes, "Metacritic %s could not be confirmed as the %s title%s "
                         "-- verify it is the right year's page."
                  % (candidate, year,
                     " (the page is dated %s)" % cyear if cyear else ""))
            return candidate
    return ""


def is_tv_rottentomatoes(url):
    """Business rule (Movies & TV Shows): only a MOVIE Rotten Tomatoes URL --
    one containing /m/ -- is accepted. A /tv/ path is never valid, so such a
    value is dropped rather than shipped to Ops."""
    return "/tv/" in str(url or "").lower()


def clean_rottentomatoes(url):
    """Return the RT URL if it satisfies the movie-only (/m/) rule, else ''."""
    u = str(url or "").strip()
    if not u or is_tv_rottentomatoes(u):
        return ""
    return u


def _rt_slug(title):
    """Slug the way Rotten Tomatoes builds /m/ movie paths (underscores)."""
    import unicodedata
    s = unicodedata.normalize("NFKD", title or "").encode("ascii", "ignore").decode("ascii")
    s = s.replace("&", " and ").replace("'", "")
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")


def _rt_alive(url):
    """True (200), False (definitive 404/410) or None (blocked/throttled)."""
    status = _url_status(url.replace("http://", "https://"))
    if status is None:
        return None
    if status == 200:
        return True
    if status in (404, 410):
        return False
    return None  # 403/429/5xx: fail open, we can't tell


def resolve_rottentomatoes(title, is_movie=True, candidate=None, curated=False,
                           year=None, notes=None):
    """Return a movie-only (/m/) Rotten Tomatoes URL, or ''.

    Same rule as IMDb/Metacritic: with a known release year the year-suffixed
    slug -- '/m/superman_2025' -- is tried before the bare slug, so a colliding
    title resolves to the right year's page.

    * curated candidate (Wikidata P1258): trusted -- dropped ONLY on a
      definitive 404/410 (and only if it satisfies the /m/ movie-only rule).
    * generated slug: kept ONLY when the page verifiably returns 200.
    Business rule: a /tv/ path is never valid, so TV Shows yield ''."""
    cand = clean_rottentomatoes(candidate)
    if not VALIDATE_URLS:
        return cand
    cyear = _slug_year(cand)
    cand_fits_year = (not year) or (cyear is not None
                                    and abs(cyear - year) <= IMDB_YEAR_TOLERANCE)
    if cand and cand_fits_year:
        alive = _rt_alive(cand)
        if (alive or (curated and alive is None)) \
                and not _page_year_conflict(cand, year, "rt"):
            return cand
    if not is_movie:
        return ""  # only movie /m/ RT URLs are shipped
    slug = _rt_slug(title)
    slugs = ([f"{slug}_{year}", slug] if year else [slug]) if slug else []
    for sl in slugs:
        url = "https://www.rottentomatoes.com/m/%s" % sl
        if cand and url.rstrip("/") == str(cand).replace(
                "http://", "https://").rstrip("/"):
            continue
        if _rt_alive(url) and _slug_ok_for_year(url, sl, year, "rt", notes):
            return "http://www.rottentomatoes.com/m/%s" % sl
    if cand and not cand_fits_year and not _page_year_conflict(cand, year, "rt"):
        alive = _rt_alive(cand)
        if alive or (curated and alive is None):
            _note(notes, "Rotten Tomatoes %s could not be confirmed as the %s "
                         "title%s -- verify it is the right year's page."
                  % (cand, year,
                     " (the page is dated %s)" % cyear if cyear else ""))
            return cand
    return ""


# ---------------- social account liveness ----------------
def _twitter_alive(handle):
    """Keyless check via Twitter's oEmbed endpoint: a 404 means the account
    does not exist or is suspended. Anything ambiguous fails open (True)."""
    h = str(handle or "").strip().lstrip("@")
    if not h:
        return False
    status = _url_status("https://publish.twitter.com/oembed?url="
                         + urllib.parse.quote("https://twitter.com/" + h, safe=""))
    return status != 404


def _instagram_alive(user):
    """404 on instagram.com/<user>/ means the account is gone. Login walls /
    throttling (200/302/429...) fail open (True)."""
    u = str(user or "").strip().lstrip("@")
    if not u:
        return False
    return _url_status("https://www.instagram.com/" + u + "/") not in (404, 410)


def _facebook_alive(page):
    """`page` is a facebook.com URL or a bare page name. 404/410 means the
    page is gone; login redirects fail open (True)."""
    p = str(page or "").strip()
    if not p:
        return False
    if "facebook.com" not in p:
        p = "https://www.facebook.com/" + p.lstrip("/")
    return _url_status(p.replace("http://", "https://")) not in (404, 410)


# Facebook page hygiene (Rule 5, Aug 2026): a /p/, /php/ or /people/ path URL,
# or a profile.php URL, is not a real usable page URL -- such values are dropped
# from discovery so they never reach the export or the review's expected value.
_FB_BAD_PATH_RE = re.compile(
    r"facebook\.com/(?:p|php|people)/|facebook\.com/profile\.php", re.I)


# SOCIAL_STRICT=1: ship ONLY handles whose profile was confirmed to exist and
# load publicly -- an account page that could not be opened (login wall,
# throttling) is dropped too, even from Wikidata / TMDB. Default (0): a
# curated handle whose page could not be opened is kept with a review note;
# a discovered / guessed one is dropped.
SOCIAL_STRICT = os.getenv("SOCIAL_STRICT", "0").strip().lower() in ("1", "true", "yes")

_VERIFY_FIELDS = (("twitter", "twitter_handle"), ("instagram", "instagram_user"),
                  ("facebook", "facebook_page"), ("tiktok", "tiktok_user"),
                  ("threads", "threads_page"))
_PLAT_LABEL = {"twitter": "X/Twitter", "instagram": "Instagram",
               "facebook": "Facebook", "tiktok": "TikTok", "threads": "Threads"}


def verify_socials(meta, title=None, reject_foreign=False, notes=None, kind=None):
    """Drop social handles that are wrong, dead or restricted.

    With reject_foreign set (movies/TV), a handle whose slug signals a different
    owner -- '...band', 'VEVO', 'Topic' -- is dropped first, so a same-named
    band's account never rides along on a movie/show (the 'Crawlers' case).

    Then every handle is probed (probe_handle): a profile that does not exist,
    is suspended / removed, private, or restricted (age / country gated
    Facebook pages) is dropped and a note says so. A profile the server could
    not open (login wall / throttling) is kept only when it came from a
    curated source (Wikidata / TMDB / IMDb / the studio's own page) and
    SOCIAL_STRICT is off; a guessed one is dropped.

    With `kind` ('movie' / 'tv' / 'game') the Facebook page's own category tag
    must fit the title type ('Film'/'Movie', 'TV Show', 'Video Game'): a
    same-named page tagged 'Musician/band', 'Public figure', 'Community' ...
    is a different owner and is dropped."""
    if not meta:
        return meta
    if reject_foreign and title:
        for k in ("twitter_handle", "instagram_user", "facebook_page"):
            v = meta.get(k)
            if v and _handle_foreign_to_title(v, title):
                log.info("dropping %s %r - looks like a band/artist, not %r", k, v, title)
                meta.pop(k, None)
    # Facebook /p/, /php/, /people/ and profile.php URLs are never usable data;
    # drop them here so they reach neither the export nor the review's expected
    # value. This is a format rule, so it runs even when VALIDATE_URLS is off.
    fb = meta.get("facebook_page")
    if fb and _FB_BAD_PATH_RE.search(str(fb)):
        log.info("dropping unusable facebook page %r (/p/, /php/, /people/ or profile.php)", fb)
        meta.pop("facebook_page", None)
    if not VALIDATE_URLS:
        return meta
    src = meta.get("_social_src") or {}
    todo = [(plat, field) for plat, field in _VERIFY_FIELDS if meta.get(field)]
    if not todo:
        return meta
    results = _parallel_calls(
        {plat: (probe_handle, (plat, str(meta[field])), {}) for plat, field in todo},
        defaults={plat: (None, "") for plat, _f in todo})
    for plat, field in todo:
        val = meta[field]
        exists = (results.get(plat) or (None, ""))[0]
        if exists is False:
            log.info("dropping dead/restricted %s %r", plat, val)
            meta.pop(field, None)
            _note(notes, "Social handles: %s %r was removed -- the profile does not "
                         "exist, is suspended/private, or is restricted."
                  % (_PLAT_LABEL[plat], val))
        elif exists is None:
            if SOCIAL_STRICT or src.get(plat) == "guess":
                log.info("dropping unconfirmed %s %r", plat, val)
                meta.pop(field, None)
                _note(notes, "Social handles: %s %r was removed -- its profile could "
                             "not be confirmed as a live public page." % (_PLAT_LABEL[plat], val))
            else:
                _note(notes, "Social handles: %s %r could not be opened to confirm it "
                             "is live -- verify." % (_PLAT_LABEL[plat], val))
    fb = meta.get("facebook_page")
    if fb and kind in _FB_ALLOWED_CATEGORIES:
        cats = facebook_category(fb)
        verdict = facebook_category_verdict(cats, kind)
        if verdict == "wrong":
            log.info("dropping facebook %r - category %s is not %s", fb, cats, kind)
            meta.pop("facebook_page", None)
            _note(notes, "Social handles: Facebook %r was removed -- the page is tagged "
                         "'%s', not '%s', so it is not the title's page."
                  % (fb, ", ".join(cats), _FB_KIND_LABEL[kind]))
        elif verdict == "soft":
            _note(notes, "Social handles: Facebook %r is tagged '%s' rather than '%s' "
                         "-- verify it is the title's official page."
                  % (fb, ", ".join(cats), _FB_KIND_LABEL[kind]))
    return meta


# ---------------- upcoming-release-movies service ----------------
_UPCOMING = {"fetched": 0.0, "by_title": {}, "by_tt": {}}
_UPCOMING_TTL = 6 * 3600  # refresh the calendar index every 6h


def _upcoming_index():
    """Cached index of the upcoming-release-movies service, keyed by
    normalized title and by tt code. The service runs on a free Render
    instance that sleeps when idle, so a failed fetch is retried once after
    a short pause (waking service). Fails soft (empty index) so the
    pipeline keeps working via the other sources."""
    now = time.time()
    if _UPCOMING["by_title"] and now - _UPCOMING["fetched"] < _UPCOMING_TTL:
        return _UPCOMING
    if _SESSION is None:
        return _UPCOMING
    start = (date.today() - timedelta(days=180)).isoformat()
    end = (date.today() + timedelta(days=730)).isoformat()
    movies = []
    for attempt in (1, 2):
        try:
            r = _SESSION.get(UPCOMING_API,
                             params={"start_date": start, "end_date": end},
                             headers=HEADERS, timeout=UPCOMING_TIMEOUT)
            r.raise_for_status()
            movies = (r.json() or {}).get("movies") or []
            break
        except Exception as e:  # noqa: BLE001
            log.warning("upcoming-release-movies fetch failed (try %d): %s", attempt, e)
            if attempt == 1:
                time.sleep(10)  # give the free instance time to wake
    if not movies:
        return _UPCOMING
    by_title, by_tt = {}, {}
    for m in movies:
        k = _norm(m.get("title"))
        tt = m.get("tt_code")
        # prefer the entry that actually has a distributor if duplicated
        if k and (k not in by_title or
                  (by_title[k].get("distributor_network") or "-") == "-"):
            by_title[k] = m
        if tt and (tt not in by_tt or
                   (by_tt[tt].get("distributor_network") or "-") == "-"):
            by_tt[tt] = m
    if by_title:
        _UPCOMING.update(fetched=now, by_title=by_title, by_tt=by_tt)
    return _UPCOMING


def warm_upcoming():
    """Fire-and-forget warm-up of the calendar index (called when the tool's
    page loads, so the sleeping service is awake before Generate is hit)."""
    import threading
    threading.Thread(target=_upcoming_index, daemon=True).start()


def _upcoming_meta(m):
    """Map an upcoming-release-movies record to our columns."""
    if not m:
        return {}
    meta = {}
    dist = str(m.get("distributor_network") or "").strip()
    if dist and dist != "-":
        meta["network"] = dist
    if m.get("release_date"):
        meta["released_on"] = str(m["release_date"])[:10]
    gs = m.get("genres") or [g.strip() for g in str(m.get("genre") or "").split(",") if g.strip()]
    if gs:
        meta["genre"] = "\n".join(gs)
        meta["primary_genre"] = gs[0]
    if str(m.get("release_scale") or "").strip().title() in ("Wide", "Limited"):
        meta["release_scale"] = str(m["release_scale"]).strip().title()
    if m.get("tt_code"):
        meta["imdb_id"] = "http://www.imdb.com/title/" + str(m["tt_code"])
    if m.get("metacritic_url"):
        # the calendar service GUESSES this URL by slugging the title --
        # hold it as a candidate; _enrich_by_tt only keeps it if it verifies
        meta["_metacritic_guess"] = str(m["metacritic_url"]).replace("https://", "http://")
    return meta


# ---------------- IMDb suggestion API (keyless, reliable) ----------------
# IMDb item type -> LF Program Type (for the TV BrandIngest schema)
_IMDB_QID_PROGRAM_TYPE = {
    "tvseries": "Series", "tvminiseries": "Mini-Series",
    "tvmovie": "TV Movie", "tvspecial": "Special", "tvshort": "Special",
}


def imdb_suggest_item(title, is_movie=True, year_hint="", require_year=False):
    """Best-matching item from IMDb's suggestion API (keyless), or None.
    Handles apostrophes/colons and titles that have no release yet.

    Prefers an exact title match of the right type. When a release year is
    known (year_hint), a candidate whose year matches it (within
    IMDB_YEAR_TOLERANCE) is preferred over a merely more-recent one -- this is
    how a same-named title from another year is avoided.

    With require_year=True the year is authoritative: if the best title match
    has a year that disagrees with year_hint by more than the tolerance, None is
    returned rather than attaching the wrong title. A candidate with no year (an
    upcoming title) is never rejected on year."""
    items = _imdb_suggest_raw(title)
    if not items:
        return None
    tl = _norm(title)
    want_tv = not is_movie
    want_year = _year_from(year_hint)

    def type_ok(it):
        qid = str(it.get("qid") or "").lower()
        if not qid:
            return True
        is_tv_item = qid.startswith("tv") and qid != "tvmovie"
        return is_tv_item == want_tv

    def year_rank(it):
        y = it.get("y")
        if not (want_year and y):
            return 0
        diff = abs(int(y) - want_year)
        return 2 if diff == 0 else (1 if diff <= IMDB_YEAR_TOLERANCE else -1)

    def score(it):
        # correct media type outranks year: a movie lookup must never return a
        # TV series of the same name, even one from the wanted year
        return (1 if _norm(it.get("l")) == tl else 0,
                1 if type_ok(it) else 0,
                year_rank(it),
                it.get("y") or 0)

    best = max(items, key=score)
    # only trust it when the title actually matches
    if _norm(best.get("l")) != tl:
        return None
    # date is authoritative: reject a same-named title from the wrong year
    if require_year and want_year and best.get("y") \
            and abs(int(best["y"]) - want_year) > IMDB_YEAR_TOLERANCE:
        log.info("imdb_suggest_item: %r best %s is year %s, want ~%s - rejected",
                 title, best.get("id"), best.get("y"), want_year)
        return None
    return best


_SUGGEST_CACHE = {}


def _imdb_suggest_raw(title):
    """tt items from IMDb's suggestion API for `title` (cached per process)."""
    q = urllib.parse.quote(str(title or "").strip().lower())
    if not q:
        return []
    if q in _SUGGEST_CACHE:
        return list(_SUGGEST_CACHE[q])
    data = _get_json(IMDB_SUGGEST.format(q=q), headers=HTML_HEADERS)
    items = [it for it in (data or {}).get("d", [])
             if str(it.get("id", "")).startswith("tt")]
    if data is not None:
        _SUGGEST_CACHE[q] = list(items)
    return items


_IMDB_KIND_LABEL = {"movie": "Movie", "tvmovie": "TV Movie", "tvseries": "TV Series",
                    "tvminiseries": "TV Mini-Series", "tvspecial": "TV Special",
                    "short": "Short", "tvshort": "TV Short", "video": "Video",
                    "documentary": "Documentary"}


def title_candidates(title, is_movie=True):
    """EVERY same-named title IMDb knows, newest first.

    The stakeholder rule (Sep 2026): when several movies / shows share a name
    ('The Rescue' 2027 Paramount western vs the 2021 National Geographic
    documentary vs ...), the user decides which one they mean. Each candidate
    carries enough to tell them apart -- year, kind, top-billed names -- and
    the tt code that then drives Wikipedia, IMDb, Rotten Tomatoes, Metacritic
    and the social handles for THAT title only.

    A trailing '(2027)' on `title` narrows the list to that year."""
    clean = re.sub(r"\s*-\s*DAR\s*$", "", str(title or ""), flags=re.IGNORECASE).strip()
    lookup, hint = _split_disambiguator(clean)
    want_year = int(hint) if (hint.isdigit() and len(hint) == 4) else None
    tl = _norm(lookup)
    out = []
    for it in _imdb_suggest_raw(lookup):
        if _norm(it.get("l")) != tl:
            continue
        qid = str(it.get("qid") or "").lower()
        is_tv_item = qid.startswith("tv") and qid != "tvmovie"
        if qid and is_tv_item == is_movie:
            continue
        y = it.get("y")
        if want_year and y and abs(int(y) - want_year) > 0:
            continue
        out.append({
            "tt": it.get("id"),
            "title": it.get("l") or lookup,
            "year": int(y) if y else None,
            "kind": _IMDB_KIND_LABEL.get(qid, qid.title() if qid else ""),
            "stars": it.get("s") or "",
            "image": ((it.get("i") or {}).get("imageUrl") or ""),
            "imdb_url": "https://www.imdb.com/title/%s/" % it.get("id"),
        })
    # upcoming / undated titles first, then newest
    out.sort(key=lambda c: -(c["year"] or 9999))
    return out


def imdb_suggest(title, is_movie=True):
    """Resolve just the IMDb tt id via the suggestion API."""
    item = imdb_suggest_item(title, is_movie)
    return item["id"] if item else None


# ---------------- Wikipedia (keyless) ----------------
def _page_qid(page_title):
    d = _get_json(WIKIPEDIA_API, {"action": "query", "prop": "pageprops",
                                  "ppprop": "wikibase_item", "redirects": 1,
                                  "titles": page_title, "format": "json"})
    pages = ((d or {}).get("query", {}) or {}).get("pages", {})
    for p in pages.values():
        qid = (p.get("pageprops") or {}).get("wikibase_item")
        if qid:
            return qid
    return None


WIKI_MAX_CANDIDATES = 5  # articles whose Wikidata item we are willing to fetch


def wiki_lookup(title, is_movie=True, tt=None, year=None):
    """Find the enwiki article for this exact film/show.
    Returns (url, page_title, wikidata_qid, year_ok).

    A candidate must match the title (ignoring a trailing '(film)'/'(TV...)')
    and, when we know the IMDb id, its Wikidata P345 must agree.

    RELEASE-DATE FIRST (same rule as IMDb / Metacritic / RT): when Ops gave a
    release year, every same-named article is ranked by whether it is that
    year's title -- the disambiguator ('Superman (2025 film)') first, then the
    Wikidata item's own P577/P580 dates -- so a remake no longer lands on the
    original's article. `year_ok` is False when the only article we could find
    demonstrably belongs to another year, so the caller can flag it for review
    instead of shipping it silently."""
    kind = "film" if is_movie else "TV series"
    hits = []
    queries = [f'{title} {kind}', title]
    if year:  # the year-qualified search surfaces the remake's article directly
        queries.insert(0, f'{title} {year} {kind}')
    for q in queries:
        data = _get_json(WIKIPEDIA_API, {"action": "query", "list": "search",
                                         "srsearch": q, "srlimit": 6, "format": "json"})
        for h in ((data or {}).get("query", {}) or {}).get("search", []):
            if h["title"] not in hits:
                hits.append(h["title"])
    tl = _norm(title)
    kind_paren = re.compile(
        r"\([^)]*\b(film|movie|miniseries|mini-series|tv series|television series|"
        r"tv film|television film|series)\)\s*$", re.IGNORECASE)
    best = None  # (rank, url, page_title, qid, year_ok)
    considered = 0
    for pt in hits:
        base = _norm(re.sub(r"\s*\([^)]*\)\s*$", "", pt))
        if base != tl:
            continue
        if considered >= WIKI_MAX_CANDIDATES:
            break  # cap the Wikidata round-trips on very common titles
        considered += 1
        qid = _page_qid(pt)
        ent = _entity(qid) if qid else None
        if ent is not None:
            imdbs = _claim_values(ent.get("claims", {}) or {}, "P345")
            if tt and imdbs and tt not in imdbs:
                continue  # same name, different film
            # the article must be the film/TV work, not a same-named band/person
            if not (entity_is_wanted_work(ent, is_movie, tt) or kind_paren.search(pt)):
                log.info("wiki_lookup: skipped %r (%s) - not a %s", pt, qid, kind)
                continue
        # 2 = this article is the wanted year, 0 = undated / no year known,
        # -1 = it belongs to another year (kept only if nothing better exists)
        py = _paren_year(pt)
        if not year:
            rank = 0
        elif py:
            rank = 2 if abs(py - year) <= IMDB_YEAR_TOLERANCE else -1
        else:
            fits = _year_fits(ent, year)
            rank = 0 if fits is None else (2 if fits else -1)
        if tt and ent is not None and tt in (_claim_values(ent.get("claims", {}) or {}, "P345")):
            rank = max(rank, 2)  # the IMDb id agreeing settles it
        cand = (rank, "http://en.wikipedia.org/wiki/" + pt.replace(" ", "_"),
                pt, qid, rank >= 0)
        if best is None or cand[0] > best[0]:
            best = cand
        if rank == 2:
            break  # exact year match -- nothing can beat it
    if best is None:
        return None, None, None, True
    if not best[4]:
        log.info("wiki_lookup: %r best article %r does not match release year %s",
                 title, best[2], year)
    return best[1], best[2], best[3], best[4]


def wiki_infobox_network(page_title, is_movie=True):
    """US distributor (films) / network (TV) from the article's infobox.
    Works for upcoming titles, where BOM has no page yet."""
    d = _get_json(WIKIPEDIA_API, {"action": "parse", "page": page_title,
                                  "prop": "wikitext", "section": "0",
                                  "redirects": 1, "format": "json"})
    txt = (((d or {}).get("parse") or {}).get("wikitext") or {}).get("*", "")
    if not txt:
        return None
    keys = ("distributor", "distributors") if is_movie else ("network", "channel", "distributor")
    for k in keys:
        m = re.search(r"\|\s*" + k + r"\s*=((?:[^\n]|\n(?!\s*[|}]))*)", txt, re.I)
        if not m:
            continue
        seg = m.group(1)
        links = re.findall(r"\[\[(?:[^\]|]*\|)?([^\]|]+)\]\]", seg)  # display text
        if links:
            return links[0].strip()
        plain = _strip_tags(re.sub(r"\{\{[^{}]*\}\}", " ", seg)).strip()
        plain = plain.replace("*", " ").strip()
        first = next((ln.strip() for ln in plain.splitlines() if ln.strip()), "")
        if first:
            return first
    return None


# ---------------- genre vocabulary (IMDb / Box Office Mojo) ----------------
# Genres must be ones IMDb (and therefore Box Office Mojo, which shows IMDb's
# genres) actually uses. Wikidata's P136 and TMDB carry other vocabularies --
# e.g. Wikidata tags Pendulum (2027, Q134114137) with 'horror fiction', a
# literature genre, which leaked through as 'Horror Fiction'. Every genre
# value is mapped onto IMDb's list (LF spelling) and anything that does not
# map is dropped with a review note.
IMDB_GENRES = (
    "Action", "Adventure", "Animation", "Biography", "Comedy", "Crime",
    "Documentary", "Drama", "Family", "Fantasy", "Film Noir", "Game Show",
    "History", "Horror", "Music", "Musical", "Mystery", "News", "Reality TV",
    "Romance", "Sci Fi", "Short", "Sport", "Talk Show", "Thriller", "War",
    "Western")
_GENRE_EXACT = {g.lower(): g for g in IMDB_GENRES}
_GENRE_EXACT.update({
    "sci-fi": "Sci Fi", "science fiction": "Sci Fi", "scifi": "Sci Fi",
    "film-noir": "Film Noir", "noir": "Film Noir", "reality-tv": "Reality TV",
    "reality": "Reality TV", "game-show": "Game Show", "talk-show": "Talk Show",
    "biographical": "Biography", "biopic": "Biography", "historical": "History",
    "animated": "Animation", "sports": "Sport", "rom-com": "Romance",
    "romantic": "Romance", "kids": "Family", "children's": "Family",
})
# multi-genre labels (Wikidata compounds, TMDB 'X & Y' TV genres)
_GENRE_COMPOUND = {
    "romantic comedy": ("Romance", "Comedy"), "comedy-drama": ("Comedy", "Drama"),
    "comedy drama": ("Comedy", "Drama"), "action & adventure": ("Action", "Adventure"),
    "sci-fi & fantasy": ("Sci Fi", "Fantasy"), "war & politics": ("War",),
    "science fiction horror": ("Sci Fi", "Horror"), "action comedy": ("Action", "Comedy"),
    "crime thriller": ("Crime", "Thriller"), "mystery thriller": ("Mystery", "Thriller"),
    "psychological thriller": ("Thriller",), "psychological horror": ("Horror",),
    "supernatural horror": ("Horror",), "folk horror": ("Horror",),
    "black comedy": ("Comedy",), "dark comedy": ("Comedy",),
    "musical film": ("Musical",), "war film": ("War",),
}
_GENRE_STRIP_RE = re.compile(
    r"\s+(film|films|movie|television series|tv series|series|television program)$", re.I)


def map_genre(label):
    """One raw genre label -> list of IMDb genres ([] when it is not one).
    'horror film' -> ['Horror']; 'horror fiction' -> [] (literature genre)."""
    raw = re.sub(r"\s+", " ", str(label or "")).strip().lower()
    if not raw:
        return []
    if raw in _GENRE_EXACT:
        return [_GENRE_EXACT[raw]]
    if raw in _GENRE_COMPOUND:
        return list(_GENRE_COMPOUND[raw])
    base = _GENRE_STRIP_RE.sub("", raw).strip()
    if base in _GENRE_EXACT:
        return [_GENRE_EXACT[base]]
    if base in _GENRE_COMPOUND:
        return list(_GENRE_COMPOUND[base])
    return []


def normalize_genres(genres, notes=None):
    """Map a genre list / newline or comma string onto IMDb's vocabulary,
    de-duplicated, order kept. Returns the list; dropped labels get a note."""
    if isinstance(genres, str):
        parts = re.split(r"[\n,]", genres)
    else:
        parts = list(genres or [])
    out, dropped = [], []
    for p in parts:
        p = str(p or "").strip()
        if not p:
            continue
        mapped = map_genre(p)
        if not mapped:
            dropped.append(p)
        for g in mapped:
            if g not in out:
                out.append(g)
    if dropped and notes is not None:
        _note(notes, "Genre: dropped %s -- not an IMDb / Box Office Mojo genre."
              % ", ".join(repr(d) for d in dropped))
    return out


def _apply_genres(meta, genres, notes=None):
    gs = normalize_genres(genres, notes)
    if gs:
        meta["genre"] = "\n".join(gs)
        meta["primary_genre"] = gs[0]
    else:
        meta.pop("genre", None)
        meta.pop("primary_genre", None)


# ---------------- IMDb scrape ----------------
def imdb_scrape(tt):
    """genre, primary_genre, datePublished (often a festival date -> lowest
    priority for released_on), production company as LAST-RESORT network."""
    if not tt:
        return {}
    html = _get_html(IMDB_TITLE.format(tt=tt))
    if not html:
        return {}
    meta = {}
    m = re.search(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)
    if m:
        try:
            j = json.loads(m.group(1))
            g = j.get("genre")
            if isinstance(g, str):
                g = [g]
            if g:
                meta["genre"] = "\n".join(g)
                meta["primary_genre"] = g[0]
            if j.get("datePublished"):
                meta["released_on"] = j["datePublished"]
        except Exception:  # noqa: BLE001
            pass
    block = re.search(r'data-testid="title-details-companies"(.*?)</ul>', html, re.S)
    if block:
        names = re.findall(r'href="/company/[^"]*"[^>]*>([^<]+)</a>', block.group(1))
        if names:
            meta["production_company"] = names[0].strip()
    # 'Official sites' -> the title's own social accounts + official homepage
    if SP is not None:
        try:
            links = SP.imdb_official_socials(html)
            if links:
                meta["_imdb_socials"] = links
            home = SP.homepage_from_imdb(html)
            if home:
                meta["_homepage_imdb"] = home
        except Exception as e:  # noqa: BLE001
            log.info("imdb official sites parse failed for %s: %s", tt, e)
    return meta


# ---------------- Box Office Mojo scrape ----------------
def _bom_value(html, label):
    m = re.search(re.escape(label) + r"</span>\s*<span[^>]*>(.*?)</span>", html, re.S)
    if not m:
        return None
    return _strip_tags(m.group(1)).strip()


def bom_scrape(tt):
    """US Domestic Distributor (network) + domestic opening box office."""
    if not tt:
        return {}
    html = _get_html(BOM_TITLE.format(tt=tt))
    if not html:
        return {}
    meta = {}
    dist = _bom_value(html, "Domestic Distributor")
    if dist:
        dist = re.sub(r"See full company information.*$", "", dist).strip()
        if dist:
            meta["network"] = dist
    opening = _bom_value(html, "Domestic Opening")
    if opening:
        opening = opening.split("(")[0].strip()
        if opening.startswith("$"):
            meta["domestic_opening_weekend_box_office"] = opening
    return meta


# ---------------- TMDB ----------------
def _tmdb_pick(results, title, want_year=None):
    if not results:
        return None
    tl = title.strip().lower()

    def year(r):
        d = str(r.get("release_date") or r.get("first_air_date") or "")
        return int(d[:4]) if d[:4].isdigit() else 0

    exact = [r for r in results if str(r.get("title") or r.get("name") or "").strip().lower() == tl]
    pool = exact or results
    if want_year:
        dated = [r for r in pool if year(r) and abs(year(r) - want_year) <= IMDB_YEAR_TOLERANCE]
        if dated:  # closest year to the target wins
            return min(dated, key=lambda r: abs(year(r) - want_year))
    return max(pool, key=year)


def _us_theatrical_date(details):
    """US theatrical (type 3) > limited (2) > premiere (1) release date."""
    results = ((details.get("release_dates") or {}).get("results")) or []
    us = next((r for r in results if r.get("iso_3166_1") == "US"), None)
    if not us:
        return None
    dates = us.get("release_dates") or []
    for wanted in (3, 2, 4, 6, 1):
        for d in dates:
            if d.get("type") == wanted and d.get("release_date"):
                return str(d["release_date"])[:10]
    return None


def _social_key(v):
    """Identity of a social account, for comparing two titles' handles."""
    s = str(v or "").strip()
    if not s:
        return ""
    s = re.sub(r"^https?://", "", s, flags=re.I)
    s = re.sub(r"^www\.", "", s, flags=re.I)
    s = re.sub(r"^(facebook|twitter|x|instagram|tiktok)\.com/", "", s, flags=re.I)
    return s.split("?")[0].strip("/@").strip().lower()


def _ext_social_keys(ext):
    """The account identities a TMDB external_ids block carries."""
    return {_social_key(ext.get(k)) for k in
            ("facebook_id", "twitter_id", "instagram_id")} - {""}


# how many earlier siblings of a franchise to check before giving up
_COLLECTION_LOOKBACK = 8


def _tmdb_shared_handle_with_earlier(details):
    """Did a PREVIOUSLY RELEASED title already use this movie's accounts?

    This is what the attribution window keys off (see attribution_window.py):
    a franchise reuses its handles, so a new instalment's activity has to be
    separated from the previous one's. A standalone film, or the first film of
    a collection, shares nothing and needs no window.

    Returns (True/False/None, sibling_title). None means we could not tell --
    no TMDB collection, or no handles to compare -- and the caller must then
    leave the question open rather than assume either way.
    """
    if not TMDB_API_KEY:
        return None, ""
    mine = _ext_social_keys(details.get("external_ids") or {})
    if not mine:
        return None, ""
    coll = details.get("belongs_to_collection") or {}
    cid = coll.get("id")
    if not cid:
        return False, ""        # no franchise at all -> nothing came before it
    own_date = str(details.get("release_date") or "")[:10]
    if not own_date:
        return None, ""
    data = _get_json(TMDB + "/collection/" + str(cid), {"api_key": TMDB_API_KEY})
    if not data:
        return None, ""
    earlier = [p for p in (data.get("parts") or [])
               if p.get("id") and p.get("id") != details.get("id")
               and str(p.get("release_date") or "")[:10]
               and str(p["release_date"])[:10] < own_date]
    if not earlier:
        return False, ""        # it IS the first film of the franchise
    earlier.sort(key=lambda p: str(p.get("release_date"))[:10], reverse=True)
    for part in earlier[:_COLLECTION_LOOKBACK]:
        ext = _get_json(TMDB + "/movie/%s/external_ids" % part["id"],
                        {"api_key": TMDB_API_KEY}) or {}
        if mine & _ext_social_keys(ext):
            return True, str(part.get("title") or "")
    # the franchise exists but every earlier film used different accounts
    return False, ""


def _tmdb_trailer_date(details):
    """Publish date (YYYY-MM-DD) of the movie's OFFICIAL trailer.

    Feeds the attribution window (app.attribution_window_date): the DAR row's
    social accounts carry a date one month before the official trailer drop.
    TMDB returns every video attached to the title; we keep YouTube trailers,
    prefer the ones flagged ``official`` and take the EARLIEST of those -- a
    later "Trailer 2" / "Final Trailer" must not move the window.
    """
    vids = ((details.get("videos") or {}).get("results")) or []

    def published(v):
        return str(v.get("published_at") or "")[:10]

    trailers = [v for v in vids
                if str(v.get("type") or "").strip().lower() == "trailer"
                and str(v.get("site") or "YouTube").strip().lower() == "youtube"
                and re.match(r"^\d{4}-\d{2}-\d{2}$", published(v))]
    if not trailers:
        return None
    official = [v for v in trailers if v.get("official")]
    return min(published(v) for v in (official or trailers))


def _tmdb_details_meta(details, kind):
    meta = {}
    genres = [g.get("name") for g in details.get("genres", []) if g.get("name")]
    if genres:
        meta["genre"] = "\n".join(genres)
        meta["primary_genre"] = genres[0]
    if kind == "movie":
        us = _us_theatrical_date(details)
        if us:
            meta["released_on_us"] = us
        # official trailer date -> attribution window on the DAR row's socials
        trailer = _tmdb_trailer_date(details)
        if trailer:
            meta["trailer_released_on"] = trailer
        # does the attribution window apply at all? Only when an earlier title
        # already used these accounts (see attribution_window.qualifies).
        shared, sibling = _tmdb_shared_handle_with_earlier(details)
        if shared is not None:
            meta["attribution_shared_handle"] = shared
            if shared and sibling:
                meta["attribution_shared_with"] = sibling
    # cross-check inputs (private keys, never exported): the official
    # homepage, every YouTube trailer/teaser (their descriptions list the
    # title's socials) and the US release types (2 = limited theatrical)
    if details.get("homepage"):
        meta["_homepage"] = str(details["homepage"])
    vids = ((details.get("videos") or {}).get("results")) or []
    keys = [v for v in vids
            if str(v.get("site") or "").lower() == "youtube" and v.get("key")
            and str(v.get("type") or "").lower() in ("trailer", "teaser")]
    keys.sort(key=lambda v: (not v.get("official"),
                             str(v.get("type") or "").lower() != "trailer",
                             str(v.get("published_at") or "")))
    if keys:
        meta["_trailer_keys"] = [v["key"] for v in keys][:4]
    us = next((r for r in ((details.get("release_dates") or {}).get("results") or [])
               if r.get("iso_3166_1") == "US"), None)
    if us:
        meta["_us_release_types"] = sorted({d.get("type") for d in us.get("release_dates") or []
                                            if isinstance(d.get("type"), int)})
    rel = details.get("release_date") or details.get("first_air_date")
    if rel:
        meta["released_on"] = rel
    if details.get("original_language"):
        meta["original_language"] = details["original_language"]
    if kind == "tv":
        nets = [n.get("name") for n in details.get("networks", []) if n.get("name")]
        if nets:
            meta["network"] = nets[0]
        # TMDB show type -> LF Program Type (fallback when IMDb didn't say)
        ttype = str(details.get("type") or "").strip().lower()
        if ttype == "miniseries":
            meta["program_type"] = "Mini-Series"
        elif ttype in ("scripted", "reality", "documentary", "talk show", "news", "soap"):
            meta["program_type"] = "Series"
    pcs = [c.get("name") for c in details.get("production_companies", []) if c.get("name")]
    if pcs:
        meta["production_company"] = pcs[0]  # NOT the network; last resort only
    ext = details.get("external_ids", {}) or {}
    if ext.get("imdb_id"):
        meta["imdb_id"] = "http://www.imdb.com/title/" + ext["imdb_id"]
    if ext.get("facebook_id"):
        meta["facebook_page"] = "http://www.facebook.com/" + ext["facebook_id"]
    if ext.get("instagram_id"):
        meta["instagram_user"] = ext["instagram_id"]
    if ext.get("twitter_id"):
        meta["twitter_handle"] = ext["twitter_id"]
    # Dec 2026: TMDB also curates TikTok and YouTube ids -- they were ignored.
    # TikTok is gap-filled like the other handles (verify_socials still
    # probes it); the YouTube id is held privately and only joins the row's
    # own-channel list once its channel page is confirmed live.
    if ext.get("tiktok_id"):
        meta["tiktok_user"] = str(ext["tiktok_id"]).lstrip("@")
    if ext.get("youtube_id"):
        meta["_tmdb_youtube"] = str(ext["youtube_id"])
    return meta, ext.get("wikidata_id")


_TMDB_APPEND = "external_ids,release_dates,videos"


def tmdb_lookup(title, is_movie, want_year=None):
    if not TMDB_API_KEY:
        return {}, None
    kind = "movie" if is_movie else "tv"
    params = {"api_key": TMDB_API_KEY, "query": title}
    if want_year:
        params["primary_release_year" if is_movie else "first_air_date_year"] = want_year
    search = _get_json(TMDB + "/search/" + kind, params)
    if not search:
        return {}, None
    hit = _tmdb_pick(search.get("results", []), title, want_year)
    if not hit:
        return {}, None
    details = _get_json(TMDB + "/" + kind + "/" + str(hit["id"]),
                        {"api_key": TMDB_API_KEY, "append_to_response": _TMDB_APPEND})
    if not details:
        return {}, None
    return _tmdb_details_meta(details, kind)


def tmdb_find_by_imdb(tt):
    if not TMDB_API_KEY or not tt:
        return {}, None
    data = _get_json(TMDB + "/find/" + tt, {"api_key": TMDB_API_KEY, "external_source": "imdb_id"})
    if not data:
        return {}, None
    for key, kind in (("movie_results", "movie"), ("tv_results", "tv")):
        res = data.get(key) or []
        if res:
            details = _get_json(TMDB + "/" + kind + "/" + str(res[0]["id"]),
                                {"api_key": TMDB_API_KEY, "append_to_response": _TMDB_APPEND})
            if details:
                return _tmdb_details_meta(details, kind)
    return {}, None


# ---------------- OMDb ----------------
def _omdb_date(s):
    m = re.match(r"(\d{1,2})\s+([A-Za-z]{3})\s+(\d{4})", s or "")
    if not m:
        return None
    d, mon, y = m.groups()
    mon = mon[:3].title()
    return "%s-%02d-%02d" % (y, _MONTHS[mon], int(d)) if mon in _MONTHS else None


def _omdb_meta(data):
    if not data or data.get("Response") == "False":
        return {}
    meta = {}
    if data.get("imdbID"):
        meta["imdb_id"] = "http://www.imdb.com/title/" + data["imdbID"]
    if data.get("Genre") and data["Genre"] != "N/A":
        gs = [g.strip() for g in data["Genre"].split(",") if g.strip()]
        if gs:
            meta["genre"] = "\n".join(gs)
            meta["primary_genre"] = gs[0]
    d = _omdb_date(data.get("Released"))
    if d:
        meta["released_on"] = d
    return meta


def omdb_by_id(tt):
    if not OMDB_API_KEY or not tt:
        return {}
    return _omdb_meta(_get_json(OMDB, {"i": tt, "apikey": OMDB_API_KEY}))


def omdb_lookup(title, want_year=None):
    if not OMDB_API_KEY:
        return {}
    params = {"t": title, "apikey": OMDB_API_KEY}
    if want_year:
        params["y"] = want_year
    return _omdb_meta(_get_json(OMDB, params))


# ---------------- Wikidata ----------------
def _search_candidates(title, limit=6):
    data = _get_json(WIKIDATA_API, {"action": "wbsearchentities", "search": title,
                                    "language": "en", "format": "json", "type": "item", "limit": limit})
    return [c["id"] for c in data.get("search", [])] if data else []


def _entity(qid):
    data = _get_json(ENTITYDATA.format(qid=qid))
    return data.get("entities", {}).get(qid) if data else None


def _labels(qids):
    qids = [q for q in qids if q]
    if not qids:
        return {}
    data = _get_json(WIKIDATA_API, {"action": "wbgetentities", "ids": "|".join(qids[:50]),
                                    "props": "labels", "languages": "en", "format": "json"})
    out = {}
    for qid, ent in (data.get("entities", {}) if data else {}).items():
        lbl = ent.get("labels", {}).get("en", {}).get("value")
        if lbl:
            out[qid] = lbl
    return out


# ---- reverse lookup: social handle -> Wikidata entity ---------------------
# Handle-first Generator mode. Given ONE account we find its Wikidata item,
# so the full profile (real name + every other social as proper URLs +
# Wikipedia + IMDb) can be pulled with the SAME extraction the name-based
# fetchers use. Keyless: CirrusSearch 'haswbstatement' matches an exact
# property value.
_HANDLE_PROPS = {
    "instagram": ["P2003"],
    "twitter":   ["P2002"],
    "facebook":  ["P2013"],
    "youtube":   ["P11245", "P2397"],   # @handle, then channel id
    "tiktok":    ["P7085"],
    "tumblr":    ["P3943"],
    "linkedin":  ["P4264", "P6634"],    # company id, then personal profile id
}


def _bare_handle(platform, handle):
    """Reduce a URL / @name to the raw value Wikidata stores for the property."""
    s = str(handle or "").strip()
    if not s:
        return ""
    s = re.sub(r"^https?://", "", s, flags=re.I)
    s = re.sub(r"^www\.", "", s, flags=re.I)
    for dom in ("instagram.com/", "twitter.com/", "x.com/", "facebook.com/",
                "youtube.com/", "youtu.be/", "tiktok.com/", "tumblr.com/",
                "linkedin.com/"):
        i = s.lower().find(dom)
        if i != -1:
            s = s[i + len(dom):]
            break
    s = s.split("?")[0].split("#")[0]
    if platform == "linkedin":
        s = re.sub(r"^(company|in)/", "", s, flags=re.I)
    if platform == "youtube":
        s = re.sub(r"^(channel|c|user)/", "", s, flags=re.I)
    s = s.strip("/").split("/")[0]
    return s.lstrip("@")


def resolve_qid_by_handle(platform, handle):
    """First Wikidata QID whose social property exactly matches this handle,
    or None. Instagram/TikTok store lowercase, so both cases are tried."""
    bare = _bare_handle(platform, handle)
    if not bare:
        return None
    variants = []
    for v in (bare, bare.lower()):
        if v and v not in variants:
            variants.append(v)
    for prop in _HANDLE_PROPS.get(platform, []):
        for v in variants:
            srch = 'haswbstatement:%s=%s' % (prop, v)
            data = _get_json(WIKIDATA_API, {"action": "query", "list": "search",
                                            "srsearch": srch, "srlimit": 3,
                                            "srnamespace": 0, "format": "json"})
            for hit in (((data or {}).get("query", {}) or {}).get("search", []) or []):
                qid = str(hit.get("title", ""))
                if qid.startswith("Q"):
                    return qid
    return None


def entity_label(qid):
    """English label (canonical real name) for a Wikidata QID, or ''."""
    if not qid:
        return ""
    return _labels([qid]).get(qid, "")


# social-account properties where an 'end time' qualifier means the account
# is closed / renamed / suspended -- such claims must never be used
_SOCIAL_PROPS = {"P2002", "P2003", "P2013", "P2397", "P11245",
                 "P7085", "P4264", "P3836", "P11892"}


def _claim_values(claims, prop, prefer_us=False, referenced=False):
    """Values for a property. With prefer_us=True, claims qualified with
    'place of publication'/'applies to' = United States (Q30) come first.
    Deprecated-rank claims are skipped; social claims carrying an 'end time'
    (P582) qualifier (defunct/suspended accounts) are skipped; within each
    group, preferred-rank claims come first. With referenced=True a claim
    with 0 references is skipped (unsourced Wikidata edits)."""
    groups = {(u, p): [] for u in (0, 1) for p in (0, 1)}  # (is_us, is_pref)
    for c in claims.get(prop, []):
        if c.get("rank") == "deprecated":
            continue
        if referenced and not c.get("references"):
            continue  # 0 references -> not trusted
        quals = c.get("qualifiers", {}) or {}
        if prop in _SOCIAL_PROPS and "P582" in quals:
            continue  # account no longer active
        snak = c.get("mainsnak", {})
        if snak.get("snaktype") != "value":
            continue
        val = snak.get("datavalue", {}).get("value")
        if isinstance(val, dict) and "id" in val:
            val = val["id"]
        if val is None:
            continue
        is_us = 0
        for qprop in ("P291", "P518", "P3005", "P1001"):
            for q in quals.get(qprop, []):
                qv = (q.get("datavalue", {}) or {}).get("value")
                if isinstance(qv, dict) and qv.get("id") == US_QID:
                    is_us = 1
        groups[(is_us, 1 if c.get("rank") == "preferred" else 0)].append(val)
    us = groups[(1, 1)] + groups[(1, 0)]
    other = groups[(0, 1)] + groups[(0, 0)]
    return us + other if prefer_us else other + us


def _parse_time(val):
    if not isinstance(val, dict):
        return None
    m = re.match(r"[+-]?(\d{4})-(\d{2})-(\d{2})", val.get("time", ""))
    if not m:
        return None
    y, mo, d = m.groups()
    return "%s-%s-%s" % (y, "01" if mo == "00" else mo, "01" if d == "00" else d)


def _entity_year_span(ent):
    """(first_year, last_year) spanned by a Wikidata item's own dates:
    P577 publication date, P580 start time, P582 end time. A film collapses to
    a single year; a series spans its run, so a 2019-2023 show fits a 2022
    release-date column. (None, None) when the item carries no usable date --
    an undated (usually upcoming) item is never rejected on year."""
    claims = (ent or {}).get("claims", {}) or {}
    years = []
    for p in ("P577", "P580", "P582"):
        for v in _claim_values(claims, p, prefer_us=True):
            y = _year_from(_parse_time(v))
            if y:
                years.append(y)
    if not years:
        return None, None
    return min(years), max(years)


def _year_fits(ent, want_year, tol=IMDB_YEAR_TOLERANCE):
    """True / False / None (undated -- unknown) for 'is this item's own date
    compatible with the release year Ops gave us'."""
    if not want_year:
        return None
    lo, hi = _entity_year_span(ent)
    if not lo:
        return None
    return (lo - tol) <= want_year <= (hi + tol)


def _paren_year(page_title):
    """The year inside an enwiki disambiguator -- 'Superman (2025 film)' -> 2025.
    None when the article title carries no year."""
    m = re.search(r"\(([^)]*)\)\s*$", str(page_title or ""))
    return _year_from(m.group(1)) if m else None


def _is_film_or_tv(claims):
    return bool(set(_claim_values(claims, "P31")) & FILM_TV_TYPES)


def _imdb_title_ids(claims):
    """IMDb *title* ids (tt...) on a Wikidata item. A person carries nm..., so
    this also separates a work from a same-named person."""
    return [v for v in _claim_values(claims, "P345") if str(v).startswith("tt")]


def entity_is_wanted_work(ent, is_movie=True, tt=None):
    """True only when this Wikidata item really is the film/TV title being
    ingested -- so its social handles belong to the movie/show, not a same-named
    band, album, person or business.

    Positive evidence only: P31 (instance of) is a film/TV type, or the item
    carries an IMDb *title* id. A same-named work whose IMDb id contradicts the
    resolved one (tt) is rejected. This is what keeps a band's Facebook /
    Instagram / Twitter off a movie row (the 'Crawlers' case)."""
    if not ent:
        return False
    claims = ent.get("claims", {}) or {}
    ids = _imdb_title_ids(claims)
    if tt and ids and tt not in ids:
        return False
    return bool(_is_film_or_tv(claims) or ids)


# Slug tokens that signal a NON film/TV owner (a band or artist channel). A
# movie/TV handle should not contain these unless the title itself does.
_FOREIGN_HANDLE_MARKERS = ("band", "vevo", "topic")  # "band" already covers *bandofficial


# Words that merely CONTAIN 'band' and say nothing about the owner. Handles are
# compared with punctuation stripped, so without this 'bandainamco' (a game
# publisher) read as a band account -- which matters now that the video-game
# path runs this check too.
_BAND_FALSE_POSITIVES = ("bandai", "bandcamp", "bandit", "bandana", "bandwidth",
                         "bandage", "husband", "headband", "wristband", "contraband")


def _handle_foreign_to_title(handle, title):
    """True when a social handle looks like a band/artist account rather than
    the title -- e.g. 'crawlersband' for the movie 'Crawlers'. A marker that
    also appears in the title (a film literally called 'The Band') is allowed."""
    h = re.sub(r"[^a-z0-9]", "", str(handle or "").lower())
    t = re.sub(r"[^a-z0-9]", "", str(title or "").lower())
    if not h:
        return False
    h_band = h
    for w in _BAND_FALSE_POSITIVES:
        h_band = h_band.replace(w, "")
    return any(m in (h_band if m == "band" else h) and m not in t
               for m in _FOREIGN_HANDLE_MARKERS)


def wikidata_meta(title, qid=None, is_movie=True, tt=None, verify=True, year=None):
    """Socials / RT / metacritic / distributor / genres off the Wikidata item.

    With verify=True (default) the item must be confirmed to be the film/TV
    title -- see entity_is_wanted_work -- before ANY field, above all its social
    handles, is trusted. This is the guard that keeps a same-named band, album
    or person from supplying a movie's Facebook / Instagram / Twitter.

    RELEASE-DATE FIRST: the social handles on this row come from THIS item, so
    a same-named title from another year passing the film/TV check is exactly
    how a 1978 film's accounts used to land on a 2025 remake. When Ops gave a
    release year, an item whose own P577/P580 dates disagree with it is only
    used if no year-matching item exists, and '_wikidata_year_note' is set so
    the reviewer is told the handles are unverified for that year."""
    year_mismatch = False
    entity = _entity(qid) if qid else None
    if entity is not None and verify and not entity_is_wanted_work(entity, is_movie, tt):
        log.info("wikidata_meta: rejected %s for %r - not the %s being ingested (P31=%s)",
                 qid, title, "film" if is_movie else "TV title",
                 ",".join(_claim_values(entity.get("claims", {}) or {}, "P31")) or "none")
        entity = None
    # a supplied qid that is the right KIND but the wrong YEAR: look for the
    # right year's item before settling for it
    if entity is not None and year and _year_fits(entity, year) is False:
        log.info("wikidata_meta: %s for %r is dated %s, want ~%s - looking for the "
                 "right year's item", qid, title, _entity_year_span(entity), year)
        better = _wikidata_pick(title, is_movie, tt, year)
        if better is not None:
            entity = better
        else:
            year_mismatch = True
    if entity is None:
        entity = _wikidata_pick(title, is_movie, tt, year)
        # nothing dated right: fall back to any confirmed film/TV item, flagged
        if entity is None and year:
            entity = _wikidata_pick(title, is_movie, tt, None)
            year_mismatch = entity is not None and _year_fits(entity, year) is False
        # No untyped fallback: taking the first search hit regardless of type is
        # exactly how a band's item used to reach a movie row.
    if entity is None:
        return {}
    claims = entity.get("claims", {})
    raw = {}
    for prop, key in PROPERTY_MAP.items():
        v = _claim_values(claims, prop)
        if v:
            raw[key] = v[0]
    meta = {}
    if "rottentomatoes" in raw:
        # movie-only rule: a /tv/ RT path is not accepted, so drop it rather
        # than emit an invalid URL (leaves a blank cell Ops can fill).
        _rt = clean_rottentomatoes(
            "http://www.rottentomatoes.com/" + raw["rottentomatoes"])
        if _rt:
            meta["rottentomatoes"] = _rt
    if "metacritic" in raw:
        meta["metacritic"] = "http://www.metacritic.com/" + raw["metacritic"].strip("/") + "/"
    if "imdb" in raw:
        meta["imdb_id"] = "http://www.imdb.com/title/" + raw["imdb"]
    # the title's OWN channel; the app decides how to combine it with the
    # network's channel when building youtube_channel_username
    yt = None
    if raw.get("youtube_handle"):
        yt = "http://www.youtube.com/@" + raw["youtube_handle"].lstrip("@")
    elif raw.get("youtube_id"):
        yt = "http://www.youtube.com/channel/" + raw["youtube_id"]
    if yt:
        meta["youtube_own_channel"] = yt
    if "twitter" in raw:
        meta["twitter_handle"] = raw["twitter"]
    if "instagram" in raw:
        meta["instagram_user"] = raw["instagram"]
    if "tiktok" in raw:
        meta["tiktok_user"] = raw["tiktok"].lstrip("@")
    if "pinterest" in raw:
        meta["pinterest_user_username"] = raw["pinterest"]
    if "facebook" in raw:
        meta["facebook_page"] = "http://www.facebook.com/" + raw["facebook"]
    if "threads" in raw:
        meta["threads_page"] = _threads_value(raw["threads"])
    for p in ("P577", "P580"):
        got = False
        for v in _claim_values(claims, p, prefer_us=True):
            d = _parse_time(v)
            if d:
                meta["released_on"] = d
                got = True
                break
        if got:
            break
    net_qid = None
    for p in (NETWORK_PROPS_MOVIE if is_movie else NETWORK_PROPS_TV):
        v = _claim_values(claims, p, prefer_us=True)
        if v:
            net_qid = v[0]
            break
    # Ops rule: a Wikidata genre with 0 references is not considered
    # (Pendulum 2027: 'horror fiction' had none)
    genre_qids = _claim_values(claims, "P136", referenced=True)
    labels = _labels(([net_qid] if net_qid else []) + genre_qids)
    if net_qid and labels.get(net_qid):
        meta["network"] = labels[net_qid]
        # the network's own Wikidata item: lets the generator read that
        # network's official YouTube channel straight from it
        meta["network_qid"] = net_qid
    # Wikidata genre labels are lowercase and suffixed ('science fiction
    # film') -- clean them into Title Case tokens the LF taxonomy expects
    # ('horror fiction' is a literature genre, not IMDb's -> dropped)
    gnames = normalize_genres([labels.get(q) for q in genre_qids if labels.get(q)])
    if gnames:
        meta["genre"] = "\n".join(gnames)
        meta["primary_genre"] = gnames[0]
    enwiki = entity.get("sitelinks", {}).get("enwiki")
    if enwiki and enwiki.get("title"):
        meta["wikipedia_page"] = "http://en.wikipedia.org/wiki/" + enwiki["title"].replace(" ", "_")
    if year_mismatch:
        lo, hi = _entity_year_span(entity)
        meta["_wikidata_year_note"] = (
            "Social handles/links come from the Wikidata item for %s (%s), but the "
            "release date says %s -- verify they belong to this title."
            % (title, lo if lo == hi else "%s-%s" % (lo, hi), year))
    return meta


def _wikidata_pick(title, is_movie, tt, year):
    """First searched Wikidata item that is confirmed to be the film/TV title
    being ingested -- and, when a release year is known, that is also dated to
    that year. None when no candidate qualifies."""
    for cand in _search_candidates(title)[:5]:
        ent = _entity(cand)
        if not (ent and entity_is_wanted_work(ent, is_movie, tt)):
            continue
        if year and _year_fits(ent, year) is False:
            continue
        return ent
    return None


# ---------------- Talent (people) ----------------
_GENDER_QIDS = {"Q6581097": "Gender - Man", "Q6581072": "Gender - Woman"}


# ---- profession hint ("Talent professional details" from Ops) -------------
# Ops type these freehand: "Football Player", "NBA basketball", "soccer
# player", "musician". The first implementation matched them with
#     hint = _norm(profession); hint_match = hint in _norm(description)
# but _norm() strips spaces as well as punctuation, so "NBA basketball"
# became "nbabasketball" and was tested against "americanbasketballplayer" --
# never a substring. Every multi-word hint silently failed and only bare
# single words that appear verbatim in a Wikidata description ("musician")
# ever worked. We tokenise the hint instead and expand league/colloquial
# shorthand into the vocabulary Wikidata actually uses in its labels.
_HINT_STOPWORDS = {
    "a", "an", "and", "at", "for", "in", "of", "on", "or", "the",
    "player", "players", "playing", "plays", "professional", "pro",
    "former", "ex", "retired", "current", "star", "famous", "celebrity",
    "personality", "person", "people", "talent", "career", "detail",
    "details", "league", "team", "club", "sport", "sports",
}

# shorthand -> terms that appear in Wikidata P106/P641 labels & descriptions
_HINT_ALIASES = {
    "nba": ["basketball"],
    "wnba": ["basketball"],
    "nfl": ["american football"],
    "mlb": ["baseball"],
    "nhl": ["ice hockey", "hockey"],
    "mls": ["association football", "soccer"],
    "fifa": ["association football", "soccer"],
    "epl": ["association football", "soccer"],
    "premier": ["association football", "soccer"],
    "soccer": ["association football", "soccer"],
    "footballer": ["football", "association football"],
    "gridiron": ["american football"],
    "f1": ["formula one", "racing driver", "motorsport"],
    "nascar": ["racing driver", "motorsport"],
    "ufc": ["mixed martial arts"],
    "mma": ["mixed martial arts"],
    "wwe": ["professional wrestling"],
    "wrestler": ["professional wrestling", "wrestling"],
    "boxer": ["boxer", "boxing"],
    "singer": ["singer", "musician"],
    "rapper": ["rapper", "musician"],
    "musician": ["musician", "singer", "songwriter", "composer"],
    "dj": ["disc jockey", "record producer"],
    "actress": ["actor"],
    "filmmaker": ["film director", "director", "film producer"],
    "youtuber": ["youtuber", "internet celebrity"],
    "influencer": ["influencer", "internet celebrity"],
    "streamer": ["streamer", "internet celebrity"],
    "presenter": ["television presenter", "presenter"],
    "host": ["television presenter", "radio host", "presenter"],
    "anchor": ["journalist", "news presenter"],
    "author": ["author", "writer"],
    "businessman": ["businessperson", "entrepreneur"],
    "businesswoman": ["businessperson", "entrepreneur"],
    "ceo": ["businessperson", "entrepreneur"],
    "athlete": ["athlete", "sportsperson"],
}


# What to do when a profession hint matches nobody:
#   * several people share the name -> ALWAYS blank + flag. We cannot tell which
#     one Ops meant, and a wrong IMDb id is expensive to unpick downstream.
#   * exactly one person has the name -> keep them, flag for review. There is no
#     rival to confuse them with, and freehand hints ("bassist", "Beatle") often
#     just do not echo Wikidata's wording. Set this True to blank those too.
STRICT_UNIQUE_HINT = os.getenv("STRICT_UNIQUE_HINT", "0") == "1"


def _clean_person_name(name):
    """Strip stray leading/trailing punctuation that comes in with pasted
    lists -- "Bill Murray:" must look up (and export) as "Bill Murray".
    Interior punctuation and a trailing period are preserved so "Martin
    Luther King Jr." and "Anna-Maria O'Brien" survive intact."""
    s = (name or "").strip()
    s = re.sub(r"^[\s\-–—:;,.|/\\*#>\"']+", "", s)
    s = re.sub(r"[\s\-–—:;,|/\\*#\"']+$", "", s)
    return re.sub(r"\s{2,}", " ", s).strip()


def _fold(s):
    """Lowercase and ASCII-fold, keeping word boundaries. Deleting non-ASCII
    outright turned "Fútbol" into "tbol" and guaranteed a false rejection."""
    import unicodedata
    s = unicodedata.normalize("NFKD", str(s or "")).encode(
        "ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9\s]", " ", s.lower())


def _hint_terms(hint):
    """Expand a freehand profession hint into lowercase match terms.
    Multi-word terms ("american football") are kept whole so they can be
    matched as phrases. Returns [] for a blank or content-free hint."""
    raw = _fold(hint)
    words = [w for w in raw.split() if w]
    terms = []   # ORDER MATTERS: callers walk these in priority order, so
                 # _HINT_ALIASES' own ordering must survive (for "host",
                 # "television presenter" has to come before "radio host").

    def _add(t):
        if t and t not in terms:
            terms.append(t)
    for w in words:
        if w in _HINT_ALIASES:
            for a in _HINT_ALIASES[w]:
                _add(a)
            _add(w)
        elif w not in _HINT_STOPWORDS and len(w) > 2:
            _add(w)
    kept = [w for w in words if w not in _HINT_STOPWORDS and len(w) > 2]
    if len(kept) > 1:
        _add(" ".join(kept))
    return terms


def _hint_haystack(ent, extra_labels=()):
    """Lowercase text a hint is scored against: the English description plus
    the resolved occupation (P106) and sport (P641) labels. The description
    alone is far too thin -- it is terse for some people and absent for
    others, which is why hint matching had nothing to bite on."""
    parts = []
    if ent:
        d = (ent.get("descriptions", {}).get("en", {}) or {}).get("value", "")
        if d:
            parts.append(str(d))
    parts.extend(str(x) for x in extra_labels if x)
    return _fold(" ".join(parts))


def _hint_score(terms, haystack):
    """How strongly a candidate supports the profession hint: whole-word hits,
    multi-word phrases weighted double. 0 == the hint is unsupported, which is
    treated as "not this person" rather than "close enough"."""
    if not terms or not haystack:
        return 0
    score = 0
    for t in terms:
        if re.search(r"\b" + re.escape(t) + r"\b", haystack):
            score += 2 if " " in t else 1
    return score


def _person_prominence(ent):
    """Notability signal for choosing between same-name people: prefer the one
    with an English Wikipedia article, then the most sitelinks, then one with an
    IMDb id. Bigger tuple = more notable."""
    claims = ent.get("claims", {}) or {}
    sitelinks = ent.get("sitelinks", {}) or {}
    return (1 if sitelinks.get("enwiki") else 0,
            len(sitelinks),
            1 if _claim_values(claims, "P345") else 0)


def _imdb_prof(item):
    """The profession an IMDb suggestion item leads with, e.g. 'actress' from
    's': 'Actress, I'm a Virgo (2023)'. '' when absent."""
    return str(item.get("s") or "").split(",", 1)[0].strip().lower()


def _pick_person_imdb(base, p345, cands):
    """Choose a person's IMDb nm from the suggestion candidates for `base`.

    Name is authoritative: keep the Wikidata P345 id only when IMDb associates
    that id with this name (it appears among the suggestions); otherwise take
    the exactly-named suggestion. This stops a stale/mislinked P345 -- e.g.
    nm0949743, which IMDb lists as 'Mary Young' -- from being returned for
    'Kara Young', substituting the correctly-named nm instead. When nothing can
    be confirmed the existing P345 is left as-is (fail-open)."""
    if not base:
        return p345
    exact = [it for it in cands if _norm(it.get("l")) == _norm(base)]
    # keep the Wikidata P345 id ONLY if IMDb lists it under this exact name --
    # not merely if it turns up as an alias hit (nm0949743 surfaces for "Kara
    # Young" but IMDb names it "Mary Young", so it must not be kept).
    if p345 and any(it.get("id") == p345 for it in exact):
        return p345
    if exact:
        return exact[0]["id"]
    return p345


def _person_base_name(entity, meta, provided):
    """Base name for the IMDb nm-code lookup. Rule: use the person's Wikipedia
    article title when they have one (the canonical spelling -- it corrects a
    mistyped/variant input and pins the search to the SAME person Wikipedia
    identifies); with no Wikipedia page, fall back to the provided name."""
    title = ""
    if entity:
        sl = (entity.get("sitelinks", {}) or {}).get("enwiki") or {}
        title = sl.get("title") or ""
    if not title and meta.get("wikipedia_page"):
        title = str(meta["wikipedia_page"]).rsplit("/", 1)[-1].replace("_", " ")
    title = re.sub(r"\s*\([^)]*\)\s*$", "", title).strip()  # drop "(actress)" etc.
    return title or provided


def fetch_person(name, qid=None, profession=""):
    """Auto-discover a PERSON (talent) via Wikidata + IMDb suggestion API.
    Returns: socials, wikipedia_page, imdb_id (nm), gender line, occupation
    labels, sport labels, us_citizen flag. Fails soft ({}).

    When qid is given the candidate search is skipped and that entity is used
    directly (handle-first resolution).

    `profession` is an optional professional-details hint from Ops (e.g.
    "Actor", "NBA basketball", "soccer player"). It is the PRIMARY
    discriminator between people who share a name: the hint is expanded into
    match terms and scored against each candidate's description, occupations
    (P106) and sports (P641). The hint is also fed into the Wikidata search so
    the intended person actually enters the candidate pool. Ignored when qid is
    given (an explicit entity needs no disambiguation).

    When a hint is supplied and NO candidate supports it, the lookup returns
    `needs_review` with no discovered ids instead of falling back to the most
    prominent same-name person -- a wrong IMDb id costs far more to unpick
    downstream than a blank cell costs to fill in.
    """
    if not name and not qid:
        return {}
    clean = re.sub(r"\s*-\s*DAR\s*$", "", name or "", flags=re.IGNORECASE).strip()
    clean = _clean_person_name(clean)
    clean, _ = _split_disambiguator(clean)
    clean = _clean_person_name(clean)
    hint_raw = "" if qid else (profession or "").strip()
    hint_terms = _hint_terms(hint_raw)
    # Tuple key, not concatenation: a name containing '|' would otherwise
    # collide with a name+hint key.
    # Include the RAW hint: "soccer" and "soccer player" expand to the same
    # terms, but each must keep its own review wording and its own search.
    key = (("person:qid", qid) if qid
           else ("person", clean.lower(), hint_raw.lower(), tuple(hint_terms)))
    if key in _CACHE:
        return dict(_CACHE[key])
    meta = {}
    hint_matched = False
    ambiguous = False  # name maps to 2+ notable people; do not guess
    hint_unconfirmed = False  # entity kept, but the hint did not corroborate it
    had_candidates = False    # any SAME-NAME human found at all
    n_named = 0               # how many same-name humans were seen
    label_map = {}
    entity = None
    try:
        # An explicit qid wins outright (handle-first resolution). If that fetch
        # fails we must NOT fall back to a name search -- adopting whoever
        # shares the name is worse than returning nothing.
        entity = _entity(qid) if qid else None
        if not qid:
            # Hint-qualified queries go FIRST. The intended person is often
            # outside the top hits for the bare name (for "David Lee" the other
            # David Lees crowd it out), and the candidate caps below would trim
            # the hint results away if the bare-name hits were queued ahead.
            searches = []
            if hint_terms:      # a hint of only stopwords must not steer the
                                # search, or it biases without being scorable
                searches.append(clean + " " + hint_raw)
                searches.extend(clean + " " + t for t in hint_terms if " " in t)
            seen_q, queries = set(), []
            for s in searches[:2]:             # Wikidata search is case-
                k = " ".join(s.lower().split())  # insensitive: dedupe on that
                if k and k not in seen_q:
                    seen_q.add(k)
                    queries.append(s)
            # The bare name is ALWAYS searched, never truncated away: it is the
            # only query guaranteed to surface the same-name people, and
            # had_candidates / the hard-fail decision depend on seeing them.
            if " ".join(clean.lower().split()) not in seen_q:
                queries.append(clean)
            # Round-robin the per-query results so a hint query returning many
            # hits cannot starve the bare-name query (or vice versa) once the
            # candidate cap bites.
            per_query = [_search_candidates(s, limit=8) for s in queries]
            cand_qids = []
            for i in range(max((len(p) for p in per_query), default=0)):
                for p in per_query:
                    if i < len(p) and p[i] not in cand_qids:
                        cand_qids.append(p[i])
            humans = []  # (entity, name_match, occ_qids, sport_qids)
            for c in cand_qids[:12]:
                ent = _entity(c)
                if not ent:
                    continue
                claims = ent.get("claims", {})
                if "Q5" not in set(_claim_values(claims, "P31")):
                    continue  # not a human
                lbl = (ent.get("labels", {}).get("en", {}) or {}).get("value", "")
                name_match = _norm(lbl) == _norm(clean) or any(
                    _norm(a.get("value")) == _norm(clean)
                    for a in ent.get("aliases", {}).get("en", []))
                humans.append((ent, name_match,
                               _claim_values(claims, "P106")[:12],
                               _claim_values(claims, "P641")[:4]))
                if len(humans) >= 6:
                    break
            had_candidates = any(h[1] for h in humans)
            # Resolve every candidate's occupation/sport labels in ONE batched
            # call so hint scoring can see them without a request per person.
            if hint_terms and humans:
                want = []
                for _ent, _nm, occ, spo in humans:
                    for q in occ + spo:
                        if q not in want:
                            want.append(q)
                label_map = _labels(want[:50])
            scored = []  # (hint_score, name_match, entity)
            for ent, name_match, occ, spo in humans:
                hay = _hint_haystack(ent, [label_map.get(q) for q in occ + spo])
                scored.append((_hint_score(hint_terms, hay), name_match, ent))
            if scored:
                if hint_terms:
                    # The hint decides BETWEEN same-name people; it must never
                    # promote a differently-named person, or searching
                    # "Mark Wahlberg soccer player" can return a footballer
                    # called Mark Walberg. Name match is a hard filter here.
                    named = [c for c in scored if c[1]]
                    named.sort(key=lambda c: c[0], reverse=True)
                    n_named = len(named)
                    if named and named[0][0] > 0:
                        hint_matched = True
                        entity = named[0][2]
                    elif n_named == 1 and not STRICT_UNIQUE_HINT:
                        # Only ONE person has this name, so there is no rival to
                        # confuse them with and nothing for the hint to
                        # disambiguate. Ops hints are freehand ("bassist",
                        # "Beatle") and often do not echo Wikidata's wording --
                        # discarding a unique, unambiguous person over that
                        # would make the hint actively harmful. Keep them, but
                        # flag it and do not classify from the unmatched hint.
                        entity = named[0][2]
                        hint_unconfirmed = True
                    else:
                        entity = None
                else:
                    # No Ops hint. Among the people who bear this name:
                    named = [ent for (_s, nm, ent) in scored if nm]
                    pool = named or [ent for (_s, _nm, ent) in scored]
                    # If TWO OR MORE are Wikipedia-notable, the bare name is a
                    # disambiguation page (e.g. 'Kara Young' -> actress & model)
                    # and nothing distinguishes them. Do NOT guess: flag it and
                    # leave the ids/details blank until a profession is given.
                    notable = [e for e in named
                               if (e.get("sitelinks", {}) or {}).get("enwiki")]
                    if len(notable) >= 2:
                        ambiguous = True
                        entity = None
                        meta["needs_review"] = True
                        meta["review_reason"] = (
                            "Multiple notable people are named '%s' (Wikipedia "
                            "lists more than one) - add a profession (e.g. "
                            "'actress') to pick the right one." % clean)
                    else:
                        # otherwise prefer the notable person over an obscure
                        # namesake (a sports commentator called 'Kevin Hart')
                        entity = max(pool, key=_person_prominence)
        if entity is None and hint_terms and had_candidates:
            # Several people share this name and none support the professional
            # details, so picking the most prominent is a coin flip on the wrong
            # person. Return nothing and flag it rather than export a wrong id.
            meta["needs_review"] = True
            meta["review_reason"] = (
                "Found %d people named '%s' but none match the professional "
                "details '%s' - check the spelling or the profession."
                % (n_named, clean, hint_raw))
            meta["profession"] = hint_raw
            meta["hint_matched"] = False
            # The hint was actively contradicted by every candidate, so it must
            # not be used to classify either -- otherwise a rejected "soccer
            # player" still stamps the row "Athlete - Soccer".
            meta["hint_rejected"] = True
            _CACHE[key] = dict(meta)
            return dict(meta)
        if entity is None and hint_terms:
            # Nobody of this name in Wikidata at all: there is no rival
            # candidate for the hint to contradict, so fall through to the
            # normal no-hint path (IMDb suggestion + hint-seeded occupation).
            # Supplying professional details must never return LESS than
            # omitting them. Still flagged, so Ops verify before ingestion.
            meta["needs_review"] = True
            meta["review_reason"] = (
                "No Wikidata entry for '%s' - details below come from an "
                "exact IMDb name match only and are unverified." % clean)
        elif hint_unconfirmed:
            # Unique same-name person kept despite an unmatched hint.
            meta["needs_review"] = True
            meta["review_reason"] = (
                "Only one person is named '%s', so their details were used, but "
                "nothing about them matches the professional details '%s' - "
                "confirm this is the right person."
                % (clean, hint_raw))
            # Classification must come from Wikidata, not the unmatched hint.
            meta["hint_rejected"] = True
        if entity is not None:
            claims = entity.get("claims", {})
            raw = {}
            for prop, k in PROPERTY_MAP.items():
                v = _claim_values(claims, prop)
                if v:
                    raw[k] = v[0]
            if raw.get("imdb", "").startswith("nm"):
                meta["imdb_id"] = "https://www.imdb.com/name/" + raw["imdb"]
            if "twitter" in raw:
                meta["twitter_handle"] = raw["twitter"]
            if "instagram" in raw:
                meta["instagram_user"] = str(raw["instagram"]).lower()
            if "facebook" in raw:
                meta["facebook_page"] = "https://www.facebook.com/" + raw["facebook"]
            if "tiktok" in raw:
                meta["tiktok_user"] = str(raw["tiktok"]).lstrip("@")
            if "threads" in raw:
                meta["threads_page"] = _threads_value(raw["threads"])
            yt = None
            if raw.get("youtube_handle"):
                yt = "https://www.youtube.com/@" + raw["youtube_handle"].lstrip("@")
            elif raw.get("youtube_id"):
                yt = "https://www.youtube.com/channel/" + raw["youtube_id"]
            if yt:
                meta["youtube_channel_username"] = yt
            enwiki = entity.get("sitelinks", {}).get("enwiki")
            if enwiki and enwiki.get("title"):
                meta["wikipedia_page"] = ("https://en.wikipedia.org/wiki/"
                                          + enwiki["title"].replace(" ", "_"))
            for g in _claim_values(claims, "P21"):
                if g in _GENDER_QIDS:
                    meta["gender"] = _GENDER_QIDS[g]
                    break
            occ_qids = _claim_values(claims, "P106")[:12]
            sport_qids = _claim_values(claims, "P641")[:4]
            # Reuse the batched candidate-scoring labels; only ask for the ones
            # we have not already resolved.
            labels = dict(label_map)
            missing = [q for q in occ_qids + sport_qids if q not in labels]
            if missing:
                labels.update(_labels(missing))
            meta["occupations"] = [labels[q] for q in occ_qids if labels.get(q)]
            meta["sports"] = [labels[q] for q in sport_qids if labels.get(q)]
            meta["us_citizen"] = "Q30" in set(_claim_values(claims, "P27"))
        # Resolve & VERIFY the IMDb nm by NAME. The base name is the Wikipedia
        # article title when the person has one, else the provided name. An nm
        # is trusted only when IMDb associates it with that name, so a stale or
        # mislinked Wikidata P345 (e.g. nm0949743 = 'Mary Young' for 'Kara
        # Young') is replaced by the correctly-named nm rather than shipped.
        base = _person_base_name(entity, meta, clean)
        if base and not ambiguous:
            m = re.search(r"nm\d+", str(meta.get("imdb_id") or ""))
            p345 = m.group(0) if m else None
            data = _get_json(IMDB_SUGGEST.format(
                q=urllib.parse.quote(base.strip().lower())), headers=HTML_HEADERS)
            cands = [it for it in (data or {}).get("d", [])
                     if str(it.get("id", "")).startswith("nm")]
            nm = _pick_person_imdb(base, p345, cands)
            if nm:
                meta["imdb_id"] = "https://www.imdb.com/name/" + nm
                if p345 and nm != p345:
                    # Wikidata's IMDb link named a DIFFERENT person on IMDb; we
                    # swapped in the correctly-named nm but flag it so a human
                    # confirms this is the intended person (Wikipedia is the
                    # source of truth for talent).
                    meta["needs_review"] = True
                    meta.setdefault(
                        "review_reason",
                        "Wikidata's IMDb link (%s) is not named '%s' on IMDb; used "
                        "the correctly-named %s instead - please confirm the person."
                        % (p345, base, nm))
                # Several IMDb people share this EXACT name AND profession (e.g.
                # two 'Kara Young' actresses, nm4526977 and nm16990294). Name
                # can't tell them apart -- flag so a reviewer confirms the page.
                chosen = next((it for it in cands if it.get("id") == nm), None)
                if chosen and _imdb_prof(chosen):
                    same = [it["id"] for it in cands
                            if _norm(it.get("l")) == _norm(base)
                            and _imdb_prof(it) == _imdb_prof(chosen)]
                    if len(same) >= 2:
                        meta["needs_review"] = True
                        meta.setdefault(
                            "review_reason",
                            "IMDb lists %d people named '%s' as %s (%s); using %s "
                            "- verify it is the right page."
                            % (len(same), base, _imdb_prof(chosen).title(),
                               ", ".join(same[:5]), nm))
            elif "imdb_id" in meta:
                meta.pop("imdb_id", None)
    except Exception as e:  # noqa: BLE001
        log.warning("fetch_person failed for %r: %s", name, e)
    # Keep the Ops hint on the payload for classification, but never overwrite
    # occupations discovered from Wikidata -- classification decides which of
    # the two wins (hint first, then P106 order), not this function.
    if hint_raw:
        meta["profession"] = hint_raw
        meta["hint_matched"] = bool(hint_matched)
        if not meta.get("occupations") and not meta.get("hint_rejected"):
            meta["occupations"] = [hint_raw]
    if SOCIAL_ENRICH_V4 and not ambiguous:
        try:
            _enrich_person(meta, entity, clean or name)
        except Exception as e:  # noqa: BLE001
            log.warning("talent social enrichment failed for %r: %s", name, e)
    verify_socials(meta)
    _person_notes(meta)
    _CACHE[key] = dict(meta)
    return meta


def _person_notes(meta):
    """Talent rows carry review text in review_reason; append any enrichment
    notes there (without clearing an existing reason)."""
    notes = [n for n in (meta.pop("_notes_tmp", None) or []) if n]
    _drop_private(meta)
    if not notes:
        return
    have = list(meta.get("_year_notes") or [])
    meta["_year_notes"] = have + [n for n in notes if n not in have]


def _enrich_person(meta, entity, name):
    """Talent gap-fill (Dec 2026): Wikidata item by the verified nm id when the
    name search found none, TMDB's person record, the official website, the
    same handle confirmed on missing platforms, and Threads."""
    notes = meta.setdefault("_notes_tmp", [])
    m = re.search(r"nm\d+", str(meta.get("imdb_id") or ""))
    nm = m.group(0) if m else None
    if entity is None and nm and not meta.get("hint_rejected"):
        qid = wikidata_qid_by_external_id("P345", nm)
        ent = _entity(qid) if qid else None
        if ent and "Q5" in set(_claim_values(ent.get("claims", {}) or {}, "P31")):
            lbl = (ent.get("labels", {}).get("en", {}) or {}).get("value", "")
            if _norm(lbl) == _norm(name) or any(
                    _norm(a.get("value")) == _norm(name)
                    for a in ent.get("aliases", {}).get("en", [])):
                entity = ent
                es = entity_socials(ent)
                if es.get("_youtube") and not meta.get("youtube_channel_username"):
                    meta["youtube_channel_username"] = es["_youtube"]
                _fill(meta, {k: v for k, v in es.items() if not k.startswith("_")})
    if nm:
        tp = tmdb_person_socials(nm)
        yt = tp.pop("_youtube", None)
        tp.pop("_wikidata_id", None)
        src = meta.setdefault("_social_src", {})
        for field, plat in (("instagram_user", "instagram"), ("twitter_handle", "twitter"),
                            ("facebook_page", "facebook"), ("tiktok_user", "tiktok")):
            if tp.get(field) and not meta.get(field):
                meta[field] = tp[field]
                src[plat] = "tmdb"
        if yt:
            meta["_tmdb_youtube"] = yt
    _discover_extras(meta, name, notes, kind="talent", entity=entity,
                     yt_key="youtube_channel_username", scheme="https")
    return meta


# ---------------- Video Games ----------------
_GAME_TYPES = {"Q7889", "Q116776512", "Q865493"}  # video game (+ expansions)


# ---------------- Metacritic game scraping (Wikidata gap-fill) ----------------
# Wikidata carries no entry for brand-new or obscure games, so fetch_game leaves
# developer / publisher (network) / platforms blank and the ingest then flags
# each blank with a loud «CONFIRM ...» placeholder. Metacritic's game page lists
# all three, so we scrape it to fill ONLY the fields Wikidata left empty -- it is
# a fallback source, never an override (see the gap-fill block in fetch_game).
# Metacritic /game/ path segments that are platform hubs / listings, never an
# individual game -- so the search fallback never mistakes one for a result.
_MC_NONGAME_SLUGS = {
    "pc", "ps5", "ps4", "ps3", "ps2", "ps1", "playstation-5", "playstation-4",
    "playstation-3", "playstation", "xbox-series-x", "xbox-one", "xbox-360",
    "xbox", "switch", "switch-2", "nintendo-switch", "nintendo-switch-2",
    "nintendo-64", "gamecube", "wii", "wii-u", "3ds", "ds", "vita", "psp",
    "ios", "android", "stadia", "mobile", "dreamcast", "browser",
}


def _mc_search_game(title):
    """Best-effort Metacritic /game/ URL via Metacritic's own search, used when
    the slugged URL doesn't resolve (editions, subtitles, odd punctuation, a
    renamed game). Returns the first genuine game result that verifies, or ''.
    Fails soft: any network/parse error yields ''."""
    q = str(title or "").strip()
    if not q:
        return ""
    enc = urllib.parse.quote(q)
    for su in ("https://www.metacritic.com/search/%s/?category=13" % enc,
               "https://www.metacritic.com/search/game/%s/results" % enc):
        try:
            html = _get_html(su)
        except Exception:  # noqa: BLE001
            html = ""
        if not html:
            continue
        seen = set()
        for m in re.finditer(r'href=["\'](?:https?://www\.metacritic\.com)?'
                             r'/game/([a-z0-9][a-z0-9\-]*)/?["\']', html, re.I):
            slug = m.group(1).lower()
            if slug in _MC_NONGAME_SLUGS or slug in seen:
                continue
            seen.add(slug)
            url = "https://www.metacritic.com/game/%s/" % slug
            if not VALIDATE_URLS or _mc_alive(url):
                return url
    return ""


def _resolve_metacritic_game(title, candidate=None):
    """A Metacritic /game/ URL that is known (or safely presumed) valid, or ''.

    Resolution order:
      1. an already-known ``candidate`` (e.g. Wikidata's P1712), if it verifies;
      2. the slugged title -- Metacritic builds paths the same way, so
         'Agefield High: Rock the School' -> '.../game/agefield-high-rock-the-school/';
      3. Metacritic's own search, for titles whose slug doesn't match the page
         URL (editions, subtitles, odd punctuation).
    A slugged/searched URL is accepted only on a verified 200 (or
    unconditionally when URL validation is switched off)."""
    if candidate:
        cand = str(candidate).replace("http://", "https://")
        if not VALIDATE_URLS or _mc_alive(cand):
            return cand
    slug = _mc_slug(title)
    if slug:
        url = "https://www.metacritic.com/game/%s/" % slug
        if not VALIDATE_URLS:
            return url
        if _mc_alive(url):
            return url
    # slug missing or 404 -> ask Metacritic search for the real URL
    return _mc_search_game(title)


def _mc_clean_company(value):
    """Trim a developer/publisher string, dropping a leading 'Developer -' /
    'Publisher -' prefix and surrounding whitespace/punctuation."""
    s = re.sub(r"^\s*(developer|publisher)s?\s*[-:]\s*", "", str(value or ""),
               flags=re.IGNORECASE)
    return s.strip().strip(",").strip()


def _mc_label_values(soup, labels):
    """Values that follow a 'Label:' heading on a Metacritic game page.

    Anchors on the visible label TEXT (confirmed present: 'Developer:',
    'Publisher:', 'Platforms:') rather than CSS class names, so it survives
    Metacritic's frequent markup churn. Climbs at most three ancestors from the
    label node to the row that also holds the value(s); prefers <a>/<li> text,
    then falls back to the row's remaining text (comma/newline split). Returns a
    case-insensitively de-duplicated, order-preserving list."""
    wanted = {str(l).lower().rstrip(":").strip() for l in labels}
    found = []
    for node in soup.find_all(string=True):
        if str(node).strip().rstrip(":").strip().lower() not in wanted:
            continue
        row = node.parent
        for _ in range(3):
            if row is None:
                break
            vals = [a.get_text(" ", strip=True) for a in row.find_all("a")]
            if not vals:
                vals = [li.get_text(" ", strip=True) for li in row.find_all("li")]
            if not vals:
                text = row.get_text("\n", strip=True)
                # drop the label itself, then split the remainder
                text = re.sub(r"(?i)^\s*(developer|publisher|platform)s?\s*:?",
                              "", text).strip()
                vals = re.split(r"[\n,]+", text)
            vals = [v.strip() for v in vals if v and
                    v.strip().rstrip(":").strip().lower() not in wanted]
            if vals:
                found = vals
                break
            row = row.parent
        if found:
            break
    seen, out = set(), []
    for v in found:
        if v.lower() not in seen:
            seen.add(v.lower())
            out.append(v)
    return out


def _mc_from_jsonld(html, out):
    """Fill developer / network / platforms / genre / released_on from any
    schema.org VideoGame JSON-LD block. Best-effort; silent on malformed JSON."""
    for m in re.finditer(
            r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
            html, re.S):
        try:
            data = json.loads(m.group(1))
        except Exception:  # noqa: BLE001
            continue
        for node in (data if isinstance(data, list) else [data]):
            if not isinstance(node, dict):
                continue
            t = node.get("@type", "")
            types = t if isinstance(t, list) else [t]
            if not any("VideoGame" in str(x) or "Game" == str(x) for x in types):
                continue

            def _name(v):
                if isinstance(v, dict):
                    return str(v.get("name") or "").strip()
                return str(v or "").strip()

            def _names(v):
                if isinstance(v, list):
                    return [n for n in (_name(x) for x in v) if n]
                n = _name(v)
                return [n] if n else []

            devs = _names(node.get("author") or node.get("creator"))
            if devs and not out.get("developer"):
                out["developer"] = devs[0]
            pubs = _names(node.get("publisher"))
            if pubs and not out.get("network"):
                out["network"] = pubs[0]
            plats = _names(node.get("gamePlatform"))
            if plats and not out.get("platforms"):
                out["platforms"] = plats
            genres = _names(node.get("genre"))
            if genres and not out.get("genre"):
                out["genre"] = genres[0]
            dp = node.get("datePublished")
            if dp and not out.get("released_on"):
                d = _parse_time(str(dp)) or str(dp).strip()
                if d:
                    out["released_on"] = d


def _mc_from_next_data(html, out):
    """Fill fields from the Next.js __NEXT_DATA__ blob. Deep-searches for the
    game item (a dict carrying a platform list) and reads its developer /
    publisher / platform / genre / release fields under whichever of the several
    key spellings Metacritic is using. Best-effort; silent on any mismatch."""
    m = re.search(r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
                  html, re.S)
    if not m:
        return
    try:
        data = json.loads(m.group(1))
    except Exception:  # noqa: BLE001
        return

    def _names(v):
        acc = []
        for x in (v if isinstance(v, list) else [v]):
            if isinstance(x, dict):
                n = x.get("name") or x.get("title") or x.get("companyName")
                if n:
                    acc.append(str(n).strip())
            elif x:
                acc.append(str(x).strip())
        return [n for n in acc if n]

    item = None

    def _walk(obj):
        nonlocal item
        if item is not None:
            return
        if isinstance(obj, dict):
            plats = obj.get("platforms")
            if isinstance(plats, list) and plats and (
                    obj.get("title") or obj.get("name") or obj.get("production")
                    or obj.get("developers") or obj.get("publishers")):
                item = obj
                return
            for v in obj.values():
                _walk(v)
        elif isinstance(obj, list):
            for v in obj:
                _walk(v)

    _walk(data)
    if not isinstance(item, dict):
        return

    if not out.get("platforms"):
        plats = _names(item.get("platforms"))
        if plats:
            out["platforms"] = plats
    if not out.get("genre"):
        genres = _names(item.get("genres") or item.get("genre"))
        if genres:
            out["genre"] = genres[0]
    if not out.get("released_on"):
        rd = (item.get("releaseDate") or item.get("date")
              or (item.get("releaseDates") or {}).get("release")
              if isinstance(item.get("releaseDates"), dict) else item.get("releaseDate"))
        if rd:
            out["released_on"] = _parse_time(str(rd)) or str(rd).strip()

    devs, pubs = [], []
    if item.get("developers"):
        devs = _names(item.get("developers"))
    if item.get("publishers"):
        pubs = _names(item.get("publishers"))
    prod = item.get("production")
    if isinstance(prod, dict):
        devs = devs or _names(prod.get("developers"))
        pubs = pubs or _names(prod.get("publishers"))
        for c in (prod.get("companies") or []):
            if not isinstance(c, dict):
                continue
            role = str(c.get("typeName") or c.get("type") or "").lower()
            nm = str(c.get("name") or "").strip()
            if not nm:
                continue
            if "develop" in role:
                devs.append(nm)
            elif "publish" in role:
                pubs.append(nm)
    if devs and not out.get("developer"):
        out["developer"] = devs[0]
    if pubs and not out.get("network"):
        out["network"] = pubs[0]


def fetch_metacritic_game(url):
    """Scrape a Metacritic /game/ page for developer, publisher (as ``network``),
    platforms, genre and release date. Tries structured data first (JSON-LD,
    then the Next.js __NEXT_DATA__ blob) and falls back to the visible-label DOM
    parse. Fails soft: returns {} on any network/parse error, and never raises.

    NOTE: used only to fill blanks Wikidata left in fetch_game -- the caller
    copies a value across ONLY when its own field is empty."""
    out = {}
    if not url:
        return out
    try:
        html = _get_html(url.replace("http://", "https://"))
    except Exception:  # noqa: BLE001
        return out
    if not html:
        return out
    try:
        _mc_from_jsonld(html, out)
    except Exception:  # noqa: BLE001
        pass
    try:
        _mc_from_next_data(html, out)
    except Exception:  # noqa: BLE001
        pass
    if not (out.get("developer") and out.get("network") and out.get("platforms")):
        try:
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(html, "html.parser")
            if not out.get("developer"):
                devs = _mc_label_values(soup, ("Developer", "Developers"))
                if devs:
                    out["developer"] = _mc_clean_company(devs[0])
            if not out.get("network"):
                pubs = _mc_label_values(soup, ("Publisher", "Publishers"))
                if pubs:
                    out["network"] = _mc_clean_company(pubs[0])
            if not out.get("platforms"):
                plats = _mc_label_values(soup, ("Platform", "Platforms"))
                if plats:
                    out["platforms"] = plats
        except Exception:  # noqa: BLE001
            pass
    # tidy company strings that came from structured data too
    if out.get("developer"):
        out["developer"] = _mc_clean_company(out["developer"])
    if out.get("network"):
        out["network"] = _mc_clean_company(out["network"])
    return out


_GAME_PAREN = re.compile(
    r"\([^)]*\b(video game|game|game series|video game series)\)\s*$", re.IGNORECASE)


def _ent_is_gamey(ent):
    """True when a Wikidata item looks like a video game: an explicit P31 game
    type, or the game-only properties developer (P178) / platform (P400)."""
    claims = (ent or {}).get("claims", {}) or {}
    return bool(set(_claim_values(claims, "P31")) & _GAME_TYPES) \
        or bool(_claim_values(claims, "P178") or _claim_values(claims, "P400"))


def _game_name_match(ent, clean):
    """2 = a label/alias IS the requested name, 1 = the name is a prefix of one
    ('Doom Eternal' for 'Doom'), 0 = a different game entirely.

    This is the guard that stopped fetch_game settling for 'the first search hit
    that happens to be a game' -- which is how another game's developer,
    publisher and social handles reached the row."""
    want = _norm(clean)
    if not want or ent is None:
        return 0
    names = []
    lbl = ((ent.get("labels", {}) or {}).get("en", {}) or {}).get("value", "")
    if lbl:
        names.append(lbl)
    for a in ((ent.get("aliases", {}) or {}).get("en", []) or []):
        v = a.get("value") if isinstance(a, dict) else a
        if v:
            names.append(v)
    best = 0
    for n in names:
        nn = _norm(n)
        if not nn:
            continue
        if nn == want:
            return 2
        if nn.startswith(want) or want.startswith(nn):
            best = 1
    return best


def wiki_lookup_game(title, year=None):
    """enwiki article for a VIDEO GAME, ranked by release year the same way the
    film/TV lookup is -- so a reboot ('Doom', 2016) no longer lands on the
    original's article. Returns (url, page_title, qid, year_ok).

    Wikidata carries an enwiki sitelink for most games, but a thin or missing
    item used to leave the Wikipedia cell blank; this is the fallback."""
    hits, from_game_query = [], set()
    queries = [(f"{title} video game", True), (title, False)]
    if year:
        queries.insert(0, (f"{title} {year} video game", True))
    for q, gameish in queries:
        data = _get_json(WIKIPEDIA_API, {"action": "query", "list": "search",
                                         "srsearch": q, "srlimit": 6, "format": "json"})
        for h in ((data or {}).get("query", {}) or {}).get("search", []):
            if h["title"] not in hits:
                hits.append(h["title"])
            if gameish:
                from_game_query.add(h["title"])
    tl = _norm(title)
    best, considered = None, 0
    for pt in hits:
        if _norm(re.sub(r"\s*\([^)]*\)\s*$", "", pt)) != tl:
            continue
        if considered >= WIKI_MAX_CANDIDATES:
            break
        considered += 1
        qid = _page_qid(pt)
        ent = _entity(qid) if qid else None
        confirmed = _ent_is_gamey(ent) if ent is not None else False
        if not (confirmed or _GAME_PAREN.search(pt) or pt in from_game_query):
            log.info("wiki_lookup_game: skipped %r (%s) - not a video game", pt, qid)
            continue
        py = _paren_year(pt)
        if not year:
            rank = 0
        elif py:
            rank = 2 if abs(py - year) <= IMDB_YEAR_TOLERANCE else -1
        else:
            fits = _year_fits(ent, year)
            rank = 0 if fits is None else (2 if fits else -1)
        cand = (rank, "https://en.wikipedia.org/wiki/" + pt.replace(" ", "_"),
                pt, qid, rank >= 0)
        if best is None or cand[0] > best[0]:
            best = cand
        if rank == 2:
            break
    if best is None:
        return None, None, None, True
    return best[1], best[2], best[3], best[4]


def imdb_suggest_game(title, year=None):
    """IMDb's suggestion API restricted to VIDEO GAME entries.
    Returns (item, year_ok) or (None, True).

    Wikidata records P345 for very few games, so the IMDb cell was blank for
    most of them; IMDb's own suggestion API has the id. Only an exact title
    match of type videoGame is accepted, and when a release year is known the
    entry for that year wins -- a wrong-year entry is still returned, flagged,
    rather than silently shipped."""
    if not title:
        return None, True
    q = urllib.parse.quote(title.strip().lower())
    data = _get_json(IMDB_SUGGEST.format(q=q), headers=HTML_HEADERS)
    tl = _norm(title)
    items = [it for it in (data or {}).get("d", [])
             if str(it.get("id", "")).startswith("tt")
             and str(it.get("qid") or "").lower() == "videogame"
             and _norm(it.get("l")) == tl]
    if not items:
        return None, True
    if not year:
        return items[0], True
    fit = [it for it in items if it.get("y")
           and abs(int(it["y"]) - year) <= IMDB_YEAR_TOLERANCE]
    if fit:
        return fit[0], True
    undated = [it for it in items if not it.get("y")]
    if undated:  # an unreleased game has no year on IMDb -- never reject on it
        return undated[0], True
    return items[0], False


def fetch_game(name, qid=None, year_hint=""):
    """Auto-discover a VIDEO GAME via Wikidata: developer (P178), publisher
    (P123), platforms (P400), genres (P136), release (P577), socials,
    wikipedia, metacritic, imdb. Fails soft ({}). qid skips the search.

    `year_hint` is the sheet's release date. Games are reboot-heavy ('Doom'
    1993 vs 2016, 'Modern Warfare' 2007 vs 2019), so -- exactly as on the
    film/TV path -- the release year picks which same-named item is used, and
    therefore whose socials, Wikipedia article and IMDb id land on the row.

    Wikipedia and IMDb no longer depend on Wikidata alone: when the item has no
    enwiki sitelink or no P345 (true for most games), they are resolved from
    Wikipedia search and IMDb's suggestion API instead of being left blank."""
    if not name and not qid:
        return {}
    clean = re.sub(r"\s*-\s*DAR\s*$", "", name or "", flags=re.IGNORECASE).strip()
    clean, hint = _split_disambiguator(clean)
    want_year = _year_from(year_hint)
    if not want_year and hint.isdigit() and len(hint) == 4:
        want_year = int(hint)
    key = ("game:qid:" + qid, want_year or 0) if qid \
        else ("game:" + clean.lower(), want_year or 0)
    if key in _CACHE:
        return dict(_CACHE[key])
    meta = {}
    notes = []
    entity = None
    try:
        entity = _entity(qid) if qid else None
        # Dec 2026: the game's EXACT IMDb id first. IMDb's suggestion API
        # matches the name and release year; the Wikidata item carrying that
        # tt is then the right game even when a name search buries it (Elden
        # Ring is the 8th hit, behind its sequel and bundles) or the item has
        # no English label (Hollow Knight 2017, which lost to a 2026 DLC).
        if entity is None and SOCIAL_ENRICH_V4:
            item, iyear_ok = imdb_suggest_game(clean, year=want_year)
            if item and iyear_ok:
                q345 = wikidata_qid_by_external_id("P345", item["id"])
                e345 = _entity(q345) if q345 else None
                if e345 and _ent_is_gamey(e345) and _year_fits(e345, want_year) is not False:
                    entity = e345
        if entity is None:
            # rank the search hits instead of taking the first game-shaped one:
            # name match first, then the release year, then an explicit P31 game
            best = None
            for cand in _search_candidates(clean, limit=8)[:6]:
                ent = _entity(cand)
                if not (ent and _ent_is_gamey(ent)):
                    continue
                nm = _game_name_match(ent, clean)
                if nm == 0:
                    continue  # a differently-named game is never the fallback
                fits = _year_fits(ent, want_year)
                yr = 0 if fits is None else (2 if fits else -1)
                is_game = bool(set(_claim_values(ent.get("claims", {}) or {}, "P31"))
                               & _GAME_TYPES)
                rank = (nm, yr, 1 if is_game else 0)
                if best is None or rank > best[0]:
                    best = (rank, ent)
                if nm == 2 and yr == 2:
                    break
            if best is not None:
                entity = best[1]
                if want_year and best[0][1] < 0:
                    lo, hi = _entity_year_span(entity)
                    _note(notes, "Social handles for %s come from a Wikidata item "
                                 "dated %s, but the release date says %s -- verify "
                                 "they (and the developer/publisher) belong to this "
                                 "release." % (clean, lo if lo == hi else
                                               "%s-%s" % (lo, hi), want_year))
        if entity is not None:
            claims = entity.get("claims", {})
            raw = {}
            for prop, k in PROPERTY_MAP.items():
                v = _claim_values(claims, prop)
                if v:
                    raw[k] = v[0]
            dev_qids = _claim_values(claims, "P178")[:2]
            pub_qids = _claim_values(claims, "P123", prefer_us=True)[:2]
            plat_qids = _claim_values(claims, "P400")[:6]
            # Ops rule: a Wikidata genre with 0 references is not considered
            genre_qids = _claim_values(claims, "P136", referenced=True)[:4]
            labels = _labels(dev_qids + pub_qids + plat_qids + genre_qids)
            if dev_qids and labels.get(dev_qids[0]):
                meta["developer"] = labels[dev_qids[0]]
            if pub_qids and labels.get(pub_qids[0]):
                meta["network"] = labels[pub_qids[0]]  # publisher
                meta["network_qid"] = pub_qids[0]
            plats = [labels[q] for q in plat_qids if labels.get(q)]
            if plats:
                meta["platforms"] = plats
            gnames = [labels[q] for q in genre_qids if labels.get(q)]
            if gnames:
                g0 = re.sub(r"\s+(video )?game$", "", gnames[0].strip(),
                            flags=re.IGNORECASE).strip().title()
                meta["genre"] = g0
            for v in _claim_values(claims, "P577", prefer_us=True):
                d = _parse_time(v)
                if d:
                    meta["released_on"] = d
                    break
            if raw.get("imdb"):
                meta["imdb_id"] = "https://www.imdb.com/title/" + raw["imdb"]
            if raw.get("metacritic"):
                meta["metacritic"] = ("https://www.metacritic.com/"
                                      + raw["metacritic"].strip("/") + "/")
            if "twitter" in raw:
                meta["twitter_handle"] = raw["twitter"]
            if "instagram" in raw:
                meta["instagram_user"] = str(raw["instagram"]).lower()
            if "facebook" in raw:
                meta["facebook_page"] = "https://www.facebook.com/" + raw["facebook"]
            if "tiktok" in raw:
                meta["tiktok_user"] = str(raw["tiktok"]).lstrip("@")
            if "threads" in raw:
                meta["threads_page"] = _threads_value(raw["threads"])
            # the game's OWN YouTube channel; the app pairs it with the title
            # variants when building youtube_channel_username, and falls back to
            # the publisher's channel only when there is none
            if raw.get("youtube_handle"):
                meta["youtube_own_channel"] = ("https://www.youtube.com/@"
                                               + str(raw["youtube_handle"]).lstrip("@"))
            elif raw.get("youtube_id"):
                meta["youtube_own_channel"] = ("https://www.youtube.com/channel/"
                                               + str(raw["youtube_id"]))
            enwiki = entity.get("sitelinks", {}).get("enwiki")
            if enwiki and enwiki.get("title"):
                meta["wikipedia_page"] = ("https://en.wikipedia.org/wiki/"
                                          + enwiki["title"].replace(" ", "_"))
    except Exception as e:  # noqa: BLE001
        log.warning("fetch_game failed for %r: %s", name, e)
    if meta.get("metacritic"):
        alive = _mc_alive(meta["metacritic"]) if VALIDATE_URLS else True
        if alive is False:
            meta.pop("metacritic")
    # ---- Metacritic is the PRIMARY source for a game's developer, publisher
    # (network) and platforms. Metacritic's data is more current and complete
    # than Wikidata's for games -- and its platform labels ('PC', 'PS5',
    # 'Xbox Series X', 'Switch 2') map straight onto the template -- so when the
    # Metacritic page is found ITS values win for those three fields, with
    # Wikidata kept only as the fallback for whatever Metacritic doesn't list.
    # Genre and release date stay gap-fill (Wikidata's are already clean).
    # The page is resolved for EVERY game: a curated Wikidata URL first, then the
    # slug, then a Metacritic search. A URL discovered here is kept only when the
    # scrape actually yielded data (so a bad search hit never pollutes the cell).
    if clean:
        mc_url = _resolve_metacritic_game(clean, candidate=meta.get("metacritic"))
        if mc_url:
            mc = fetch_metacritic_game(mc_url)
            for k in ("developer", "network", "platforms"):
                if mc.get(k):
                    meta[k] = mc[k]           # Metacritic wins
            for k in ("genre", "released_on"):
                if not meta.get(k) and mc.get(k):
                    meta[k] = mc[k]           # gap-fill only
            if mc and not meta.get("metacritic"):
                meta["metacritic"] = mc_url
    # Wikidata lists a game's channel far less often than a film's, so fall back
    # to the verified channel search when it has none (see youtube_channel for
    # the quota note).
    if not meta.get("youtube_own_channel") and clean:
        _fill(meta, youtube_channel(clean))

    # ---- Wikipedia / IMDb: Wikidata is the first source, not the only one ----
    # A game whose item has no enwiki sitelink used to ship a blank Wikipedia
    # cell, and P345 is recorded for so few games that the IMDb cell was blank
    # almost always. Both now fall back to a year-aware search.
    if clean and not meta.get("wikipedia_page"):
        wurl, wtitle, _wqid, wyear_ok = wiki_lookup_game(clean, year=want_year)
        if wurl:
            meta["wikipedia_page"] = wurl
            if not wyear_ok:
                _note(notes, "Wikipedia article %r is not the %s release -- verify "
                             "it is the right version of the game."
                      % (wtitle, want_year))
    if clean and not meta.get("imdb_id"):
        item, iyear_ok = imdb_suggest_game(clean, year=want_year)
        if item:
            meta["imdb_id"] = "https://www.imdb.com/title/" + item["id"]
            if not iyear_ok:
                _note(notes, "IMDb %s is dated %s but the release date says %s -- "
                             "verify it is the right version of the game."
                      % (item["id"], item.get("y"), want_year))

    # Dec 2026: no Wikidata item by name -> the item that carries the game's
    # IMDb tt (exact id), then the official website / cross-platform / Threads
    if SOCIAL_ENRICH_V4 and clean:
        try:
            if entity is None and meta.get("imdb_id"):
                m = re.search(r"tt\d+", str(meta["imdb_id"]))
                qid2 = wikidata_qid_by_external_id("P345", m.group(0)) if m else None
                ent2 = _entity(qid2) if qid2 else None
                # the tt was already matched by name + year on IMDb
                if ent2 and _ent_is_gamey(ent2) and _year_fits(ent2, want_year) is not False:
                    entity = ent2
                    es = entity_socials(ent2)
                    if es.get("_youtube") and not meta.get("youtube_own_channel"):
                        meta["youtube_own_channel"] = es["_youtube"]
                    _fill(meta, {k: v for k, v in es.items() if not k.startswith("_")})
            _discover_extras(meta, clean, notes, kind="game", year=want_year,
                             entity=entity, yt_key="youtube_own_channel", scheme="https")
        except Exception as e:  # noqa: BLE001
            log.warning("game social enrichment failed for %r: %s", name, e)
    # the title is what tells a wrong-owner handle from the game's own, so pass
    # it -- the film/TV path has always done this, the game path never did
    verify_socials(meta, clean, reject_foreign=True, notes=notes, kind="game")
    _drop_private(meta)
    _carry_year_notes(meta, notes)
    _CACHE[key] = dict(meta)
    return meta


# ---------------- Brands (Beauty / Beverages / Sports Teams / General) ---------------
# P31 values that identify a brand / company / organization / sports team.
_BRAND_TYPES = {
    "Q431289",    # brand
    "Q4830453",   # business
    "Q783794",    # company
    "Q891723",    # public company
    "Q167037",    # corporation
    "Q6881511",   # enterprise
    "Q43229",     # organization
    "Q4438121",   # sports organization
    "Q12973014",  # sports team
    "Q476028",    # association football club
}
# never accept these as a brand match
_NOT_BRAND_TYPES = {"Q5", "Q4167410"}  # human, disambiguation page


def fetch_brand(name, qid=None):
    """Auto-discover a BRAND (Beauty / Beverages / Sports / General) via
    Wikidata: social accounts, Wikipedia page, ticker symbol.

    Unlike the film/TV path, candidates are NOT filtered to FILM_TV_TYPES --
    that filter is exactly why brand lookups used to come back empty. Returns
    keys named after the BrandDef columns so create_tfx_row can map them
    straight onto the row. Fails soft ({}). qid skips the search."""
    if not name and not qid:
        return {}
    clean = re.sub(r"\s*-\s*DAR\s*$", "", name or "", flags=re.IGNORECASE).strip()
    clean, _ = _split_disambiguator(clean)
    key = ("brand:qid:" + qid,) if qid else ("brand:" + clean.lower(),)
    if key in _CACHE:
        return dict(_CACHE[key])
    meta = {}
    try:
        skip = FILM_TV_TYPES | _GAME_TYPES | _NOT_BRAND_TYPES
        entity = brand_fb = name_fb = None
        if qid:
            entity = _entity(qid)
        for cand in ([] if qid else _search_candidates(clean, limit=8)[:6]):
            ent = _entity(cand)
            if not ent:
                continue
            claims = ent.get("claims", {})
            p31 = set(_claim_values(claims, "P31"))
            if p31 & skip:
                continue  # a film/show/game/person, not a brand
            has_social = any(p in claims for p in _SOCIAL_PROPS)
            is_brandish = bool(p31 & _BRAND_TYPES)
            lbl = (ent.get("labels", {}).get("en", {}) or {}).get("value", "")
            name_match = _norm(lbl) == _norm(clean) or any(
                _norm(a.get("value")) == _norm(clean)
                for a in ent.get("aliases", {}).get("en", []))
            if name_match and (is_brandish or has_social):
                entity = ent  # exact name + clearly a brand: take it
                break
            if brand_fb is None and is_brandish and has_social:
                brand_fb = ent  # right shape, name didn't match exactly
            if name_fb is None and name_match:
                name_fb = ent   # weakest: name-only match
        entity = entity or brand_fb or name_fb
        if entity is not None:
            claims = entity.get("claims", {})
            raw = {}
            for prop, k in PROPERTY_MAP.items():
                v = _claim_values(claims, prop)
                if v:
                    raw[k] = v[0]
            if "facebook" in raw:
                meta["facebook_page"] = ("http://www.facebook.com/"
                                         + str(raw["facebook"]).strip("/"))
            if "twitter" in raw:
                meta["twitter_handle"] = str(raw["twitter"]).lstrip("@")
            if "instagram" in raw:
                meta["instagram_user"] = str(raw["instagram"]).lower().lstrip("@")
            if "tiktok" in raw:
                meta["tiktok_user"] = str(raw["tiktok"]).lstrip("@")
            if "pinterest" in raw:
                meta["pinterest_user_username"] = str(raw["pinterest"]).strip("/")
            if "threads" in raw:
                meta["threads_page"] = _threads_value(raw["threads"])
            if "linkedin_co" in raw:
                meta["linkedin_page"] = ("http://www.linkedin.com/company/"
                                         + str(raw["linkedin_co"]).strip("/"))
            yt = None
            if raw.get("youtube_handle"):
                yt = "http://www.youtube.com/@" + str(raw["youtube_handle"]).lstrip("@")
            elif raw.get("youtube_id"):
                yt = "http://www.youtube.com/channel/" + raw["youtube_id"]
            if yt:
                meta["youtube_channel_username"] = yt
            tumblr = _claim_values(claims, "P3943")  # Tumblr username
            if tumblr:
                meta["tumblr_page"] = str(tumblr[0]).strip("/")
            ticker = _claim_values(claims, "P249")   # ticker symbol
            if ticker:
                meta["ticker_symbol"] = str(ticker[0])
            enwiki = entity.get("sitelinks", {}).get("enwiki")
            if enwiki and enwiki.get("title"):
                meta["wikipedia_page"] = ("http://en.wikipedia.org/wiki/"
                                          + enwiki["title"].replace(" ", "_"))
    except Exception as e:  # noqa: BLE001
        log.warning("fetch_brand failed for %r: %s", name, e)
    verify_socials(meta)
    _CACHE[key] = dict(meta)
    return meta


_YT_OWN_SUFFIXES = {
    "", "movie", "the movie", "film", "the film", "official", "official channel",
    "official movie", "official film", "movie official", "film official",
    "official trailer", "trailers", "uk", "us", "usa", "india", "latam",
}
#: `_norm` strips spaces, so the suffixes are compared in the same shape.
_YT_OWN_SUFFIXES_NORM = {re.sub(r"[^a-z0-9]", "", s) for s in _YT_OWN_SUFFIXES}

#: Setting YOUTUBE_OWN_CHANNEL_ALWAYS=1 runs the channel search even when
#: Wikidata already supplied a channel, which widens multi-channel coverage at
#: the cost of 100 YouTube quota units per title. Off by default: search.list is
#: the single most expensive call in this module.
YOUTUBE_OWN_CHANNEL_ALWAYS = os.getenv("YOUTUBE_OWN_CHANNEL_ALWAYS", "0").strip().lower() in (
    "1", "true", "yes", "on")


def _yt_own_channel_matches(channel_title, title):
    """True when a channel is plausibly the title's OWN channel."""
    ct, tl = _norm(channel_title), _norm(title)
    if not ct or not tl:
        return False
    if ct == tl:
        return True
    if ct.startswith(tl):
        return ct[len(tl):] in _YT_OWN_SUFFIXES_NORM
    return False


_YT_CHANNEL_DETAIL_CACHE = {}


def _yt_channel_details(channel_id):
    """snippet + statistics for a channel id, so the official-channel filter can
    see the description and the subscriber count (search.list returns neither).
    One cheap channels.list call (1 quota unit), cached for the process lifetime.
    Returns {} on any failure -- the filter then scores on the search snippet
    alone rather than losing the candidate."""
    if not channel_id or not YOUTUBE_API_KEY:
        return {}
    if channel_id in _YT_CHANNEL_DETAIL_CACHE:
        return _YT_CHANNEL_DETAIL_CACHE[channel_id]
    detail = {}
    data = _get_json(YT_CHANNELS, {"part": "snippet,statistics,status",
                                   "id": channel_id, "key": YOUTUBE_API_KEY})
    for item in (data or {}).get("items", []) or []:
        snip = item.get("snippet", {}) or {}
        stats = item.get("statistics", {}) or {}
        subs = stats.get("subscriberCount")
        try:
            subs = int(subs) if subs is not None else 0
        except (TypeError, ValueError):
            subs = 0
        detail = {
            "channel_id": channel_id,
            "title": snip.get("title") or "",
            "description": snip.get("description") or "",
            "custom_url": snip.get("customUrl") or "",
            "subscriber_count": subs,
            "hidden_subscriber_count": bool(stats.get("hiddenSubscriberCount")),
        }
        break
    _YT_CHANNEL_DETAIL_CACHE[channel_id] = detail
    return detail


def _yt_channel_is_official(channel_id, snippet, title):
    """True when a name-matching channel also looks like the title's OFFICIAL
    channel rather than a fan / clips / reaction channel.

    Delegates the scoring to youtube_validator.YouTubeChannelValidator. Fails
    OPEN in two cases, so the filter can never silently empty the column:
      * YOUTUBE_OFFICIAL_ONLY is switched off, or
      * youtube_validator.py is not deployed / raised.
    """
    if not YOUTUBE_OFFICIAL_ONLY or _YT_VALIDATOR is None:
        return True
    snippet = snippet or {}
    channel = {
        "channel_id": channel_id,
        "title": snippet.get("title") or "",
        "description": snippet.get("description") or "",
        "url": "http://www.youtube.com/channel/" + str(channel_id),
        "subscriber_count": 0,
        "is_verified": False,
    }
    detail = _yt_channel_details(channel_id)
    if detail:
        channel["title"] = detail.get("title") or channel["title"]
        channel["description"] = detail.get("description") or channel["description"]
        channel["custom_url"] = detail.get("custom_url") or ""
        channel["subscriber_count"] = detail.get("subscriber_count") or 0
    try:
        return bool(_YT_VALIDATOR.is_official(channel, title=title))
    except Exception as e:  # noqa: BLE001
        log.warning("youtube_validator failed for %s (%s) - keeping the channel",
                    channel_id, e)
        return True


def youtube_channel(title, limit=5):
    """The title's OWN YouTube channel(s) via the YouTube Data API (optional key).

    Most movies have no channel of their own - trailers live on the
    distributor's or the production company's channel - but some do, and a few
    run more than one (a franchise or regional channel alongside the main one).
    Every verified match is returned, newline separated, so the ingest template
    can carry them all in a single ``youtube_channel_username`` cell, one per
    row.

    A hit is only trusted when BOTH checks pass:
      1. the channel is NAMED like the title (optionally plus a suffix such as
         "Movie" or "Official"), so a same-named band, artist or topic channel
         is not picked up; and
      2. (v3.1) it clears the OFFICIAL-channel score in youtube_validator --
         verification badge / official wording / subscriber scale, with fan,
         clips, reaction, tribute and parody channels disqualified outright.
    Set YOUTUBE_OFFICIAL_ONLY=0 to skip check 2.
    """
    if not YOUTUBE_API_KEY or not title:
        return {}
    data = _get_json(YT_SEARCH, {"part": "snippet", "type": "channel",
                                 "maxResults": max(1, min(int(limit), 10)),
                                 "q": title, "key": YOUTUBE_API_KEY})
    urls = []
    for item in (data or {}).get("items", []) or []:
        snip = item.get("snippet", {}) or {}
        cid = snip.get("channelId") or (item.get("id", {}) or {}).get("channelId")
        if not cid or not _yt_own_channel_matches(snip.get("title"), title):
            continue
        if not _yt_channel_is_official(cid, snip, title):
            log.info("youtube_channel: dropped %r (%s) for %r - not an official channel",
                     snip.get("title"), cid, title)
            continue
        url = "http://www.youtube.com/channel/" + cid
        if url not in urls:
            urls.append(url)
    return {"youtube_own_channel": "\n".join(urls)} if urls else {}


# ---------------- merge / entry ----------------
# ======================= cross-source verification (Sep 2026) ==============
# Stakeholder feedback on 'The Rescue' (2027, Paramount):
#   * release scale came from Box Office Mojo alone and said Limited, while
#     Rotten Tomatoes and the distributor show Wide  -> release_scale is now a
#     consensus of RT, Metacritic, the distributor/official site, BOM and TMDB
#   * RT / Metacritic pointed at a same-named title from another year -> every
#     RT / MC page is now opened and its release year compared to the title's
#   * no social handles were found although the studio lists them on the
#     trailer ('#TheRescueMovie / Instagram: instagram.com/therescuemovie ...')
#     -> _discover_socials() reads the trailer descriptions, IMDb 'Official
#     sites' and the official homepage, then probes the same handle on any
#     platform still missing.
VERIFY_PAGE_CONTENT = os.getenv("VERIFY_PAGE_CONTENT", "1").strip().lower() \
    not in ("0", "false", "no", "off")
SOCIAL_DISCOVERY = os.getenv("SOCIAL_DISCOVERY", "1").strip().lower() \
    not in ("0", "false", "no", "off")
SOCIAL_GUESSING = os.getenv("SOCIAL_GUESSING", "1").strip().lower() \
    not in ("0", "false", "no", "off")
try:
    MAX_SOCIAL_PROBES = max(0, int(os.getenv("MAX_SOCIAL_PROBES", "3")))
except ValueError:
    MAX_SOCIAL_PROBES = 3

_PAGE_CACHE = {}
_PAGE_LOCK = threading.Lock()

try:
    PARALLEL_SOURCES = max(1, int(os.getenv("PARALLEL_SOURCES", "6")))
except ValueError:
    PARALLEL_SOURCES = 6


def _parallel_calls(calls, defaults=None):
    """Run independent lookups concurrently: {name: (fn, args, kwargs) | None}
    -> {name: result}. A failing / skipped call yields defaults[name]; results
    are identical to calling each one in turn, only faster."""
    defaults = defaults or {}
    jobs = {k: v for k, v in calls.items() if v}
    out = {k: defaults.get(k) for k in calls}
    if not jobs:
        return out
    if PARALLEL_SOURCES == 1 or len(jobs) == 1:
        for k, (fn, a, kw) in jobs.items():
            try:
                out[k] = fn(*a, **kw)
            except Exception as e:  # noqa: BLE001
                log.warning("lookup %s failed: %s", k, e)
        return out
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=min(PARALLEL_SOURCES, len(jobs))) as ex:
        futs = {k: ex.submit(fn, *a, **kw) for k, (fn, a, kw) in jobs.items()}
        for k, f in futs.items():
            try:
                out[k] = f.result()
            except Exception as e:  # noqa: BLE001
                log.warning("lookup %s failed: %s", k, e)
    return out


def _fetch(url, params=None, headers=None):
    """(status, text) with the polite session; (None, '') on network failure."""
    if _SESSION is None or not url:
        return None, ""
    try:
        # ONE attempt under the per-host cap -- these are best-effort reads
        # (account pages, trailer pages). The polite 4x retry/backoff used for
        # the core APIs turned a single login-walled site into ~30 s per title.
        if _MG is not None:
            _MG.wait_for_headroom()
        with _host_sem(url), _INFLIGHT:
            r = _SESSION.get(url, params=params, headers=headers or HTML_HEADERS,
                             timeout=VALIDATE_TIMEOUT, allow_redirects=True)
        return r.status_code, (r.text or "")
    except Exception as e:  # noqa: BLE001
        log.info("fetch failed (%s): %s", url, e)
        return None, ""


# MEMORY (Sep 2026 fix): full HTML pages (Rotten Tomatoes / Metacritic pages
# are ~1 MB each) used to be kept for the life of the process. A few hundred
# titles filled the 512 MB instance, Render restarted it, and the running job
# vanished ("Unknown or expired job"). Raw HTML is now held in a SMALL LRU
# only; what is kept long-term is the few fields parsed out of each page.
try:
    PAGE_CACHE_MAX = max(0, int(os.getenv("PAGE_CACHE_MAX", "24")))
except ValueError:
    PAGE_CACHE_MAX = 24
_INFO_CACHE = {}
_INFO_CACHE_MAX = 5000


def _page(url):
    """HTML of a page ('' when unavailable). Raw pages are cached in a small
    LRU (PAGE_CACHE_MAX) so memory stays flat however many titles run."""
    if not (VALIDATE_URLS and VERIFY_PAGE_CONTENT and url):
        return ""
    u = str(url).replace("http://", "https://")
    with _PAGE_LOCK:
        if u in _PAGE_CACHE:
            html = _PAGE_CACHE.pop(u)
            _PAGE_CACHE[u] = html            # move to the newest end
            return html
    status, text = _fetch(u)
    html = text if status == 200 else ""
    if PAGE_CACHE_MAX:
        with _PAGE_LOCK:
            _PAGE_CACHE[u] = html
            while len(_PAGE_CACHE) > PAGE_CACHE_MAX:
                _PAGE_CACHE.pop(next(iter(_PAGE_CACHE)))
    return html


def _parsed(kind, url, parse):
    """Small parsed facts about a page, cached long-term (a few hundred bytes
    per page instead of the page itself)."""
    if not url:
        return {}
    key = (kind, str(url).replace("http://", "https://"))
    with _PAGE_LOCK:
        if key in _INFO_CACHE:
            return dict(_INFO_CACHE[key])
    info = parse(_page(url)) or {}
    if info:
        with _PAGE_LOCK:
            if len(_INFO_CACHE) >= _INFO_CACHE_MAX:
                _INFO_CACHE.clear()
            _INFO_CACHE[key] = dict(info)
    return info


def rt_info(url):
    return _parsed("rt", url, SP.parse_rottentomatoes) if (SP and url) else {}


def mc_info(url):
    return _parsed("mc", url, SP.parse_metacritic) if (SP and url) else {}


def _home_parse(html):
    if not html:
        return {}
    return {"scale": SP.parse_official_site_scale(html),
            "links": SP.extract_social_links(html),
            "hashtags": SP.extract_hashtags(SP.page_text(html))[:5]}


def home_info(url):
    """Wide/Limited wording, social links and hashtags of an official site."""
    return _parsed("home", url, _home_parse) if (SP and url) else {}


def _slug_ok_for_year(url, slug, year, kind, notes=None):
    """A GENERATED RT / Metacritic slug is accepted only when it fits the
    release year. A year-suffixed slug carries its own proof; a bare slug
    (usually the oldest same-named title -- /m/falling is the 2020 film) whose
    page year cannot be read is kept as the best match but FLAGGED for review."""
    if not year or re.search(r"[-_](?:19|20)\d{2}$", slug or ""):
        return not _page_year_conflict(url, year, kind)
    conflict = _page_year_conflict(url, year, kind)
    if conflict is None and notes is not None:
        # best match kept, but flagged (stated rule) -- never silently shipped
        _note(notes, "%s %s could not be confirmed as the %s title -- verify it "
                     "is the right year's page." % (
                         "Rotten Tomatoes" if kind == "rt" else "Metacritic", url, year))
    return not conflict


def _page_year_conflict(url, year, kind):
    """True when the RT / MC page at `url` is dated to a different year than
    the title's (a same-named title). False/None when it fits or can't tell."""
    if not (year and url and SP):
        return None
    info = rt_info(url) if kind == "rt" else mc_info(url)
    py = info.get("year")
    if not py:
        return None
    return abs(int(py) - int(year)) > IMDB_YEAR_TOLERANCE


def _same_studio(a, b):
    try:
        import network_resolver as NR
        ca, cb = NR._core(a), NR._core(b)
    except Exception:  # noqa: BLE001
        ca, cb = _norm(a), _norm(b)
    return bool(ca and cb) and (ca == cb or ca.startswith(cb) or cb.startswith(ca))


def _cross_check(meta, is_movie, year, notes):
    """Confirm network + Wide/Limited against Rotten Tomatoes, Metacritic and
    the distributor / official site instead of trusting one source."""
    homes = [h for h in (meta.get("_homepage"), meta.get("_homepage_imdb")) if h][:2]
    # read every page this check needs, all at once
    got = _parallel_calls({
        "rt": (rt_info, (meta.get("rottentomatoes"),), {}) if is_movie and meta.get("rottentomatoes") else None,
        "mc": (mc_info, (meta.get("metacritic"),), {}) if meta.get("metacritic") else None,
        **{("home", h): (home_info, (h,), {}) for h in homes},
    }, defaults={"rt": {}, "mc": {}})
    rt = got.get("rt") or {}
    mc = got.get("mc") or {}
    # -- network ----------------------------------------------------------
    rt_dist = rt.get("distributor") or ""
    mc_dist = mc.get("distributor") or ""
    if is_movie:
        if not meta.get("network") and (rt_dist or mc_dist):
            meta["network"] = rt_dist or mc_dist
            meta["_network_source"] = "Rotten Tomatoes" if rt_dist else "Metacritic"
        elif meta.get("network"):
            for label, d in (("Rotten Tomatoes", rt_dist), ("Metacritic", mc_dist)):
                if d and not _same_studio(meta["network"], d):
                    _note(notes, "Network: %r was found but %s lists the distributor as "
                                 "%r -- verify." % (meta["network"], label, d))
    # -- release date gap-fill ---------------------------------------------
    if not meta.get("released_on"):
        for d in (rt.get("release_date"), mc.get("release_date")):
            if d:
                meta["released_on"] = d
                break
    # -- Wide / Limited (movies) ----------------------------------------------
    if is_movie and SP is not None:
        homes = [h for h in (meta.get("_homepage"), meta.get("_homepage_imdb")) if h]
        dist_scale = ""
        for h in homes[:2]:
            dist_scale = (got.get(("home", h)) or home_info(h) or {}).get("scale", "")
            if dist_scale:
                break
        votes = {
            "rottentomatoes": rt.get("scale", ""),
            "metacritic": mc.get("scale", ""),
            "distributor": dist_scale,
            "boxofficemojo": meta.get("release_scale", ""),
            "tmdb": SP.tmdb_us_scale(meta.get("_us_release_types")),
        }
        scale, conflict = SP.release_scale_consensus(votes)
        if scale:
            meta["release_scale"] = scale
            meta["release_scale_sources"] = ", ".join(
                "%s=%s" % (k, v) for k, v in votes.items() if v)
        if conflict:
            _note(notes, conflict)
    return meta


# ---------------- social accounts from the studio's own material ----------
_SOCIAL_FIELD = {"instagram": "instagram_user", "facebook": "facebook_page",
                 "twitter": "twitter_handle", "tiktok": "tiktok_user"}
_SOCIAL_LABEL = {"instagram": "Instagram", "facebook": "Facebook",
                 "twitter": "X/Twitter", "tiktok": "TikTok"}


def _social_value(plat, handle):
    h = str(handle or "").strip().lstrip("@").strip("/")
    if plat == "facebook":
        return "http://www.facebook.com/" + h
    return h


def _existing_handle(meta, plat):
    v = str(meta.get(_SOCIAL_FIELD[plat]) or "").strip()
    if not v:
        return ""
    if plat == "facebook":
        v = re.sub(r"^https?://(?:www\.|m\.)?facebook\.com/", "", v, flags=re.I)
    return v.strip("/").lstrip("@").split("?")[0]


def youtube_descriptions(video_ids):
    """[(video_id, title, description)] for YouTube videos (API when a key
    is configured, the public watch page otherwise)."""
    ids = [v for v in (video_ids or []) if v][:4]
    if not ids:
        return []
    out = []
    if YOUTUBE_API_KEY:
        data = _get_json("https://www.googleapis.com/youtube/v3/videos",
                         {"part": "snippet", "id": ",".join(ids), "key": YOUTUBE_API_KEY})
        for it in (data or {}).get("items") or []:
            sn = it.get("snippet") or {}
            out.append((it.get("id"), sn.get("title") or "", sn.get("description") or ""))
        if out:
            return out
    if SP is None:
        return out
    pages = _parallel_calls(
        {vid: (_fetch, ("https://www.youtube.com/watch",), {"params": {"v": vid}}) for vid in ids},
        defaults={vid: (None, "") for vid in ids})
    for vid in ids:
        status, html = pages.get(vid) or (None, "")
        if status == 200 and html:
            t = re.search(r"<title>(.*?)</title>", html, re.S)
            out.append((vid, (t.group(1) if t else ""), SP.youtube_description_from_watch_html(html)))
    return out


def youtube_trailer_ids(title, year=None, limit=3):
    """Official-trailer video ids from a YouTube search, used when TMDB lists
    no trailer (common for upcoming titles)."""
    q = "%s %s official trailer" % (title, year or "")
    ids = []
    if YOUTUBE_API_KEY:
        data = _get_json(YT_SEARCH, {"part": "snippet", "q": q.strip(), "type": "video",
                                     "maxResults": 8, "key": YOUTUBE_API_KEY})
        for it in (data or {}).get("items") or []:
            vt = (it.get("snippet") or {}).get("title") or ""
            vid = (it.get("id") or {}).get("videoId")
            if vid and SP and SP.is_trailer_for(vt, title) and re.search(r"official", vt, re.I):
                ids.append(vid)
        return ids[:limit]
    if SP is None:
        return ids
    status, html = _fetch("https://www.youtube.com/results", params={"search_query": q.strip()})
    if status == 200:
        for vid, vt in SP.youtube_search_results(html, limit=8):
            # search results include fan 'first look' uploads: official only
            if SP.is_trailer_for(vt, title) and re.search(r"official", vt, re.I):
                ids.append(vid)
    return ids[:limit]


_PROBE_CACHE = {}


def probe_handle(plat, handle):
    """Cached wrapper -- the same handle is probed once per process."""
    h = str(handle or "").strip().lstrip("@")
    if plat == "facebook":  # a full page URL and its bare name are one page
        h = re.sub(r"^https?://(?:www\.|m\.)?facebook\.com/", "", h, flags=re.I)
        h = h.split("?")[0].strip("/")
    key = (plat, h.lower())
    if key in _PROBE_CACHE:
        return _PROBE_CACHE[key]
    res = _probe_handle(plat, handle)
    _PROBE_CACHE[key] = res
    return res


# Optional Facebook Graph credentials. With them, Facebook existence is decided
# by the Graph API (a removed, unpublished, age- or country-restricted page
# answers with an error), which is the only check Facebook does not wall off
# for a datacenter IP. Without them the keyless page probe below is used.
FB_ACCESS_TOKEN = (os.getenv("FB_ACCESS_TOKEN") or "").strip() or (
    ("%s|%s" % (os.getenv("FB_APP_ID", "").strip(), os.getenv("FB_APP_SECRET", "").strip()))
    if os.getenv("FB_APP_ID") and os.getenv("FB_APP_SECRET") else "")
FB_GRAPH = "https://graph.facebook.com/v19.0/"

# Text Facebook serves (with HTTP 200) for a page that is gone or restricted.
_FB_UNAVAILABLE_RE = re.compile(
    r"this content isn.t available|this page isn.t available|content isn.t available"
    r" right now|the link you followed may be broken|page may have been removed|"
    r"isn.t available in your country|restricted to people|content_unavailable|"
    r"page not found", re.I)
_FB_GENERIC_TITLE_RE = re.compile(r"^(facebook|log in|log into|error|page not found|"
                                  r"content not found|this content isn)", re.I)
# Browser UA gets the login wall; Facebook's own crawler UA gets the public
# page's og: tags (and the 'not available' page for a gone / restricted one).
_FB_CRAWLER_HEADERS = {"User-Agent": "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)",
                       "Accept-Language": "en-US,en;q=0.9"}
_IG_API_HEADERS = {"User-Agent": HTML_HEADERS.get("User-Agent", "Mozilla/5.0"),
                   "x-ig-app-id": "936619743392459", "Accept": "application/json"}


# The page's own category tag ("Film", "TV Show", "Video Game" under the page
# name). It is what tells the title's official page from a same-named band,
# fan page, person or business. Graph API gives it reliably; Facebook's page
# HTML only carries it as "category_name" for some viewers, so it may be blank.
_FB_CATEGORY = {}
_FB_ALLOWED_CATEGORIES = {
    "movie": {"movie", "movies", "film", "films"},
    "tv": {"tv show", "tv shows", "tv programme", "tv program", "tv series",
           "television show", "television programme", "tv & movies", "show"},
    "game": {"video game", "video games", "games/toys", "game"},
}
# Media-ish tags some official title pages carry: kept, but flagged to verify.
_FB_SOFT_CATEGORIES = {"media", "entertainment", "entertainment website",
                       "media/news company", "fictional character", "movie character",
                       "tv/movie award", "digital creator"}
_FB_KIND_LABEL = {"movie": "Film/Movie", "tv": "TV Show", "game": "Video Game"}


def _fb_category_from_html(html, page_name):
    """The category_name that sits next to THIS page's name in the embedded
    JSON (other pages' categories appear on the same HTML, so an unanchored
    first match is not trusted)."""
    if not (html and page_name):
        return ""
    name = re.escape(json.dumps(page_name)[1:-1])
    m = (re.search(r'"category_name"\s*:\s*"([^"]{1,60})"\s*,\s*"name"\s*:\s*"%s"' % name, html)
         or re.search(r'"name"\s*:\s*"%s"\s*,\s*"category_name"\s*:\s*"([^"]{1,60})"' % name, html))
    return m.group(1) if m else ""


def facebook_category(page):
    """Category tag(s) of a Facebook page, [] when unknown."""
    h = re.sub(r"^https?://(?:www\.|m\.)?facebook\.com/", "", str(page or ""), flags=re.I)
    h = h.split("?")[0].strip("/").lstrip("@")
    if not h:
        return []
    probe_handle("facebook", h)
    return list(_FB_CATEGORY.get(h.lower()) or [])


def facebook_category_verdict(categories, kind):
    """'ok' | 'soft' | 'wrong' | '' (unknown) for a page's categories."""
    cats = [str(c).strip().lower() for c in (categories or []) if c]
    if not (cats and kind in _FB_ALLOWED_CATEGORIES):
        return ""
    if any(c in _FB_ALLOWED_CATEGORIES[kind] for c in cats):
        return "ok"
    if any(c in _FB_SOFT_CATEGORIES for c in cats):
        return "soft"
    return "wrong"


def _probe_facebook(h):
    if FB_ACCESS_TOKEN:
        status, text = _fetch(FB_GRAPH + urllib.parse.quote(h, safe="."),
                              params={"fields": "name,link,is_published,category,category_list",
                                      "access_token": FB_ACCESS_TOKEN},
                              headers=HEADERS)
        try:
            data = json.loads(text or "{}")
        except Exception:  # noqa: BLE001
            data = {}
        if status == 200 and data.get("name"):
            if data.get("is_published") is False:
                return False, ""
            cats = [data.get("category")] + [c.get("name") for c in (data.get("category_list") or [])
                                             if isinstance(c, dict)]
            _FB_CATEGORY[h.lower()] = [c for c in cats if c]
            return True, str(data["name"])
        err = (data.get("error") or {}) if isinstance(data, dict) else {}
        # Only 803 ("no such alias") is a definitive "page does not exist".
        # Code 100 / 10 are also returned when the app simply lacks Meta's
        # "Page Public Content Access" feature, so they must NOT blank a page:
        # they, bad tokens (190) and throttling fall through to the keyless probe.
        if err.get("code") == 803:
            return False, ""
        # token problem / throttled -> fall through to the keyless probe
    for headers in (_FB_CRAWLER_HEADERS, None):
        status, text = _fetch("https://www.facebook.com/%s" % h, headers=headers)
        if status in (404, 410):
            return False, ""
        if status != 200 or not text:
            continue
        m = re.search(r'property="og:title"\s+content="([^"]*)"', text)
        t = (SP.page_text(m.group(1)) if SP else m.group(1)).strip() if m else ""
        if t and not _FB_GENERIC_TITLE_RE.search(t):
            cat = _fb_category_from_html(text, t)
            if cat and h.lower() not in _FB_CATEGORY:
                _FB_CATEGORY[h.lower()] = [cat]
            return True, t
        if _FB_UNAVAILABLE_RE.search(text[:200000]):
            return False, ""
    return None, ""


def _probe_instagram(h):
    status, text = _fetch("https://www.instagram.com/api/v1/users/web_profile_info/",
                          params={"username": h}, headers=_IG_API_HEADERS)
    if status == 404:
        return False, ""
    if status == 200:
        try:
            user = ((json.loads(text or "{}") or {}).get("data") or {}).get("user")
        except Exception:  # noqa: BLE001
            user = None
        if user is None and text and '"user":null' in text.replace(" ", ""):
            return False, ""
        if isinstance(user, dict):
            if user.get("is_private"):
                return False, ""  # a private account is not a usable brand handle
            return True, str(user.get("full_name") or user.get("username") or h)
    status, text = _fetch("https://www.instagram.com/%s/" % h)
    if status in (404, 410):
        return False, ""
    if re.search(r"Sorry, this page isn.t available|The link you followed may be broken",
                 text or "", re.I):
        return False, ""
    m = re.search(r'property="og:title"\s+content="([^"]*)"', text or "")
    if m:
        t = SP.page_text(m.group(1)) if SP else m.group(1)
        if ("@" + h).lower() in t.lower():
            return True, t.split("(@")[0].strip()
    return None, ""


def _probe_handle(plat, handle):
    """(exists, display_name) for a handle on a platform, keyless.
    exists: True (the account page answered as that account), False (a
    definitive 'no such account' OR a page that is removed, suspended,
    private or restricted -- i.e. not a usable public profile), None (login
    wall / throttled -- unknown)."""
    h = str(handle or "").strip().lstrip("@")
    if plat == "facebook":
        h = re.sub(r"^https?://(?:www\.|m\.)?facebook\.com/", "", h, flags=re.I)
        h = h.split("?")[0].strip("/")
    if not h:
        return False, ""
    try:
        if plat == "twitter":
            status, text = _fetch("https://publish.twitter.com/oembed",
                                  params={"url": "https://twitter.com/" + h})
            if status in (404, 403, 410):  # 403 = suspended / protected
                return False, ""
            if status == 200:
                try:
                    return True, str((json.loads(text) or {}).get("author_name") or "")
                except Exception:  # noqa: BLE001
                    return None, ""
            return None, ""
        if plat == "instagram":
            return _probe_instagram(h)
        if plat == "tiktok":
            status, text = _fetch("https://www.tiktok.com/@%s" % h)
            if status in (404, 410):
                return False, ""
            if re.search(r'"statusCode"\s*:\s*(?:10221|10202|10222)|Couldn.t find this account',
                         text or ""):
                return False, ""
            if re.search(r'"uniqueId"\s*:\s*"%s"' % re.escape(h), text or "", re.I):
                if re.search(r'"privateAccount"\s*:\s*true', text or ""):
                    return False, ""
                n = re.search(r'"nickname"\s*:\s*"((?:[^"\\]|\\.)*)"', text)
                return True, (n.group(1) if n else "")
            return None, ""
        if plat == "facebook":
            return _probe_facebook(h)
        if plat == "threads":
            return _probe_threads(h)
        if plat == "youtube":
            return _probe_youtube(h)
    except Exception as e:  # noqa: BLE001
        log.info("probe %s %s failed: %s", plat, h, e)
    return None, ""


def _name_fits(display_name, title):
    dn = _norm(display_name)
    return bool(dn) and any(k in dn for k in (SP.title_keys(title) if SP else {_norm(title)})
                            if len(k) >= 3)


def _discover_socials(meta, title, year, notes, network=""):
    """Studio-material discovery (below), then the Dec 2026 extras: the title's
    Threads account and any own YouTube channel the studio lists."""
    meta = _discover_socials_core(meta, title, year, notes, network=network)
    if SOCIAL_ENRICH_V4:
        try:
            _discover_extras(meta, title, notes, kind="title", year=year,
                             yt_key="youtube_own_channel", scheme="http")
        except Exception as e:  # noqa: BLE001
            log.warning("extra social discovery failed for %r: %s", title, e)
    return meta


def _discover_socials_core(meta, title, year, notes, network=""):
    """Fill / correct the title's social handles from the studio's OWN
    material, then probe the same handle on any platform still missing."""
    if not (SP and SOCIAL_DISCOVERY and title):
        return meta
    exclude = []
    if network:
        exclude.append(network)
    found, hashtags = {}, []

    extra = meta.setdefault("_social_extra", {})

    def take(links, source):
        for plat, h in SP.pick_title_handles(links, title, year, exclude=exclude).items():
            if plat in _SOCIAL_FIELD:
                found.setdefault(plat, (h, source))
            elif plat in ("threads", "youtube"):
                # Dec 2026: these were extracted and then thrown away
                extra.setdefault(plat, [])
                if (h, source) not in extra[plat]:
                    extra[plat].append((h, source))

    # 1) IMDb 'Official sites'
    take(meta.get("_imdb_socials") or {}, "IMDb official sites")
    # 2) official trailer / teaser descriptions (TMDB's list, else a search)
    vids = list(meta.get("_trailer_keys") or [])
    if VALIDATE_URLS and len(found) < len(_SOCIAL_FIELD):
        if not vids:
            vids = youtube_trailer_ids(title, year)
        for vid, vt, desc in youtube_descriptions(vids):
            take(SP.extract_social_links(desc), "official trailer")
            hashtags += [t for t in SP.extract_hashtags(desc) if t not in hashtags]
    # 3) official homepage(s)
    if VALIDATE_URLS and len(found) < len(_SOCIAL_FIELD):
        for home in [h for h in (meta.get("_homepage"), meta.get("_homepage_imdb")) if h][:2]:
            info = home_info(home)
            if info:
                take(info.get("links") or {}, "official site")
                hashtags += [t for t in info.get("hashtags") or [] if t not in hashtags]

    src = meta.setdefault("_social_src", {})
    for plat, (h, source) in found.items():
        field = _SOCIAL_FIELD[plat]
        cur = _existing_handle(meta, plat)
        if not cur:
            meta[field] = _social_value(plat, h)
            src[plat] = source
        elif _norm(cur) != _norm(h):
            # A curated handle (Wikidata / TMDB) is only overwritten when the
            # studio-listed one is CONFIRMED to be a live public account, or
            # the curated one is confirmed dead. Before Sep 2026 a same-named
            # franchise / network handle scraped from a trailer description
            # silently replaced a correct Wikidata handle.
            new_ok = probe_handle(plat, h)[0] if VALIDATE_URLS else None
            cur_ok = probe_handle(plat, cur)[0] if VALIDATE_URLS else None
            if new_ok is True or (cur_ok is False and new_ok is not False):
                _note(notes, "Social handles: %s %r replaced by %r listed on the %s "
                             "-- verify." % (_SOCIAL_LABEL[plat], cur, h, source))
                meta[field] = _social_value(plat, h)
                src[plat] = source
            else:
                _note(notes, "Social handles: the %s lists %s %r, but %r (from "
                             "Wikidata/TMDB) was kept -- check which is the title's "
                             "account." % (source, _SOCIAL_LABEL[plat], h, cur))

    # 4) platforms still missing -> probe the handle the studio uses elsewhere
    missing = [p for p in _SOCIAL_FIELD if not _existing_handle(meta, p)]
    if not (missing and SOCIAL_GUESSING and VALIDATE_URLS):
        return meta
    known = [_existing_handle(meta, p) for p in _SOCIAL_FIELD]
    known = [k for k in known if k and SP.handle_matches_title(k, title, year)]
    guesses = SP.handle_guesses(title, year, known=known, hashtags=hashtags)
    # Speed: a handle the title already uses elsewhere (or its hashtag) is the
    # only thing worth probing when we have one; bare naming-pattern guesses
    # are tried only when nothing is known at all, and only the top two.
    strong = [g for g in guesses if g[1] == "strong"]
    guesses = (strong or guesses[:2])[:MAX_SOCIAL_PROBES]
    # every (platform, handle) probe runs concurrently
    results = _parallel_calls(
        {(plat, h): (probe_handle, (plat, h), {}) for plat in missing for h, _s in guesses},
        defaults={(plat, h): (None, "") for plat in missing for h, _s in guesses})
    for plat in missing:
        for h, strength in guesses:
            exists, name = results.get((plat, h)) or (None, "")
            # A GUESSED handle ships only when the account was confirmed to
            # exist and be public. Accepting an unopenable page (exists None)
            # is what put non-existent / restricted Facebook pages on rows:
            # Facebook login-walls every request from the server, so every
            # guess looked 'unknown' and was accepted.
            accept = exists is True and (strength == "strong" or _name_fits(name, title))
            if not accept:
                continue
            meta[_SOCIAL_FIELD[plat]] = _social_value(plat, h)
            src[plat] = "guess"
            _note(notes, "Social handles: %s %r was not listed by any source; it "
                         "matches the title's handle on other platforms -- verify."
                  % (_SOCIAL_LABEL[plat], h))
            break
    return meta


# ============== SOCIAL ENRICHMENT v4 (Dec 2026) ==============================
# Gaps closed, all with free / keyless sources:
#   * threads_page was never filled on ANY category. Sources now: Wikidata
#     P11892, Threads links on IMDb official sites / trailer descriptions /
#     official websites, and the Instagram username -- a Threads profile is
#     created FROM an Instagram account and always carries the same username,
#     so the Instagram handle is probed on Threads and kept only when the
#     profile is confirmed to exist.
#   * TMDB's tiktok_id / youtube_id were ignored (movies, TV and people).
#   * Talent socials came from Wikidata alone: now also TMDB's person record
#     (keyed by the verified nm id), the person's official website, and the
#     same handle confirmed on the platforms still missing.
#   * Video Game socials came from Wikidata alone: now also the game's official
#     website and the same cross-platform confirmation.
#   * The Wikidata item is found by its exact IMDb id (haswbstatement P345)
#     before any title text search -- for movies, TV, talent and games.
# Everything here is GAP-FILL: it never replaces a value an earlier source
# supplied, and a handle that was not curated ships only once its profile is
# confirmed live. SOCIAL_ENRICH_V4=0 switches all of it off without a deploy.
SOCIAL_ENRICH_V4 = os.getenv("SOCIAL_ENRICH_V4", "1").strip().lower() \
    not in ("0", "false", "no", "off")
THREADS_FROM_INSTAGRAM = os.getenv("THREADS_FROM_INSTAGRAM", "1").strip().lower() \
    not in ("0", "false", "no", "off")
THREADS_URL = "https://www.threads.com/@%s"

_THREADS_RE = re.compile(r"threads\.(?:net|com)/@?([A-Za-z0-9_.]{1,30})", re.I)


def _threads_value(v):
    """Threads username, the same bare form as instagram_user / tiktok_user."""
    s = str(v or "").strip()
    m = _THREADS_RE.search(s)
    if m:
        s = m.group(1)
    return s.strip("/").lstrip("@").split("?")[0].lower()


def _probe_threads(h):
    """(exists, display_name). Threads serves the public profile's og:title
    ('Name (@user) - Threads') to logged-out visitors."""
    h = _threads_value(h)
    if not h:
        return False, ""
    # A datacenter IP gets the login shell for EVERY profile with a browser
    # UA (seen live on Render, Dec 2026); Meta's own link-preview crawler UA
    # is served the public profile's og: tags -- the same trick the Facebook
    # probe uses. The browser UA is the fallback.
    for headers in (_FB_CRAWLER_HEADERS, None):
        status, text = _fetch(THREADS_URL % h, headers=headers)
        if status in (404, 410):
            return False, ""
        if status != 200 or not text:
            continue
        m = re.search(r'property="og:title"\s+content="([^"]*)"', text) \
            or re.search(r"<title>([^<]*)</title>", text)
        t = (SP.page_text(m.group(1)) if SP else m.group(1)) if m else ""
        if ("(@%s)" % h).lower() in t.lower():
            return True, t.split("(@")[0].strip()
        if re.search(r"Sorry, this page isn.t available|profile isn.t available", text, re.I):
            return False, ""
    return None, ""


def _yt_path(v):
    """'@name' | 'channel/UC...' | 'c/name' | 'user/name' from any YouTube value."""
    s = str(v or "").strip()
    s = re.sub(r"^https?://", "", s, flags=re.I)
    s = re.sub(r"^(?:www\.|m\.)?youtube\.com/", "", s, flags=re.I)
    s = s.split("?")[0].split("#")[0].strip("/")
    if not s:
        return ""
    if re.match(r"^(channel|c|user)/", s, re.I):
        return "/".join(s.split("/")[:2])
    if re.match(r"^UC[A-Za-z0-9_\-]{22}$", s):
        return "channel/" + s
    return "@" + s.split("/")[0].lstrip("@")


def _yt_url(v, scheme="https"):
    p = _yt_path(v)
    return ("%s://www.youtube.com/%s" % (scheme, p)) if p else ""


def _probe_youtube(h):
    """(exists, channel_name) for a YouTube channel path, keyless."""
    p = _yt_path(h)
    if not p:
        return False, ""
    status, text = _fetch("https://www.youtube.com/" + p)
    if status in (404, 410):
        return False, ""
    if status != 200 or not text:
        return None, ""
    if not re.search(r'"(?:channelId|externalId)"\s*:\s*"UC', text):
        return None, ""
    m = re.search(r'property="og:title"\s+content="([^"]*)"', text)
    return True, ((SP.page_text(m.group(1)) if SP else m.group(1)) if m else "")


def _yt_lines(meta, key):
    return [u.strip() for u in str(meta.get(key) or "").splitlines() if u.strip()]


def _add_youtube(meta, url, key, single=False):
    """Append a channel to the row's YouTube cell unless already there.
    single=True (talent): only fill an empty cell."""
    if not url:
        return False
    have = _yt_lines(meta, key)
    if single and have:
        return False
    norm = {_yt_path(u).lower() for u in have}
    if _yt_path(url).lower() in norm:
        return False
    meta[key] = "\n".join(have + [url])
    return True


def wikidata_qid_by_external_id(prop, value):
    """QID of the Wikidata item whose `prop` equals `value` exactly (P345 =
    IMDb tt/nm id), or None. Exact-id matching cannot pick a same-named
    remake, band or namesake the way a title text search can."""
    v = str(value or "").strip()
    if not v:
        return None
    data = _get_json(WIKIDATA_API, {"action": "query", "list": "search",
                                    "srsearch": "haswbstatement:%s=%s" % (prop, v),
                                    "srlimit": 2, "srnamespace": 0, "format": "json"})
    hits = [str(h.get("title", "")) for h in
            (((data or {}).get("query", {}) or {}).get("search", []) or [])]
    hits = [h for h in hits if h.startswith("Q")]
    # two items claiming the same id is a Wikidata conflict: trust neither
    return hits[0] if len(hits) == 1 else None


def entity_socials(entity, scheme="https"):
    """Social / reference fields straight off a Wikidata entity."""
    if not entity:
        return {}
    claims = entity.get("claims", {}) or {}
    raw = {}
    for prop, k in PROPERTY_MAP.items():
        v = _claim_values(claims, prop)
        if v:
            raw[k] = v[0]
    out = {}
    if raw.get("twitter"):
        out["twitter_handle"] = str(raw["twitter"]).lstrip("@")
    if raw.get("instagram"):
        out["instagram_user"] = str(raw["instagram"]).lower().lstrip("@")
    if raw.get("facebook"):
        out["facebook_page"] = "%s://www.facebook.com/%s" % (scheme, str(raw["facebook"]).strip("/"))
    if raw.get("tiktok"):
        out["tiktok_user"] = str(raw["tiktok"]).lstrip("@")
    if raw.get("threads"):
        out["threads_page"] = _threads_value(raw["threads"])
    if raw.get("youtube_handle"):
        out["_youtube"] = _yt_url("@" + str(raw["youtube_handle"]).lstrip("@"), scheme)
    elif raw.get("youtube_id"):
        out["_youtube"] = _yt_url("channel/" + str(raw["youtube_id"]), scheme)
    enwiki = (entity.get("sitelinks", {}) or {}).get("enwiki")
    if enwiki and enwiki.get("title"):
        out["wikipedia_page"] = "%s://en.wikipedia.org/wiki/%s" % (
            scheme, enwiki["title"].replace(" ", "_"))
    homes = _claim_values(claims, "P856")
    if homes:
        out["_homepages"] = [h for h in homes if str(h).startswith("http")][:2]
    return out


def tmdb_person_socials(nm):
    """Socials TMDB curates for a PERSON, keyed by the verified IMDb nm id."""
    if not (TMDB_API_KEY and nm):
        return {}
    data = _get_json(TMDB + "/find/" + nm, {"api_key": TMDB_API_KEY,
                                            "external_source": "imdb_id"})
    res = (data or {}).get("person_results") or []
    if len(res) != 1:
        return {}
    ext = _get_json(TMDB + "/person/%s/external_ids" % res[0].get("id"),
                    {"api_key": TMDB_API_KEY}) or {}
    out = {}
    if ext.get("instagram_id"):
        out["instagram_user"] = str(ext["instagram_id"]).lower().lstrip("@")
    if ext.get("twitter_id"):
        out["twitter_handle"] = str(ext["twitter_id"]).lstrip("@")
    if ext.get("facebook_id"):
        out["facebook_page"] = "https://www.facebook.com/" + str(ext["facebook_id"]).strip("/")
    if ext.get("tiktok_id"):
        out["tiktok_user"] = str(ext["tiktok_id"]).lstrip("@")
    if ext.get("youtube_id"):
        out["_youtube"] = str(ext["youtube_id"])
    if ext.get("wikidata_id"):
        out["_wikidata_id"] = str(ext["wikidata_id"])
    return out


def person_handle_matches(handle, name):
    """True when a handle plausibly belongs to the person: it contains their
    full name ('tomholland2013'), or their surname together with the start of
    their first name ('zendaya' for the single-name 'Zendaya'; 'jlo' is not
    accepted -- a nickname needs a curated source)."""
    h = _norm(str(handle or "").lstrip("@"))
    words = [_norm(w) for w in re.findall(r"[A-Za-z0-9']+", str(name or "")) if _norm(w)]
    if not (h and words):
        return False
    full = "".join(words)
    if len(full) >= 4 and full in h:
        return True
    if len(words) >= 2:
        first, last = words[0], words[-1]
        if len(last) >= 4 and last in h and first[:3] in h:
            return True
    return False


def _handle_fits(handle, name, kind, year=None):
    if kind == "talent":
        return person_handle_matches(handle, name)
    return bool(SP and SP.handle_matches_title(str(handle or "").lstrip("@"), name, year))


def _display_fits(display, name, kind):
    if not display:
        return False
    if kind == "talent":
        d = _norm(display)
        words = [_norm(w) for w in re.findall(r"[A-Za-z0-9']+", str(name or "")) if _norm(w)]
        return bool(words) and ("".join(words) in d or (len(words) >= 2 and words[-1] in d
                                                        and len(words[-1]) >= 4))
    return _name_fits(display, name)


def _fill_threads(meta, notes, name=None, kind="title"):
    """threads_page from the Instagram username (Threads profiles share it),
    kept only when the Threads profile is confirmed to exist."""
    if meta.get("threads_page") or not (THREADS_FROM_INSTAGRAM and VALIDATE_URLS):
        return
    ig = str(meta.get("instagram_user") or "").strip().lstrip("@")
    ig = re.sub(r"^https?://(?:www\.)?instagram\.com/", "", ig, flags=re.I).strip("/")
    if not ig:
        return
    # the Threads profile IS the Instagram account (same owner, same username),
    # so once the Instagram handle is the title's, existence is the only check
    exists, _display = probe_handle("threads", ig)
    if exists is True:
        meta["threads_page"] = ig.lower()
        meta.setdefault("_social_src", {})["threads"] = "instagram"
    elif exists is None:
        _note(notes, "Social handles: Threads @%s is likely (Threads uses the Instagram "
                     "username) but its profile could not be opened -- verify and add "
                     "it if it exists." % ig.lower())


def _discover_extras(meta, name, notes, kind="title", year=None, entity=None,
                     yt_key="youtube_own_channel", scheme="https", homepages=()):
    """Gap-fill threads_page, the own YouTube channel and -- for talent and
    games -- the handles their official website lists, then confirm the same
    handle on platforms still missing. Never overwrites a value."""
    if not name:
        return meta
    src = meta.setdefault("_social_src", {})
    extra = meta.get("_social_extra") or {}
    if not isinstance(extra, dict):
        extra = {}

    # official website(s): talent / games (titles already read theirs)
    homes = list(homepages or [])
    if entity is not None:
        homes += [h for h in (entity_socials(entity).get("_homepages") or []) if h not in homes]
    if kind in ("talent", "game") and SP and VALIDATE_URLS and SOCIAL_DISCOVERY:
        for home in homes[:2]:
            info = home_info(home) or {}
            for plat, handles in (info.get("links") or {}).items():
                for h in handles:
                    if _handle_fits(h, name, kind, year):
                        extra.setdefault(plat, [])
                        if (h, "official site") not in extra[plat]:
                            extra[plat].append((h, "official site"))
                        break
        for plat, field in _SOCIAL_FIELD.items():
            if not meta.get(field) and extra.get(plat):
                h, source = extra[plat][0]
                meta[field] = (_social_value(plat, h) if plat != "facebook" else
                               "%s://www.facebook.com/%s" % (scheme, h.strip("/")))
                if plat == "instagram":
                    meta[field] = meta[field].lower()
                src[plat] = source

    # Threads listed by a source
    if not meta.get("threads_page") and extra.get("threads"):
        meta["threads_page"] = _threads_value(extra["threads"][0][0])
        src["threads"] = extra["threads"][0][1]

    # own YouTube channel(s): listed by a source / TMDB -> confirmed live first
    yt_cands = [h for h, _s in (extra.get("youtube") or [])]
    if meta.get("_tmdb_youtube"):
        yt_cands.append(meta["_tmdb_youtube"])
    single = kind == "talent"
    if yt_cands and VALIDATE_URLS and not (single and _yt_lines(meta, yt_key)):
        for cand in yt_cands[:3]:
            exists, display = probe_handle("youtube", _yt_path(cand))
            if exists is True and (not display or _display_fits(display, name, kind)
                                   or _handle_fits(_yt_path(cand), name, kind, year)):
                if _add_youtube(meta, _yt_url(cand, scheme), yt_key, single=single):
                    _note(notes, "YouTube: added the channel %s listed by the title's own "
                                 "sources -- verify it is official." % _yt_url(cand, scheme)
                          if kind != "talent" else
                          "YouTube: %s comes from TMDB / the official site -- verify."
                          % _yt_url(cand, scheme))
                if single:
                    break

    # talent / games: a handle confirmed on one platform, probed on the others
    if kind in ("talent", "game") and SOCIAL_GUESSING and VALIDATE_URLS:
        known = []
        for plat in ("instagram", "twitter", "tiktok"):
            v = str(meta.get(_SOCIAL_FIELD[plat]) or "").strip().lstrip("@")
            if v and _handle_fits(v, name, kind, year) and v.lower() not in [k.lower() for k in known]:
                known.append(v)
        missing = [p for p in ("instagram", "twitter", "tiktok") if not meta.get(_SOCIAL_FIELD[p])]
        known = known[:MAX_SOCIAL_PROBES or 0]
        if known and missing:
            res = _parallel_calls(
                {(p, h): (probe_handle, (p, h), {}) for p in missing for h in known},
                defaults={(p, h): (None, "") for p in missing for h in known})
            for p in missing:
                for h in known:
                    exists, display = res.get((p, h)) or (None, "")
                    if exists is True and _display_fits(display, name, kind):
                        meta[_SOCIAL_FIELD[p]] = h.lower() if p == "instagram" else h
                        src[p] = "guess"
                        _note(notes, "Social handles: %s %r was not listed by any source; "
                                     "the same handle is used on another platform and the "
                                     "profile is live -- verify." % (_SOCIAL_LABEL[p], h))
                        break

    _fill_threads(meta, notes, name=name, kind=kind)
    return meta


_PRIVATE_KEYS = ("_trailer_keys", "_homepage", "_homepage_imdb", "_us_release_types",
                 "_imdb_socials", "_network_source", "_social_src",
                 "_social_extra", "_tmdb_youtube")


def _drop_private(meta):
    for k in _PRIVATE_KEYS:
        meta.pop(k, None)
    return meta


def _fill(dst, src):
    for k, v in (src or {}).items():
        if v not in (None, "") and dst.get(k) in (None, ""):
            dst[k] = v


_CACHE = {}


def _enrich_by_tt(tt, is_movie, title_hint, wikidata_id=None, want_year=None):
    """Merge all sources keyed off an exact IMDb tt (see module docstring
    for the field-priority rationale).

    `want_year` is the year in the sheet's release-date column. It is the
    AUTHORITY for every same-named-title decision here -- Wikipedia article,
    Wikidata item (and therefore the social handles), Metacritic and Rotten
    Tomatoes -- and it is used even when the resolved release date is missing
    (upcoming titles) or is a festival date."""
    meta = {}
    notes = []

    # Speed (Sep 2026): every source below that is keyed only by the tt / title
    # is independent of the others, so they are fetched CONCURRENTLY up front
    # and then merged in exactly the old priority order. Same answers, one
    # round-trip of wall time instead of six.
    pre = _parallel_calls({
        "bom": (bom_scrape, (tt,), {}),
        "wiki": (wiki_lookup, (title_hint, is_movie), {"tt": tt, "year": want_year}),
        "omdb": (omdb_by_id, (tt,), {}),
        "tmdb": (tmdb_find_by_imdb, (tt,), {}),
        "imdb": (imdb_scrape, (tt,), {}),
        "yt": (youtube_channel, (title_hint,), {}) if YOUTUBE_OWN_CHANNEL_ALWAYS else None,
        # Dec 2026: the Wikidata item that carries THIS tt (exact, no text
        # search). Used when the Wikipedia lookup found no item and the caller
        # passed none -- the title-search fallback is what picks same-named
        # items for remakes / sequels.
        "wdq": (wikidata_qid_by_external_id, ("P345", tt), {})
        if SOCIAL_ENRICH_V4 and not wikidata_id else None,
    }, defaults={"bom": {}, "wiki": (None, None, None, True), "omdb": {},
                 "tmdb": ({}, None), "imdb": {}, "yt": {}, "wdq": None})

    # 0) upcoming-release-movies service (BOM calendar): distributor, genres,
    #    release date + Wide/Limited scale -- authoritative when present
    upcoming = _upcoming_meta(_upcoming_index()["by_tt"].get(tt)) if is_movie else {}
    if is_movie:
        _fill(meta, upcoming)

    # 1) Box Office Mojo -- US Domestic Distributor (released titles only)
    _fill(meta, pre["bom"])

    # 2) Wikipedia article, verified against the IMDb id and the release year
    wurl, wtitle, wqid, wyear_ok = pre["wiki"]
    if wurl:
        meta.setdefault("wikipedia_page", wurl)
        if not wyear_ok:
            _note(notes, "Wikipedia article %r is not the %s title -- verify it is "
                         "the right year's page." % (wtitle, want_year))
    if wtitle and not meta.get("network"):
        dist = wiki_infobox_network(wtitle, is_movie)
        if dist:
            meta["network"] = dist

    # 3) Wikidata item -> RT / metacritic / socials / own-YouTube / distributor
    _fill(meta, wikidata_meta(title_hint, qid=(wqid or wikidata_id or pre.get("wdq")),
                              is_movie=is_movie,
                              tt=tt, verify=True, year=want_year))

    # 4) OMDb by exact id -> genre / release fallback (reliable API)
    _fill(meta, pre["omdb"])

    # 5) TMDB by exact id -> socials, genres, US theatrical date, wikidata id
    tmeta, wid = pre["tmdb"]
    tmeta = dict(tmeta or {})
    us_rel = tmeta.pop("released_on_us", None)
    if us_rel:
        meta["released_on"] = us_rel  # US theatrical beats festival/first dates
    prod_co = tmeta.pop("production_company", None)
    _fill(meta, tmeta)
    if not (wqid or wikidata_id or pre.get("wdq")) and wid:
        _fill(meta, wikidata_meta(title_hint, qid=wid, is_movie=is_movie, tt=tt,
                                  verify=True, year=want_year))

    # 6) IMDb page scrape -- genre + datePublished as last resort
    imeta = dict(pre["imdb"] or {})
    imdb_prod_co = imeta.pop("production_company", None)
    _fill(meta, imeta)

    # GENRE: IMDb's own genres win (Box Office Mojo calendar -> OMDb -> IMDb
    # page, all IMDb data); Wikidata / TMDB genres are only a fallback, and
    # either way every value is held to IMDb's genre list.
    imdb_genre = next((src.get("genre") for src in (upcoming, pre["omdb"] or {}, pre["imdb"] or {})
                       if src and src.get("genre")), None)
    if imdb_genre or meta.get("genre"):
        _apply_genres(meta, imdb_genre or meta.get("genre"), notes)

    # production company is a LAST RESORT for network (it caused wrong
    # distributor attributions before -- e.g. prod-co instead of Neon).
    # MOVIES rule (Box Office Mojo is the source of truth): when BOM / Wikipedia /
    # Wikidata yield no distributor, leave `network` BLANK rather than guessing it
    # from a production company. TV titles may still use the prod-co last resort.
    if not meta.get("network"):
        fallback = "" if is_movie else (imdb_prod_co or prod_co or "")
        if fallback:
            meta["network"] = fallback
        else:
            meta.pop("network", None)

    # a title can have its own channel(s) alongside the distributor's; collect
    # every verified one so they share the cell, one per line
    if YOUTUBE_OWN_CHANNEL_ALWAYS or not meta.get("youtube_own_channel"):
        own = [u.strip() for u in str(meta.get("youtube_own_channel") or "").splitlines() if u.strip()]
        _yt = pre["yt"] if YOUTUBE_OWN_CHANNEL_ALWAYS else youtube_channel(title_hint)
        for u in str((_yt or {}).get("youtube_own_channel") or "").splitlines():
            if u.strip() and u.strip() not in own:
                own.append(u.strip())
        if own:
            meta["youtube_own_channel"] = "\n".join(own)
    meta.setdefault("imdb_id", "http://www.imdb.com/title/" + tt)

    # release-date first for MC & RT (same rule as IMDb): the known year picks
    # the correct same-named title's page. The sheet's release date wins over
    # the resolved one -- the latter is blank for upcoming titles and is
    # sometimes a festival date.
    _yr = want_year or _year_from(meta.get("released_on"))

    # metacritic: verify what we found. A Wikidata URL is curated (kept unless
    # definitively 404); the calendar service's slug guess is only kept when the
    # page really exists; otherwise a year-suffixed slug fallback is tried.
    guess = meta.pop("_metacritic_guess", None)
    curated = bool(meta.get("metacritic"))
    # Metacritic and Rotten Tomatoes are independent -> resolve both at once
    _mcrt = _parallel_calls({
        "mc": (resolve_metacritic, (title_hint, is_movie),
               {"candidate": meta.get("metacritic") or guess, "curated": curated,
                "year": _yr, "notes": notes}),
        "rt": (resolve_rottentomatoes, (title_hint, is_movie),
               {"candidate": meta.get("rottentomatoes"),
                "curated": bool(meta.get("rottentomatoes")), "year": _yr, "notes": notes}),
    }, defaults={"mc": "", "rt": ""})
    mc = _mcrt["mc"]
    if mc:
        meta["metacritic"] = mc
    else:
        meta.pop("metacritic", None)

    # rotten tomatoes: same treatment -- trust a curated Wikidata URL, else try
    # the year-suffixed /m/ slug; keep a generated URL only if it verifies.
    rt = _mcrt["rt"]
    if rt:
        meta["rottentomatoes"] = rt
    else:
        meta.pop("rottentomatoes", None)

    # confirm network + Wide/Limited on RT / Metacritic / the distributor's
    # site, then find the socials the studio itself publishes for the title
    # separate guards: a cross-check failure must not skip social discovery
    try:
        _cross_check(meta, is_movie, _yr, notes)
    except Exception as e:  # noqa: BLE001
        log.warning("cross-check failed for %s: %s", tt, e)
    try:
        _discover_socials(meta, title_hint, _yr, notes, network=meta.get("network", ""))
    except Exception as e:  # noqa: BLE001
        log.warning("social discovery failed for %s: %s", tt, e)

    # drop wrong-owner (band/artist) handles first, then dead / restricted ones
    verify_socials(meta, title_hint, reject_foreign=True, notes=notes,
                   kind="movie" if is_movie else "tv")
    _carry_year_notes(meta, notes)
    return _drop_private(meta)


def _carry_year_notes(meta, notes):
    """Surface release-year warnings on the row instead of dropping the value.
    '_wikidata_year_note' is set by wikidata_meta itself; the rest arrive via
    the notes list the resolvers append to."""
    wd = meta.pop("_wikidata_year_note", "")
    if wd:
        _note(notes, wd)
    if notes:
        meta["_year_notes"] = list(notes)


def fetch_metadata_by_tt(tt, is_movie=True, title="", year_hint=""):
    """Preferred entry point when the exact IMDb id is known (reliable).

    When a release year is known, the tt's own year is checked against it and a
    disagreement is surfaced via '_imdb_year_note' -- the id is kept (it was
    supplied explicitly) but the reviewer is told it looks wrong for the date."""
    tt = _tt(tt)
    if not tt:
        return {}
    want_year = _year_from(year_hint)
    if not want_year:
        # 'The Rescue (2027)' -> 2027 (the bracket year the user typed)
        _, _br = _split_disambiguator(
            re.sub(r"\s*-\s*DAR\s*$", "", title or "", flags=re.IGNORECASE).strip())
        if _br.isdigit() and len(_br) == 4:
            want_year = int(_br)
    key = ("tt:" + tt, bool(is_movie), want_year or 0)
    if key in _CACHE:
        return dict(_CACHE[key])
    meta = {}
    try:
        hint_title, _ = _split_disambiguator(
            re.sub(r"\s*-\s*DAR\s*$", "", title or "", flags=re.IGNORECASE).strip())
        meta = _enrich_by_tt(tt, is_movie, hint_title or tt, want_year=want_year)
        if want_year:
            yr = _year_from(meta.get("released_on"))
            if yr and abs(yr - want_year) > IMDB_YEAR_TOLERANCE:
                meta["_imdb_year_note"] = (
                    "IMDb %s is dated %s but the release year is %s -- verify it is "
                    "the right title." % (tt, yr, want_year))
    except Exception as e:  # noqa: BLE001
        log.warning("fetch_metadata_by_tt failed for %s: %s", tt, e)
    _CACHE[key] = dict(meta)
    return meta


def fetch_metadata(title, is_movie=True, year_hint=""):
    """Entry point when only the title is known. Resolution order:
    IMDb suggestion API (exact, keyless) > TMDB search > OMDb search.

    When a release date/year is known (year_hint -- e.g. from the ingest sheet
    a reviewer is checking), it is resolved FIRST and used to pick the IMDb entry
    for that year, so a same-named title from another year is not matched. If no
    candidate fits the year, no IMDb id is attached and '_imdb_year_note' is set
    so the caller can flag it for review."""
    if not title:
        return {}
    clean = re.sub(r"\s*-\s*DAR\s*$", "", title, flags=re.IGNORECASE).strip()
    want_year = _year_from(year_hint)  # known release year makes lookup year-specific
    key = (clean.lower(), bool(is_movie), want_year or 0)
    if key in _CACHE:
        return dict(_CACHE[key])

    # a trailing '(2026)' / '(Netflix)' disambiguator is NOT part of the real
    # name -- all lookups use the stripped title. An explicit release year wins
    # over a parenthetical one as the same-named-title tie-breaker.
    lookup, hint = _split_disambiguator(clean)
    if not want_year and hint.isdigit() and len(hint) == 4:
        want_year = int(hint)
    year_hint = str(want_year) if want_year else ""

    meta = {}
    try:
        # the upcoming-release-movies calendar resolves the tt code by exact
        # title AND supplies distributor/genre/date/scale -- but only trust it
        # when its year agrees with the known release year
        um = _upcoming_index()["by_title"].get(_norm(lookup)) if is_movie else None
        if um and want_year:
            uy = _year_from(um.get("release_date"))
            if uy and abs(uy - want_year) > IMDB_YEAR_TOLERANCE:
                um = None
        sug = imdb_suggest_item(lookup, is_movie, year_hint,
                                require_year=bool(want_year)) if not um else None
        tt = _tt((um or {}).get("tt_code")) or (sug or {}).get("id")
        # the IMDb item type gives the TV Program Type (Series / Mini-Series /
        # TV Movie / Special) used by the BrandIngest schema
        sug_ptype = _IMDB_QID_PROGRAM_TYPE.get(str((sug or {}).get("qid") or "").lower())
        tmdb_meta, wid = ({}, None)
        if not tt:
            tmdb_meta, wid = tmdb_lookup(lookup, is_movie, want_year)
            tt = _tt(tmdb_meta.get("imdb_id")) or _tt(omdb_lookup(lookup, want_year).get("imdb_id"))
        # No year given: the chosen IMDb entry's own year becomes the year
        # every other source (Wikipedia, RT, Metacritic, socials) must match,
        # so they all describe the SAME title (Sep 2026 'The Rescue' fix: RT /
        # MC used to fall back to the bare slug -- another same-named film).
        eff_year = want_year
        if not eff_year:
            eff_year = _year_from((um or {}).get("release_date")) \
                or (int(sug["y"]) if (sug and str(sug.get("y") or "").isdigit()) else None)
        # several same-named titles and the user did not say which -> tell them
        same_named = [] if want_year else title_candidates(lookup, is_movie)
        if tt:
            meta = _enrich_by_tt(tt, is_movie, lookup, wikidata_id=wid, want_year=eff_year)
            _drop_private(tmdb_meta)
            tmdb_meta.pop("production_company", None)
            tmdb_meta.pop("released_on_us", None)
            _fill(meta, tmdb_meta)
            if len(same_named) > 1:
                others = [c for c in same_named if c["tt"] != tt]
                chosen = next((c for c in same_named if c["tt"] == tt), None)
                meta["_same_named"] = same_named
                meta.setdefault("_year_notes", []).append(
                    "IMDb: %d titles are named %r -- used %s%s. Others: %s. Add the "
                    "year in brackets, e.g. '%s (%s)', to pick another."
                    % (len(same_named), lookup,
                       ("the %s one" % chosen["year"]) if chosen and chosen["year"] else tt,
                       (" (%s)" % tt),
                       "; ".join("%s %s (%s)" % (c["year"] or "undated", c["kind"], c["tt"])
                                 for c in others[:6]),
                       lookup, (others[0]["year"] or "YYYY")))
        else:
            notes = []
            tmdb_meta.pop("production_company", None)
            tmdb_meta.pop("released_on_us", None)
            _fill(meta, tmdb_meta)
            # no IMDb id to verify against, so the release year is the ONLY
            # thing separating this title from its same-named siblings
            wurl, wtitle, wqid, wyear_ok = wiki_lookup(lookup, is_movie, year=want_year)
            if wurl:
                meta.setdefault("wikipedia_page", wurl)
                if not wyear_ok:
                    _note(notes, "Wikipedia article %r is not the %s title -- verify "
                                 "it is the right year's page." % (wtitle, want_year))
            _fill(meta, wikidata_meta(lookup, qid=(wqid or wid), is_movie=is_movie,
                                      verify=True, year=want_year))
            _fill(meta, omdb_lookup(lookup, want_year))
            _yr = eff_year or _year_from(meta.get("released_on"))
            mc = resolve_metacritic(lookup, is_movie,
                                    candidate=meta.get("metacritic"),
                                    curated=bool(meta.get("metacritic")),
                                    year=_yr, notes=notes)
            if mc:
                meta["metacritic"] = mc
            else:
                meta.pop("metacritic", None)
            rt = resolve_rottentomatoes(lookup, is_movie,
                                        candidate=meta.get("rottentomatoes"),
                                        curated=bool(meta.get("rottentomatoes")),
                                        year=_yr, notes=notes)
            if rt:
                meta["rottentomatoes"] = rt
            else:
                meta.pop("rottentomatoes", None)
            try:
                _cross_check(meta, is_movie, _yr, notes)
            except Exception as e:  # noqa: BLE001
                log.warning("cross-check failed for %r: %s", lookup, e)
            try:
                _discover_socials(meta, lookup, _yr, notes, network=meta.get("network", ""))
            except Exception as e:  # noqa: BLE001
                log.warning("social discovery failed for %r: %s", lookup, e)
            verify_socials(meta, lookup, reject_foreign=True, notes=notes,
                           kind="movie" if is_movie else "tv")
            if meta.get("genre"):
                # TMDB / Wikidata genres held to IMDb's genre list
                _apply_genres(meta, meta["genre"], notes)
            _carry_year_notes(meta, notes)
            _drop_private(meta)
        if sug_ptype:
            meta["program_type"] = sug_ptype  # IMDb's own type beats TMDB's
        # date is authoritative: if we still hold an IMDb id whose year disagrees
        # with the known release year, drop it; if none resolved for that year,
        # leave IMDb blank and flag for a human reviewer (never guess).
        if want_year and _tt(meta.get("imdb_id")):
            yr = _year_from(meta.get("released_on")) \
                or _year_from(omdb_by_id(_tt(meta["imdb_id"])).get("released_on"))
            if yr and abs(yr - want_year) > IMDB_YEAR_TOLERANCE:
                log.info("fetch_metadata: dropping IMDb %s (year %s) for %r, want ~%s",
                         meta.get("imdb_id"), yr, title, want_year)
                meta.pop("imdb_id", None)
        if want_year and not _tt(meta.get("imdb_id")):
            meta["_imdb_year_note"] = (
                "No IMDb title found for release year %s; left blank for review."
                % want_year)
    except Exception as e:  # noqa: BLE001
        log.warning("fetch_metadata failed for %r: %s", title, e)

    _CACHE[key] = dict(meta)
    return meta


# ============ same-name candidates for Video Games and Talent (Sep 2026) ====
# Extends the Movies / TV same-name picker (title_candidates above) to the two
# other templates where one name routinely means several entities:
#   * Video Games -- reboots share a name ('Doom' 1993 vs 2016): candidates are
#     keyed by release year; picking one writes 'Doom (2016)', which fetch_game
#     already honours, and pins the chosen Wikidata item.
#   * Talent -- people share names (two Michael B. Jordans, several Chris
#     Evanses): candidates are the same-name HUMANS on Wikidata with their
#     description, birth year, occupations and IMDb nm code; picking one pins
#     that Wikidata item, so fetch_person skips name matching entirely.
def _first_year(ent, props=("P577",)):
    claims = (ent or {}).get("claims", {}) or {}
    ys = []
    for p in props:
        for v in _claim_values(claims, p, prefer_us=True):
            y = _year_from(_parse_time(v))
            if y:
                ys.append(y)
    return min(ys) if ys else None


def _en_desc(ent):
    return (((ent or {}).get("descriptions", {}) or {}).get("en", {}) or {}).get("value", "")


def game_candidates(name):
    """Every same-named VIDEO GAME (IMDb + Wikidata), newest first.
    A trailing '(2016)' on `name` narrows the list to that year."""
    clean = re.sub(r"\s*-\s*DAR\s*$", "", str(name or ""), flags=re.IGNORECASE).strip()
    clean, hint = _split_disambiguator(clean)
    want_year = int(hint) if (hint.isdigit() and len(hint) == 4) else None
    tl = _norm(clean)
    if not tl:
        return []
    by_year = {}      # year (or 'u<n>' when undated) -> candidate

    def slot(year, key):
        return year if year else key

    # 1) Wikidata game items (developer / publisher live here)
    qids = []
    for q in (clean + " video game", clean):
        for c in _search_candidates(q, limit=8):
            if c not in qids:
                qids.append(c)
    for q in qids[:10]:
        ent = _entity(q)
        if not (ent and _ent_is_gamey(ent)) or _game_name_match(ent, clean) != 2:
            continue
        y = _first_year(ent)
        k = slot(y, "u" + q)
        if k in by_year:
            continue
        by_year[k] = {"qid": q, "tt": "", "year": y, "title": clean,
                      "kind": "Video Game", "stars": _en_desc(ent),
                      "imdb_url": "", "wikidata_url": "https://www.wikidata.org/wiki/" + q}
    # 2) IMDb videoGame entries (tt code; fills games Wikidata lacks)
    for it in _imdb_suggest_raw(clean):
        if str(it.get("qid") or "").lower() != "videogame" or _norm(it.get("l")) != tl:
            continue
        y = int(it["y"]) if str(it.get("y") or "").isdigit() else None
        k = slot(y, "t" + str(it.get("id")))
        c = by_year.setdefault(k, {"qid": "", "tt": "", "year": y, "title": clean,
                                   "kind": "Video Game", "stars": "", "imdb_url": "",
                                   "wikidata_url": ""})
        if not c["tt"]:
            c["tt"] = it.get("id") or ""
            c["imdb_url"] = "https://www.imdb.com/title/%s/" % c["tt"]
        if not c["stars"] and it.get("s"):
            c["stars"] = it["s"]
    out = [c for c in by_year.values()
           if not want_year or (c["year"] and c["year"] == want_year)]
    out.sort(key=lambda c: -(c["year"] or 9999))
    return out


def talent_candidates(name):
    """Every same-named PERSON on Wikidata, most notable first, with what tells
    them apart: description, birth year, occupations, IMDb nm code."""
    clean = re.sub(r"\s*-\s*DAR\s*$", "", str(name or ""), flags=re.IGNORECASE).strip()
    clean = _clean_person_name(clean)
    clean, _ = _split_disambiguator(clean)
    clean = _clean_person_name(clean)
    want = _norm(clean)
    if not want:
        return []
    people = []
    for q in _search_candidates(clean, limit=10)[:10]:
        ent = _entity(q)
        if not ent:
            continue
        claims = ent.get("claims", {}) or {}
        if "Q5" not in set(_claim_values(claims, "P31")):
            continue
        lbl = ((ent.get("labels", {}) or {}).get("en", {}) or {}).get("value", "")
        names = [lbl] + [a.get("value") for a in (ent.get("aliases", {}) or {}).get("en", [])
                         if isinstance(a, dict)]
        if not any(_norm(n) == want for n in names if n):
            continue
        people.append((ent, q, lbl or clean))
    if len(people) < 2:
        return [{"qid": q, "title": l} for _e, q, l in people]
    occ = {}
    for ent, q, _l in people:
        occ[q] = _claim_values(ent.get("claims", {}) or {}, "P106")[:3]
    labels = _labels([o for v in occ.values() for o in v][:50])
    out = []
    for ent, q, lbl in sorted(people, key=lambda p: _person_prominence(p[0]), reverse=True):
        nm = (_claim_values(ent.get("claims", {}) or {}, "P345") or [""])[0]
        nm = nm if str(nm).startswith("nm") else ""
        out.append({
            "qid": q, "title": lbl,
            "born": _first_year(ent, ("P569",)),
            "description": _en_desc(ent),
            "occupations": [labels[o] for o in occ.get(q, []) if labels.get(o)],
            "nm": nm,
            "imdb_url": ("https://www.imdb.com/name/%s/" % nm) if nm else "",
            "wikidata_url": "https://www.wikidata.org/wiki/" + q,
        })
    return out


if __name__ == "__main__":
    import sys
    logging.basicConfig(level=logging.INFO)
    t = sys.argv[1] if len(sys.argv) > 1 else "Dune"
    print(json.dumps(fetch_metadata(t, True), indent=2))


# Caches the memory guard may empty under pressure (cheapest to lose first).
# Emptying any of them only costs a re-fetch -- results are unchanged.
if _MG is not None:
    _MG.register_cache("page html", _PAGE_CACHE, priority=0, lock=_PAGE_LOCK)
    _MG.register_cache("url status", _URL_STATUS_CACHE, priority=1)
    _MG.register_cache("probes", _PROBE_CACHE, priority=1)
    _MG.register_cache("imdb suggest", _SUGGEST_CACHE, priority=1)
    _MG.register_cache("yt channels", _YT_CHANNEL_DETAIL_CACHE, priority=1)
    _MG.register_cache("page info", _INFO_CACHE, priority=2)
    _MG.register_cache("title metadata", _CACHE, priority=3)
