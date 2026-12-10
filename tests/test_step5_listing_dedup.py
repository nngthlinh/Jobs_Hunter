"""Offline tests for Priority-1 Discovery/Curator fixes (synthetic fixtures only, no network/API)."""

from datetime import date
import unittest

from src.agents.curator import OpportunityCurator, determine_posting_status
from src.agents.discovery import (
    DEFAULT_EU_SEEDS,
    DiscoveryScout,
    HtmlPortalConnector,
    SourceSeed,
    _extract_detail_links,
)
from src.core.posting_extraction import _text_posting, extract_postings
from src.core.url_rules import (
    alt_identity_key,
    is_listing_like_url,
    normalize_title,
    normalize_url,
)

FILLER = "<p>" + ("Research environment and team description. " * 12) + "</p>"


def _listing_html(h1: str, links: list[str], *, visible_apply: bool, script_apply: bool) -> bytes:
    anchors = "".join(f'<a href="{href}">link</a>' for href in links)
    visible = "<p>For more information about the application procedure, contact HR.</p>" if visible_apply else ""
    script = (
        '<script>window.__NUXT__={"jobs":[{"text":"For more information about the application procedure"}]}</script>'
        if script_apply else ""
    )
    css = "<style>.Header[data-v-1]{z-index:100}</style>"
    return f"<html><head>{css}</head><body><h1>{h1}</h1>{FILLER}{visible}{anchors}{script}</body></html>".encode("utf-8")


def _detail_html(title: str) -> bytes:
    return (
        f"<html><body><h1>{title}</h1>{FILLER}"
        "<p>How to apply: submit your application online before the deadline.</p></body></html>"
    ).encode("utf-8")


class UrlRulesTests(unittest.TestCase):
    def test_listing_like_urls(self):
        for url in (
            "https://jobs.example.org/",
            "https://portal.example.com/en/jobs/",
            "https://portal.example.com/en/jobs?is_active=0",
            "https://portal.example.com/nl/jobs",
            "https://eu.example.eu/jobs/search",
            "https://jobs.example.fr/public/classic/en/offres",
            "https://jobs.example.fr/public/classic/fr/offres?locale=fr",
        ):
            self.assertTrue(is_listing_like_url(url), url)
        for url in (
            "https://portal.example.com/en/jobs/366166/phd-in-x/",
            "https://eu.example.eu/jobs/485622",
            "https://jobs.example.ch/job/view/JOPG_abc123",
            "https://jobs.example.fr/public/classic/fr/offres/2026-10501",
        ):
            self.assertFalse(is_listing_like_url(url), url)
        # Seed path with a different query is still the seed listing.
        self.assertTrue(is_listing_like_url(
            "https://site.example/careers-board?tri=asc", seed_url="https://site.example/careers-board"
        ))

    def test_normalize_url_and_title(self):
        self.assertEqual(
            normalize_url("HTTPS://Jobs.Example.fr/offres/2026-1/?locale=fr&utm_source=x#top"),
            normalize_url("https://jobs.example.fr/offres/2026-1"),
        )
        self.assertNotEqual(normalize_url("https://x.example/a?id=1"), normalize_url("https://x.example/a?id=2"))
        self.assertEqual(
            normalize_title("Gestionnaire Administratif, Financier et Comptable F/H"),
            normalize_title("Gestionnaire Administratif, Financier et Comptable"),
        )
        self.assertEqual(
            normalize_title("PhD Position F/M \u2014 [Numetab project] Survival modelling."),
            normalize_title("PhD Position F/M [Numetab project] Survival modelling"),
        )
        self.assertEqual(
            normalize_title("Ing\u00e9nieur\u00b7e infrastructures d\u2019IA"),
            normalize_title("Ing\u00e9nieur\u00b7e infrastructures d'IA"),
        )

    def test_alt_key_never_built_for_listing_urls(self):
        self.assertIsNone(alt_identity_key({"title": "PhD X", "application_url": "https://p.example/en/jobs/"}))
        self.assertIsNotNone(alt_identity_key({"title": "PhD X", "application_url": "https://p.example/en/jobs/1/x"}))


class PostingExtractionTests(unittest.TestCase):
    def test_apply_phrase_inside_script_or_style_is_ignored(self):
        html = _listing_html("Discover your research career", [], visible_apply=False, script_apply=True).decode()
        self.assertIsNone(_text_posting(html, "https://p.example/en/jobs/"))

    def test_description_excludes_css_and_scripts(self):
        posting = _text_posting(_detail_html("PhD in Control").decode() + "<style>.x{a:b}</style>", "ref")
        self.assertIsNotNone(posting)
        self.assertNotIn("data-v-", posting["description"])
        self.assertNotIn(".x{a:b}", posting["description"])
        self.assertEqual(posting["extraction_method"], "html_h1")

    def test_listing_page_never_falls_back_to_h1_posting(self):
        html = _listing_html("Discover your research career", [], visible_apply=True, script_apply=False).decode()
        self.assertEqual(len(extract_postings(html, "ref")), 1)  # legacy behaviour still available
        self.assertEqual(extract_postings(html, "ref", allow_text_fallback=False), [])

    def test_malformed_jsonld_does_not_crash(self):
        html = '<html><script type="application/ld+json">{bad</script><body></body></html>'
        self.assertEqual(extract_postings(html, "ref"), [])


class DetailLinkSelectionTests(unittest.TestCase):
    def test_host_named_jobs_does_not_make_nav_links_details(self):
        base = "https://jobs.example.fr/"
        anchors = [(h, "", "") for h in (
            "/public/classic/fr/offres?locale=fr",
            "/public/classic/en/offres",
            "/public/classic/fr/offres?tri=asc",
            "/",
            "/public/classic/fr/offres/2026-10501",
            "/public/classic/fr/offres/2026-10501/",
        )]
        # Default hints: nothing in the paths contains a hint, and host "jobs." must not match.
        self.assertEqual(_extract_detail_links(anchors, base, (), set(), 15), [])
        picked = _extract_detail_links(anchors, base, (r"re:/offres/\d{4}-\d+/?$",), set(), 15)
        self.assertEqual(picked, ["https://jobs.example.fr/public/classic/fr/offres/2026-10501"])

    def test_listing_variants_of_seed_are_excluded(self):
        base = "https://portal.example.com/en/jobs/"
        anchors = [(h, "", "") for h in (
            "/en/jobs", "/nl/jobs", "/en/jobs/?is_active=0", "/en/jobs?is_active=0",
            "/en/jobs/366166/phd-in-x/", "/en/jobs/366165/phd-in-y/",
        )]
        picked = _extract_detail_links(anchors, base, (), set(), 15, seed_url=base)
        self.assertEqual(picked, [
            "https://portal.example.com/en/jobs/366166/phd-in-x/",
            "https://portal.example.com/en/jobs/366165/phd-in-y/",
        ])

    def test_default_seed_patterns_match_observed_detail_shapes(self):
        observed = {
            "euraxess_eu": ("https://euraxess.ec.europa.eu/jobs/485622", "https://euraxess.ec.europa.eu/jobs/search"),
            "academic_transfer_nl": (
                "https://www.academictransfer.com/en/jobs/366166/phd-in-x/",
                "https://www.academictransfer.com/en/jobs/?is_active=0",
            ),
            "eth_zurich_jobs": ("https://jobs.ethz.ch/job/view/JOPG_ethz_abc", "https://jobs.ethz.ch/?lang=en"),
            "inria_fr": (
                "https://jobs.inria.fr/public/classic/fr/offres/2026-10501",
                "https://jobs.inria.fr/public/classic/en/offres",
            ),
        }
        seeds = {s.source_id: s for s in DEFAULT_EU_SEEDS}
        for sid, (detail, listing) in observed.items():
            seed = seeds[sid]
            self.assertTrue(seed.detail_url_patterns, sid)
            anchors = [(detail, "", ""), (listing, "", "")]
            picked = _extract_detail_links(anchors, seed.url, seed.detail_url_patterns, set(), 15, seed_url=seed.url)
            self.assertEqual(picked, [detail], sid)


class HtmlConnectorListingTests(unittest.TestCase):
    def test_listing_page_with_visible_apply_text_is_not_a_job(self):
        seed_url = "https://portal.example.com/en/jobs/"
        pages = {
            seed_url: _listing_html(
                "Discover your research career",
                ["/en/jobs", "/nl/jobs", "/en/jobs/?is_active=0", "/en/jobs/1/phd-a/", "/en/jobs/2/phd-b/"],
                visible_apply=True, script_apply=True,
            ),
            "https://portal.example.com/en/jobs/1/phd-a/": _detail_html("PhD A"),
            "https://portal.example.com/en/jobs/2/phd-b/": _detail_html("PhD B"),
        }
        fetched = []

        def fetcher(url):
            fetched.append(url)
            body = pages.get(url)
            return (200, body, "text/html") if body else (404, b"", "")

        conn = HtmlPortalConnector(SourceSeed(
            "portal", "Portal", seed_url, "html", organization="Uni", max_pages=1,
            detail_url_patterns=(r"re:^/(?:en|nl)/jobs/\d+(?:/|$)",),
        ))
        items = conn.fetch_postings(fetcher=fetcher)
        self.assertEqual([i["title"] for i in items], ["PhD A", "PhD B"])
        self.assertEqual(conn.last_stats["listing_pages_rejected"], 1)
        self.assertEqual(conn.last_stats["detail_pages_fetched"], 2)
        for listing_variant in ("https://portal.example.com/en/jobs", "https://portal.example.com/nl/jobs"):
            self.assertNotIn(listing_variant, fetched)
        self.assertTrue(all(i["extraction_method"] == "html_h1" for i in items))

        scout = DiscoveryScout(connectors=[conn], fetcher=fetcher)
        res = scout.run(is_first_run=True, first_day_target=500)
        self.assertEqual(res.new_verified_count, 2)
        self.assertEqual(res.listing_pages_rejected, 1)
        self.assertEqual(res.sources_checked[0]["listing_pages_rejected"], 1)


class _StaticConnector:
    def __init__(self, seed, items):
        self.seed = seed
        self._items = items
        self.last_stats = {"listing_pages_rejected": 0}

    def fetch_postings(self, *, fetcher, llm_client=None, model=None):
        return [dict(i) for i in self._items]


class DiscoveryDedupTests(unittest.TestCase):
    def _base(self, **kw):
        item = {
            "source_id": "s", "organization": "Inria", "title": "DataUrge - Ing\u00e9nieur de recherche",
            "description": "desc", "source_url": "https://jobs.example.fr/public/classic/fr/offres/2026-10699",
            "application_url": "https://jobs.example.fr/public/classic/fr/offres/2026-10699",
        }
        item.update(kw)
        return item

    def test_same_posting_url_variant_and_reworded_description_is_duplicate(self):
        seed = SourceSeed("s", "S", "https://jobs.example.fr/", "html")
        items = [
            self._base(description="Research engineer on data urgency."),
            self._base(
                title="DataUrge \u2014 Ing\u00e9nieur de recherche (F/H)",
                description="A different LLM summary of the same ad.",
                source_url="https://jobs.example.fr/public/classic/en/offres/2026-10699/?locale=en",
                application_url="https://jobs.example.fr/public/classic/fr/offres/2026-10699/?locale=en",
            ),
            # Same title, different professor -> must stay separate (SPEC).
            self._base(professor_or_group="Prof. Beta", description="Track 2"),
        ]
        res = DiscoveryScout(connectors=[_StaticConnector(seed, items)], fetcher=lambda u: (404, b"", "")).run(
            is_first_run=True, first_day_target=500
        )
        # In-run soft variants pass to Curator; Curator collapses them to 2.
        self.assertEqual(res.new_verified_count, 3)
        self.assertTrue(all(c.get("discovery_alt_key", "").startswith("alt:") for c in res.candidates))
        curated = OpportunityCurator().curate(res.candidates)
        self.assertEqual(len(curated.jobs), 2)
        self.assertEqual(len(curated.duplicates), 1)

        # Next day: alt keys recorded in history also block re-adding the variant at Discovery.
        known = [c["discovery_fingerprint"] for c in res.candidates] + [c["discovery_alt_key"] for c in res.candidates]
        res2 = DiscoveryScout(connectors=[_StaticConnector(seed, [items[1]])], fetcher=lambda u: (404, b"", "")).run(
            is_first_run=False, known_fingerprints=known, daily_target=200
        )
        self.assertEqual(res2.new_verified_count, 0)
        self.assertEqual(res2.duplicates_skipped, 1)

    def test_listing_url_records_are_not_merged_by_alt_key(self):
        seed = SourceSeed("s", "S", "https://jobs.example.fr/", "html", follow_detail_links=False)
        listing = "https://jobs.example.fr/public/classic/en/offres"
        items = [
            self._base(source_url=listing, application_url=listing, description="Snippet one"),
            self._base(source_url=listing, application_url=listing, description="Snippet two"),
        ]
        res = DiscoveryScout(connectors=[_StaticConnector(seed, items)], fetcher=lambda u: (404, b"", "")).run(
            is_first_run=True, first_day_target=500
        )
        self.assertEqual(res.new_verified_count, 2)

    def test_scout_rejects_h1_record_from_listing_url(self):
        seed = SourceSeed("p", "P", "https://portal.example.com/en/jobs/", "html")
        items = [
            {"organization": "P", "title": "Discover your research career", "description": "x" * 400,
             "source_url": "https://portal.example.com/en/jobs?is_active=0",
             "application_url": "https://portal.example.com/en/jobs?is_active=0", "extraction_method": "html_h1"},
            {"organization": "P", "title": "PhD A", "description": "y" * 400,
             "source_url": "https://portal.example.com/en/jobs/1/phd-a/",
             "application_url": "https://portal.example.com/en/jobs/1/phd-a/", "extraction_method": "html_h1"},
        ]
        res = DiscoveryScout(connectors=[_StaticConnector(seed, items)], fetcher=lambda u: (404, b"", "")).run(
            is_first_run=True, first_day_target=500
        )
        self.assertEqual([c["title"] for c in res.candidates], ["PhD A"])
        self.assertEqual(res.listing_pages_rejected, 1)


class CuratorPriorityOneTests(unittest.TestCase):
    def test_open_until_filled_is_not_closed(self):
        today = date(2026, 12, 6)
        self.assertEqual(determine_posting_status({
            "posting_status": "Open; applications reviewed on a rolling basis until the position is filled.",
            "deadline": "2027-01-15",
        }, today), "\u0110ang tuy\u1ec3n")
        self.assertEqual(determine_posting_status({"posting_status": "Open until filled"}, today), "\u0110ang tuy\u1ec3n")
        self.assertEqual(determine_posting_status({"posting_status": "The position has been filled"}, today), "\u0111\u00e3 \u0111\u00f3ng")
        self.assertEqual(determine_posting_status({"posting_status": "Expired"}, today), "\u0111\u00e3 \u0111\u00f3ng")
        self.assertEqual(determine_posting_status({"posting_status": "open", "deadline": "2026-12-05"}, today), "\u0111\u00e3 \u0111\u00f3ng")

    def test_alt_dedup_keeps_distinct_professors_and_existing_uids(self):
        curator = OpportunityCurator()
        detail = "https://uni.example/vacancies/77/phd-ai/"
        items = [
            {"employer": "Uni", "title": "PhD in AI (m/w/d)", "professor_or_group": "Prof. A",
             "description": "Summary v1", "application_url": detail, "source_url": detail},
            {"employer": "Uni", "title": "PhD in AI", "professor_or_group": "Prof. A",
             "description": "Summary v2 reworded", "application_url": detail.rstrip("/") + "?lang=en",
             "source_url": detail},
            {"employer": "Uni", "title": "PhD in AI", "professor_or_group": "Prof. B",
             "description": "Summary v1", "application_url": detail, "source_url": detail},
        ]
        out = curator.curate(items, today=date(2026, 12, 6))
        self.assertEqual(len(out.jobs), 2)
        self.assertEqual(len(out.duplicates), 1)
        self.assertIn("normalized", out.duplicates[0]["reason"])

        # A later run sees the reworded variant again -> duplicate of the stored job, uid unchanged.
        again = curator.curate([items[1]], today=date(2026, 12, 7), existing_jobs=out.jobs)
        self.assertEqual(again.jobs, [])
        self.assertEqual(again.duplicates[0]["duplicate_of"], out.jobs[0]["job_uid"])

    def test_listing_url_jobs_are_not_merged(self):
        curator = OpportunityCurator()
        listing = "https://jobs.example.fr/public/classic/en/offres"
        items = [
            {"employer": "Inria", "title": "Engineer", "description": "A", "application_url": listing, "source_url": listing},
            {"employer": "Inria", "title": "Engineer", "description": "B", "application_url": listing, "source_url": listing},
        ]
        out = curator.curate(items, today=date(2026, 12, 6))
        self.assertEqual(len(out.jobs), 2)


if __name__ == "__main__":
    unittest.main()
