"""FCC migration regression tests: all secrets, HTTP and subprocesses are mocked."""
from dataclasses import replace
from datetime import date
import io
import json
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, patch, mock_open

from src.config import load_config, AGENT_ROLES
from src.agents import fcc_runtime as fcc
from src.agents.checkpoint import ApprovalGate, ApprovalGateError
from src.agents.llm_client import LLMHttpStatusError
from src.agents import JobHunterPipeline, JsonApiConnector, SourceSeed
from scripts.build_notebook import build_notebook_document


def response(obj, finish="stop"):
    return 200, {"model": "reported-model", "choices": [{"message": {"content": json.dumps(obj)},
                  "finish_reason": finish}], "usage": {"total_tokens": 30}}


class FccRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.base = load_config(env={"AI_JOB_HUNTER_MODEL_REVIEWER": "legacy-model"})
        self.config = fcc.fcc_config(self.base, "nvidia", fcc.SUGGESTED_MODELS["nvidia"])

    def test_all_roles_and_first_day_target(self):
        for role in AGENT_ROLES:
            self.assertEqual(self.config.models.for_role(role), fcc.SUGGESTED_MODELS["nvidia"])
        self.assertEqual(self.config.limits.first_day_target_jobs, 500)
        self.assertEqual(self.config.limits.daily_new_target_jobs, 200)
        self.assertEqual(self.config.api.chat_completions_url, fcc.FCC_URL + "/v1/chat/completions")
        self.assertFalse(self.config.api.follow_redirects)
        self.assertEqual(self.base.models.for_role("reviewer"), "legacy-model")

    def test_explicit_provider_and_prefix_required(self):
        for provider, model in [("unknown", "x"), ("nvidia", "open_router/x"), ("nvidia", "nvidia_nim/")]:
            with self.assertRaises(ValueError):
                fcc.fcc_config(self.base, provider, model)

    def test_no_approval_no_secret_or_setup(self):
        reader = Mock()
        with patch.object(fcc, "start_fcc") as start:
            with self.assertRaises(ApprovalGateError):
                fcc.prepare_fcc_pipeline(self.base, provider="nvidia", model=fcc.SUGGESTED_MODELS["nvidia"],
                                         approval="NO", secret_reader=reader)
        reader.assert_not_called()
        start.assert_not_called()

    def test_one_synthetic_json_request(self):
        transport = Mock(return_value=response({"company": "Example Energy", "title": "GIS Analyst"}))
        report = fcc.preflight(self.config, lambda: "mock-proxy", transport=transport)
        self.assertEqual(report["status"], "PREFLIGHT_OK")
        transport.assert_called_once()
        url, headers, payload, _, redirects = transport.call_args.args
        self.assertEqual(url, self.config.api.chat_completions_url)
        self.assertEqual(headers["Authorization"], "Bearer mock-proxy")
        self.assertEqual(payload["model"], self.config.models.default_model)
        self.assertNotIn("response_format", payload)
        self.assertFalse(redirects)

    def test_bad_json_empty_and_truncation_stop(self):
        for obj, finish in [({}, "stop"), (None, "stop"), ({"company": "Example Energy", "title": "GIS Analyst"}, "length")]:
            transport = Mock(return_value=response(obj, finish))
            with self.assertRaisesRegex(RuntimeError, "Pipeline has not started"):
                fcc.preflight(self.config, lambda: "mock", transport=transport)
            transport.assert_called_once()

    def test_http_errors_no_retry_or_secret_leak(self):
        for status in (401, 403, 404, 429, 500):
            transport = Mock(side_effect=LLMHttpStatusError(status, "secret-do-not-print"))
            with self.assertRaises(RuntimeError) as raised:
                fcc.preflight(self.config, lambda: "mock", transport=transport)
            self.assertIn(str(status), str(raised.exception))
            self.assertNotIn("secret-do-not-print", str(raised.exception))
            transport.assert_called_once()

    def test_start_requires_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            reader = Mock()
            with self.assertRaises(ApprovalGateError):
                fcc.start_fcc("nvidia", fcc.SUGGESTED_MODELS["nvidia"], reader, ApprovalGate(tmp), install=False)
            reader.assert_not_called()

    def test_selected_secret_only_and_owned_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            gate = ApprovalGate(tmp)
            gate.record_approval(run_id="*", approved=True)
            reader = Mock(return_value="mock-new-key")
            old = Mock(); old.poll.return_value = None
            child = Mock(); child.poll.return_value = None
            with patch.object(fcc, "_process", old), patch.object(fcc, "_healthy", side_effect=[False, True]), \
                 patch.object(Path, "is_file", return_value=True), patch("builtins.open", mock_open()), \
                 patch.object(fcc.subprocess, "Popen", return_value=child) as popen, \
                 patch.dict(fcc.os.environ, {"GEMINI_API_KEY":"old", "OPENROUTER_API_KEY":"old", "TEAMSOCLO_API_KEY":"old"}):
                fcc.start_fcc("nvidia", fcc.SUGGESTED_MODELS["nvidia"], reader, gate, install=False)
                env = popen.call_args.kwargs["env"]
                self.assertEqual(env["NVIDIA_NIM_API_KEY"], "mock-new-key")
                for name in ("GEMINI_API_KEY", "OPENROUTER_API_KEY", "TEAMSOCLO_API_KEY"):
                    self.assertNotIn(name, env)
                old.terminate.assert_called_once()
            reader.assert_called_once_with("NVIDIA_NIM_API_KEY")

    def test_existing_unowned_server_not_reused(self):
        with tempfile.TemporaryDirectory() as tmp:
            gate = ApprovalGate(tmp); gate.record_approval(run_id="*", approved=True)
            with patch.object(fcc, "_process", None), patch.object(fcc, "_healthy", return_value=True), \
                 patch.object(Path, "is_file", return_value=True), patch.object(fcc.subprocess, "Popen") as popen:
                with self.assertRaisesRegex(RuntimeError, "Restart Colab"):
                    fcc.start_fcc("openrouter", fcc.SUGGESTED_MODELS["openrouter"], lambda _: "mock", gate, install=False)
                popen.assert_not_called()

    def test_failed_preflight_does_not_construct_pipeline(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = replace(self.base, paths=replace(self.base.paths, colab_output_dir=tmp))
            with patch.object(fcc, "start_fcc", return_value="mock"), \
                 patch.object(fcc, "preflight", side_effect=RuntimeError("failed")), \
                 patch.object(fcc, "JobHunterPipeline") as pipeline:
                with self.assertRaises(RuntimeError):
                    fcc.prepare_fcc_pipeline(base, provider="nvidia", model=fcc.SUGGESTED_MODELS["nvidia"],
                                             approval="APPROVE", secret_reader=Mock())
                pipeline.assert_not_called()

    def test_proxy_token_cached_for_repeated_pipeline_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = replace(self.base, paths=replace(self.base.paths, colab_output_dir=tmp))
            with patch.object(fcc, "start_fcc", return_value="mock-proxy") as start, \
                 patch.object(fcc, "preflight", return_value={"status": "PREFLIGHT_OK"}), \
                 patch.object(fcc, "JobHunterPipeline") as pipeline:
                fcc.prepare_fcc_pipeline(base, provider="nvidia", model=fcc.SUGGESTED_MODELS["nvidia"],
                                         approval="APPROVE", secret_reader=Mock())
                provider = pipeline.call_args.kwargs["api_key_provider"]
                self.assertEqual(provider(), "mock-proxy")
                self.assertEqual(provider(), "mock-proxy")
                start.assert_called_once()
                ApprovalGate(Path(tmp) / "state").record_approval(run_id="*", approved=False)
                with self.assertRaises(ApprovalGateError):
                    provider()

    def test_notebook_uses_module_and_clears_old_pipeline(self):
        nb = build_notebook_document({"bundle_sha256": "0" * 64, "code_fingerprint": "1" * 64})
        code = ["".join(c["source"]) for c in nb["cells"] if c["cell_type"] == "code"]
        for cell in code:
            compile(cell, "generated_cell", "exec")
        self.assertIn("prepare_fcc_pipeline", code[1])
        self.assertNotIn("TEAMSOCLO_API_KEY", code[1])
        self.assertLess(code[1].index("pipeline = None"), code[1].index("drive.mount"))
        self.assertIn("if pipeline is None", code[2])

    def test_500_positions_fcc_pipeline_and_resume_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); profile = root / "Profile"; profile.mkdir()
            (profile / "cv.md").write_text("Synthetic MSc GIS profile", encoding="utf-8")
            jobs = [{"organization": f"Example University {i}", "title": f"GIS Researcher {i}",
                     "role_type": "Research", "country": "Belgium", "description": f"GIS project {i}",
                     "source_url": f"https://example.test/jobs/{i}", "deadline": "2027-01-30"} for i in range(500)]
            requests = []
            def fetcher(url):
                return 200, json.dumps({"jobs": jobs}).encode(), "application/json"
            def transport(url, headers, payload, timeout, redirects):
                self.assertEqual(url, fcc.FCC_URL + "/v1/chat/completions")
                self.assertEqual(payload["model"], fcc.SUGGESTED_MODELS["nvidia"])
                self.assertFalse(redirects)
                requests.append(payload)
                if "synthesize strictly grounded facts" in payload["messages"][0]["content"]:
                    return response({"disciplines": ["GIS"], "core_knowledge": ["GIS"], "specializations": [],
                                     "strengths": [], "gaps": [], "verified_facts": {}, "profile_policies": {}})
                return response({"fit_score": 10, "shortlisted": False, "match_reason": "Synthetic low match",
                                 "uncertainty": "Low", "missing_info": "", "published_criteria": "GIS",
                                 "expert_assessment": "Synthetic fixture"})
            pipeline = JobHunterPipeline(config=self.config, output_dir=root / "output", profile_dir=profile,
                api_key_provider=lambda: "mock-proxy", transport=transport, http_fetcher=fetcher,
                connectors=[JsonApiConnector(SourceSeed("mock", "Mock", "https://example.test/api", "json_api"))])
            pipeline.approval_gate.record_approval(run_id="*", approved=True)
            summary = pipeline.synthesize_profile_for_confirmation(approval_run_id="*")
            pipeline.confirm_profile(expected_digest=summary["profile_digest"])
            with redirect_stdout(io.StringIO()):
                result = pipeline.run(run_id="fcc500", today=date(2026, 12, 10))
                count = len(requests)
                resumed = pipeline.run(resume_run_id="fcc500", today=date(2026, 12, 10))
            self.assertEqual(result["status"], "COMPLETED")
            self.assertEqual(result["discovery_summary"]["new_verified_count"], 500)
            self.assertEqual(len(result["assessed_jobs"]), 500)
            self.assertEqual(result["discovery_summary"]["shortfall"], 0)
            self.assertEqual(resumed["status"], "COMPLETED")
            self.assertEqual(len(requests), count)


if __name__ == "__main__":
    unittest.main()
