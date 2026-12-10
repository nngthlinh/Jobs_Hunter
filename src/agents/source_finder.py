"""SourceFinder (Agent A): free university & startup career website discovery."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
import hashlib
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import threading
from typing import Any, Callable, Iterable, Sequence
from urllib.parse import parse_qs, quote_plus, unquote, urljoin, urlparse

from src.core.posting_extraction import extract_postings
from src.core.url_rules import normalize_url
from .discovery import (
    DEFAULT_DETAIL_HINTS,
    HttpFetcher,
    SourceSeed,
    _extract_detail_links,
    _parse_html_page,
    default_http_fetcher,
    load_source_seeds,
)

ROR_API_URL = "https://api.ror.org/v2/organizations"
DUCKDUCKGO_HTML_URL = "https://html.duckduckgo.com/html/"

DEFAULT_COUNTRIES: tuple[tuple[str, str], ...] = (
    ("Denmark", "DK"),
    ("Finland", "FI"),
    ("Netherlands", "NL"),
    ("Germany", "DE"),
    ("Sweden", "SE"),
    ("Norway", "NO"),
    ("Switzerland", "CH"),
    ("Belgium", "BE"),
    ("France", "FR"),
    ("Austria", "AT"),
    ("Spain", "ES"),
    ("Italy", "IT"),
    ("Ireland", "IE"),
    ("Portugal", "PT"),
)

COMMON_CAREER_PATHS: tuple[str, ...] = (
    "/en/vacancies",
    "/vacancies",
    "/careers",
    "/jobs",
    "/phd",
    "/positions",
    "/en/jobs",
    "/about/vacancies",
    "/work-with-us",
)

IGNORED_DOMAINS = frozenset({
    "facebook.com",
    "instagram.com",
    "linkedin.com",
    "twitter.com",
    "x.com",
    "youtube.com",
    "wikipedia.org",
    "wikimedia.org",
    "indeed.com",
    "glassdoor.com",
    "reddit.com",
    "quora.com",
    "duckduckgo.com",
    "google.com",
    "bing.com",
})

BLOCKED_MARKERS = (
    "cf-browser-verification",
    "just a moment...",
    "enable javascript and cookies",
    "access denied",
    "captcha",
)


class _DDGResultParser(HTMLParser):
    """Extract outbound result URLs and titles from DuckDuckGo HTML."""

    def __init__(self) -> None:
        super().__init__()
        self.results: list[tuple[str, str]] = []
        self._in_result_link = False
        self._href = ""
        self._text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "a":
            return
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        cls = attr_map.get("class", "")
        if "result__a" in cls or "result-link" in cls:
            self._in_result_link = True
            self._href = attr_map.get("href", "")
            self._text = []

    def handle_data(self, data: str) -> None:
        if self._in_result_link:
            self._text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self._in_result_link:
            title = re.sub(r"\s+", " ", "".join(self._text)).strip()
            href = _unwrap_ddg_url(self._href)
            if href:
                self.results.append((href, title))
            self._in_result_link = False
            self._href = ""
            self._text = []


def _unwrap_ddg_url(href: str) -> str:
    """Decode DuckDuckGo /l/?uddg=... redirect links to target URLs."""
    href = (href or "").strip()
    if not href:
        return ""
    if href.startswith("//"):
        href = "https:" + href
    parsed = urlparse(href)
    if "duckduckgo.com" in parsed.netloc and parsed.path.startswith("/l/"):
        uddg = parse_qs(parsed.query).get("uddg", [])
        if uddg:
            return unquote(uddg[0]).strip()
    if parsed.scheme in {"http", "https"}:
        return href
    return ""


def _is_ignored_domain(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    if not host:
        return True
    return any(host == d or host.endswith("." + d) for d in IGNORED_DOMAINS)


def _slug_source_id(prefix: str, url: str) -> str:
    host = (urlparse(url).hostname or "site").lower().replace("www.", "")
    slug = re.sub(r"[^a-z0-9]+", "_", host).strip("_")[:28]
    digest = hashlib.sha256(normalize_url(url).encode("utf-8")).hexdigest()[:8]
    return f"{prefix}_{slug}_{digest}"


def _looks_blocked_html(html: str) -> bool:
    low = html.lower()
    if any(marker in low for marker in BLOCKED_MARKERS) and len(html) < 25000:
        return True
    return False


def _seed_to_dict(seed: SourceSeed) -> dict[str, Any]:
    data = asdict(seed)
    data["detail_url_patterns"] = list(seed.detail_url_patterns)
    data["queries"] = list(seed.queries)
    return data


def save_discovered_seeds(
    seeds_file: str | Path,
    new_seeds: Sequence[SourceSeed],
) -> Path:
    """Merge newly discovered SourceSeeds into sources_seeds.json without duplicates."""
    path = Path(seeds_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    existing: list[SourceSeed] = []
    if path.is_file():
        try:
            existing = load_source_seeds(path, defaults=())
        except Exception:
            existing = []

    merged: list[SourceSeed] = []
    seen_urls: set[str] = set()
    seen_ids: set[str] = set()
    for seed in [*existing, *new_seeds]:
        norm = normalize_url(seed.url)
        if not norm or norm in seen_urls or seed.source_id in seen_ids:
            continue
        seen_urls.add(norm)
        seen_ids.add(seed.source_id)
        merged.append(seed)

    payload = {"seeds": [_seed_to_dict(seed) for seed in merged], "replace_defaults": False}
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


@dataclass(frozen=True)
class SourceDiscoveryReport:
    """Summary of website discovery run by SourceFinder."""

    discovered_seeds: list[SourceSeed]
    source_records: list[dict[str, Any]]
    queries_run: int
    candidates_probed: int


class SourceFinder:
    """Agent A: discovers university & startup career websites using free ROR + DuckDuckGo."""

    def __init__(
        self,
        *,
        fetcher: HttpFetcher | None = None,
        countries: Sequence[tuple[str, str]] = DEFAULT_COUNTRIES,
        max_new_sources: int = 20,
        max_workers: int = 6,
    ) -> None:
        self.fetcher = fetcher or default_http_fetcher
        self.countries = tuple(countries)
        self.max_new_sources = max(1, int(max_new_sources))
        self.max_workers = max(1, int(max_workers))

    def search_ror_universities(
        self,
        country_name: str,
        country_code: str,
        *,
        limit: int = 5,
    ) -> list[dict[str, str]]:
        """Query free ROR v2 API for universities/research orgs in a country."""
        url = (
            f"{ROR_API_URL}?filter=country.country_code:{quote_plus(country_code.upper())},"
            f"types:education"
        )
        try:
            status, body, _ = self.fetcher(url)
        except Exception:
            return []
        if not (200 <= status < 300) or not body:
            return []
        try:
            payload = json.loads(body.decode("utf-8", errors="replace"))
        except Exception:
            return []

        items = payload.get("items") if isinstance(payload, dict) else []
        if not isinstance(items, list):
            return []

        candidates: list[dict[str, str]] = []
        for org in items:
            if not isinstance(org, dict):
                continue
            names = org.get("names") or []
            org_name = ""
            for entry in names:
                if isinstance(entry, dict) and "ror_display" in (entry.get("types") or []):
                    org_name = str(entry.get("value") or "").strip()
                    break
            if not org_name and names and isinstance(names[0], dict):
                org_name = str(names[0].get("value") or "").strip()

            homepage = ""
            for link in org.get("links") or []:
                if isinstance(link, dict) and link.get("type") == "website":
                    homepage = str(link.get("value") or "").strip()
                    break
            if not homepage or _is_ignored_domain(homepage):
                continue
            candidates.append({
                "organization": org_name or country_name,
                "homepage": homepage,
                "country": country_name,
                "role_scope": "PhD & Research",
                "origin": "ror",
            })
            if len(candidates) >= limit:
                break
        return candidates

    def search_duckduckgo(
        self,
        query: str,
        *,
        country_name: str,
        role_scope: str,
        limit: int = 8,
    ) -> list[dict[str, str]]:
        """Query DuckDuckGo HTML endpoint for career/PhD pages without an API key."""
        url = f"{DUCKDUCKGO_HTML_URL}?q={quote_plus(query)}"
        try:
            status, body, _ = self.fetcher(url)
        except Exception:
            return []
        if not (200 <= status < 300) or not body:
            return []
        html = body.decode("utf-8", errors="replace")
        parser = _DDGResultParser()
        parser.feed(html)
        parser.close()

        out: list[dict[str, str]] = []
        seen: set[str] = set()
        for href, title in parser.results:
            if _is_ignored_domain(href):
                continue
            norm = normalize_url(href)
            if not norm or norm in seen:
                continue
            seen.add(norm)
            out.append({
                "url": href,
                "organization": title[:80] if title else (urlparse(href).hostname or ""),
                "country": country_name,
                "role_scope": role_scope,
                "origin": "duckduckgo",
            })
            if len(out) >= limit:
                break
        return out

    def probe_and_build_seed(
        self,
        candidate: dict[str, str],
    ) -> tuple[SourceSeed | None, dict[str, Any]]:
        """Probe candidate URL(s), check HTTP/HTML extractability, and build a SourceSeed."""
        urls_to_try: list[str] = []
        if candidate.get("url"):
            urls_to_try.append(candidate["url"])
        elif candidate.get("homepage"):
            base = candidate["homepage"].rstrip("/")
            urls_to_try.extend(urljoin(base + "/", p.lstrip("/")) for p in COMMON_CAREER_PATHS)

        last_status = 0
        last_reason = "no_candidate_url"
        for target_url in urls_to_try:
            try:
                status, body, content_type = self.fetcher(target_url)
            except Exception as exc:
                last_reason = f"fetch_error:{type(exc).__name__}"
                continue
            last_status = status
            if status in (401, 403, 429):
                last_reason = f"blocked_http_{status}"
                continue
            if not (200 <= status < 300) or not body:
                last_reason = f"http_{status}"
                continue

            raw_text = body.decode("utf-8", errors="replace")
            ctype = (content_type or "").lower()
            connector_type = "html"
            follow_details = True
            patterns: tuple[str, ...] = ()

            if "xml" in ctype or raw_text.lstrip().startswith(("<rss", "<?xml", "<feed")):
                connector_type = "rss"
                follow_details = False
            elif "json" in ctype or raw_text.lstrip().startswith(("{", "[")):
                try:
                    json.loads(raw_text)
                    connector_type = "json_api"
                    follow_details = False
                except Exception:
                    connector_type = "html"

            if connector_type == "html":
                if _looks_blocked_html(raw_text):
                    last_reason = "js_or_captcha_blocked"
                    continue
                _, _, anchors = _parse_html_page(raw_text)
                detail_links = _extract_detail_links(
                    anchors, target_url, (), exclude_urls=set(), limit=10
                )
                structured = extract_postings(raw_text, target_url)
                if not detail_links and not structured:
                    last_reason = "no_job_links_found"
                    continue
                if detail_links:
                    patterns = DEFAULT_DETAIL_HINTS

            org = candidate.get("organization") or (urlparse(target_url).hostname or "Discovered")
            country = candidate.get("country") or ""
            role_scope = candidate.get("role_scope") or "PhD & Industry"
            seed = SourceSeed(
                source_id=_slug_source_id(candidate.get("origin", "web"), target_url),
                name=f"{org} ({country})" if country else org,
                url=target_url,
                connector_type=connector_type,
                region=f"EU ({country})" if country else "EU",
                role_scope=role_scope,
                organization=org,
                country=country,
                max_pages=3,
                max_detail_links=20,
                follow_detail_links=follow_details,
                detail_url_patterns=patterns,
            )
            record = {
                "source_id": seed.source_id,
                "name": seed.name,
                "url": seed.url,
                "country": country,
                "connector_type": connector_type,
                "origin": candidate.get("origin", "web"),
                "status": "active",
                "http_status": status,
                "reason": "",
            }
            return seed, record

        return None, {
            "source_id": "",
            "name": candidate.get("organization", ""),
            "url": urls_to_try[0] if urls_to_try else "",
            "country": candidate.get("country", ""),
            "connector_type": "",
            "origin": candidate.get("origin", "web"),
            "status": "rejected",
            "http_status": last_status,
            "reason": last_reason,
        }

    def discover_sources(
        self,
        *,
        existing_urls: Iterable[str] = (),
        seeds_file: str | Path | None = None,
        on_seed_found: Callable[[SourceSeed, dict[str, Any]], None] | None = None,
    ) -> SourceDiscoveryReport:
        """Discover and validate university & startup career sites in parallel."""
        known = {normalize_url(u) for u in existing_urls if u}
        raw_candidates: list[dict[str, str]] = []
        queries_run = 0

        for country_name, country_code in self.countries:
            if len(raw_candidates) >= self.max_new_sources * 4:
                break
            queries_run += 1
            raw_candidates.extend(self.search_ror_universities(country_name, country_code, limit=3))
            for query, scope in (
                (f"university in {country_name} phd vacancies", "PhD & Research"),
                (f"startups in {country_name} careers jobs", "Industry"),
            ):
                queries_run += 1
                raw_candidates.extend(
                    self.search_duckduckgo(query, country_name=country_name, role_scope=scope, limit=4)
                )

        deduped_candidates: list[dict[str, str]] = []
        seen_cand: set[str] = set()
        for cand in raw_candidates:
            key = normalize_url(cand.get("url") or cand.get("homepage") or "")
            if not key or key in known or key in seen_cand:
                continue
            seen_cand.add(key)
            deduped_candidates.append(cand)

        discovered: list[SourceSeed] = []
        records: list[dict[str, Any]] = []
        lock = threading.Lock()
        probed = 0

        with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
            futures = [pool.submit(self.probe_and_build_seed, cand) for cand in deduped_candidates]
            for fut in as_completed(futures):
                probed += 1
                seed, rec = fut.result()
                with lock:
                    records.append(rec)
                    if seed is not None:
                        norm = normalize_url(seed.url)
                        if norm not in known and len(discovered) < self.max_new_sources:
                            known.add(norm)
                            discovered.append(seed)
                            if on_seed_found is not None:
                                on_seed_found(seed, rec)

        if seeds_file is not None and discovered:
            save_discovered_seeds(seeds_file, discovered)

        return SourceDiscoveryReport(
            discovered_seeds=discovered,
            source_records=records,
            queries_run=queries_run,
            candidates_probed=probed,
        )
