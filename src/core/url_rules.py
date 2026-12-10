"""Pure URL/title normalization rules shared by Discovery and Curator.

Offline helpers only: no network access, no model calls. They decide whether a
URL looks like a job *listing/search* page (not a single posting) and build a
secondary identity key used to catch duplicates whose raw fingerprint differs
only by URL variants or paraphrased descriptions.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

# Query keys that only change navigation/language/sorting/tracking, never the posting.
NAV_QUERY_KEYS = frozenset({
    "locale", "lang", "language", "hl", "tri", "sort", "order", "orderby",
    "ref", "fbclid", "gclid",
})

# Last path segment typical of listing/search pages (EN/FR/NL/DE variants).
LISTING_PATH_SEGMENTS = frozenset({
    "jobs", "job", "offres", "offre", "offers", "vacancies", "vacancy",
    "vacatures", "careers", "career", "search", "find-jobs", "job-search",
    "jobsearch", "positions", "opportunities", "stellen", "emplois", "recherche",
})

_GENDER_MARKERS = re.compile(
    r"\(\s*(?:f/h|h/f|f/m|m/f|m/w/d|w/m/d|m/f/d|f/m/d|all genders?)\s*\)"
    r"|(?<![a-z0-9])(?:f/m|m/f|h/f|f/h|m/w/d|w/m/d)(?![a-z0-9])"
)
_TITLE_SEPARATORS = re.compile(r"[\s\-\u2010-\u2015:;,./()\[\]|\u00b7]+")


def _norm_path(path: str) -> str:
    collapsed = re.sub(r"/{2,}", "/", path or "/")
    if len(collapsed) > 1:
        collapsed = collapsed.rstrip("/")
    return collapsed or "/"


def normalize_url(url: str | None) -> str:
    """Canonical form for comparison: lowercase scheme/host, no fragment,
    no trailing slash, navigation/tracking query keys dropped, query sorted.
    Path case is preserved (IDs can be case-sensitive)."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return raw
    query = sorted(
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if k.casefold() not in NAV_QUERY_KEYS and not k.casefold().startswith("utm_")
    )
    return urlunparse((
        parsed.scheme.lower(),
        parsed.netloc.lower(),
        _norm_path(parsed.path),
        "",
        urlencode(query),
        "",
    ))


def is_listing_like_url(url: str | None, *, seed_url: str | None = None) -> bool:
    """True when the URL looks like a listing/search page rather than one posting.

    Rules: site root; last path segment is a generic listing word
    (e.g. /en/jobs, /nl/jobs, /jobs/search, /public/classic/en/offres);
    or same host+path as the seed (query variants like ?is_active=0, ?locale=fr).
    """
    parsed = urlparse(str(url or "").strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False
    if seed_url:
        seed = urlparse(seed_url)
        if seed.netloc.lower() == parsed.netloc.lower() and _norm_path(seed.path) == _norm_path(parsed.path):
            return True
    segments = [s.casefold() for s in parsed.path.split("/") if s]
    if not segments:
        return True
    return segments[-1] in LISTING_PATH_SEGMENTS


def normalize_title(title: str | None) -> str:
    """Casefold, unify quotes/dashes, drop gender markers (F/M, H/F, m/w/d) and punctuation."""
    text = unicodedata.normalize("NFKC", str(title or "")).casefold()
    text = text.replace("\u2019", "'").replace("\u2018", "'").replace("`", "'")
    text = _GENDER_MARKERS.sub(" ", text)
    text = _TITLE_SEPARATORS.sub(" ", text)
    return " ".join(text.split())


def _norm_text(value) -> str:
    return " ".join(str(value or "").casefold().split())


def alt_identity_key(item: dict) -> str | None:
    """Secondary identity: canonical posting URL + normalized title + professor/group + team.

    Returns None when the posting URL is missing or listing-like, so records that
    only point to a listing page are never merged by this key (SPEC: do not merge
    only because of same institution or similar title).
    """
    url = (
        item.get("application_url")
        or item.get("canonical_apply_url")
        or item.get("source_url")
        or ""
    )
    url = str(url).strip()
    if not url or is_listing_like_url(url):
        return None
    title = normalize_title(item.get("title"))
    if not title:
        return None
    parts = [
        normalize_url(url),
        title,
        _norm_text(item.get("professor_or_group") or item.get("professor") or item.get("lab")),
        _norm_text(item.get("team")),
    ]
    return "alt:" + hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()
