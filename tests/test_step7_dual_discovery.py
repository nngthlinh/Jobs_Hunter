"""Offline tests for dual-agent Discovery (SourceFinder + parallel DiscoveryScout + Sources sheet)."""

from __future__ import annotations

from datetime import date
import json
from pathlib import Path
import queue
import tempfile
import unittest
from contextlib import redirect_stdout
import io

from openpyxl import load_workbook

from src.agents import (
    DiscoveryScout,
    JobHunterPipeline,
    JsonApiConnector,
    SourceFinder,
    SourceSeed,
    load_source_seeds,
    save_discovered_seeds,
)
from src.agents.discovery import build_connector
from src.config import SHEET_ALL_JOBS, SHEET_LOW_MATCH, SHEET_SHORTLIST, SHEET_SOURCES, load_config


def _llm_response(obj: dict) -> tuple[int, dict]:
    return 200, {
        "model": "mock-fcc",
        "choices": [{"message": {"content": json.dumps(obj)}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
    }


class DualDiscoveryTests(unittest.TestCase):
    def test_source_finder_ror_ddg_probe_and_seed_persistence(self) -> None:
        ror_payload = json.dumps({
            "items": [
                {
                    "names": [{"value": "Technical University of Denmark", "types": ["ror_display"]}],
                    "links": [{"type": "website", "value": "https://dtu.example"}],
                }
            ]
        }).encode("utf-8")
        ddg_html = (
            '<html><body>'
            '<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fstartup.example%2Fcareers">'
            'Nordic AI Startup Careers</a>'
            '<a class="result__a" href="https://www.linkedin.com/jobs/123">LinkedIn</a>'
            '<a class="result__a" href="https://blocked.example/jobs">Blocked Site</a>'
            '</body></html>'
        ).encode("utf-8")
        career_html = (
            '<html><body><h1>Open Positions</h1>'
            '<a href="/jobs/phd-101">PhD in Smart Grids</a>'
            '<a href="/jobs/eng-102">ML Engineer</a>'
            '</body></html>'
        ).encode("utf-8")

        def fetcher(url: str) -> tuple[int, bytes, str]:
            if "api.ror.org" in url:
                return 200, ror_payload, "application/json"
            if "duckduckgo.com" in url:
                return 200, ddg_html, "text/html"
            if url == "https://dtu.example/en/vacancies":
                return 200, career_html, "text/html"
            if url == "https://startup.example/careers":
                return 200, career_html, "text/html"
            if "blocked.example" in url:
                return 403, b"Access Denied", "text/html"
            return 404, b"Not found", "text/html"

        with tempfile.TemporaryDirectory() as tmp:
            seeds_path = Path(tmp) / "sources_seeds.json"
            finder = SourceFinder(
                fetcher=fetcher,
                countries=[("Denmark", "DK")],
                max_new_sources=10,
                max_workers=3,
            )
            found_stream: list[str] = []
            report = finder.discover_sources(
                seeds_file=seeds_path,
                on_seed_found=lambda seed, _rec: found_stream.append(seed.url),
            )
            self.assertEqual(len(report.discovered_seeds), 2)
            self.assertEqual(len(found_stream), 2)
            self.assertTrue(seeds_path.is_file())

            # Reload via load_source_seeds and verify defaults are preserved + new seeds added.
            loaded = load_source_seeds(seeds_path)
            loaded_urls = {s.url for s in loaded}
            self.assertIn("https://dtu.example/en/vacancies", loaded_urls)
            self.assertIn("https://startup.example/careers", loaded_urls)
            self.assertTrue(any(s.source_id == "euraxess_eu" for s in loaded))

            # Calling save_discovered_seeds again does not duplicate URLs.
            save_discovered_seeds(seeds_path, report.discovered_seeds)
            raw = json.loads(seeds_path.read_text(encoding="utf-8"))
            self.assertEqual(len(raw["seeds"]), 2)

    def test_parallel_scout_with_streaming_queue_and_sources_sheet(self) -> None:
        base_jobs = [
            {
                "organization": "Base Org",
                "title": "GIS Analyst",
                "role_type": "Industry",
                "country": "Netherlands",
                "description": "Python and GIS.",
                "source_url": "https://base.example/jobs/1",
                "deadline": "2027-01-30",
            }
        ]
        detail_html = (
            '<html><head><script type="application/ld+json">'
            '{"@context":"https://schema.org","@type":"JobPosting",'
            '"title":"PhD in Wind Energy","hiringOrganization":{"name":"DTU Example"},'
            '"jobLocation":{"address":{"addressCountry":"Denmark"}},'
            '"description":"Research on offshore wind grids.","validThrough":"2027-02-15"}'
            '</script></head><body><h1>PhD in Wind Energy</h1>Apply now</body></html>'
        ).encode("utf-8")
        listing_html = (
            '<html><body>'
            '<a href="/jobs/phd-wind">PhD in Wind Energy</a>'
            '</body></html>'
        ).encode("utf-8")
        ror_payload = json.dumps({
            "items": [
                {
                    "names": [{"value": "DTU Example", "types": ["ror_display"]}],
                    "links": [{"type": "website", "value": "https://dtu.example"}],
                }
            ]
        }).encode("utf-8")

        def fetcher(url: str) -> tuple[int, bytes, str]:
            if url == "https://base.example/api":
                return 200, json.dumps({"jobs": base_jobs}).encode("utf-8"), "application/json"
            if "api.ror.org" in url:
                return 200, ror_payload, "application/json"
            if url == "https://dtu.example/vacancies":
                return 200, listing_html, "text/html"
            if url == "https://dtu.example/jobs/phd-wind":
                return 200, detail_html, "text/html"
            return 404, b"", "text/html"

        def transport(url: str, headers: dict, payload: dict, timeout: int, redirects: bool):
            content = payload["messages"][0]["content"]
            if "synthesize strictly grounded facts" in content:
                return _llm_response({
                    "disciplines": ["Energy"],
                    "core_knowledge": ["GIS", "Wind"],
                    "specializations": [],
                    "strengths": [],
                    "gaps": [],
                    "verified_facts": {},
                    "profile_policies": {},
                })
            return _llm_response({
                "fit_score": 12,
                "shortlisted": False,
                "match_reason": "Synthetic test",
                "uncertainty": "Low",
                "missing_info": "",
                "published_criteria": "Energy",
                "expert_assessment": "Synthetic",
            })

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = root / "Profile"
            profile.mkdir()
            (profile / "cv.md").write_text("MSc Energy & GIS", encoding="utf-8")
            output_dir = root / "output"

            finder = SourceFinder(fetcher=fetcher, countries=[("Denmark", "DK")], max_new_sources=5)
            pipeline = JobHunterPipeline(
                config=load_config(),
                output_dir=output_dir,
                profile_dir=profile,
                api_key_provider=lambda: "mock-key",
                transport=transport,
                http_fetcher=fetcher,
                connectors=[JsonApiConnector(SourceSeed("base_api", "Base API", "https://base.example/api", "json_api"))],
                source_finder=finder,
            )
            pipeline.approval_gate.record_approval(run_id="*", approved=True)
            summary = pipeline.synthesize_profile_for_confirmation(approval_run_id="*")
            pipeline.confirm_profile(expected_digest=summary["profile_digest"])

            with redirect_stdout(io.StringIO()):
                result = pipeline.run(run_id="dual1", today=date(2026, 12, 10))

            self.assertEqual(result["status"], "COMPLETED")
            self.assertEqual(result["discovery_summary"]["new_verified_count"], 2)
            wb = load_workbook(output_dir / "Job_Review.xlsx")
            try:
                self.assertEqual(
                    wb.sheetnames[:4],
                    [SHEET_ALL_JOBS, SHEET_SHORTLIST, SHEET_LOW_MATCH, SHEET_SOURCES],
                )
                src_ws = wb[SHEET_SOURCES]
                urls = [src_ws.cell(r, 6).value for r in range(2, src_ws.max_row + 1)]
                self.assertIn("https://base.example/api", urls)
                self.assertIn("https://dtu.example/vacancies", urls)
            finally:
                wb.close()

    def test_discovery_scout_parallel_queue_directly(self) -> None:
        seed1 = SourceSeed("s1", "S1", "https://s1.example/api", "json_api")
        seed2 = SourceSeed("s2", "S2", "https://s2.example/api", "json_api")

        def fetcher(url: str) -> tuple[int, bytes, str]:
            idx = "1" if "s1" in url else "2"
            data = {"jobs": [{"organization": f"Org {idx}", "title": f"Role {idx}", "role_type": "Industry",
                              "country": "DE", "description": "Desc", "source_url": f"https://s{idx}.example/j/1"}]}
            return 200, json.dumps(data).encode("utf-8"), "application/json"

        q: queue.Queue = queue.Queue()
        q.put(build_connector(seed2))
        q.put(None)

        scout = DiscoveryScout(connectors=[build_connector(seed1)], fetcher=fetcher)
        res = scout.run(is_first_run=True, max_workers=2, extra_connectors_queue=q)
        self.assertEqual(res.new_verified_count, 2)
        self.assertEqual(len(res.sources_checked), 2)


if __name__ == "__main__":
    unittest.main()
