"""SourceFinder (Agent A): free university & startup career website discovery."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
import hashlib
import http.client
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import threading
from typing import Any, Callable, Iterable, Sequence
from urllib.parse import parse_qs, quote_plus, unquote, urljoin, urlparse
import urllib.error
import urllib.request

from src.config import DEFAULT_USER_AGENT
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
SERPER_API_URL = "https://google.serper.dev/search"
SERPER_SECRET_NAMES = ("SERPER_API_KEY", "SERPER_API_KEY_2")

SerperPostFn = Callable[[str, dict[str, str], dict[str, Any], int], tuple[int, bytes]]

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
    "/en/open-positions",
    "/open-positions",
    "/en/vacancies",
    "/vacancies",
    "/english/about/vacancies",
    "/careers",
    "/jobs",
    "/phd",
    "/positions",
    "/en/jobs",
    "/about/vacancies",
    "/work-with-us",
)

HOMEPAGE_CAREER_HINTS = (
    "vacanc",
    "open-position",
    "open position",
    "vacant-position",
    "vacant position",
    "career",
    "jobs",
    "employment",
    "work-with-us",
    "work with us",
    "work-at",
    "lediga-jobb",
    "lediga jobb",
    "phd",
    "recruit",
    "jobbnorge",
    "varbi",
    "teamtailor",
    "greenhouse",
    "lever.co",
    "ashbyhq",
)

ATS_SEARCH_SITES = (
    "site:teamtailor.com OR site:boards.greenhouse.io OR site:jobs.lever.co "
    "OR site:jobs.ashbyhq.com OR site:apply.workable.com"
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


def _is_linkedin_public_job(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return (host == "linkedin.com" or host.endswith(".linkedin.com")) and "/jobs/view/" in parsed.path.lower()


def _is_ignored_domain(url: str, *, allow_linkedin_jobs: bool = False) -> bool:
    host = (urlparse(url).hostname or "").lower()
    if not host:
        return True
    if allow_linkedin_jobs and _is_linkedin_public_job(url):
        return False
    return any(host == d or host.endswith("." + d) for d in IGNORED_DOMAINS)


def _same_root_domain(host_a: str, host_b: str) -> bool:
    a = [p for p in host_a.lower().split(".") if p]
    b = [p for p in host_b.lower().split(".") if p]
    if len(a) < 2 or len(b) < 2:
        return host_a.lower() == host_b.lower()
    return a[-2:] == b[-2:]


def _discover_career_links_from_homepage(homepage_url: str, html: str, *, limit: int = 6) -> list[str]:
    """Find likely career/vacancy links (including same-org subdomains and ATS portals) from a homepage."""
    base_host = (urlparse(homepage_url).hostname or "").lower()
    _, _, anchors = _parse_html_page(html)
    found: list[str] = []
    seen: set[str] = set()
    ats_hosts = ("jobbnorge.no", "varbi.com", "teamtailor.com", "greenhouse.io", "lever.co", "ashbyhq.com", "workable.com")
    for anchor in anchors:
        href = anchor[0]
        text = anchor[2] if len(anchor) > 2 else ""
        label = anchor[3] if len(anchor) > 3 else ""
        if not href or href.startswith(("#", "mailto:", "javascript:")):
            continue
        resolved = urljoin(homepage_url, href).split("#", 1)[0]
        parsed = urlparse(resolved)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            continue
        host = parsed.hostname.lower()
        is_same_org = _same_root_domain(base_host, host)
        is_ats = any(host == d or host.endswith("." + d) for d in ats_hosts)
        if not (is_same_org or is_ats):
            continue
        combined = f"{parsed.path} {text} {label}".casefold()
        if any(h in combined for h in HOMEPAGE_CAREER_HINTS):
            norm = normalize_url(resolved)
            if norm and norm not in seen and norm != normalize_url(homepage_url):
                seen.add(norm)
                found.append(resolved)
                if len(found) >= limit:
                    break
    return found


def _default_serper_post(
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    timeout: int = 20,
) -> tuple[int, bytes]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", resp.getcode())
            return int(status), resp.read(500_000)
    except urllib.error.HTTPError as exc:
        return int(exc.code), b""
    except (urllib.error.URLError, TimeoutError, http.client.HTTPException, OSError):
        return 0, b""


class SerperSearchClient:
    """Google Search via Serper.dev with automatic failover across multiple API keys."""

    def __init__(
        self,
        api_keys: Sequence[str] | Callable[[], Sequence[str]] = (),
        *,
        post_fn: SerperPostFn | None = None,
        endpoint: str = SERPER_API_URL,
        timeout: int = 20,
    ) -> None:
        self._keys_source = api_keys
        self._resolved_keys: list[str] | None = None
        self._exhausted: set[int] = set()
        self._lock = threading.Lock()
        self._post_fn = post_fn or _default_serper_post
        self.endpoint = endpoint
        self.timeout = int(timeout)
        self.queries_sent = 0
        self.failovers = 0

    def _get_keys(self) -> list[str]:
        with self._lock:
            if self._resolved_keys is None:
                raw = self._keys_source() if callable(self._keys_source) else self._keys_source
                self._resolved_keys = [str(k).strip() for k in (raw or ()) if str(k).strip()]
            return list(self._resolved_keys)

    def has_keys(self) -> bool:
        keys = self._get_keys()
        with self._lock:
            return any(idx not in self._exhausted for idx in range(len(keys)))

    def search(self, query: str, *, num: int = 10) -> list[dict[str, str]]:
        keys = self._get_keys()
        if not keys:
            return []
        for idx, key in enumerate(keys):
            with self._lock:
                if idx in self._exhausted:
                    continue
            headers = {
                "X-API-KEY": key,
                "Content-Type": "application/json",
                "User-Agent": DEFAULT_USER_AGENT,
            }
            payload = {"q": query, "num": max(1, min(20, int(num)))}
            status, raw = self._post_fn(self.endpoint, headers, payload, self.timeout)
            with self._lock:
                self.queries_sent += 1
            if status in (401, 402, 403, 429):
                with self._lock:
                    self._exhausted.add(idx)
                    if idx + 1 < len(keys):
                        self.failovers += 1
                continue
            if not (200 <= status < 300) or not raw:
                return []
            try:
                data = json.loads(raw.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                return []
            organic = data.get("organic") if isinstance(data, dict) else []
            if not isinstance(organic, list):
                return []
            results: list[dict[str, str]] = []
            for item in organic:
                if not isinstance(item, dict):
                    continue
                link = str(item.get("link") or "").strip()
                if not link:
                    continue
                results.append({
                    "url": link,
                    "title": str(item.get("title") or "").strip(),
                    "snippet": str(item.get("snippet") or "").strip(),
                })
            return results
        return []


def load_search_keywords(path: str | Path) -> list[str]:
    """Load optional keyword list from search_keywords.json (list or {keywords: [...]})."""
    p = Path(path)
    if not p.is_file():
        return []
    raw_text = p.read_text(encoding="utf-8-sig").strip()
    if not raw_text:
        return []
    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError:
        return []
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        items = payload.get("keywords") or []
    else:
        return []
    return [str(k).strip() for k in items if str(k).strip()]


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
    """Agent A: discovers official university, company ATS & public job websites via Serper + ROR + DDG."""

    def __init__(
        self,
        *,
        fetcher: HttpFetcher | None = None,
        countries: Sequence[tuple[str, str]] = DEFAULT_COUNTRIES,
        max_new_sources: int = 20,
        max_workers: int = 6,
        serper_client: SerperSearchClient | None = None,
        keywords: Sequence[str] = (),
    ) -> None:
        self.fetcher = fetcher or default_http_fetcher
        self.countries = tuple(countries)
        self.max_new_sources = max(1, int(max_new_sources))
        self.max_workers = max(1, int(max_workers))
        self.serper_client = serper_client
        self.keywords = tuple(str(k).strip() for k in keywords if str(k).strip())

    def search_serper(
        self,
        query: str,
        *,
        country_name: str,
        role_scope: str,
        limit: int = 8,
        allow_linkedin_jobs: bool = False,
    ) -> list[dict[str, str]]:
        """Query Google Search via Serper.dev (with automatic multi-key failover)."""
        if self.serper_client is None or not self.serper_client.has_keys():
            return []
        hits = self.serper_client.search(query, num=min(20, max(limit, 10)))
        out: list[dict[str, str]] = []
        seen: set[str] = set()
        for hit in hits:
            href = hit.get("url", "")
            if _is_ignored_domain(href, allow_linkedin_jobs=allow_linkedin_jobs):
                continue
            norm = normalize_url(href)
            if not norm or norm in seen:
                continue
            seen.add(norm)
            title = hit.get("title", "")
            out.append({
                "url": href,
                "organization": title[:80] if title else (urlparse(href).hostname or ""),
                "country": country_name,
                "role_scope": role_scope,
                "origin": "serper_linkedin" if _is_linkedin_public_job(href) else "serper",
            })
            if len(out) >= limit:
                break
        return out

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
            # First inspect the organization's homepage for real career/vacancy links
            # (catches subdomains like employment.ku.dk, vacancies.aau.dk, and ATS links).
            try:
                hp_status, hp_body, _ = self.fetcher(base)
                if 200 <= hp_status < 300 and hp_body:
                    hp_html = hp_body.decode("utf-8", errors="replace")
                    urls_to_try.extend(_discover_career_links_from_homepage(base, hp_html))
            except Exception:
                pass
            seen_try = {normalize_url(u) for u in urls_to_try}
            for p in COMMON_CAREER_PATHS:
                cand_url = urljoin(base + "/", p.lstrip("/"))
                norm_c = normalize_url(cand_url)
                if norm_c not in seen_try:
                    seen_try.add(norm_c)
                    urls_to_try.append(cand_url)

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
                if _is_linkedin_public_job(target_url):
                    # LinkedIn public job view page is a single posting, not a multi-link directory.
                    structured = extract_postings(raw_text, target_url)
                    if not structured and len(raw_text) < 4000:
                        last_reason = "linkedin_login_or_empty"
                        continue
                    follow_details = False
                else:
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

        use_serper = self.serper_client is not None and self.serper_client.has_keys()
        if use_serper:
            kw_list = list(self.keywords) if self.keywords else ["PhD research", "engineer data"]
            nordic_geo = "(Denmark OR Finland OR Norway OR Sweden)"
            for kw in kw_list[:6]:
                if len(raw_candidates) >= self.max_new_sources * 4:
                    break
                # 1. Official Nordic & EU university vacancy pages
                queries_run += 1
                raw_candidates.extend(
                    self.search_serper(
                        f'"{kw}" (PhD OR "open positions" OR vacancies) (site:.dk OR site:.fi OR site:.no OR site:.se)',
                        country_name="Nordic",
                        role_scope="PhD & Research",
                        limit=8,
                    )
                )
                # 2. Direct company ATS hiring pages (Nordic & EU)
                queries_run += 1
                raw_candidates.extend(
                    self.search_serper(
                        f'"{kw}" {nordic_geo} ({ATS_SEARCH_SITES})',
                        country_name="Nordic/EU",
                        role_scope="Industry",
                        limit=8,
                    )
                )
                # 3. Public LinkedIn job view pages (no login/CAPTCHA bypass)
                queries_run += 1
                raw_candidates.extend(
                    self.search_serper(
                        f'site:linkedin.com/jobs/view "{kw}" {nordic_geo}',
                        country_name="Nordic/EU",
                        role_scope="PhD & Industry",
                        limit=6,
                        allow_linkedin_jobs=True,
                    )
                )

        for country_name, country_code in self.countries:
            if len(raw_candidates) >= self.max_new_sources * 4:
                break
            queries_run += 1
            raw_candidates.extend(self.search_ror_universities(country_name, country_code, limit=3))
            if use_serper:
                kw_hint = f' "{self.keywords[0]}"' if self.keywords else ""
                for query, scope in (
                    (f"university {country_name}{kw_hint} (PhD vacancies OR open positions)", "PhD & Research"),
                    (f"careers jobs {country_name}{kw_hint} ({ATS_SEARCH_SITES})", "Industry"),
                ):
                    queries_run += 1
                    raw_candidates.extend(
                        self.search_serper(query, country_name=country_name, role_scope=scope, limit=4)
                    )
            else:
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
