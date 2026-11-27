import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlparse, urlunparse

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from flask import Flask, Response, jsonify, render_template, request, stream_with_context

load_dotenv(Path(__file__).resolve().parent / ".env")

app = Flask(__name__)

LANGUAGES = [
    "tamil",
    "hindi",
    "telugu",
    "malayalam",
    "kannada",
    "bengali",
    "marathi",
    "punjabi",
]

EINTHUSAN_ORIGIN = "https://einthusan.tv"
RESULTS_URL = f"{EINTHUSAN_ORIGIN}/movie/results/"
BROWSE_URL = f"{EINTHUSAN_ORIGIN}/movie/browse/"
FEATURED_LIMIT = 7
WATCH_ID_RE = re.compile(r"/movie/watch/([A-Za-z0-9]+)/")
MOVIE_ID_RE = re.compile(r"^[A-Za-z0-9]+$")
YEAR_RE = re.compile(r"\b((?:19|20)\d{2})\b")
UNSAFE_FILENAME_RE = re.compile(r'[\\/:*?"<>|\r\n]+')
DOUBLE_VOWEL_RE = re.compile(r"([aeiou])\1", re.IGNORECASE)
SHORT_VOWEL_RE = re.compile(
    r"(?<=[bcdfghjklmnpqrstvwxyz])[iu](?=[bcdfghjklmnpqrstvwxyz])",
    re.IGNORECASE,
)
CDN_HOSTS = (
    "cdn2.einthusan.io",
    "cdn3.einthusan.io",
    "cdn4.einthusan.io",
)
SIGNED_URL_SKEW_SECONDS = 30
STREAM_WINDOW_BYTES = 2 * 1024 * 1024
EDGE_CACHE_CONTROL = "public, s-maxage=300, stale-while-revalidate=1800"
_SINGLE_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$", re.IGNORECASE)
_CONTENT_RANGE_RE = re.compile(r"^bytes (\d+)-(\d+)/(\d+|\*)$", re.IGNORECASE)
# Einthusan puts a base64 md5 in the query, not a 32-character hex digest.
_MD5_RE = re.compile(r"^[A-Za-z0-9+/=_-]{8,128}$")
FORWARD_STREAM_HEADERS = {
    "content-type",
    "content-length",
    "content-range",
    "accept-ranges",
}
_cdn_url_cache = {}
_tmdb_poster_cache = {}
_tmdb_credits_cache = {}
TMDB_SEARCH_URL = "https://api.themoviedb.org/3/search/movie"
TMDB_DISCOVER_URL = "https://api.themoviedb.org/3/discover/movie"
TMDB_MOVIE_IMAGES_URL = "https://api.themoviedb.org/3/movie/{movie_id}/images"
TMDB_CREDITS_URL = "https://api.themoviedb.org/3/movie/{movie_id}/credits"
TMDB_IMAGE_BASE = "https://image.tmdb.org/t/p/w500"
TMDB_PROFILE_BASE = "https://image.tmdb.org/t/p/w185"
TMDB_MUSIC_JOBS = (
    "Original Music Composer",
    "Music",
    "Music Director",
    "Composer",
    "Songs",
)
TMDB_TIMEOUT = 4
TMDB_WORKERS = 6
TMDB_YEAR_MATCH_MIN_SCORE = 70.0
TMDB_NO_YEAR_MIN_SCORE = 95.0
TMDB_ORIGINAL_LANGUAGE = {
    "tamil": "ta",
    "hindi": "hi",
    "telugu": "te",
    "malayalam": "ml",
    "kannada": "kn",
    "bengali": "bn",
    "marathi": "mr",
    "punjabi": "pa",
}
TMDB_POSTER_LANGUAGES = tuple(TMDB_ORIGINAL_LANGUAGE.values())
TMDB_READ_TOKEN = (os.environ.get("TMDB_API_READ_ACCESS_TOKEN") or "").strip()
TMDB_API_KEY = (os.environ.get("TMDB_API_KEY") or "").strip()
REQUEST_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": f"{EINTHUSAN_ORIGIN}/",
}


RATING_KEYS = ("action", "comedy", "romance", "storyline", "performance")
RATING_MINS = (0, 1, 2, 3, 4)
RATECOUNTS = (1, 5, 10, 20, 50, 100)
NAMED_TP = (
    "alltime",
    "td",
    "yd",
    "tw",
    "tm",
    "ty",
    "lw",
    "lm",
    "ly",
)
LAST_N_TP_RE = re.compile(r"^l([1-9]\d*)([dmy])$")
MONTH_TP_RE = re.compile(
    r"^(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)-\d{4}$"
)


def absolute_url(src):
    if not src:
        return None
    if src.startswith("//"):
        return "https:" + src
    return urljoin(EINTHUSAN_ORIGIN + "/", src)


def parse_average_ratings(item):
    ratings = {}
    for row in item.select("ul.average-rating li"):
        label_el = row.select_one("label")
        if label_el is None:
            continue
        key = label_el.get_text(strip=True).lower()
        if key not in RATING_KEYS:
            continue
        value_el = row.select_one("p")
        if value_el is None:
            continue
        raw = (value_el.get("data-value") or value_el.get_text(strip=True) or "").strip()
        try:
            ratings[key] = round(float(raw), 1)
        except ValueError:
            continue
    return ratings or None


def movie_from_item(item):
    link = item.select_one('a[href*="/movie/watch/"]')
    if not link or not link.get("href"):
        return None
    match = WATCH_ID_RE.search(link["href"])
    if not match:
        return None

    title_el = (
        item.select_one("a.title h3")
        or item.select_one("a.title h2")
        or item.select_one("h3")
        or item.select_one("h2")
    )
    title = title_el.get_text(strip=True) if title_el else match.group(1)

    year = None
    info = item.select_one(".info p")
    if info:
        year_match = YEAR_RE.search(info.get_text(" ", strip=True))
        if year_match:
            year = year_match.group(1)

    poster_el = item.select_one(".block1 img") or item.select_one("img")
    poster = absolute_url(poster_el.get("src") if poster_el else None)

    movie = {
        "id": match.group(1),
        "title": title,
        "year": year,
        "poster": poster,
    }
    ratings = parse_average_ratings(item)
    if ratings:
        movie["ratings"] = ratings
    return movie


def parse_has_next_page(soup):
    pagination = soup.select_one(".pagination")
    if pagination is None:
        return False
    controls = pagination.select("[data-disabled][href]")
    if not controls:
        return False
    disabled = (controls[-1].get("data-disabled") or "").strip().lower()
    return disabled != "true"


def parse_movie_list_html(html, missing_message):
    soup = BeautifulSoup(html, "html.parser")
    section = soup.select_one("#UIMovieSummary")
    if section is None:
        raise ValueError(missing_message)

    results = []
    seen = set()
    for item in section.select("li"):
        movie = movie_from_item(item)
        if not movie or movie["id"] in seen:
            continue
        seen.add(movie["id"])
        results.append(movie)
    return results, parse_has_next_page(soup)


def parse_featured_html(html):
    soup = BeautifulSoup(html, "html.parser")
    section = soup.select_one("#UIFeaturedFilms")
    if section is None:
        raise ValueError("Browse page did not contain featured movies.")

    results = []
    seen = set()
    for radio in section.select('input[name="newrelease_tab"]'):
        view = radio.find_next("div", class_="tabview")
        if view is None:
            continue
        movie = movie_from_item(view)
        if not movie or movie["id"] in seen:
            continue
        seen.add(movie["id"])
        results.append(movie)
        if len(results) >= FEATURED_LIMIT:
            break

    if not results:
        raise ValueError("Browse page did not contain featured movies.")
    return results


def normalize_title(value):
    text = re.sub(r"&", " and ", (value or "").lower())
    return re.sub(r"[^a-z0-9]+", "", text)


def collapse_double_vowels(value):
    return DOUBLE_VOWEL_RE.sub(r"\1", value or "")


def fold_short_vowels(value):
    text = value or ""
    for _ in range(8):
        folded = SHORT_VOWEL_RE.sub("", text)
        if folded == text:
            return folded
        text = folded
    return text


def translit_key(value):
    return collapse_double_vowels(normalize_title(value))


def romanization_key(value):
    return fold_short_vowels(translit_key(value))


def colon_prefix(title):
    if ":" not in (title or ""):
        return None
    left, right = title.split(":", 1)
    left = left.strip()
    compact = normalize_title(left)
    if len(compact) < 2:
        return None
    right_tokens = re.findall(r"[A-Za-z0-9]+", right)
    initials = "".join(token[0] for token in right_tokens).lower() if right_tokens else ""
    if initials and compact == initials:
        return left
    letters = re.sub(r"[^A-Za-z]", "", left)
    if letters and letters.isupper() and " " not in left and 2 <= len(compact) <= 8:
        return left
    return None


def title_match_score(query, title):
    """Higher is better. Prefers exact titles over near-misses like Don vs Dono."""
    q = (query or "").strip().lower()
    t = (title or "").strip().lower()
    qn = normalize_title(q)
    tn = normalize_title(t)
    if not qn or not tn:
        return 0.0

    if qn == tn:
        return 100.0

    tokens = re.findall(r"[a-z0-9]+", t)
    if qn in tokens:
        return 95.0 - abs(len(tn) - len(qn)) * 0.01

    if tn.startswith(qn):
        return 80.0 - (len(tn) - len(qn))

    if qn.startswith(tn) and len(tn) >= 3:
        return 70.0 - (len(qn) - len(tn))

    ratio = SequenceMatcher(None, qn, tn).ratio()
    return ratio * 60.0


def rank_results(results, query):
    return sorted(
        results,
        key=lambda movie: (
            title_match_score(query, movie.get("title", "")),
            -(int(movie["year"]) if movie.get("year") and str(movie["year"]).isdigit() else 0),
        ),
        reverse=True,
    )


def tmdb_configured():
    return bool(TMDB_READ_TOKEN or TMDB_API_KEY)


def tmdb_poster_url(poster_path):
    if not poster_path:
        return None
    if not str(poster_path).startswith("/"):
        poster_path = "/" + str(poster_path)
    return TMDB_IMAGE_BASE + poster_path


def tmdb_profile_url(profile_path):
    if not profile_path:
        return None
    if not str(profile_path).startswith("/"):
        profile_path = "/" + str(profile_path)
    return TMDB_PROFILE_BASE + profile_path


def tmdb_auth():
    headers = {}
    params = {}
    if TMDB_READ_TOKEN:
        headers["Authorization"] = f"Bearer {TMDB_READ_TOKEN}"
    elif TMDB_API_KEY:
        params["api_key"] = TMDB_API_KEY
    return headers, params


def tmdb_get(url, extra_params=None):
    headers, params = tmdb_auth()
    if extra_params:
        params = {**params, **extra_params}
    response = requests.get(url, params=params, headers=headers, timeout=TMDB_TIMEOUT)
    response.raise_for_status()
    return response.json()


def tmdb_release_year(hit):
    date = (hit.get("release_date") or "").strip()
    if len(date) >= 4 and date[:4].isdigit():
        return int(date[:4])
    return None


def tmdb_title_score(query_title, hit):
    titles = (hit.get("title") or "", hit.get("original_title") or "")
    score = max(title_match_score(query_title, title) for title in titles)
    query_key = translit_key(query_title)
    query_fold = romanization_key(query_title)
    query_norm = normalize_title(query_title)
    if not query_norm:
        return score

    for title in titles:
        title_norm = normalize_title(title)
        if not title_norm:
            continue
        ratio = SequenceMatcher(None, query_norm, title_norm).ratio()
        if query_key and translit_key(title) == query_key and ratio >= 0.88:
            score = max(score, 90.0)
            continue
        if (
            query_fold
            and romanization_key(title) == query_fold
            and min(len(query_norm), len(title_norm)) >= 8
            and ratio >= 0.85
        ):
            score = max(score, 90.0)

    prefix = colon_prefix(query_title)
    prefix_norm = normalize_title(prefix) if prefix else ""
    if prefix_norm:
        for title in titles:
            if prefix_norm == normalize_title(title):
                score = max(score, 96.0)
                break
    return score


def tmdb_search_queries(title):
    queries = []
    seen = set()

    def add(query):
        query = " ".join((query or "").split())
        key = query.lower()
        if query and key not in seen:
            seen.add(key)
            queries.append(query)

    add(title)
    add(colon_prefix(title))
    add(re.sub(r"\s+&\s+", " and ", title or ""))
    add(re.sub(r"\s+\band\b\s+", " & ", title or "", flags=re.IGNORECASE))
    tokens = re.findall(r"[A-Za-z0-9]+", title or "")
    if tokens:
        collapsed = [collapse_double_vowels(token) for token in tokens]
        add(" ".join(tokens[:-1] + [collapsed[-1]]))
        add(" ".join(collapsed))
        add(" ".join(fold_short_vowels(token) for token in collapsed))
    return queries


def search_tmdb_movies(title, lang=None, year=None):
    seen_ids = set()
    hits = []
    for query in tmdb_search_queries(title):
        payload = tmdb_get(
            TMDB_SEARCH_URL,
            {
                "query": query,
                "include_adult": "false",
                "language": "en-US",
                "region": "IN",
            },
        )
        batch = payload.get("results") or []
        if not batch:
            continue
        for hit in batch:
            movie_id = hit.get("id")
            if movie_id in seen_ids:
                continue
            seen_ids.add(movie_id)
            hits.append(hit)
        if lang and choose_tmdb_hit(title, hits, lang, year):
            break
        if not lang and hits:
            break
    return hits


def discover_tmdb_movies(lang, year=None, any_language=False):
    params = {
        "include_adult": "false",
        "include_video": "false",
        "language": "en-US",
        "page": 1,
        "region": "IN",
        "sort_by": "popularity.desc",
        "with_origin_country": "IN",
    }
    language_code = TMDB_ORIGINAL_LANGUAGE.get(lang)
    if language_code and not any_language:
        params["with_original_language"] = language_code
    if year:
        try:
            params["primary_release_year"] = int(year)
        except (TypeError, ValueError):
            pass
    payload = tmdb_get(TMDB_DISCOVER_URL, params)
    return payload.get("results") or []


def fetch_tmdb_movie_posters(movie_id):
    payload = tmdb_get(
        TMDB_MOVIE_IMAGES_URL.format(movie_id=movie_id),
        {
            "include_image_language": ",".join(
                ("null", "en") + TMDB_POSTER_LANGUAGES
            )
        },
    )
    return payload.get("posters") or []


def is_two_by_three(width, height):
    try:
        width = int(width)
        height = int(height)
    except (TypeError, ValueError):
        return False
    if width <= 0 or height <= 0:
        return False
    return abs((width / height) - (2 / 3)) <= 0.02


def is_usable_poster(poster, language_mode):
    path = poster.get("file_path")
    if not path or not is_two_by_three(poster.get("width"), poster.get("height")):
        return False
    iso_code = poster.get("iso_639_1")
    if language_mode == "indian":
        return iso_code in TMDB_POSTER_LANGUAGES
    if language_mode == "english":
        return iso_code == "en"
    return not iso_code


def first_two_by_three_poster_path(posters):
    for language_mode in ("indian", "english", "null"):
        for poster in posters:
            if is_usable_poster(poster, language_mode):
                return poster.get("file_path")
    return None


def best_poster_url(movie_id, fallback_path):
    if movie_id:
        try:
            path = first_two_by_three_poster_path(fetch_tmdb_movie_posters(movie_id))
            if path:
                return tmdb_poster_url(path)
        except (requests.RequestException, ValueError, TypeError, KeyError):
            pass
    return tmdb_poster_url(fallback_path)


def language_matches(hits, lang):
    code = TMDB_ORIGINAL_LANGUAGE.get(lang)
    if not code:
        return []
    return [hit for hit in hits if (hit.get("original_language") or "") == code]


def indian_language_hits(hits):
    return [
        hit
        for hit in hits
        if (hit.get("original_language") or "") in TMDB_POSTER_LANGUAGES
    ]


def filter_by_year(hits, year):
    try:
        year_int = int(year)
    except (TypeError, ValueError):
        return hits

    exact = []
    near = []
    for hit in hits:
        release_year = tmdb_release_year(hit)
        if release_year is None:
            continue
        if release_year == year_int:
            exact.append(hit)
        elif abs(release_year - year_int) == 1:
            near.append(hit)

    if exact:
        return exact
    if len(near) == 1:
        return near
    return []


def best_scored_hit(query_title, hits, min_score):
    best = None
    best_score = None
    for hit in hits:
        score = tmdb_title_score(query_title, hit)
        if score < min_score:
            continue
        popularity = hit.get("popularity") or 0
        if (
            best is None
            or score > best_score
            or (score == best_score and popularity > (best.get("popularity") or 0))
        ):
            best = hit
            best_score = score
    return best


def select_tmdb_hit(title, hits, lang, year, min_score):
    candidates = language_matches(hits, lang)
    if year:
        candidates = filter_by_year(candidates, year)
    return best_scored_hit(title, candidates, min_score)


def choose_tmdb_hit(title, hits, lang, year):
    chosen = select_tmdb_hit(title, hits, lang, year, TMDB_YEAR_MATCH_MIN_SCORE)
    if chosen is None:
        chosen = select_tmdb_hit(title, hits, lang, None, TMDB_NO_YEAR_MIN_SCORE)
    if chosen is None and year:
        chosen = best_scored_hit(
            title,
            filter_by_year(indian_language_hits(hits), year),
            TMDB_NO_YEAR_MIN_SCORE,
        )
    return chosen


def tmdb_overview_text(hit):
    text = (hit.get("overview") or "").strip()
    return text or None


def pick_tmdb_metadata(title, year, lang):
    if not title:
        return None, None, None

    chosen = choose_tmdb_hit(title, search_tmdb_movies(title, lang, year), lang, year)
    if chosen is None:
        chosen = choose_tmdb_hit(title, discover_tmdb_movies(lang, year), lang, year)
    if chosen is None and year:
        chosen = choose_tmdb_hit(
            title, discover_tmdb_movies(lang, year, any_language=True), lang, year
        )

    if chosen is None:
        return None, None, None
    poster = best_poster_url(chosen.get("id"), chosen.get("poster_path"))
    return poster, tmdb_overview_text(chosen), chosen.get("id")


def tmdb_cache_key(title, year, lang):
    return (normalize_title(title), str(year or ""), lang)


def lookup_tmdb_metadata(title, year, lang):
    key = tmdb_cache_key(title, year, lang)
    if key in _tmdb_poster_cache:
        cached = _tmdb_poster_cache[key]
        if isinstance(cached, dict):
            return cached
        return {"poster": cached, "overview": None, "tmdb_id": None}

    meta = {"poster": None, "overview": None, "tmdb_id": None}
    try:
        poster, overview, tmdb_id = pick_tmdb_metadata(title, year, lang)
        meta = {"poster": poster, "overview": overview, "tmdb_id": tmdb_id}
    except (requests.RequestException, ValueError, TypeError, KeyError):
        pass

    _tmdb_poster_cache[key] = meta
    return meta


def apply_tmdb_poster(movie, lang):
    einthusan = movie.get("poster")
    meta = lookup_tmdb_metadata(movie.get("title"), movie.get("year"), lang)
    tmdb_url = meta.get("poster")
    overview = meta.get("overview")
    tmdb_id = meta.get("tmdb_id")
    if tmdb_url:
        movie["poster"] = tmdb_url
        movie["poster_fallback"] = einthusan
    else:
        movie["poster_fallback"] = None
    if overview:
        movie["overview"] = overview
    else:
        movie.pop("overview", None)
    if tmdb_id:
        movie["tmdb_id"] = tmdb_id
    else:
        movie.pop("tmdb_id", None)
    return movie


def tmdb_credit_item(role, person):
    name = (person.get("name") or "").strip()
    if not name:
        return None
    return {
        "role": role,
        "name": name,
        "photo": tmdb_profile_url(person.get("profile_path")),
    }


def summarize_tmdb_credits(payload):
    credits = []
    seen = set()
    crew = payload.get("crew") or []
    cast = payload.get("cast") or []

    def add(role, person):
        item = tmdb_credit_item(role, person)
        if not item:
            return False
        person_id = person.get("id")
        if person_id is not None:
            key = (person_id, role)
            if key in seen:
                return False
            seen.add(key)
        credits.append(item)
        return True

    director = next((member for member in crew if member.get("job") == "Director"), None)
    if director:
        add("Director", director)

    ordered_cast = sorted(
        cast,
        key=lambda member: member.get("order") if isinstance(member.get("order"), int) else 999,
    )
    added_cast = 0
    for person in ordered_cast:
        if added_cast >= 5:
            break
        if add("Cast", person):
            added_cast += 1

    composer = next(
        (member for member in crew if member.get("job") == "Original Music Composer"),
        None,
    )
    if composer is None:
        composer = next(
            (
                member
                for member in crew
                if (member.get("department") or "") == "Music"
                and (member.get("job") or "") in TMDB_MUSIC_JOBS
            ),
            None,
        )
    if composer:
        add("Music", composer)
    return credits


def enrich_movie_posters(movies, lang):
    if not movies or not tmdb_configured():
        return movies

    with ThreadPoolExecutor(max_workers=TMDB_WORKERS) as executor:
        futures = [executor.submit(apply_tmdb_poster, movie, lang) for movie in movies]
        for future in as_completed(futures):
            try:
                future.result()
            except Exception:
                continue
    return movies


def fetch_html(url, params, empty_message):
    response = requests.get(
        url,
        params=params,
        headers=REQUEST_HEADERS,
        timeout=20,
    )
    response.raise_for_status()
    html = response.text
    if not html.strip():
        raise ValueError(empty_message)
    return html


def fetch_search_results(query, lang):
    html = fetch_html(
        RESULTS_URL,
        {"lang": lang, "query": query},
        "Einthusan returned an empty search page.",
    )
    results, _has_next = parse_movie_list_html(
        html, "Search results HTML did not contain movie listings."
    )
    return rank_results(results, query)


def fetch_latest_results(lang, page):
    html = fetch_html(
        RESULTS_URL,
        {"lang": lang, "find": "Recent", "page": page},
        "Einthusan returned an empty latest page.",
    )
    return parse_movie_list_html(
        html, "Latest results HTML did not contain movie listings."
    )


def fetch_popularity_results(lang, tp, page):
    html = fetch_html(
        RESULTS_URL,
        {
            "lang": lang,
            "find": "Popularity",
            "ptype": "view",
            "tp": tp,
            "page": page,
        },
        "Einthusan returned an empty popularity page.",
    )
    try:
        return parse_movie_list_html(
            html, "Popularity results HTML did not contain movie listings."
        )
    except ValueError:
        # Unsupported/empty tp values (e.g. arbitrary l7d) often omit the list section.
        return [], False


def fetch_rating_results(lang, filters, page):
    html = fetch_html(
        RESULTS_URL,
        {
            "lang": lang,
            "find": "Rating",
            **filters,
            "page": page,
        },
        "Einthusan returned an empty rating page.",
    )
    try:
        return parse_movie_list_html(
            html, "Rating results HTML did not contain movie listings."
        )
    except ValueError:
        return [], False


def fetch_featured_results(lang):
    html = fetch_html(
        BROWSE_URL,
        {"lang": lang},
        "Einthusan returned an empty browse page.",
    )
    return parse_featured_html(html)


def signed_mp4_from_link(raw_link):
    parsed = urlparse(raw_link or "")
    query = parse_qs(parsed.query)
    expires_values = query.get("e") or []
    signature_values = query.get("md5") or []
    if not parsed.path or not expires_values or not signature_values:
        raise ValueError("Watch page video URL was not signed.")
    try:
        expires = int(expires_values[0])
    except ValueError as exc:
        raise ValueError("Watch page video URL was not signed.") from exc
    signed = urlunparse(
        (
            "https",
            CDN_HOSTS[0],
            parsed.path,
            "",
            urlencode({"e": expires_values[0], "md5": signature_values[0]}),
            "",
        )
    )
    return signed, expires


def cdn_url_for_host(url, host):
    parsed = urlparse(url)
    return urlunparse((parsed.scheme or "https", host, parsed.path, "", parsed.query, ""))


def cdn_host_candidates(url):
    current = urlparse(url).hostname
    hosts = []
    if current in CDN_HOSTS:
        hosts.append(current)
    for host in CDN_HOSTS:
        if host not in hosts:
            hosts.append(host)
    return [cdn_url_for_host(url, host) for host in hosts]


def fetch_signed_mp4(movie_id):
    html = fetch_html(
        f"{EINTHUSAN_ORIGIN}/movie/watch/{movie_id}/",
        None,
        "Einthusan returned an empty watch page.",
    )
    player = BeautifulSoup(html, "html.parser").select_one("#UIVideoPlayer")
    raw_link = player.get("data-mp4-link") if player else None
    if not raw_link:
        raise ValueError("Watch page did not include a video URL.")
    return signed_mp4_from_link(raw_link)


def cached_signed_url(movie_id):
    cached = _cdn_url_cache.get(movie_id)
    if not cached:
        return None
    if cached["expires"] <= time.time() + SIGNED_URL_SKEW_SECONDS:
        _cdn_url_cache.pop(movie_id, None)
        return None
    return cached["url"]


def remember_signed_url(movie_id, url, expires):
    _cdn_url_cache[movie_id] = {"url": url, "expires": expires}


def resolve_signed_url(movie_id, force_refresh=False):
    if force_refresh:
        _cdn_url_cache.pop(movie_id, None)
    else:
        cached = cached_signed_url(movie_id)
        if cached:
            return cached
    url, expires = fetch_signed_mp4(movie_id)
    remember_signed_url(movie_id, url, expires)
    return url


def valid_cdn_path(path):
    if not isinstance(path, str) or not path or len(path) > 1024:
        return False
    if not path.startswith("/") or path.startswith("//"):
        return False
    if any(segment == ".." for segment in path.split("/")):
        return False
    for char in path:
        if char in "\\?#\r\n\x00 @":
            return False
        if ord(char) < 32 or ord(char) == 127:
            return False
    return True


def signed_url_from_parts(path, expires_raw, signature):
    if not expires_raw.isdigit() or len(expires_raw) > 12:
        raise ValueError("Invalid video URL.")
    if not _MD5_RE.fullmatch(signature):
        raise ValueError("Invalid video URL.")
    if not valid_cdn_path(path):
        raise ValueError("Invalid video URL.")
    signed = urlunparse(
        (
            "https",
            CDN_HOSTS[0],
            path,
            "",
            urlencode({"e": expires_raw, "md5": signature}),
            "",
        )
    )
    return signed, int(expires_raw)


def ticket_from_request():
    expires_raw = (request.args.get("e") or "").strip()
    signature = (request.args.get("md5") or "").strip()
    path = request.args.get("path") or ""
    if not expires_raw and not signature and not path:
        return None
    if not expires_raw or not signature or not path:
        raise ValueError("Invalid video URL.")
    return signed_url_from_parts(path, expires_raw, signature)


def stream_src_for(movie_id, signed_url):
    parsed = urlparse(signed_url)
    query = parse_qs(parsed.query)
    expires_raw = (query.get("e") or [""])[0]
    signature = (query.get("md5") or [""])[0]
    signed_url_from_parts(parsed.path, expires_raw, signature)
    return "/api/stream/{}?{}".format(
        quote(movie_id),
        urlencode({"e": expires_raw, "md5": signature, "path": parsed.path}),
    )


def clamp_playback_range(range_header):
    """Return the upstream Range, the most bytes to send, and the window start.

    An open or oversized range becomes a 2 MB window. A short suffix range is
    kept so the player can read the end of the file. max_bytes is None when the
    body should be forwarded unchanged.
    """
    if not range_header:
        return None, None, None
    header = range_header.strip()
    if "," in header:
        return header, None, None
    match = _SINGLE_RANGE_RE.fullmatch(header)
    if not match:
        return header, None, None
    start_s, end_s = match.group(1), match.group(2)
    if start_s == "" and end_s == "":
        return header, None, None
    if start_s == "":
        try:
            suffix = int(end_s)
        except ValueError:
            return header, None, None
        if suffix <= 0:
            return header, None, None
        if suffix <= STREAM_WINDOW_BYTES:
            return header, suffix, None
        return f"bytes=-{STREAM_WINDOW_BYTES}", STREAM_WINDOW_BYTES, None
    try:
        start = int(start_s)
    except ValueError:
        return header, None, None
    if start < 0:
        return header, None, None
    if end_s == "":
        end = start + STREAM_WINDOW_BYTES - 1
        return f"bytes={start}-{end}", STREAM_WINDOW_BYTES, start
    try:
        end = int(end_s)
    except ValueError:
        return header, None, None
    if end < start:
        return header, None, None
    length = end - start + 1
    if length <= STREAM_WINDOW_BYTES:
        return header, length, start
    end = start + STREAM_WINDOW_BYTES - 1
    return f"bytes={start}-{end}", STREAM_WINDOW_BYTES, start


def _header_key(headers, name):
    folded = name.lower()
    for key in headers:
        if key.lower() == folded:
            return key
    return None


def _header_value(headers, name):
    key = _header_key(headers, name)
    if key is None:
        return None
    return headers[key]


def _set_header(headers, name, value):
    key = _header_key(headers, name)
    if key is not None and key != name:
        del headers[key]
    headers[name] = value


def _content_range_parts(value):
    if not value:
        return None
    match = _CONTENT_RANGE_RE.fullmatch(value.strip())
    if not match:
        return None
    start = int(match.group(1))
    end = int(match.group(2))
    if end < start:
        return None
    total_raw = match.group(3)
    total = None if total_raw == "*" else int(total_raw)
    return start, end, total


def _format_content_range(start, end, total):
    total_text = "*" if total is None else str(total)
    return f"bytes {start}-{end}/{total_text}"


def fit_stream_headers(response_headers, status, max_bytes, range_start):
    """Keep a clamped playback response a finished window, not an open stream."""
    if max_bytes is None or status not in (200, 206):
        return status
    length_raw = _header_value(response_headers, "content-length")
    content_length = None
    if length_raw and length_raw.strip().isdigit():
        content_length = int(length_raw.strip())
    if status == 206:
        parts = _content_range_parts(_header_value(response_headers, "content-range"))
        if parts is None:
            if content_length is not None and content_length > max_bytes:
                _set_header(response_headers, "Content-Length", str(max_bytes))
            return status
        start, end, total = parts
        if end - start + 1 <= max_bytes:
            return status
        end = start + max_bytes - 1
        _set_header(response_headers, "Content-Range", _format_content_range(start, end, total))
        _set_header(response_headers, "Content-Length", str(max_bytes))
        return 206
    if range_start != 0 or content_length is None or content_length <= max_bytes:
        return status
    _set_header(
        response_headers,
        "Content-Range",
        _format_content_range(0, max_bytes - 1, content_length),
    )
    _set_header(response_headers, "Content-Length", str(max_bytes))
    return 206


def open_cdn_stream(movie_id, range_header, preset=None):
    headers_base = {
        "User-Agent": REQUEST_HEADERS["User-Agent"],
        "Referer": f"{EINTHUSAN_ORIGIN}/",
        "Accept": "*/*",
    }
    preset_url = None
    preset_expires = None
    if preset:
        preset_url, preset_expires = preset
    if preset_url and preset_expires > time.time() + SIGNED_URL_SKEW_SECONDS:
        url = preset_url
    else:
        url = resolve_signed_url(movie_id, force_refresh=bool(preset_url))
    refreshed = False
    while True:
        last_response = None
        signature_rejected = False
        for candidate in cdn_host_candidates(url):
            headers = dict(headers_base)
            if range_header:
                headers["Range"] = range_header
            try:
                response = requests.get(
                    candidate,
                    headers=headers,
                    stream=True,
                    timeout=(10, 60),
                )
            except requests.RequestException:
                continue
            if response.status_code in (200, 206, 416):
                cached = _cdn_url_cache.get(movie_id)
                expires = cached["expires"] if cached else None
                if expires is None:
                    expires_values = parse_qs(urlparse(candidate).query).get("e") or []
                    expires = int(expires_values[0]) if expires_values else 0
                remember_signed_url(movie_id, candidate, expires)
                return response
            response.close()
            last_response = response
            if response.status_code == 403:
                signature_rejected = True
                break
            if response.status_code == 404:
                continue
            _cdn_url_cache.pop(movie_id, None)
            return response
        _cdn_url_cache.pop(movie_id, None)
        if not refreshed and (signature_rejected or last_response is None or last_response.status_code == 404):
            url = resolve_signed_url(movie_id, force_refresh=True)
            refreshed = True
            continue
        if last_response is not None:
            return last_response
        raise requests.RequestException("Failed to reach the video CDN.")


def json_response(payload, status=200, cache=False):
    response = jsonify(payload)
    response.status_code = status
    if cache and status < 400:
        response.headers["Cache-Control"] = EDGE_CACHE_CONTROL
    return response


def no_store(payload, status):
    response = jsonify(payload)
    response.status_code = status
    response.headers["Cache-Control"] = "no-store"
    return response


def parse_language():
    lang = (request.args.get("lang") or "").strip().lower()
    if lang not in LANGUAGES:
        return None
    return lang


def parse_tp():
    tp = (request.args.get("tp") or "alltime").strip()
    if tp in NAMED_TP or LAST_N_TP_RE.fullmatch(tp) or MONTH_TP_RE.fullmatch(tp):
        return tp
    return None


def parse_rating_filters():
    filters = {}
    for key in RATING_KEYS:
        raw = (request.args.get(key) or "0").strip()
        try:
            value = int(raw)
        except ValueError:
            return None
        if value not in RATING_MINS:
            return None
        filters[key] = value

    ratecount_raw = (request.args.get("ratecount") or "1").strip()
    try:
        ratecount = int(ratecount_raw)
    except ValueError:
        return None
    if ratecount not in RATECOUNTS:
        return None
    filters["ratecount"] = ratecount
    return filters


@app.route("/")
def index():
    return render_template("index.html", languages=LANGUAGES)


@app.route("/api/featured")
def featured():
    lang = parse_language()
    if lang is None:
        return jsonify({"results": [], "error": "Unsupported language."}), 400

    try:
        results = fetch_featured_results(lang)
    except requests.RequestException:
        return jsonify({"results": [], "error": "Failed to reach Einthusan browse."}), 502
    except ValueError as exc:
        return jsonify({"results": [], "error": str(exc)}), 502

    enrich_movie_posters(results, lang)
    return json_response({"results": results}, cache=True)


@app.route("/api/latest")
def latest():
    lang = parse_language()
    page_raw = (request.args.get("page") or "1").strip()
    try:
        page = int(page_raw)
    except ValueError:
        return jsonify({"results": [], "error": "Invalid page."}), 400

    if lang is None:
        return jsonify({"results": [], "error": "Unsupported language."}), 400
    if page < 1:
        return jsonify({"results": [], "error": "Invalid page."}), 400

    try:
        results, has_next = fetch_latest_results(lang, page)
    except requests.RequestException:
        return jsonify({"results": [], "error": "Failed to reach Einthusan latest."}), 502
    except ValueError as exc:
        return jsonify({"results": [], "error": str(exc)}), 502

    enrich_movie_posters(results, lang)
    return json_response(
        {
            "results": results,
            "page": page,
            "has_next": has_next,
            "has_prev": page > 1,
        },
        cache=True,
    )


@app.route("/api/top")
def top():
    lang = parse_language()
    tp = parse_tp()
    page_raw = (request.args.get("page") or "1").strip()
    try:
        page = int(page_raw)
    except ValueError:
        return jsonify({"results": [], "error": "Invalid page."}), 400

    if lang is None:
        return jsonify({"results": [], "error": "Unsupported language."}), 400
    if tp is None:
        return jsonify({"results": [], "error": "Invalid time period."}), 400
    if page < 1:
        return jsonify({"results": [], "error": "Invalid page."}), 400

    try:
        results, has_next = fetch_popularity_results(lang, tp, page)
    except requests.RequestException:
        return jsonify({"results": [], "error": "Failed to reach Einthusan popularity."}), 502
    except ValueError as exc:
        return jsonify({"results": [], "error": str(exc)}), 502

    enrich_movie_posters(results, lang)
    return json_response(
        {
            "results": results,
            "page": page,
            "has_next": has_next,
            "has_prev": page > 1,
            "tp": tp,
        },
        cache=True,
    )


@app.route("/api/pick")
def pick():
    lang = parse_language()
    filters = parse_rating_filters()
    page_raw = (request.args.get("page") or "1").strip()
    try:
        page = int(page_raw)
    except ValueError:
        return jsonify({"results": [], "error": "Invalid page."}), 400

    if lang is None:
        return jsonify({"results": [], "error": "Unsupported language."}), 400
    if filters is None:
        return jsonify({"results": [], "error": "Invalid rating filters."}), 400
    if page < 1:
        return jsonify({"results": [], "error": "Invalid page."}), 400

    try:
        results, has_next = fetch_rating_results(lang, filters, page)
    except requests.RequestException:
        return jsonify({"results": [], "error": "Failed to reach Einthusan ratings."}), 502
    except ValueError as exc:
        return jsonify({"results": [], "error": str(exc)}), 502

    enrich_movie_posters(results, lang)
    return json_response(
        {
            "results": results,
            "page": page,
            "has_next": has_next,
            "has_prev": page > 1,
            **filters,
        },
        cache=True,
    )


@app.route("/api/search")
def search():
    query = (request.args.get("q") or "").strip()
    lang = parse_language()

    if not query:
        return jsonify({"results": [], "error": "Missing search query."}), 400
    if lang is None:
        return jsonify({"results": [], "error": "Unsupported language."}), 400

    try:
        results = fetch_search_results(query, lang)
    except requests.RequestException:
        return jsonify({"results": [], "error": "Failed to reach Einthusan search."}), 502
    except ValueError as exc:
        return jsonify({"results": [], "error": str(exc)}), 502

    enrich_movie_posters(results, lang)
    return json_response({"results": results}, cache=True)


@app.route("/api/tmdb/credits/<int:tmdb_id>")
def tmdb_credits(tmdb_id):
    if tmdb_id < 1:
        return jsonify({"credits": [], "error": "Invalid id."}), 400
    if not tmdb_configured():
        return json_response({"credits": []}, cache=True)
    if tmdb_id in _tmdb_credits_cache:
        return json_response({"credits": _tmdb_credits_cache[tmdb_id]}, cache=True)

    credits = []
    try:
        payload = tmdb_get(TMDB_CREDITS_URL.format(movie_id=tmdb_id))
        credits = summarize_tmdb_credits(payload)
    except (requests.RequestException, ValueError, TypeError, KeyError):
        credits = []

    _tmdb_credits_cache[tmdb_id] = credits
    return json_response({"credits": credits}, cache=True)


@app.route("/api/stream/<movie_id>")
def stream_movie(movie_id):
    if not MOVIE_ID_RE.fullmatch(movie_id):
        return no_store({"error": "Invalid movie id."}, 400)

    if request.args.get("ticket") == "1":
        try:
            src = stream_src_for(movie_id, resolve_signed_url(movie_id))
        except ValueError:
            return no_store({"error": "Video file was not found on the CDN."}, 404)
        except requests.RequestException:
            return no_store({"error": "Failed to reach the video CDN."}, 502)
        return no_store({"src": src}, 200)

    try:
        preset = ticket_from_request()
    except ValueError:
        return no_store({"error": "Invalid video URL."}, 400)

    download = request.args.get("download") == "1"
    range_header = request.headers.get("Range")
    max_bytes = None
    range_start = None
    if not download:
        range_header, max_bytes, range_start = clamp_playback_range(range_header)

    try:
        upstream = open_cdn_stream(movie_id, range_header, preset)
    except ValueError:
        return no_store({"error": "Video file was not found on the CDN."}, 404)
    except requests.RequestException:
        return no_store({"error": "Failed to reach the video CDN."}, 502)

    if upstream.status_code not in (200, 206, 416):
        upstream.close()
        return no_store({"error": "Video file was not found on the CDN."}, 404)

    response_headers = {}
    for key, value in upstream.headers.items():
        if key.lower() in FORWARD_STREAM_HEADERS:
            response_headers[key] = value
    lower_keys = {key.lower() for key in response_headers}
    if "accept-ranges" not in lower_keys:
        response_headers["Accept-Ranges"] = "bytes"
    if "content-type" not in lower_keys:
        response_headers["Content-Type"] = "video/mp4"
    if download:
        raw_name = UNSAFE_FILENAME_RE.sub("", (request.args.get("filename") or "").strip()).strip(" .")
        if not raw_name:
            raw_name = f"D{movie_id}"
        if not raw_name.lower().endswith(".mp4"):
            raw_name = f"{raw_name}.mp4"
        ascii_name = raw_name.encode("ascii", "ignore").decode("ascii").strip(" .") or f"D{movie_id}.mp4"
        if not ascii_name.lower().endswith(".mp4"):
            ascii_name = f"{ascii_name}.mp4"
        response_headers["Content-Disposition"] = (
            f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(raw_name)}'
        )
    status = fit_stream_headers(response_headers, upstream.status_code, max_bytes, range_start)
    response_headers["Cache-Control"] = "no-store"

    def generate():
        remaining = max_bytes if status == 206 else None
        try:
            for chunk in upstream.iter_content(chunk_size=256 * 1024):
                if not chunk:
                    continue
                if remaining is None:
                    yield chunk
                    continue
                if remaining <= 0:
                    break
                if len(chunk) > remaining:
                    yield chunk[:remaining]
                    break
                remaining -= len(chunk)
                yield chunk
        finally:
            upstream.close()

    return Response(
        stream_with_context(generate()),
        status=status,
        headers=response_headers,
    )


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=True, threaded=True)
