"""Offline unit tests for Step 2 (LLM client, 5 agents, 30-round Writer-Reviewer, checkpoint/resume)."""
from __future__ import annotations

from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest

from openpyxl import load_workbook

from src.agents import (
    ApprovalGateError,
    ChatCompletionsClient,
    DiscoveryScout,
    HtmlPortalConnector,
    JobHunterPipeline,
    JsonApiConnector,
    OpportunityCurator,
    ProfileConfirmationRequiredError,
    ProfileStore,
    RedirectBlockedError,
    RssFeedConnector,
    SourceSeed,
    WriterReviewerRunner,
)
from src.agents.llm_client import InvalidModelJsonError, LLMTimeoutError
from src.config import (
    ApiConfig,
    COLAB_OUTPUT_DIR,
    COLAB_PROFILE_DIR,
    LOCAL_PROFILE_DIR,
    load_config,
)
from src.core.dashboard_store import DashboardStore


def _make_chat_response(obj: dict | list, *, model: str = "claude-opus-5") -> tuple[int, dict]:
    return 200, {
        "id": "chatcmpl_mock",
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": json.dumps(obj, ensure_ascii=False)},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
    }


class Step2ConfigAndClientTests(unittest.TestCase):
    def test_colab_paths_separated(self):
        cfg = load_config()
        self.assertEqual(cfg.paths.local_profile_dir, LOCAL_PROFILE_DIR)
        self.assertEqual(cfg.paths.colab_profile_dir, COLAB_PROFILE_DIR)
        self.assertEqual(cfg.paths.colab_output_dir, COLAB_OUTPUT_DIR)
        self.assertEqual(cfg.paths.colab_output_dir, "/content/drive/MyDrive/AI_Agents(2)/output")

    def test_injected_transport_and_json_fences(self):
        captured = {}

        def fake_transport(url, headers, payload, timeout, follow_redirects):
            captured["url"] = url
            captured["headers"] = headers
            captured["payload"] = payload
            captured["follow_redirects"] = follow_redirects
            return 200, {
                "model": payload["model"],
                "choices": [
                    {
                        "message": {"role": "assistant", "content": "```json\n{\"ok\": true}\n```"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            }

        client = ChatCompletionsClient(ApiConfig(), lambda: "mock-secret", transport=fake_transport)
        parsed, result = client.complete_json(
            model="claude-opus-5",
            messages=[{"role": "user", "content": "ping"}],
        )
        self.assertEqual(parsed, {"ok": True})
        self.assertEqual(captured["url"], "https://gpt.teamsoclo.site/v1/chat/completions")
        self.assertEqual(captured["headers"]["Authorization"], "Bearer mock-secret")
        self.assertFalse(captured["follow_redirects"])
        self.assertEqual(result.finish_reason, "stop")
        self.assertEqual(client.usage_totals["total_tokens"], 15)

    def test_complete_json_retries_empty_response_and_handles_trailing_braces(self):
        attempts = {"n": 0}

        def retry_transport(url, headers, payload, timeout, follow_redirects):
            attempts["n"] += 1
            if attempts["n"] == 1:
                content = ""
            else:
                content = 'Here is the JSON: {"ok": true, "items": [1]} (ignore {trailing} braces)'
            return 200, {
                "model": payload["model"],
                "choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10},
            }

        client = ChatCompletionsClient(ApiConfig(), lambda: "mock-secret", transport=retry_transport, max_json_retries=2)
        parsed, _ = client.complete_json(model="claude-opus-5", messages=[{"role": "user", "content": "ping"}])
        self.assertEqual(parsed, {"ok": True, "items": [1]})
        self.assertEqual(attempts["n"], 2)

    def test_complete_json_ignores_prose_brackets_and_retries_wrong_type(self):
        attempts = {"n": 0}

        def bracket_transport(url, headers, payload, timeout, follow_redirects):
            attempts["n"] += 1
            if attempts["n"] == 1:
                # Simulate model returning a bare list [1, 2] when a dict object is expected -> triggers retry
                content = "[1, 2]"
            else:
                # Simulate prose with [1] bracket before fenced JSON object (previously parsed [1] as a list!)
                content = 'Evaluation [1]:\n```json\n{"fit_score": "61%", "shortlisted": true, "match_reason": "Good fit"}\n```'
            return 200, {
                "model": payload["model"],
                "choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10},
            }

        client = ChatCompletionsClient(ApiConfig(), lambda: "mock-secret", transport=bracket_transport, max_json_retries=2)
        from src.agents.matcher import ProfileMatchExpert

        expert = ProfileMatchExpert(client, "claude-opus-5")
        assessed = expert.evaluate_job(
            {"job_uid": "j64", "employer": "Inria", "title": "PhD", "role_type": "PhD", "description": "ML"},
            {"confirmed_by_user": True, "disciplines": ["ML"]},
        )
        self.assertEqual(attempts["n"], 2)
        self.assertEqual(assessed["fit_score"], 61)
        self.assertTrue(assessed["shortlisted"])

        def always_empty(url, headers, payload, timeout, follow_redirects):
            return 200, {
                "model": payload["model"],
                "choices": [{"message": {"role": "assistant", "content": ""}, "finish_reason": "length"}],
                "usage": {},
            }

        bad_client = ChatCompletionsClient(ApiConfig(), lambda: "mock-secret", transport=always_empty, max_json_retries=1)
        with self.assertRaises(InvalidModelJsonError) as ctx:
            bad_client.complete_json(model="claude-opus-5", messages=[{"role": "user", "content": "ping"}])
        self.assertIn("finish_reason='length'", str(ctx.exception))

    def test_matcher_handles_null_and_range_fit_score_without_crashing(self):
        from src.agents.matcher import ProfileMatchExpert

        # 1. Model returns fit_score=null on attempt 1 -> retries via validator and returns 30-40% on attempt 2
        attempts = {"n": 0}

        def null_then_range(url, headers, payload, timeout, follow_redirects):
            attempts["n"] += 1
            if attempts["n"] == 1:
                body = {"fit_score": None, "shortlisted": False, "match_reason": "Incomplete JD"}
            else:
                body = {"fit_score": "30-40%", "shortlisted": False, "match_reason": "Partial fit"}
            return 200, {
                "model": payload["model"],
                "choices": [{"message": {"role": "assistant", "content": json.dumps(body)}, "finish_reason": "stop"}],
                "usage": {},
            }

        c1 = ChatCompletionsClient(ApiConfig(), lambda: "k", transport=null_then_range, max_json_retries=2)
        res1 = ProfileMatchExpert(c1, "claude-opus-5").evaluate_job(
            {"job_uid": "j144a", "employer": "Lab", "title": "PhD", "role_type": "PhD", "description": ""},
            {"confirmed_by_user": True},
        )
        self.assertEqual(attempts["n"], 2)
        self.assertEqual(res1["fit_score"], 35)

        # 2. Model always returns fit_score=null -> graceful provisional fallback (no crash)
        def always_null(url, headers, payload, timeout, follow_redirects):
            body = {"fit_score": None, "shortlisted": True, "match_reason": "", "missing_info": "No JD text"}
            return 200, {
                "model": payload["model"],
                "choices": [{"message": {"role": "assistant", "content": json.dumps(body)}, "finish_reason": "stop"}],
                "usage": {},
            }

        c2 = ChatCompletionsClient(ApiConfig(), lambda: "k", transport=always_null, max_json_retries=1)
        res2 = ProfileMatchExpert(c2, "claude-opus-5").evaluate_job(
            {"job_uid": "j144b", "employer": "Lab", "title": "PhD", "role_type": "PhD", "description": ""},
            {"confirmed_by_user": True},
        )
        self.assertEqual(res2["fit_score"], 0)
        self.assertFalse(res2["shortlisted"])
        self.assertTrue(res2["in_low_match"])
        self.assertEqual(res2["uncertainty"], "Rất cao")

    def test_timeout_retries_and_raises_llm_timeout_error(self):
        import time as _time

        calls = {"n": 0}

        class SlowThenOkHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                calls["n"] += 1
                if calls["n"] == 1:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    _time.sleep(1.5)
                    return
                body = json.dumps({
                    "model": "claude-opus-5",
                    "choices": [{"message": {"role": "assistant", "content": '{"ok": true}'}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, fmt, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), SlowThenOkHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port = server.server_address[1]
        try:
            api_cfg = ApiConfig(
                chat_completions_url=f"http://127.0.0.1:{port}/v1/chat/completions",
                timeout_seconds=1,
            )
            client = ChatCompletionsClient(
                api_cfg,
                lambda: "mock-secret",
                max_transport_retries=1,
                retry_backoff_seconds=0.0,
            )
            parsed, _ = client.complete_json(model="claude-opus-5", messages=[{"role": "user", "content": "ping"}])
            self.assertEqual(parsed, {"ok": True})
            self.assertEqual(calls["n"], 2)

            # When retries are exhausted on timeout, LLMTimeoutError (not raw TimeoutError) is raised.
            calls["n"] = 0
            no_retry = ChatCompletionsClient(api_cfg, lambda: "mock-secret", max_transport_retries=0)
            with self.assertRaises(LLMTimeoutError):
                no_retry.complete(model="claude-opus-5", messages=[{"role": "user", "content": "ping"}])
        finally:
            server.shutdown()
            server.server_close()

    def test_live_http_handler_blocks_redirects(self):
        seen_headers = {}

        class RedirectHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                seen_headers["user_agent"] = self.headers.get("User-Agent", "")
                seen_headers["accept"] = self.headers.get("Accept", "")
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:1/leak")
                self.end_headers()

            def log_message(self, fmt, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), RedirectHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port = server.server_address[1]
        try:
            api_cfg = ApiConfig(chat_completions_url=f"http://127.0.0.1:{port}/v1/chat/completions")
            client = ChatCompletionsClient(api_cfg, lambda: "mock-secret")
            with self.assertRaises(RedirectBlockedError):
                client.complete(model="claude-opus-5", messages=[{"role": "user", "content": "hi"}])
            self.assertEqual(seen_headers.get("accept"), "application/json")
            self.assertTrue(seen_headers.get("user_agent"))
            self.assertNotIn("Python-urllib", seen_headers.get("user_agent", ""))
        finally:
            server.shutdown()
            server.server_close()


class DiscoveryAndCuratorTests(unittest.TestCase):
    def test_connectors_and_non_duplicate_target_counting(self):
        json_payload = {
            "jobs": [
                {
                    "organization": "TU Delft",
                    "title": "PhD in Scientific ML",
                    "professor_or_group": "Prof. A",
                    "description": "PDE and ML research.",
                    "source_url": "https://tudelft.example/1",
                    "application_url": "https://apply.tudelft.example/1",
                },
                {
                    # Duplicate of above -> must not count as new position
                    "organization": "TU Delft",
                    "title": "PhD in Scientific ML",
                    "professor_or_group": "Prof. A",
                    "description": "PDE and ML research.",
                    "source_url": "https://mirror.example/1",
                    "application_url": "https://apply.tudelft.example/1",
                },
            ]
        }
        rss_payload = (
            b"<rss><channel><item><title>ML Engineer</title>"
            b"<link>https://company.example/ml</link>"
            b"<description>Build distributed inference services.</description></item></channel></rss>"
        )
        html_payload = (
            b'<html><script type="application/ld+json">'
            b'{"@type": "JobPosting", "title": "PhD in Robotics", "description": "Control and RL", "validThrough": "2026-01-01"}'
            b"</script></html>"
        )

        def fake_fetcher(url):
            if "json" in url:
                return 200, json.dumps(json_payload).encode("utf-8"), "application/json"
            if "rss" in url:
                return 200, rss_payload, "application/rss+xml"
            return 200, html_payload, "text/html"

        scout = DiscoveryScout(
            connectors=[
                JsonApiConnector(SourceSeed("s1", "S1", "https://seed.example/json", "json_api")),
                RssFeedConnector(SourceSeed("s2", "S2", "https://seed.example/rss", "rss", organization="EuroAI")),
                HtmlPortalConnector(SourceSeed("s3", "S3", "https://seed.example/html", "html", organization="ETH")),
            ],
            fetcher=fake_fetcher,
        )
        res = scout.run(is_first_run=True, first_day_target=500)
        self.assertEqual(res.target_count, 500)
        self.assertEqual(res.new_verified_count, 3)
        self.assertEqual(res.duplicates_skipped, 1)
        self.assertTrue(res.shortfall_reported)
        self.assertEqual(res.shortfall, 497)

        # Day 2 run targets 200 and skips fingerprints from Day 1
        res_day2 = scout.run(
            is_first_run=False,
            known_fingerprints=[c["discovery_fingerprint"] for c in res.candidates],
            daily_target=200,
        )
        self.assertEqual(res_day2.target_count, 200)
        self.assertEqual(res_day2.new_verified_count, 0)
        self.assertEqual(res_day2.duplicates_skipped, 4)

    def test_curator_keeps_distinct_pi_and_closed_postings(self):
        curator = OpportunityCurator()
        items = [
            {
                "employer": "TU Delft",
                "title": "PhD in AI",
                "professor_or_group": "Prof. Alpha",
                "description": "Project X track 1",
                "application_url": "https://apply.example/alpha",
                "deadline": "2026-12-30",
                "source_url": "https://tudelft.example/a",
            },
            {
                # Same university, same title, different professor/JD -> MUST NOT merge
                "employer": "TU Delft",
                "title": "PhD in AI",
                "professor_or_group": "Prof. Beta",
                "description": "Project X track 2",
                "application_url": "https://apply.example/beta",
                "deadline": "2026-11-01",  # Expired relative to 2026-12-06 -> "đã đóng"
                "source_url": "https://tudelft.example/b",
            },
            {
                # Exact duplicate of Prof. Alpha -> deduplicated
                "employer": "TU Delft",
                "title": "PhD in AI",
                "professor_or_group": "Prof. Alpha",
                "description": "Project X track 1",
                "application_url": "https://apply.example/alpha",
                "deadline": "2026-12-30",
                "source_url": "https://tudelft.example/a-mirror",
            },
        ]
        out = curator.curate(items, today=date(2026, 12, 6))
        self.assertEqual(len(out.jobs), 2)
        self.assertEqual(len(out.duplicates), 1)
        self.assertEqual(out.closed_count, 1)
        statuses = {j["professor_or_group"]: j["posting_status"] for j in out.jobs}
        self.assertEqual(statuses["Prof. Alpha"], "Đang tuyển")
        self.assertEqual(statuses["Prof. Beta"], "đã đóng")


class ProfileMatcherAndWriterReviewerTests(unittest.TestCase):
    def test_profile_confirmation_and_change_approval_gates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile_dir = root / "Profile"
            profile_dir.mkdir()
            (profile_dir / "cv.md").write_text("MSc Applied Math, Python, PyTorch.", encoding="utf-8")

            def transport(url, headers, payload, timeout, follow_redirects):
                return _make_chat_response({
                    "disciplines": ["Applied Math", "ML"],
                    "core_knowledge": ["PDE", "Deep Learning"],
                    "specializations": ["Scientific ML"],
                    "strengths": ["PyTorch"],
                    "gaps": ["No German"],
                    "verified_facts": {"degree": "MSc"},
                    "profile_policies": {},
                })

            client = ChatCompletionsClient(ApiConfig(), lambda: "k", transport=transport)
            store = ProfileStore(root / "state")
            summary = store.synthesize(profile_dir, client, "claude-opus-5")
            self.assertFalse(summary["confirmed_by_user"])
            with self.assertRaises(ProfileConfirmationRequiredError):
                store.require_confirmed()

            confirmed = store.confirm(expected_digest=summary["profile_digest"])
            self.assertTrue(confirmed["confirmed_by_user"])

            staged = store.propose_change({"gaps": []}, reason="User added German B2 certificate")
            cid = staged["pending_changes"][0]["change_id"]
            # Must still have old gaps until approved
            self.assertEqual(store.load()["gaps"], ["No German"])
            approved = store.approve_change(cid, approved=True)
            self.assertEqual(approved["gaps"], [])

    def test_writer_reviewer_early_stop_pause_and_30_round_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            profile = {
                "disciplines": ["ML"],
                "core_knowledge": ["PyTorch"],
                "specializations": ["SciML"],
                "strengths": ["Research"],
                "gaps": [],
                "verified_facts": {"degree": "MSc"},
                "confirmed_by_user": True,
                "profile_policies": {
                    "cv_banned_phrases": [{"phrase": "world-class expert", "reason": "exaggeration"}]
                },
            }

            # Case 1: Early stop on round 2 after Writer rebuts/revises
            round_counter = {"n": 0}

            def transport_early(url, headers, payload, timeout, follow_redirects):
                sys_msg = payload["messages"][0]["content"]
                if "Writer Mentor" in sys_msg:
                    round_counter["n"] += 1
                    return _make_chat_response({
                        "language": "English",
                        "documents": {
                            "cv.md": f"# CV v{round_counter['n']}",
                            "cover_letter.md": "Evidence-backed motivation",
                            "answers.md": "Prepared answers",
                        },
                        "why_me_evidence": ["MSc thesis in SciML"],
                        "rebuttal": "Removed unsupported phrase" if round_counter["n"] > 1 else "",
                        "missing_user_facts": [],
                    })
                if round_counter["n"] == 1:
                    return _make_chat_response({
                        "reviewer_persona": "Professor",
                        "approved": False,
                        "missing_user_facts": [],
                        "verdict_summary": "Needs clearer thesis link",
                        "critical_issues": [],
                        "revision_requests": ["Highlight MSc thesis metrics"],
                        "remaining_limitations": [],
                    })
                return _make_chat_response({
                    "reviewer_persona": "Professor",
                    "approved": True,
                    "missing_user_facts": [],
                    "verdict_summary": "Accepted with grounded evidence.",
                    "critical_issues": [],
                    "revision_requests": [],
                    "remaining_limitations": ["Minor domain ramp-up"],
                })

            runner = WriterReviewerRunner(
                ChatCompletionsClient(ApiConfig(), lambda: "k", transport=transport_early),
                writer_model="claude-opus-5",
                reviewer_model="claude-opus-5",
            )
            outcome = runner.run_for_job(
                {
                    "job_uid": "job_early",
                    "employer": "ETH",
                    "title": "PhD SciML",
                    "role_type": "PhD",
                    "application_method": "Portal",
                    "application_url": "https://apply.eth.example",
                },
                profile,
                out,
            )
            self.assertEqual(outcome.package_status, "Đạt")
            self.assertEqual(outcome.rounds_completed, 2)
            self.assertTrue((out / "applications" / "job_early" / "writer_reviewer_log.md").is_file())
            self.assertTrue((out / "applications" / "job_early" / "submission_info.json").is_file())

            # Case 2: Never approved -> hits 30-round cap and saves "Chưa đạt"
            def transport_30(url, headers, payload, timeout, follow_redirects):
                sys_msg = payload["messages"][0]["content"]
                if "Writer Mentor" in sys_msg:
                    return _make_chat_response({
                        "language": "English",
                        "documents": {"cv.md": "CV", "cover_letter.md": "Letter", "answers.md": "Ans"},
                        "why_me_evidence": ["Evidence"],
                        "rebuttal": "Rebuttal",
                        "missing_user_facts": [],
                    })
                return _make_chat_response({
                    "reviewer_persona": "Hiring Manager",
                    "approved": False,
                    "missing_user_facts": [],
                    "verdict_summary": "Still missing production scale evidence",
                    "critical_issues": ["No distributed systems proof"],
                    "revision_requests": ["Add benchmark"],
                    "remaining_limitations": [],
                })

            runner_30 = WriterReviewerRunner(
                ChatCompletionsClient(ApiConfig(), lambda: "k", transport=transport_30),
                writer_model="claude-opus-5",
                reviewer_model="claude-opus-5",
                max_rounds=30,
            )
            out_30 = runner_30.run_for_job(
                {"job_uid": "job_cap30", "employer": "Corp", "title": "Staff ML", "role_type": "Industry"},
                profile,
                out,
            )
            self.assertEqual(out_30.package_status, "Chưa đạt")
            self.assertEqual(out_30.rounds_completed, 30)
            self.assertIn("No distributed systems proof", out_30.remaining_issues)


class EndToEndPipelineAndCheckpointTests(unittest.TestCase):
    def test_approval_gate_pause_isolation_and_checkpoint_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile_dir = root / "Profile"
            output_dir = root / "output"
            profile_dir.mkdir()
            (profile_dir / "cv.md").write_text("MSc AI, PyTorch, PDEs.", encoding="utf-8")

            seed_jobs = {
                "jobs": [
                    {
                        "organization": "TU Delft",
                        "title": "PhD SciML",
                        "role_type": "PhD",
                        "tracks": ["AI_RESEARCH"],
                        "country": "Netherlands",
                        "professor_or_group": "Prof. A",
                        "description": "SciML PhD requiring transcript GPA.",
                        "source_url": "https://tudelft.example/1",
                        "application_url": "https://apply.tudelft.example/1",
                        "deadline": "2026-12-30",
                    },
                    {
                        "organization": "INRIA",
                        "title": "PhD Physics-Informed ML",
                        "role_type": "PhD",
                        "tracks": ["AI_RESEARCH"],
                        "country": "France",
                        "professor_or_group": "Prof. B",
                        "description": "Physics-informed neural networks.",
                        "source_url": "https://inria.example/2",
                        "application_url": "https://apply.inria.example/2",
                        "deadline": "2026-12-30",
                    },
                    {
                        "organization": "RetailCorp",
                        "title": "Account Executive",
                        "role_type": "Industry",
                        "tracks": ["SALES"],
                        "country": "Germany",
                        "description": "B2B enterprise sales.",
                        "source_url": "https://retail.example/3",
                        "application_url": "https://apply.retail.example/3",
                        "deadline": "2026-12-30",
                    },
                ]
            }

            def fetcher(url):
                return 200, json.dumps(seed_jobs).encode("utf-8"), "application/json"

            calls_log = []

            def transport(url, headers, payload, timeout, follow_redirects):
                sys_msg = payload["messages"][0]["content"]
                user_msg = payload["messages"][1]["content"]
                calls_log.append(sys_msg[:40])
                if "synthesize strictly grounded facts" in sys_msg:
                    return _make_chat_response({
                        "disciplines": ["AI"],
                        "core_knowledge": ["PyTorch", "PDEs"],
                        "specializations": ["SciML"],
                        "strengths": ["Research"],
                        "gaps": [],
                        "verified_facts": {"degree": "MSc"},
                        "profile_policies": {},
                    })
                if "Profile & Match Expert" in sys_msg:
                    req = json.loads(user_msg)
                    title = req["job"]["title"]
                    if "Account" in title:
                        return _make_chat_response({
                            "fit_score": 8,
                            "shortlisted": False,
                            "match_reason": "Ngoài chuyên ngành kỹ thuật.",
                            "uncertainty": "Thấp",
                            "missing_info": "",
                            "published_criteria": "Sales KPIs",
                            "expert_assessment": "Not aligned with ML research.",
                        })
                    return _make_chat_response({
                        "fit_score": 90,
                        "shortlisted": True,
                        "match_reason": "Rất phù hợp SciML.",
                        "uncertainty": "Thấp",
                        "missing_info": "",
                        "published_criteria": "MSc + PyTorch",
                        "expert_assessment": "Strong core knowledge alignment.",
                    })
                if "Writer Mentor" in sys_msg:
                    req = json.loads(user_msg)
                    if "TU Delft" in req["job"]["employer"]:
                        # Job 1 missing user-only GPA -> pauses ONLY Job 1
                        return _make_chat_response({
                            "language": "English",
                            "documents": {"cv.md": "Draft CV", "cover_letter.md": "Draft Letter", "answers.md": "Draft"},
                            "why_me_evidence": ["SciML thesis"],
                            "rebuttal": "",
                            "missing_user_facts": ["Exact official GPA percentile on transcript"],
                        })
                    return _make_chat_response({
                        "language": "English",
                        "documents": {"cv.md": "INRIA CV", "cover_letter.md": "INRIA Letter", "answers.md": "INRIA Ans"},
                        "why_me_evidence": ["PINN research"],
                        "rebuttal": "",
                        "missing_user_facts": [],
                    })
                return _make_chat_response({
                    "reviewer_persona": "Professor",
                    "approved": True,
                    "missing_user_facts": [],
                    "verdict_summary": "Đạt yêu cầu, lập luận chặt chẽ.",
                    "critical_issues": [],
                    "revision_requests": [],
                    "remaining_limitations": [],
                })

            secret_reads = {"count": 0}

            def secret_provider():
                secret_reads["count"] += 1
                return "synthetic-api-key"

            pipeline = JobHunterPipeline(
                output_dir=output_dir,
                profile_dir=profile_dir,
                api_key_provider=secret_provider,
                transport=transport,
                http_fetcher=fetcher,
                connectors=[JsonApiConnector(SourceSeed("eu_seed", "EU Seed", "https://seed.example/json", "json_api"))],
            )

            # Unapproved run must be blocked BEFORE accessing secret_provider
            with self.assertRaises(ApprovalGateError):
                pipeline.synthesize_profile_for_confirmation(approval_run_id="*")
            self.assertEqual(secret_reads["count"], 0)

            # User approves synthesis and confirms profile
            pipeline.approval_gate.record_approval(run_id="*", approved=True, note="Offline mock run")
            summary = pipeline.synthesize_profile_for_confirmation(approval_run_id="*")
            pipeline.confirm_profile(expected_digest=summary["profile_digest"])

            # Run and simulate interruption right after first Writer-Reviewer job
            partial = pipeline.run(
                run_id="run_test_01",
                today=date(2026, 12, 6),
                stop_after_stage="writer_first_job",
            )
            self.assertEqual(partial["status"], "PARTIAL")
            self.assertEqual(len(partial["package_outcomes"]), 1)

            calls_before_resume = len(calls_log)
            completed = pipeline.run(resume_run_id="run_test_01", today=date(2026, 12, 6))
            self.assertEqual(completed["status"], "COMPLETED")
            self.assertTrue(completed["stages"]["excel_exported"])
            # Resumed run only ran the remaining shortlist job (not discovery/matcher/job1 again)
            self.assertLess(len(calls_log) - calls_before_resume, 4)

            statuses = {v["package_status"] for v in completed["package_outcomes"].values()}
            self.assertEqual(statuses, {"Tạm dừng", "Đạt"})

            wb = load_workbook(output_dir / "Job_Review.xlsx")
            try:
                self.assertEqual(wb.sheetnames[:3], ["All_Jobs", "Shortlist", "Low_Match"])
                self.assertEqual(wb["All_Jobs"].max_row, 4)  # header + 3 jobs
                self.assertEqual(wb["Shortlist"].max_row, 3)  # header + 2 shortlisted
                self.assertEqual(wb["Low_Match"].max_row, 2)  # header + 1 low match (8%)
            finally:
                wb.close()

            store = DashboardStore(output_dir, output_dir)
            dash_state = store.state()
            self.assertEqual(dash_state["stats"]["total"], 3)
            self.assertEqual(dash_state["stats"]["shortlist"], 2)
            self.assertEqual(dash_state["stats"]["low_match"], 1)


if __name__ == "__main__":
    unittest.main()
