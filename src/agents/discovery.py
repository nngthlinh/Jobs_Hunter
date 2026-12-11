"""Discovery / Source Scout agent with custom seeds, pagination, and bounded detail crawling."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
import hashlib
import http.client
from html.parser import HTMLParser
import json
from pathlib import Path
import queue
import re
import threading
from typing import Any, Callable, Iterable, Protocol, Sequence
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

from src.config import DAILY_NEW_TARGET_JOBS, DEFAULT_USER_AGENT, FIRST_DAY_TARGET_JOBS
from src.core.posting_extraction import extract_postings
from src.core.url_rules import alt_identity_key, is_listing_like_url, normalize_url
from .llm_client import ChatCompletionsClient, InvalidModelJsonError, LLMTimeoutError

HttpFetcher = Callable[[str], tuple[int, bytes, str]]

MAX_SAFE_PAGES = 30
MAX_SAFE_DETAIL_LINKS = 100
DEFAULT_DETAIL_HINTS = (
    "/job",
    "/jobs/",
    "/position",
    "/vacanc",
    "/phd",
    "/offer",
    "/posting",
    "/career",
    "/recruit",
)
NEXT_PAGE_LABELS = frozenset({
    "next", "next >", "next page", "next »", "»", "›", ">",
    "suivant", "page suivante",
    "volgende", "volgende pagina",
    "weiter", "nächste", "nächste seite",
})
NEXT_PAGE_ATTR_HINTS = (
    "next page", "go to next", "page suivante", "volgende pagina", "nächste seite",
)


@dataclass(frozen=True)
class SourceSeed:
    """Definition of a job source connector target."""

    source_id: str
    name: str
    url: str
    connector_type: str  # "json_api" | "rss" | "html" | "fixture"
    region: str = "EU"
    role_scope: str = "PhD & Industry"
    organization: str = ""
    country: str = ""
    max_pages: int = 5
    follow_detail_links: bool = True
    max_detail_links: int = 25
    detail_url_patterns: tuple[str, ...] = ()
    page_param: str = ""
    page_start: int = 1
    page_step: int = 1
    query_param: str = ""
    queries: tuple[str, ...] = ()


@dataclass(frozen=True)
class DiscoveryResult:
    """Output of Discovery / Source Scout before matching."""

    candidates: list[dict[str, Any]]
    target_count: int
    new_verified_count: int
    duplicates_skipped: int
    unverified_skipped: int
    shortfall: int
    shortfall_reported: bool
    sources_checked: list[dict[str, Any]] = field(default_factory=list)
    listing_pages_rejected: int = 0
    unverified_reasons: dict[str, int] = field(default_factory=dict)


DEFAULT_EU_SEEDS: tuple[SourceSeed, ...] = (
    # --- Nordic Official University & Research Portals (Priority: DK, FI, NO, SE) ---
    SourceSeed(
        source_id="dtu_dk_jobs",
        name="Technical University of Denmark (DTU)",
        url="https://www.dtu.dk/english/about/job-and-career/vacant-positions",
        connector_type="html",
        region="EU (Denmark)",
        role_scope="PhD & Research",
        organization="Technical University of Denmark (DTU)",
        country="Denmark",
        max_pages=3,
        max_detail_links=25,
    ),
    SourceSeed(
        source_id="ku_dk_phd",
        name="University of Copenhagen (KU) PhD Vacancies",
        url="https://employment.ku.dk/phd/",
        connector_type="html",
        region="EU (Denmark)",
        role_scope="PhD & Research",
        organization="University of Copenhagen",
        country="Denmark",
        max_pages=3,
        max_detail_links=25,
        detail_url_patterns=("show=", "/phd/"),
    ),
    SourceSeed(
        source_id="au_dk_jobs",
        name="Aarhus University Vacant Positions",
        url="https://international.au.dk/about/profile/vacant-positions",
        connector_type="html",
        region="EU (Denmark)",
        role_scope="PhD & Research",
        organization="Aarhus University",
        country="Denmark",
        max_pages=3,
        max_detail_links=25,
    ),
    SourceSeed(
        source_id="aau_dk_jobs",
        name="Aalborg University Vacancies",
        url="https://www.vacancies.aau.dk/",
        connector_type="html",
        region="EU (Denmark)",
        role_scope="PhD & Research",
        organization="Aalborg University",
        country="Denmark",
        max_pages=3,
        max_detail_links=25,
        detail_url_patterns=("/show-vacancy", "/vacancy"),
    ),
    SourceSeed(
        source_id="aalto_fi_jobs",
        name="Aalto University Open Positions",
        url="https://www.aalto.fi/en/open-positions",
        connector_type="html",
        region="EU (Finland)",
        role_scope="PhD & Research",
        organization="Aalto University",
        country="Finland",
        max_pages=3,
        max_detail_links=25,
        detail_url_patterns=("/open-positions/",),
    ),
    SourceSeed(
        source_id="helsinki_fi_jobs",
        name="University of Helsinki Open Positions",
        url="https://www.helsinki.fi/en/about-us/careers/open-positions",
        connector_type="html",
        region="EU (Finland)",
        role_scope="PhD & Research",
        organization="University of Helsinki",
        country="Finland",
        max_pages=3,
        max_detail_links=25,
    ),
    SourceSeed(
        source_id="tuni_fi_jobs",
        name="Tampere University Open Positions",
        url="https://www.tuni.fi/en/about-us/working-at-tampere-university/open-positions",
        connector_type="html",
        region="EU (Finland)",
        role_scope="PhD & Research",
        organization="Tampere University",
        country="Finland",
        max_pages=3,
        max_detail_links=25,
    ),
    SourceSeed(
        source_id="jobbnorge_no_jobs",
        name="Jobbnorge Norway Academic & Research Portal",
        url="https://www.jobbnorge.no/en/available-jobs",
        connector_type="html",
        region="EU/EEA (Norway)",
        role_scope="PhD & Research",
        country="Norway",
        max_pages=4,
        max_detail_links=25,
        detail_url_patterns=("/available-jobs/job/",),
        page_param="page",
        page_start=1,
    ),
    SourceSeed(
        source_id="ntnu_no_jobs",
        name="NTNU Vacancies",
        url="https://www.ntnu.edu/vacancies",
        connector_type="html",
        region="EU/EEA (Norway)",
        role_scope="PhD & Research",
        organization="NTNU",
        country="Norway",
        max_pages=3,
        max_detail_links=25,
    ),
    SourceSeed(
        source_id="uio_no_jobs",
        name="University of Oslo (UiO) Vacancies",
        url="https://www.uio.no/english/about/vacancies/",
        connector_type="html",
        region="EU/EEA (Norway)",
        role_scope="PhD & Research",
        organization="University of Oslo",
        country="Norway",
        max_pages=3,
        max_detail_links=25,
    ),
    SourceSeed(
        source_id="kth_se_jobs",
        name="KTH Royal Institute of Technology Vacancies",
        url="https://www.kth.se/en/om/work-at-kth/lediga-jobb-pa-kth-1.572149",
        connector_type="html",
        region="EU (Sweden)",
        role_scope="PhD & Research",
        organization="KTH Royal Institute of Technology",
        country="Sweden",
        max_pages=3,
        max_detail_links=25,
    ),
    SourceSeed(
        source_id="chalmers_se_jobs",
        name="Chalmers University of Technology Vacancies",
        url="https://www.chalmers.se/en/about-chalmers/work-with-us/vacancies/",
        connector_type="html",
        region="EU (Sweden)",
        role_scope="PhD & Research",
        organization="Chalmers University of Technology",
        country="Sweden",
        max_pages=3,
        max_detail_links=25,
    ),
    # --- Core EU PhD & University Portals ---
    SourceSeed(
        source_id="euraxess_eu",
        name="EURAXESS EU Research & PhD Portal",
        url="https://euraxess.ec.europa.eu/jobs/search",
        connector_type="html",
        region="EU",
        role_scope="PhD & Research",
        max_pages=5,
        max_detail_links=25,
        # Detail URL shape observed in saved run: /jobs/485622
        detail_url_patterns=(r"re:^/jobs/\d+/?$",),
        page_param="page",
        page_start=0,
    ),
    SourceSeed(
        source_id="academic_transfer_nl",
        name="AcademicTransfer Netherlands",
        url="https://www.academictransfer.com/en/jobs/",
        connector_type="html",
        region="EU (Netherlands)",
        role_scope="PhD & Research",
        max_pages=5,
        max_detail_links=25,
        # Detail URL shape observed in saved run: /en/jobs/366166/<slug>/
        detail_url_patterns=(r"re:^/(?:en|nl)/jobs/\d+(?:/|$)",),
        page_param="page",
        page_start=1,
    ),
    SourceSeed(
        source_id="academic_positions_eu",
        name="AcademicPositions Europe",
        url="https://academicpositions.com/find-jobs",
        connector_type="html",
        region="EU",
        role_scope="PhD & Academic",
        max_pages=5,
        max_detail_links=25,
        detail_url_patterns=(r"re:^/ad/",),
        page_param="page",
        page_start=1,
    ),
    SourceSeed(
        source_id="eth_zurich_jobs",
        name="ETH Zurich Careers",
        url="https://jobs.ethz.ch/",
        connector_type="html",
        region="EU/CH",
        role_scope="PhD & Engineering",
        max_pages=5,
        max_detail_links=30,
        # Detail URL shape observed in saved run: /job/view/JOPG_ethz_...
        detail_url_patterns=("/job/view/",),
    ),
    SourceSeed(
        source_id="inria_fr",
        name="Inria Recruitment",
        url="https://jobs.inria.fr/",
        connector_type="html",
        region="EU (France)",
        role_scope="PhD & Research Engineer",
        max_pages=5,
        max_detail_links=30,
        # Detail URL shape observed in saved run: /public/classic/fr/offres/2026-10501
        detail_url_patterns=(r"re:/offres/\d{4}-\d+/?$",),
        page_param="page",
        page_start=1,
    ),
    # --- Structured JSON APIs (EU priority & Global remote Industry) ---
    SourceSeed(
        source_id="arbeitnow_eu_api",
        name="Arbeitnow EU Job Board API",
        url="https://www.arbeitnow.com/api/job-board-api",
        connector_type="json_api",
        region="EU (Germany/Europe)",
        role_scope="Industry",
        max_pages=8,
        follow_detail_links=False,
        page_param="page",
        page_start=1,
    ),
    SourceSeed(
        source_id="remotive_global_api",
        name="Remotive Global Remote Jobs API",
        url="https://remotive.com/api/remote-jobs",
        connector_type="json_api",
        region="Global / EU Remote",
        role_scope="Industry",
        max_pages=1,
        follow_detail_links=False,
    ),
    SourceSeed(
        source_id="jobicy_eu_api",
        name="Jobicy Europe Remote Jobs API",
        url="https://jobicy.com/api/v2/remote-jobs?count=50&geo=europe",
        connector_type="json_api",
        region="EU Remote",
        role_scope="Industry",
        max_pages=1,
        follow_detail_links=False,
    ),
    # --- Additional EU PhD & University Portals ---
    SourceSeed(
        source_id="findaphd_eu",
        name="FindAPhD Europe",
        url="https://www.findaphd.com/phds/europe/",
        connector_type="html",
        region="EU",
        role_scope="PhD & Research",
        max_pages=5,
        max_detail_links=25,
        detail_url_patterns=(r"re:/phds/project/",),
        page_param="PG",
        page_start=1,
    ),
    SourceSeed(
        source_id="epfl_ch_jobs",
        name="EPFL Careers",
        url="https://careers.epfl.ch/search/",
        connector_type="html",
        region="EU/CH",
        role_scope="PhD & Engineering",
        organization="EPFL",
        max_pages=4,
        max_detail_links=25,
        detail_url_patterns=("/job/",),
        page_param="startrow",
        page_start=0,
        page_step=25,
    ),
    SourceSeed(
        source_id="tu_delft_nl_jobs",
        name="TU Delft Careers",
        url="https://careers.tudelft.nl/search/",
        connector_type="html",
        region="EU (Netherlands)",
        role_scope="PhD & Research",
        organization="TU Delft",
        max_pages=4,
        max_detail_links=25,
        detail_url_patterns=("/job/",),
        page_param="startrow",
        page_start=0,
        page_step=25,
    ),
)


def resolve_seeds_file(output_dir: str | Path) -> Path | None:
    """Locate optional sources_seeds.json under output_dir, state/, or its parent Drive folder."""
    out = Path(output_dir)
    for candidate in (
        out / "sources_seeds.json",
        out / "state" / "sources_seeds.json",
        out.parent / "sources_seeds.json",
    ):
        if candidate.is_file():
            return candidate
    return None


def _parse_seed_dict(raw: dict[str, Any]) -> SourceSeed:
    for req in ("source_id", "name", "url", "connector_type"):
        if not str(raw.get(req) or "").strip():
            raise ValueError(f"Seed entry missing required field: {req}")
    patterns = raw.get("detail_url_patterns") or ()
    if isinstance(patterns, str):
        patterns = (patterns,)
    queries = raw.get("queries") or ()
    if isinstance(queries, str):
        queries = (queries,)
    return SourceSeed(
        source_id=str(raw["source_id"]).strip(),
        name=str(raw["name"]).strip(),
        url=str(raw["url"]).strip(),
        connector_type=str(raw["connector_type"]).strip(),
        region=str(raw.get("region") or "EU"),
        role_scope=str(raw.get("role_scope") or "PhD & Industry"),
        organization=str(raw.get("organization") or ""),
        country=str(raw.get("country") or ""),
        max_pages=max(1, min(MAX_SAFE_PAGES, int(raw.get("max_pages", 5)))),
        follow_detail_links=bool(raw.get("follow_detail_links", True)),
        max_detail_links=max(0, min(MAX_SAFE_DETAIL_LINKS, int(raw.get("max_detail_links", 25)))),
        detail_url_patterns=tuple(str(p) for p in patterns if str(p).strip()),
        page_param=str(raw.get("page_param") or "").strip(),
        page_start=int(raw.get("page_start", 1)),
        page_step=max(1, int(raw.get("page_step", 1))),
        query_param=str(raw.get("query_param") or "").strip(),
        queries=tuple(str(q).strip() for q in queries if str(q).strip()),
    )


def load_source_seeds(
    seeds_path: str | Path,
    *,
    defaults: Sequence[SourceSeed] = DEFAULT_EU_SEEDS,
) -> list[SourceSeed]:
    """Load custom SourceSeeds from sources_seeds.json and merge/replace defaults."""
    raw_text = Path(seeds_path).read_text(encoding="utf-8-sig").strip()
    if not raw_text:
        return list(defaults)
    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in sources_seeds file {seeds_path}: {exc}") from exc
    if isinstance(payload, list):
        raw_seeds = payload
        replace_defaults = False
    elif isinstance(payload, dict):
        raw_seeds = payload.get("seeds") or []
        replace_defaults = bool(payload.get("replace_defaults", False))
    else:
        raise ValueError("sources_seeds.json must be a JSON list or {seeds, replace_defaults} object.")

    custom = [_parse_seed_dict(item) for item in raw_seeds]
    if replace_defaults:
        return custom
    by_id = {s.source_id: s for s in defaults}
    for s in custom:
        by_id[s.source_id] = s
    return list(by_id.values())


MAX_HTTP_BODY_BYTES = 2_000_000
BINARY_URL_SUFFIXES = (
    ".pdf", ".zip", ".tar", ".gz", ".doc", ".docx", ".xls", ".xlsx",
    ".ppt", ".pptx", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".mp4", ".mp3",
)


def default_http_fetcher(url: str, timeout: int = 20) -> tuple[int, bytes, str]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json;q=0.8,*/*;q=0.7",
            "Accept-Language": "en-US,en;q=0.9",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", resp.getcode())
            ctype = resp.headers.get("Content-Type", "")
            return int(status), resp.read(MAX_HTTP_BODY_BYTES), ctype
    except urllib.error.HTTPError as exc:
        return int(exc.code), b"", ""
    except (urllib.error.URLError, TimeoutError, http.client.HTTPException, OSError):
        return 0, b"", ""


class SourceConnector(Protocol):
    seed: SourceSeed

    def fetch_postings(
        self,
        *,
        fetcher: HttpFetcher,
        llm_client: ChatCompletionsClient | None = None,
        model: str | None = None,
    ) -> list[dict[str, Any]]: ...


def _raw_identity_key(item: dict[str, Any]) -> str:
    apply_route = str(
        item.get("application_url") or item.get("canonical_apply_url") or ""
    ).strip()
    parts = [
        str(item.get("organization") or item.get("employer") or "").strip().casefold(),
        str(item.get("title") or "").strip().casefold(),
        str(item.get("professor_or_group") or item.get("professor") or item.get("lab") or "").strip().casefold(),
        str(item.get("team") or "").strip().casefold(),
        apply_route or str(item.get("source_url") or "").strip(),
        hashlib.sha256(str(item.get("description") or "").strip().encode("utf-8")).hexdigest()[:16],
    ]
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


def _missing_verifiable_fields(item: dict[str, Any]) -> list[str]:
    missing: list[str] = []
    if not str(item.get("title") or "").strip():
        missing.append("missing_title")
    if not str(item.get("source_url") or "").strip():
        missing.append("missing_source_url")
    if not str(item.get("organization") or item.get("employer") or "").strip():
        missing.append("missing_organization")
    if not str(item.get("description") or "").strip():
        missing.append("missing_description")
    return missing


def _has_verifiable_fields(item: dict[str, Any]) -> bool:
    return not _missing_verifiable_fields(item)


def _empty_connector_stats() -> dict[str, Any]:
    return {
        "pages_visited": 0,
        "pages_succeeded": 0,
        "http_status_counts": {},
        "detail_links_found": 0,
        "detail_pages_fetched": 0,
        "listing_pages_rejected": 0,
        "llm_extraction_errors": 0,
        "pagination_next_used": 0,
    }


def _record_http_status(stats: dict[str, Any], status: int) -> None:
    counts = stats.setdefault("http_status_counts", {})
    key = str(int(status))
    counts[key] = int(counts.get(key, 0)) + 1


def _with_query_param(url: str, key: str, value: str) -> str:
    parsed = urlparse(url)
    pairs = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k != key]
    pairs.append((key, str(value)))
    return urlunparse((
        parsed.scheme,
        parsed.netloc,
        parsed.path,
        parsed.params,
        urlencode(pairs),
        "",
    ))


def _seed_entry_urls(seed: SourceSeed) -> list[str]:
    if seed.query_param and seed.queries:
        return [_with_query_param(seed.url, seed.query_param, q) for q in seed.queries]
    return [seed.url]


class _LinkAndTextParser(HTMLParser):
    """Extract clean readable text plus <link rel=next> and <a href> links."""

    SKIP_TAGS = {"script", "style", "noscript", "svg"}

    def __init__(self):
        super().__init__()
        self._skip_depth = 0
        self._in_anchor = False
        self._current_href: str | None = None
        self._current_rel: str = ""
        self._current_label: str = ""
        self._anchor_text: list[str] = []
        self.text_parts: list[str] = []
        self.next_links: list[str] = []
        self.anchors: list[tuple[str, str, str, str]] = []  # (href, rel, text, aria_or_title)

    def handle_starttag(self, tag, attrs):
        tag_l = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag_l in self.SKIP_TAGS:
            self._skip_depth += 1
            return
        if tag_l == "link":
            rel = attr_map.get("rel", "").casefold()
            href = attr_map.get("href", "").strip()
            if "next" in rel.split() and href:
                self.next_links.append(href)
        elif tag_l == "a":
            self._in_anchor = True
            self._current_href = attr_map.get("href", "").strip()
            self._current_rel = attr_map.get("rel", "").casefold()
            aria = attr_map.get("aria-label", "").strip()
            title = attr_map.get("title", "").strip()
            self._current_label = " ".join(p for p in (aria, title) if p)
            self._anchor_text = []

    def handle_endtag(self, tag):
        tag_l = tag.lower()
        if tag_l in self.SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if tag_l == "a" and self._in_anchor:
            text = " ".join(" ".join(self._anchor_text).split())
            if self._current_href:
                self.anchors.append((self._current_href, self._current_rel, text, self._current_label))
                if "next" in self._current_rel.split():
                    self.next_links.append(self._current_href)
            self._in_anchor = False
            self._current_href = None
            self._current_rel = ""
            self._current_label = ""
            self._anchor_text = []

    def handle_data(self, data):
        if self._skip_depth > 0:
            return
        self.text_parts.append(data)
        if self._in_anchor:
            self._anchor_text.append(data)


def _parse_html_page(html: str) -> tuple[str, list[str], list[tuple[str, str, str, str]]]:
    parser = _LinkAndTextParser()
    parser.feed(html)
    parser.close()
    clean_text = " ".join(" ".join(parser.text_parts).split())
    return clean_text, parser.next_links, parser.anchors


def _find_next_page_url(
    next_links: list[str],
    anchors: Sequence[tuple[str, ...]],
    base_url: str,
) -> str | None:
    base_host = urlparse(base_url).netloc
    for raw_href in next_links:
        resolved = urljoin(base_url, raw_href)
        if urlparse(resolved).scheme in {"http", "https"} and urlparse(resolved).netloc == base_host:
            return resolved
    for anchor in anchors:
        href = anchor[0]
        rel = anchor[1] if len(anchor) > 1 else ""
        text = anchor[2] if len(anchor) > 2 else ""
        label = anchor[3] if len(anchor) > 3 else ""
        t_low = text.casefold()
        l_low = label.casefold()
        is_next = (
            "next" in rel.split()
            or t_low in NEXT_PAGE_LABELS
            or l_low in NEXT_PAGE_LABELS
            or any(hint in l_low for hint in NEXT_PAGE_ATTR_HINTS)
        )
        if is_next:
            resolved = urljoin(base_url, href)
            if urlparse(resolved).scheme in {"http", "https"} and urlparse(resolved).netloc == base_host:
                return resolved
    return None


def _url_matches_patterns(path_and_query: str, patterns: tuple[str, ...]) -> bool:
    """Match detail patterns against path(+query) only, never against scheme/host.

    Plain patterns are case-insensitive substrings; patterns prefixed with "re:"
    are case-insensitive regular expressions.
    """
    low = path_and_query.casefold()
    for pattern in patterns:
        if pattern.startswith("re:"):
            try:
                if re.search(pattern[3:], path_and_query, flags=re.IGNORECASE):
                    return True
            except re.error:
                continue
        elif pattern.casefold() in low:
            return True
    return False


def _extract_detail_links(
    anchors: Sequence[tuple[str, ...]],
    base_url: str,
    patterns: tuple[str, ...],
    exclude_urls: set[str],
    limit: int,
    *,
    seed_url: str | None = None,
) -> list[str]:
    """Select same-host links that look like single postings.

    - Hints/patterns are matched on path+query only (the host "jobs.example"
      must not satisfy the "/job" hint).
    - Listing/search URLs (site root, /jobs, /offres, seed path with other
      query such as ?is_active=0 or ?locale=fr) are never treated as details.
    - Comparison uses normalized URLs (trailing slash, nav/tracking params).
    """
    if limit <= 0:
        return []
    base_parsed = urlparse(base_url)
    hints = tuple(patterns) if patterns else DEFAULT_DETAIL_HINTS
    excluded_norm = {normalize_url(u) for u in exclude_urls}
    excluded_norm.add(normalize_url(base_url))
    candidates: list[str] = []
    seen: set[str] = set()
    for anchor in anchors:
        href = anchor[0]
        rel = anchor[1] if len(anchor) > 1 else ""
        if "next" in rel.split():
            continue
        if href.startswith(("#", "mailto:", "javascript:")):
            continue
        resolved = urljoin(base_url, href).split("#", 1)[0]
        parsed = urlparse(resolved)
        if parsed.scheme not in {"http", "https"} or parsed.netloc != base_parsed.netloc:
            continue
        if parsed.path.casefold().endswith(BINARY_URL_SUFFIXES):
            continue
        norm = normalize_url(resolved)
        if norm in excluded_norm or norm in seen:
            continue
        if is_listing_like_url(resolved, seed_url=seed_url or base_url):
            continue
        path_and_query = parsed.path + (("?" + parsed.query) if parsed.query else "")
        if _url_matches_patterns(path_and_query, hints):
            seen.add(norm)
            candidates.append(resolved)
            if len(candidates) >= limit:
                break
    return candidates


def _chunk_text(text: str, *, chunk_size: int = 16000, overlap: int = 400, max_chunks: int = 3) -> list[str]:
    if not text:
        return []
    if len(text) <= chunk_size:
        return [text]
    chunks: list[str] = []
    start = 0
    while start < len(text) and len(chunks) < max_chunks:
        end = start + chunk_size
        chunks.append(text[start:end])
        if end >= len(text):
            break
        start = max(0, end - overlap)
    return chunks


class JsonApiConnector:
    """Connector for JSON job-board APIs with pagination, query fan-out, and field aliases."""

    def __init__(self, seed: SourceSeed):
        self.seed = seed
        self.last_stats: dict[str, Any] = _empty_connector_stats()

    @staticmethod
    def _extract_items_and_next(data: Any) -> tuple[list[Any], str | None, bool]:
        if isinstance(data, list):
            return data, None, False
        if not isinstance(data, dict):
            return [], None, False
        items: Any = None
        for key in ("jobs", "items", "opportunities", "results", "postings", "vacancies", "data"):
            val = data.get(key)
            if isinstance(val, list):
                items = val
                break
            if isinstance(val, dict):
                for inner in ("jobs", "items", "results", "opportunities"):
                    if isinstance(val.get(inner), list):
                        items = val[inner]
                        break
                if items is not None:
                    break
        pagination = data.get("pagination") if isinstance(data.get("pagination"), dict) else {}
        links = data.get("links") if isinstance(data.get("links"), dict) else {}
        has_explicit_next = (
            "next" in data
            or "next_page_url" in data
            or "next" in pagination
            or "next" in links
        )
        raw_next = (
            data.get("next")
            or data.get("next_page_url")
            or pagination.get("next")
            or links.get("next")
        )
        return (items if isinstance(items, list) else []), (str(raw_next) if raw_next else None), has_explicit_next

    def fetch_postings(
        self,
        *,
        fetcher: HttpFetcher,
        llm_client: ChatCompletionsClient | None = None,
        model: str | None = None,
    ) -> list[dict[str, Any]]:
        self.last_stats = _empty_connector_stats()
        results: list[dict[str, Any]] = []
        visited: set[str] = set()
        max_pages = max(1, min(MAX_SAFE_PAGES, self.seed.max_pages))

        for entry_url in _seed_entry_urls(self.seed):
            next_url: str | None = entry_url
            for page_idx in range(max_pages):
                if not next_url:
                    break
                norm_next = normalize_url(next_url)
                if norm_next in visited:
                    break
                visited.add(norm_next)
                self.last_stats["pages_visited"] += 1
                status, body, _ = fetcher(next_url)
                _record_http_status(self.last_stats, status)
                if not 200 <= status < 300 or not body:
                    break
                try:
                    data = json.loads(body.decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    break
                self.last_stats["pages_succeeded"] += 1
                items, raw_next, has_explicit_next = self._extract_items_and_next(data)
                if not items:
                    break

                for raw in items:
                    if not isinstance(raw, dict):
                        continue
                    categories = raw.get("categories") if isinstance(raw.get("categories"), dict) else {}
                    org = (
                        raw.get("organization")
                        or raw.get("employer")
                        or raw.get("company_name")
                        or raw.get("companyName")
                        or raw.get("company")
                        or raw.get("institution")
                        or self.seed.organization
                        or self.seed.name
                    )
                    title = (
                        raw.get("title")
                        or raw.get("jobTitle")
                        or raw.get("position")
                        or raw.get("name")
                        or raw.get("text")
                        or ""
                    )
                    desc = (
                        raw.get("description")
                        or raw.get("jobDescription")
                        or raw.get("descriptionPlain")
                        or raw.get("jobExcerpt")
                        or raw.get("summary")
                        or raw.get("content")
                        or ""
                    )
                    src_url = (
                        raw.get("source_url")
                        or raw.get("url")
                        or raw.get("absolute_url")
                        or raw.get("hostedUrl")
                        or raw.get("link")
                        or next_url
                    )
                    apply_url = (
                        raw.get("application_url")
                        or raw.get("apply_url")
                        or raw.get("applyUrl")
                        or raw.get("source_url")
                        or raw.get("url")
                        or raw.get("absolute_url")
                        or ""
                    )
                    country = (
                        raw.get("country")
                        or raw.get("location")
                        or raw.get("candidate_required_location")
                        or raw.get("jobGeo")
                        or categories.get("location")
                        or self.seed.country
                        or self.seed.region
                    )
                    role_type = (
                        raw.get("role_type")
                        or raw.get("opportunity_type")
                        or raw.get("job_type")
                        or raw.get("jobType")
                        or raw.get("category")
                        or self.seed.role_scope
                        or "PhD / Industry"
                    )
                    if isinstance(role_type, list):
                        role_type = ", ".join(str(x) for x in role_type if x)
                    results.append({
                        "source_id": self.seed.source_id,
                        "source_name": self.seed.name,
                        "organization": org,
                        "title": title,
                        "role_type": role_type,
                        "tracks": raw.get("tracks") or raw.get("tags") or [],
                        "country": country,
                        "professor_or_group": raw.get("professor_or_group") or raw.get("professor") or raw.get("lab") or "",
                        "team": raw.get("team") or categories.get("team") or "",
                        "description": desc,
                        "source_url": src_url,
                        "application_url": apply_url,
                        "application_method": raw.get("application_method") or "Online portal",
                        "deadline": raw.get("deadline") or raw.get("deadline_at") or raw.get("validThrough") or raw.get("closing_date") or "",
                        "posting_status": raw.get("posting_status") or raw.get("status") or "Đang tuyển",
                        "checked_date": raw.get("checked_date") or "",
                    })

                if raw_next:
                    candidate_next = urljoin(next_url, raw_next)
                elif not has_explicit_next and self.seed.page_param and page_idx + 1 < max_pages:
                    next_num = self.seed.page_start + (page_idx + 1) * self.seed.page_step
                    candidate_next = _with_query_param(entry_url, self.seed.page_param, str(next_num))
                else:
                    candidate_next = None

                if candidate_next and normalize_url(candidate_next) not in visited:
                    self.last_stats["pagination_next_used"] += 1
                    next_url = candidate_next
                else:
                    next_url = None

        return results


class RssFeedConnector:
    """Connector for RSS/Atom feeds published by universities and labs."""

    def __init__(self, seed: SourceSeed):
        self.seed = seed
        self.last_stats: dict[str, Any] = _empty_connector_stats()

    def fetch_postings(
        self,
        *,
        fetcher: HttpFetcher,
        llm_client: ChatCompletionsClient | None = None,
        model: str | None = None,
    ) -> list[dict[str, Any]]:
        self.last_stats = _empty_connector_stats()
        results: list[dict[str, Any]] = []
        for entry_url in _seed_entry_urls(self.seed):
            self.last_stats["pages_visited"] += 1
            status, body, _ = fetcher(entry_url)
            _record_http_status(self.last_stats, status)
            if not 200 <= status < 300 or not body:
                continue
            try:
                root = ET.fromstring(body.decode("utf-8", errors="replace"))
            except ET.ParseError:
                continue
            self.last_stats["pages_succeeded"] += 1
            for item in root.findall(".//item") + root.findall(".//{http://www.w3.org/2005/Atom}entry"):
                title = (item.findtext("title") or item.findtext("{http://www.w3.org/2005/Atom}title") or "").strip()
                link = (item.findtext("link") or "").strip()
                if not link:
                    atom_link = item.find("{http://www.w3.org/2005/Atom}link")
                    if atom_link is not None:
                        link = (atom_link.attrib.get("href") or "").strip()
                desc = (
                    item.findtext("description")
                    or item.findtext("{http://www.w3.org/2005/Atom}summary")
                    or item.findtext("{http://www.w3.org/2005/Atom}content")
                    or ""
                ).strip()
                creator = (
                    item.findtext("{http://purl.org/dc/elements/1.1/}creator")
                    or item.findtext("author")
                    or item.findtext("{http://www.w3.org/2005/Atom}author/{http://www.w3.org/2005/Atom}name")
                    or ""
                ).strip()
                results.append({
                    "source_id": self.seed.source_id,
                    "source_name": self.seed.name,
                    "organization": self.seed.organization or creator or self.seed.name,
                    "title": title,
                    "role_type": self.seed.role_scope,
                    "country": self.seed.country or self.seed.region,
                    "description": desc,
                    "source_url": link or entry_url,
                    "application_url": link or entry_url,
                    "application_method": "Theo link nguồn",
                    "posting_status": "Đang tuyển",
                })
        return results


class HtmlPortalConnector:
    """Connector for HTML career portals with pagination, detail-link crawling, and cleaned text."""

    def __init__(self, seed: SourceSeed):
        self.seed = seed
        self.last_stats: dict[str, Any] = _empty_connector_stats()

    def _extract_from_html_page(
        self,
        html: str,
        page_url: str,
        *,
        llm_client: ChatCompletionsClient | None,
        model: str | None,
        allow_text_fallback: bool = True,
        llm_method: str = "llm",
    ) -> list[dict[str, Any]]:
        extracted = extract_postings(html, page_url)
        if not allow_text_fallback:
            # Listing/search page: an <h1>-based guess would turn the whole page into one fake job.
            kept = [i for i in extracted if i.get("extraction_method") != "html_h1"]
            self.last_stats["listing_pages_rejected"] += len(extracted) - len(kept)
            extracted = kept
        results: list[dict[str, Any]] = []
        for item in extracted:
            results.append({
                "source_id": self.seed.source_id,
                "source_name": self.seed.name,
                "organization": self.seed.organization or self.seed.name,
                "title": item.get("title", ""),
                "role_type": (
                    item.get("opportunity_type")
                    if item.get("opportunity_type") != "UNKNOWN"
                    else self.seed.role_scope
                ),
                "country": self.seed.country or self.seed.region,
                "description": item.get("description") or "",
                "source_url": page_url,
                "application_url": item.get("canonical_apply_url") or page_url,
                "application_method": "Online portal",
                "deadline": item.get("raw_deadline") or "",
                "posting_status": "Đang tuyển",
                "extraction_method": item.get("extraction_method") or "",
            })
        if results or llm_client is None or not model:
            return results

        clean_text, _, _ = _parse_html_page(html)
        if len(clean_text.strip()) < 80:
            return results
        for chunk in _chunk_text(clean_text):
            try:
                parsed, _ = llm_client.complete_json(
                    model=model,
                    messages=[
                        {
                            "role": "system",
                            "content": (
                                "Extract concrete open/closed PhD or industry job postings from cleaned web text. "
                                "Return JSON list of objects with keys: organization, title, role_type, "
                                "country, professor_or_group, description, source_url, application_url, "
                                "application_method, deadline, posting_status. Do not invent jobs. "
                                "If no concrete job postings appear in the text, return []. Return ONLY valid JSON."
                            ),
                        },
                        {"role": "user", "content": f"Source URL: {page_url}\n\n{chunk}"},
                    ],
                )
            except (InvalidModelJsonError, LLMTimeoutError):
                self.last_stats["llm_extraction_errors"] += 1
                continue
            if isinstance(parsed, list):
                for row in parsed:
                    if isinstance(row, dict):
                        row.setdefault("source_id", self.seed.source_id)
                        row.setdefault("source_name", self.seed.name)
                        row.setdefault("source_url", page_url)
                        row.setdefault("extraction_method", llm_method)
                        results.append(row)
        return results

    def fetch_postings(
        self,
        *,
        fetcher: HttpFetcher,
        llm_client: ChatCompletionsClient | None = None,
        model: str | None = None,
    ) -> list[dict[str, Any]]:
        self.last_stats = _empty_connector_stats()
        results: list[dict[str, Any]] = []
        visited_pages: set[str] = set()  # normalized URLs
        visited_details: set[str] = set()  # normalized URLs
        max_pages = max(1, min(MAX_SAFE_PAGES, self.seed.max_pages))
        max_details = max(0, min(MAX_SAFE_DETAIL_LINKS, self.seed.max_detail_links))

        for entry_url in _seed_entry_urls(self.seed):
            page_url: str | None = entry_url
            for page_idx in range(max_pages):
                if not page_url or normalize_url(page_url) in visited_pages:
                    break
                visited_pages.add(normalize_url(page_url))
                self.last_stats["pages_visited"] += 1
                status, body, _ = fetcher(page_url)
                _record_http_status(self.last_stats, status)
                if not 200 <= status < 300 or not body:
                    break
                self.last_stats["pages_succeeded"] += 1
                html = body.decode("utf-8", errors="replace")
                _, next_links, anchors = _parse_html_page(html)

                # Seed and pagination pages are listing pages when detail links are followed;
                # otherwise only generic listing-shaped URLs are protected.
                page_is_listing = self.seed.follow_detail_links or is_listing_like_url(page_url)
                page_items = self._extract_from_html_page(
                    html,
                    page_url,
                    llm_client=llm_client if not self.seed.follow_detail_links else None,
                    model=model,
                    allow_text_fallback=not page_is_listing,
                    llm_method="llm_listing",
                )
                results.extend(page_items)

                detail_urls: list[str] = []
                detail_items_added = 0
                if self.seed.follow_detail_links and max_details > 0:
                    detail_urls = _extract_detail_links(
                        anchors,
                        page_url,
                        self.seed.detail_url_patterns,
                        exclude_urls=visited_pages | visited_details,
                        limit=max_details,
                        seed_url=entry_url,
                    )
                    self.last_stats["detail_links_found"] += len(detail_urls)
                    for detail_url in detail_urls:
                        visited_details.add(normalize_url(detail_url))

                    llm_sem = threading.Semaphore(2)
                    detail_lock = threading.Lock()

                    def _fetch_one_detail(detail_url: str) -> list[dict[str, Any]]:
                        d_status, d_body, d_ctype = fetcher(detail_url)
                        with detail_lock:
                            _record_http_status(self.last_stats, d_status)
                        if not 200 <= d_status < 300 or not d_body:
                            return []
                        ctype_low = (d_ctype or "").casefold()
                        if ctype_low and not any(tok in ctype_low for tok in ("html", "text", "xml", "xhtml")):
                            return []
                        with detail_lock:
                            self.last_stats["detail_pages_fetched"] += 1
                        d_html = d_body.decode("utf-8", errors="replace")
                        with llm_sem:
                            return self._extract_from_html_page(
                                d_html,
                                detail_url,
                                llm_client=llm_client,
                                model=model,
                            )

                    if detail_urls:
                        worker_count = min(6, len(detail_urls))
                        with ThreadPoolExecutor(max_workers=worker_count) as pool:
                            for extracted_detail in pool.map(_fetch_one_detail, detail_urls):
                                detail_items_added += len(extracted_detail)
                                results.extend(extracted_detail)
                    if not detail_urls and not page_items and llm_client is not None and model:
                        fallback_items = self._extract_from_html_page(
                            html,
                            page_url,
                            llm_client=llm_client,
                            model=model,
                            allow_text_fallback=False,
                            llm_method="llm_listing",
                        )
                        detail_items_added += len(fallback_items)
                        results.extend(fallback_items)

                next_page = _find_next_page_url(next_links, anchors, page_url)
                if not next_page and self.seed.page_param and page_idx + 1 < max_pages:
                    # Only advance synthetic ?page= when this page yielded items or detail links.
                    if page_items or detail_urls or detail_items_added > 0:
                        next_num = self.seed.page_start + (page_idx + 1) * self.seed.page_step
                        next_page = _with_query_param(entry_url, self.seed.page_param, str(next_num))

                if next_page and normalize_url(next_page) not in visited_pages:
                    self.last_stats["pagination_next_used"] += 1
                    page_url = next_page
                else:
                    page_url = None

        return results


def build_connector(seed: SourceSeed) -> SourceConnector:
    if seed.connector_type == "json_api":
        return JsonApiConnector(seed)
    if seed.connector_type == "rss":
        return RssFeedConnector(seed)
    return HtmlPortalConnector(seed)


class DiscoveryScout:
    """Discovery / Source Scout agent enforcing non-duplicate position targets."""

    def __init__(
        self,
        connectors: Sequence[SourceConnector] | None = None,
        *,
        fetcher: HttpFetcher | None = None,
        llm_client: ChatCompletionsClient | None = None,
        model: str | None = None,
        seeds_file: str | Path | None = None,
    ):
        if connectors is not None:
            self.connectors = list(connectors)
        elif seeds_file is not None:
            self.connectors = [build_connector(seed) for seed in load_source_seeds(seeds_file)]
        else:
            self.connectors = [build_connector(seed) for seed in DEFAULT_EU_SEEDS]
        self.fetcher = fetcher or default_http_fetcher
        self.llm_client = llm_client
        self.model = model

    def run(
        self,
        *,
        is_first_run: bool,
        known_fingerprints: Iterable[str] = (),
        first_day_target: int = FIRST_DAY_TARGET_JOBS,
        daily_target: int = DAILY_NEW_TARGET_JOBS,
        completed_source_ids: Iterable[str] = (),
        initial_candidates: Sequence[dict[str, Any]] = (),
        initial_sources_checked: Sequence[dict[str, Any]] = (),
        on_source_complete: Callable[[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]], None] | None = None,
        max_workers: int = 4,
        extra_connectors_queue: queue.Queue[SourceConnector | None] | None = None,
    ) -> DiscoveryResult:
        target = first_day_target if is_first_run else daily_target
        known_set = set(known_fingerprints)
        seen = set(known_set)
        completed = set(completed_source_ids)
        candidates: list[dict[str, Any]] = []
        for existing in initial_candidates:
            rec = dict(existing)
            fp = str(rec.get("discovery_fingerprint") or _raw_identity_key(rec))
            rec["discovery_fingerprint"] = fp
            seen.add(fp)
            candidates.append(rec)
        duplicates_skipped = 0
        unverified_skipped = 0
        listing_pages_rejected = 0
        unverified_reasons: dict[str, int] = {}
        sources_checked: list[dict[str, Any]] = [dict(s) for s in initial_sources_checked]
        for prior in sources_checked:
            listing_pages_rejected += int(prior.get("listing_pages_rejected", 0) or 0)
            duplicates_skipped += int(prior.get("duplicates_skipped", 0) or 0)
            unverified_skipped += int(prior.get("unverified_skipped", 0) or 0)
            for reason_key, cnt in (prior.get("unverified_reasons") or {}).items():
                unverified_reasons[reason_key] = unverified_reasons.get(reason_key, 0) + int(cnt or 0)

        state_lock = threading.Lock()
        seen_source_ids: set[str] = {c.seed.source_id for c in self.connectors if c.seed.source_id in completed}

        def _run_one_connector(connector: SourceConnector) -> None:
            nonlocal duplicates_skipped, unverified_skipped, listing_pages_rejected
            with state_lock:
                if len(candidates) >= target or connector.seed.source_id in seen_source_ids:
                    return
                seen_source_ids.add(connector.seed.source_id)

            fetched = connector.fetch_postings(
                fetcher=self.fetcher,
                llm_client=self.llm_client,
                model=self.model,
            )
            stats = dict(getattr(connector, "last_stats", {}) or {})

            with state_lock:
                added_from_source = 0
                dups_from_source = 0
                unverified_from_source = 0
                source_unverified_reasons: dict[str, int] = {}
                rejected_from_source = int(stats.get("listing_pages_rejected", 0) or 0)
                for item in fetched:
                    if len(candidates) >= target:
                        break
                    missing = _missing_verifiable_fields(item)
                    if missing:
                        unverified_skipped += 1
                        unverified_from_source += 1
                        for reason_key in missing:
                            source_unverified_reasons[reason_key] = source_unverified_reasons.get(reason_key, 0) + 1
                            unverified_reasons[reason_key] = unverified_reasons.get(reason_key, 0) + 1
                        continue
                    if item.get("extraction_method") == "html_h1" and is_listing_like_url(
                        str(item.get("source_url") or ""), seed_url=connector.seed.url
                    ):
                        # Defensive guard: a listing/search page is never a single posting.
                        rejected_from_source += 1
                        continue
                    fp = _raw_identity_key(item)
                    alt = alt_identity_key(item)
                    # In-run soft variants pass to Curator for audit-logged dedup; cross-run alt keys skip here.
                    if fp in seen or (alt and alt in known_set):
                        duplicates_skipped += 1
                        dups_from_source += 1
                        continue
                    seen.add(fp)
                    record = dict(item)
                    record["discovery_fingerprint"] = fp
                    if alt:
                        record["discovery_alt_key"] = alt
                    candidates.append(record)
                    added_from_source += 1
                listing_pages_rejected += rejected_from_source
                source_summary = {
                    "source_id": connector.seed.source_id,
                    "name": connector.seed.name,
                    "url": connector.seed.url,
                    "country": connector.seed.country,
                    "region": connector.seed.region,
                    "role_scope": connector.seed.role_scope,
                    "connector_type": connector.seed.connector_type,
                    "fetched": len(fetched),
                    "accepted_new": added_from_source,
                    "duplicates_skipped": dups_from_source,
                    "unverified_skipped": unverified_from_source,
                    "unverified_reasons": source_unverified_reasons,
                    "listing_pages_rejected": rejected_from_source,
                    "pages_visited": int(stats.get("pages_visited", 0) or 0),
                    "pages_succeeded": int(stats.get("pages_succeeded", 0) or 0),
                    "http_status_counts": dict(stats.get("http_status_counts") or {}),
                    "detail_links_found": int(stats.get("detail_links_found", 0) or 0),
                    "detail_pages_fetched": int(stats.get("detail_pages_fetched", 0) or 0),
                    "llm_extraction_errors": int(stats.get("llm_extraction_errors", 0) or 0),
                    "pagination_next_used": int(stats.get("pagination_next_used", 0) or 0),
                }
                sources_checked.append(source_summary)
                if on_source_complete is not None:
                    on_source_complete(source_summary, list(candidates), list(sources_checked))

        workers = max(1, int(max_workers))
        pending_connectors = [c for c in self.connectors if c.seed.source_id not in completed]
        if workers == 1 and extra_connectors_queue is None:
            for connector in pending_connectors:
                if len(candidates) >= target:
                    break
                _run_one_connector(connector)
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [pool.submit(_run_one_connector, c) for c in pending_connectors]
                if extra_connectors_queue is not None:
                    while True:
                        item = extra_connectors_queue.get()
                        if item is None:
                            break
                        with state_lock:
                            if len(candidates) >= target:
                                continue
                        futures.append(pool.submit(_run_one_connector, item))
                for fut in as_completed(futures):
                    fut.result()

        new_count = len(candidates)
        shortfall = max(0, target - new_count)
        return DiscoveryResult(
            candidates=candidates,
            target_count=target,
            new_verified_count=new_count,
            duplicates_skipped=duplicates_skipped,
            unverified_skipped=unverified_skipped,
            shortfall=shortfall,
            shortfall_reported=shortfall > 0,
            sources_checked=sources_checked,
            listing_pages_rejected=listing_pages_rejected,
            unverified_reasons=unverified_reasons,
        )
