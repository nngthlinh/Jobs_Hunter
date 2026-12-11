"""Offline tests for Priority-2 (coverage/pagination/APIs) & Priority-3 (telemetry/resume/secret cache)."""

from datetime import date
import json
from pathlib import Path
import tempfile
import unittest

from scripts.build_notebook import build_notebook_document
from src.agents import JobHunterPipeline
from src.agents.discovery import (
    DEFAULT_EU_SEEDS,
    DiscoveryScout,
    HtmlPortalConnector,
    JsonApiConnector,
    RssFeedConnector,
    SourceSeed,
    load_source_seeds,
)
from src.agents.llm_client import InvalidModelJsonError


def _chat_resp(obj, *, prompt_tokens=10, completion_tokens=5):
    return 200, {
        "model": "claude-opus-5",
        "choices": [{
            "message": {"role": "assistant", "content": json.dumps(obj, ensure_ascii=False)},
            "finish_reason": "stop",
        }],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }


class Priority2CoverageTests(unittest.TestCase):
    def test_expanded_default_seeds_cover_phd_and_industry_connectors(self):
        self.assertGreaterEqual(len(DEFAULT_EU_SEEDS), 20)
        types = {s.connector_type for s in DEFAULT_EU_SEEDS}
        self.assertTrue({"html", "json_api"}.issubset(types))
        scopes = " ".join(s.role_scope.casefold() for s in DEFAULT_EU_SEEDS)
        self.assertIn("phd", scopes)
        self.assertIn("industry", scopes)
        # All IDs unique, broken 404 RSS removed, and Nordic universities prioritized first
        ids = [s.source_id for s in DEFAULT_EU_SEEDS]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertNotIn("jobs_ac_uk_phd", ids)
        nordic_countries = {s.country for s in DEFAULT_EU_SEEDS[:12]}
        self.assertTrue({"Denmark", "Finland", "Norway", "Sweden"}.issubset(nordic_countries))

    def test_json_api_parses_jobicy_v2_fields(self):
        payload = json.dumps({
            "jobs": [{
                "jobTitle": "Senior Energy Data Engineer",
                "companyName": "NordicGrid AB",
                "jobDescription": "Build European energy analytics pipelines.",
                "jobGeo": "Europe",
                "url": "https://jobicy.example/jobs/999",
            }]
        }).encode("utf-8")
        conn = JsonApiConnector(SourceSeed(
            "jobicy_test", "Jobicy", "https://jobicy.example/api/v2/remote-jobs", "json_api", max_pages=1
        ))
        items = conn.fetch_postings(fetcher=lambda u: (200, payload, "application/json"))
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], "Senior Energy Data Engineer")
        self.assertEqual(items[0]["organization"], "NordicGrid AB")
        scout = DiscoveryScout(connectors=[conn], fetcher=lambda u: (200, payload, "application/json"))
        res = scout.run(is_first_run=True, first_day_target=50)
        self.assertEqual(res.new_verified_count, 1)
        self.assertEqual(res.unverified_skipped, 0)

    def test_load_source_seeds_parses_pagination_and_queries(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "sources_seeds.json"
            p.write_text(json.dumps({
                "replace_defaults": True,
                "seeds": [{
                    "source_id": "targeted_api",
                    "name": "Targeted API",
                    "url": "https://api.example/jobs",
                    "connector_type": "json_api",
                    "max_pages": 6,
                    "page_param": "offset",
                    "page_start": 0,
                    "page_step": 25,
                    "query_param": "q",
                    "queries": ["urban energy", "smart cities"],
                }],
            }), encoding="utf-8")
            seeds = load_source_seeds(p)
            self.assertEqual(len(seeds), 1)
            s = seeds[0]
            self.assertEqual(s.page_param, "offset")
            self.assertEqual(s.page_start, 0)
            self.assertEqual(s.page_step, 25)
            self.assertEqual(s.query_param, "q")
            self.assertEqual(s.queries, ("urban energy", "smart cities"))

    def test_json_api_aliases_links_next_and_query_fanout(self):
        seen_urls = []

        def fetcher(url):
            seen_urls.append(url)
            if "q=energy" in url and "page=2" not in url:
                return 200, json.dumps({
                    "data": [{
                        "company_name": "GridLab GmbH",
                        "title": "Energy Systems Engineer",
                        "description": "District heating optimization.",
                        "url": "https://api.example/jobs/1",
                        "location": "Berlin, Germany",
                    }],
                    "links": {"next": "https://api.example/jobs?q=energy&page=2"},
                }).encode("utf-8"), "application/json"
            if "q=energy" in url and "page=2" in url:
                return 200, json.dumps({
                    "data": [{
                        "company_name": "SolarTech BV",
                        "title": "Smart Grid Data Scientist",
                        "description": "Time-series forecasting for grids.",
                        "url": "https://api.example/jobs/2",
                        "location": "Delft, Netherlands",
                    }],
                    "links": {"next": None},
                }).encode("utf-8"), "application/json"
            if "q=gis" in url and "page=2" not in url:
                return 200, json.dumps({
                    "jobs": [{
                        "company": "GeoLabs",
                        "title": "Geospatial ML Engineer",
                        "jobDescription": "QGIS and graph routing.",
                        "absolute_url": "https://api.example/jobs/3",
                        "jobGeo": "Europe",
                    }],
                }).encode("utf-8"), "application/json"
            return 200, json.dumps({"jobs": []}).encode("utf-8"), "application/json"

        seed = SourceSeed(
            source_id="multi_api",
            name="Multi API",
            url="https://api.example/jobs",
            connector_type="json_api",
            max_pages=3,
            page_param="page",
            page_start=1,
            query_param="q",
            queries=("energy", "gis"),
        )
        conn = JsonApiConnector(seed)
        items = conn.fetch_postings(fetcher=fetcher)
        self.assertEqual([i["title"] for i in items], [
            "Energy Systems Engineer",
            "Smart Grid Data Scientist",
            "Geospatial ML Engineer",
        ])
        self.assertEqual(items[0]["organization"], "GridLab GmbH")
        self.assertEqual(items[2]["organization"], "GeoLabs")
        self.assertEqual(conn.last_stats["pages_visited"], 4)  # energy p1,p2 + gis p1,p2(empty)
        self.assertEqual(conn.last_stats["pages_succeeded"], 4)
        self.assertGreaterEqual(conn.last_stats["pagination_next_used"], 2)

    def test_html_multilingual_next_and_synthetic_page_param(self):
        # 1. Multilingual next link ("Suivant")
        pages_ml = {
            "https://portal.example/fr/list": (
                b'<html><body><a href="/fr/job/1">J1</a>'
                b'<a href="/fr/list?p=2" aria-label="Page suivante">Suivant</a></body></html>'
            ),
            "https://portal.example/fr/list?p=2": (
                b'<html><body><a href="/fr/job/2">J2</a></body></html>'
            ),
            "https://portal.example/fr/job/1": (
                b'<html><script type="application/ld+json">{"@type":"JobPosting","title":"Job 1","description":"JD 1"}</script></html>'
            ),
            "https://portal.example/fr/job/2": (
                b'<html><script type="application/ld+json">{"@type":"JobPosting","title":"Job 2","description":"JD 2"}</script></html>'
            ),
        }
        conn_ml = HtmlPortalConnector(SourceSeed(
            "ml_html", "ML HTML", "https://portal.example/fr/list", "html",
            organization="Org", max_pages=3, detail_url_patterns=("/fr/job/",),
        ))
        items_ml = conn_ml.fetch_postings(fetcher=lambda u: (200, pages_ml[u], "text/html") if u in pages_ml else (404, b"", ""))
        self.assertEqual([i["title"] for i in items_ml], ["Job 1", "Job 2"])
        self.assertEqual(conn_ml.last_stats["pagination_next_used"], 1)

        # 2. Synthetic page_param with page_start=0, page_step=25 (no next link in HTML)
        pages_syn = {
            "https://uni.example/search/": b'<html><body><a href="/job/101">J101</a></body></html>',
            "https://uni.example/search/?startrow=25": b'<html><body><a href="/job/102">J102</a></body></html>',
            "https://uni.example/search/?startrow=50": b'<html><body><p>No more results</p></body></html>',
            "https://uni.example/job/101": (
                b'<html><script type="application/ld+json">{"@type":"JobPosting","title":"PhD 101","description":"JD 101"}</script></html>'
            ),
            "https://uni.example/job/102": (
                b'<html><script type="application/ld+json">{"@type":"JobPosting","title":"PhD 102","description":"JD 102"}</script></html>'
            ),
        }
        conn_syn = HtmlPortalConnector(SourceSeed(
            "syn_html", "Syn HTML", "https://uni.example/search/", "html",
            organization="Uni", max_pages=5, detail_url_patterns=("/job/",),
            page_param="startrow", page_start=0, page_step=25,
        ))
        items_syn = conn_syn.fetch_postings(fetcher=lambda u: (200, pages_syn[u], "text/html") if u in pages_syn else (404, b"", ""))
        self.assertEqual([i["title"] for i in items_syn], ["PhD 101", "PhD 102"])
        # Stopped cleanly at startrow=50 (0 items, 0 detail links) without fetching startrow=75.
        self.assertEqual(conn_syn.last_stats["pages_visited"], 3)
        self.assertEqual(conn_syn.last_stats["detail_links_found"], 2)
        self.assertEqual(conn_syn.last_stats["detail_pages_fetched"], 2)

    def test_rss_and_json_survive_malformed_payloads(self):
        rss_conn = RssFeedConnector(SourceSeed("bad_rss", "Bad RSS", "https://rss.example/feed", "rss"))
        self.assertEqual(rss_conn.fetch_postings(fetcher=lambda u: (200, b"<rss><broken", "application/xml")), [])
        self.assertEqual(rss_conn.last_stats["http_status_counts"], {"200": 1})
        self.assertEqual(rss_conn.last_stats["pages_succeeded"], 0)

        api_conn = JsonApiConnector(SourceSeed("bad_api", "Bad API", "https://api.example/bad", "json_api"))
        self.assertEqual(api_conn.fetch_postings(fetcher=lambda u: (200, b"{not json", "application/json")), [])
        self.assertEqual(api_conn.last_stats["http_status_counts"], {"200": 1})
        self.assertEqual(api_conn.last_stats["pages_succeeded"], 0)


class Priority3TelemetryAndResumeTests(unittest.TestCase):
    def test_discovery_records_http_statuses_llm_errors_and_unverified_reasons(self):
        # Source 1: 403 blocked
        s1 = HtmlPortalConnector(SourceSeed("blocked", "Blocked", "https://blocked.example/jobs", "html", max_pages=1))
        # Source 2: HTML detail with LLM error
        s2 = HtmlPortalConnector(SourceSeed("llm_err", "LLM Err", "https://err.example/jobs", "html", max_pages=1))
        # Source 3: JSON API returning 1 valid + 1 missing description + 1 missing title
        s3 = JsonApiConnector(SourceSeed("mixed_api", "Mixed", "https://mixed.example/api", "json_api", max_pages=1))

        def fetcher(url):
            if "blocked.example" in url:
                return 403, b"", ""
            if url == "https://err.example/jobs":
                return 200, b'<html><body><a href="/jobs/1">Job 1</a></body></html>', "text/html"
            if url == "https://err.example/jobs/1":
                return 200, ("<html><body><main>" + ("Detailed research role text. " * 10) + "</main></body></html>").encode(), "text/html"
            if "mixed.example" in url:
                return 200, json.dumps({
                    "jobs": [
                        {"organization": "Lab", "title": "Valid PhD", "description": "Full JD", "source_url": "https://mixed.example/j/1"},
                        {"organization": "Lab", "title": "No Desc", "description": "", "source_url": "https://mixed.example/j/2"},
                        {"organization": "Lab", "title": "", "description": "Has desc", "source_url": "https://mixed.example/j/3"},
                    ]
                }).encode("utf-8"), "application/json"
            return 404, b"", ""

        class BadLLM:
            def complete_json(self, *, model, messages):
                raise InvalidModelJsonError("bad json")

        scout = DiscoveryScout(connectors=[s1, s2, s3], fetcher=fetcher, llm_client=BadLLM(), model="claude-opus-5")
        res = scout.run(is_first_run=True, first_day_target=50)
        self.assertEqual(res.new_verified_count, 1)
        self.assertEqual(res.unverified_skipped, 2)
        self.assertEqual(res.unverified_reasons, {"missing_description": 1, "missing_title": 1})

        by_id = {s["source_id"]: s for s in res.sources_checked}
        self.assertEqual(by_id["blocked"]["http_status_counts"], {"403": 1})
        self.assertEqual(by_id["blocked"]["pages_succeeded"], 0)
        self.assertEqual(by_id["llm_err"]["llm_extraction_errors"], 1)
        self.assertEqual(by_id["llm_err"]["detail_pages_fetched"], 1)
        self.assertEqual(by_id["mixed_api"]["unverified_skipped"], 2)
        self.assertEqual(by_id["mixed_api"]["unverified_reasons"], {"missing_description": 1, "missing_title": 1})

    def test_pipeline_resume_accumulates_usage_and_clears_last_error_on_complete(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile_dir = root / "Profile"
            output_dir = root / "output"
            profile_dir.mkdir()
            (profile_dir / "cv.md").write_text("MSc Urban Energy & Python.", encoding="utf-8")

            api_payload = json.dumps({
                "jobs": [
                    {
                        "organization": "TU Delft",
                        "title": "PhD Urban Energy",
                        "description": "District heating modeling.",
                        "source_url": "https://tudelft.example/j/1",
                        "application_url": "https://tudelft.example/apply/1",
                    },
                    {
                        "organization": "ETH Zurich",
                        "title": "PhD Smart Grid",
                        "description": "Power grid optimization.",
                        "source_url": "https://ethz.example/j/2",
                        "application_url": "https://ethz.example/apply/2",
                    },
                ]
            }).encode("utf-8")

            matcher_calls = {"count": 0}

            def make_transport(*, fail_on_second_match: bool):
                def transport(url, headers, payload, timeout, follow_redirects):
                    sys_msg = payload["messages"][0]["content"]
                    if "synthesize strictly grounded facts" in sys_msg:
                        return _chat_resp({
                            "disciplines": ["Energy"], "core_knowledge": ["Python"],
                            "specializations": ["District Heating"], "strengths": ["Modeling"],
                            "gaps": [], "verified_facts": {}, "profile_policies": {},
                        }, prompt_tokens=100, completion_tokens=50)
                    if "Profile & Match Expert" in sys_msg:
                        matcher_calls["count"] += 1
                        if fail_on_second_match and matcher_calls["count"] == 2:
                            raise RuntimeError("Simulated Colab disconnect")
                        return _chat_resp({
                            "fit_score": 40, "shortlisted": False, "match_reason": "Moderate",
                            "uncertainty": "Thấp", "missing_info": "",
                            "published_criteria": "MSc", "expert_assessment": "OK",
                        }, prompt_tokens=20, completion_tokens=10)
                    raise AssertionError(f"Unexpected prompt: {sys_msg[:80]}")
                return transport

            def make_pipeline(fail_second: bool):
                return JobHunterPipeline(
                    output_dir=output_dir,
                    profile_dir=profile_dir,
                    api_key_provider=lambda: "mock-key",
                    transport=make_transport(fail_on_second_match=fail_second),
                    http_fetcher=lambda u: (200, api_payload, "application/json"),
                    connectors=[JsonApiConnector(SourceSeed("eu", "EU", "https://api.example/jobs", "json_api"))],
                )

            p1 = make_pipeline(fail_second=True)
            p1.approval_gate.record_approval(run_id="*", approved=True)
            summary = p1.synthesize_profile_for_confirmation(approval_run_id="*")
            p1.confirm_profile(expected_digest=summary["profile_digest"])

            # First attempt fails on job 2 after 1 Matcher call (20+10=30 tokens)
            with self.assertRaises(RuntimeError):
                p1.run(run_id="run_resume_test", today=date(2026, 12, 10))

            interrupted = p1.checkpoint_mgr.load("run_resume_test")
            self.assertEqual(interrupted["status"], "INTERRUPTED")
            self.assertIn("Simulated Colab disconnect", interrupted["last_error"])
            self.assertEqual(len(interrupted["error_history"]), 1)
            self.assertEqual(interrupted["api_calls"], 1)
            self.assertEqual(interrupted["usage_totals"]["total_tokens"], 30)

            # Second brand-new pipeline instance resumes the same run_id and finishes job 2 (+1 call, +30 tokens)
            p2 = make_pipeline(fail_second=False)
            completed = p2.run(resume_run_id="run_resume_test", today=date(2026, 12, 10))
            self.assertEqual(completed["status"], "COMPLETED")
            self.assertIsNone(completed["last_error"])
            self.assertEqual(len(completed["error_history"]), 1)
            self.assertEqual(completed["api_calls"], 2)  # 1 + 1 cumulative!
            self.assertEqual(completed["usage_totals"]["total_tokens"], 60)

            report = json.loads((output_dir / "run_report.json").read_text(encoding="utf-8"))
            self.assertEqual(report["api_completion_calls"], 2)
            self.assertEqual(report["usage_totals"]["total_tokens"], 60)

    def test_notebook_cell2_delegates_fcc_secret_handling_and_compiles(self):
        doc = build_notebook_document({
            "bundle_sha256": "a" * 64,
            "code_fingerprint": "b" * 64,
        })
        code_cells = [c for c in doc["cells"] if c["cell_type"] == "code"]
        cell2_src = "".join(code_cells[1]["source"])
        self.assertIn("prepare_fcc_pipeline", cell2_src)
        self.assertIn("secret_reader=userdata.get", cell2_src)
        self.assertNotIn("read_teamsoclo_secret", cell2_src)
        for idx, cell in enumerate(code_cells, start=1):
            compile("".join(cell["source"]), f"cell_{idx}.py", "exec")

    def test_writer_uses_higher_max_tokens_and_length_retry_bumps_limit(self):
        from src.agents.llm_client import ChatCompletionsClient
        from src.agents.writer_reviewer import REVIEWER_MAX_TOKENS, WRITER_MAX_TOKENS, WriterReviewerRunner
        from src.config import ApiConfig

        seen_calls = []

        def transport(url, headers, payload, timeout, follow_redirects):
            seen_calls.append({
                "max_tokens": payload["max_tokens"],
                "messages": payload["messages"],
            })
            if len(seen_calls) == 1:
                return 200, {
                    "model": payload["model"],
                    "choices": [{
                        "message": {"role": "assistant", "content": '{"language": "English", "documents": {"cv.md": "# Truncated...'},
                        "finish_reason": "length",
                    }],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 4096, "total_tokens": 4146},
                }
            if len(seen_calls) == 2:
                return _chat_resp({
                    "language": "English",
                    "documents": {"cv.md": "CV", "cover_letter.md": "CL", "answers.md": "Ans"},
                    "why_me_evidence": ["Thesis"],
                    "rebuttal": "",
                    "missing_user_facts": [],
                })
            return _chat_resp({
                "reviewer_persona": "Professor",
                "approved": True,
                "missing_user_facts": [],
                "verdict_summary": "Approved.",
                "critical_issues": [],
                "revision_requests": [],
                "remaining_limitations": [],
            })

        client = ChatCompletionsClient(ApiConfig(max_tokens=4096), lambda: "mock-key", transport=transport)
        runner = WriterReviewerRunner(client, writer_model="claude-opus-5", reviewer_model="claude-opus-5", max_rounds=3)
        with tempfile.TemporaryDirectory() as tmp:
            outcome = runner.run_for_job(
                {"job_uid": "job_test_len", "title": "PhD Energy", "employer": "DTU", "role_type": "PhD", "description": "Energy"},
                {"confirmed_by_user": True, "disciplines": ["Energy"], "core_knowledge": ["Python"], "specializations": [], "strengths": [], "gaps": [], "verified_facts": {}},
                Path(tmp),
            )
        self.assertEqual(outcome.package_status, "Đạt")
        self.assertEqual(len(seen_calls), 3)
        self.assertEqual(seen_calls[0]["max_tokens"], WRITER_MAX_TOKENS)
        self.assertEqual(seen_calls[1]["max_tokens"], 16384)
        self.assertFalse(any(m.get("role") == "assistant" for m in seen_calls[1]["messages"]))
        self.assertEqual(seen_calls[2]["max_tokens"], REVIEWER_MAX_TOKENS)

    def test_serper_two_key_failover_and_source_finder_homepage_linkedin(self):
        from src.agents.source_finder import SerperSearchClient, SourceFinder

        used_keys = []

        def fake_serper_post(url, headers, payload, timeout):
            used_keys.append(headers["X-API-KEY"])
            if headers["X-API-KEY"] == "key-1":
                return 402, b""  # quota exhausted -> fail over to key-2
            q = payload["q"]
            if "linkedin.com/jobs/view" in q:
                return 200, json.dumps({
                    "organic": [
                        {"link": "https://www.linkedin.com/jobs/view/1234567890/", "title": "Energy Analyst - NordicCo"},
                        {"link": "https://www.linkedin.com/feed/", "title": "LinkedIn Feed"},
                    ]
                }).encode("utf-8")
            return 200, json.dumps({
                "organic": [
                    {"link": "https://nordicco.teamtailor.com/jobs", "title": "NordicCo Careers"},
                ]
            }).encode("utf-8")

        client = SerperSearchClient(["key-1", "key-2"], post_fn=fake_serper_post)
        hits = client.search("urban energy", num=5)
        self.assertEqual(len(hits), 1)
        self.assertEqual(used_keys, ["key-1", "key-2"])
        self.assertEqual(client.failovers, 1)

        # Homepage career-link discovery finds subdomain (employment.uni.dk) + LinkedIn public job view
        pages = {
            "https://uni.dk": b'<html><body><a href="https://employment.uni.dk/phd/">Open PhD positions</a></body></html>',
            "https://employment.uni.dk/phd/": b'<html><body><a href="/phd/vacancy-99">PhD Energy</a></body></html>',
            "https://nordicco.teamtailor.com/jobs": b'<html><body><a href="/jobs/42-energy-eng">Energy Eng</a></body></html>',
            "https://www.linkedin.com/jobs/view/1234567890/": (
                b'<html><script type="application/ld+json">'
                b'{"@type":"JobPosting","title":"Energy Analyst","description":"Grid modeling"}'
                b'</script></html>'
            ),
        }

        def fake_fetcher(url):
            if "api.ror.org" in url:
                return 200, json.dumps({"items": [{
                    "names": [{"value": "Uni DK", "types": ["ror_display"]}],
                    "links": [{"type": "website", "value": "https://uni.dk"}],
                }]}).encode("utf-8"), "application/json"
            body = pages.get(url)
            return (200, body, "text/html") if body else (404, b"", "")

        finder = SourceFinder(
            fetcher=fake_fetcher,
            countries=(("Denmark", "DK"),),
            max_new_sources=10,
            serper_client=client,
            keywords=("Urban Energy",),
        )
        report = finder.discover_sources()
        urls = {s.url for s in report.discovered_seeds}
        self.assertIn("https://employment.uni.dk/phd/", urls)
        self.assertIn("https://nordicco.teamtailor.com/jobs", urls)
        self.assertIn("https://www.linkedin.com/jobs/view/1234567890/", urls)
        self.assertNotIn("https://www.linkedin.com/feed/", urls)
        li_seed = next(s for s in report.discovered_seeds if "linkedin.com" in s.url)
        self.assertFalse(li_seed.follow_detail_links)


if __name__ == "__main__":
    unittest.main()
