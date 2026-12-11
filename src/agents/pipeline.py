"""End-to-end 5-agent pipeline orchestrator with checkpoint/resume & Excel export."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
import json
from pathlib import Path
import queue
import sys
from typing import Any, Callable, Sequence
import uuid

from src.config import AppConfig, load_config
from src.core.export import write_or_refresh_workbook
from .checkpoint import (
    ApprovalGate,
    CheckpointManager,
    DiscoveryHistoryStore,
    _atomic_write_json,
)
from .curator import OpportunityCurator
from .discovery import (
    DiscoveryScout,
    HttpFetcher,
    SourceConnector,
    build_connector,
    resolve_seeds_file,
)
from .llm_client import ChatCompletionsClient, TransportFn
from .matcher import ProfileMatchExpert, ProfileStore
from .source_finder import SERPER_SECRET_NAMES, SerperSearchClient, SourceFinder, load_search_keywords
from .writer_reviewer import WriterReviewerRunner


def _safe_print(message: str) -> None:
    """Print progress safely even when stdout uses cp1252 (e.g. python -I on Windows)."""
    try:
        print(message, flush=True)
    except UnicodeEncodeError:
        enc = getattr(sys.stdout, "encoding", None) or "ascii"
        safe = message.encode(enc, errors="replace").decode(enc, errors="replace")
        print(safe, flush=True)


class JobHunterPipeline:
    """Orchestrates Discovery -> Curator -> Matcher -> Shortlist -> Writer <-> Reviewer -> Excel."""

    def __init__(
        self,
        *,
        config: AppConfig | None = None,
        output_dir: str | Path,
        profile_dir: str | Path,
        api_key_provider: Callable[[], str],
        transport: TransportFn | None = None,
        http_fetcher: HttpFetcher | None = None,
        connectors: Sequence[SourceConnector] | None = None,
        seeds_file: str | Path | None = None,
        source_finder: SourceFinder | None = None,
        enable_source_finder: bool | None = None,
    ):
        self.config = config or load_config()
        self.output_dir = Path(output_dir)
        self.profile_dir = Path(profile_dir)
        self.state_dir = self.output_dir / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)

        self.approval_gate = ApprovalGate(self.state_dir)
        self.history_store = DiscoveryHistoryStore(self.state_dir)
        self.checkpoint_mgr = CheckpointManager(self.output_dir)
        self.profile_store = ProfileStore(self.state_dir)

        # Wrap api_key_provider behind ApprovalGate so Secret cannot be read unapproved.
        self._raw_key_provider = api_key_provider
        self._active_run_id: str | None = None

        def gated_key_provider() -> str:
            self.approval_gate.require_approved(self._active_run_id)
            return self._raw_key_provider()

        self.llm_client = ChatCompletionsClient(
            self.config.api,
            gated_key_provider,
            transport=transport,
        )
        self.seeds_path = Path(seeds_file) if seeds_file is not None else (self.output_dir / "sources_seeds.json")
        self.scout = DiscoveryScout(
            connectors=connectors,
            fetcher=http_fetcher,
            llm_client=self.llm_client,
            model=self.config.models.for_role("discovery"),
            seeds_file=seeds_file or resolve_seeds_file(self.output_dir),
        )
        if enable_source_finder is None:
            self._use_source_finder = (connectors is None) or (source_finder is not None)
        else:
            self._use_source_finder = bool(enable_source_finder)
        saved_keywords = load_search_keywords(self.output_dir / "search_keywords.json")
        self.source_finder = source_finder if source_finder is not None else (
            SourceFinder(fetcher=self.scout.fetcher, keywords=saved_keywords) if self._use_source_finder else None
        )
        self.curator = OpportunityCurator(
            llm_client=self.llm_client,
            model=self.config.models.for_role("curator"),
        )
        self.matcher = ProfileMatchExpert(
            llm_client=self.llm_client,
            model=self.config.models.for_role("matcher"),
        )
        self.writer_reviewer = WriterReviewerRunner(
            self.llm_client,
            writer_model=self.config.models.for_role("writer"),
            reviewer_model=self.config.models.for_role("reviewer"),
            max_rounds=self.config.limits.max_writer_reviewer_rounds,
        )

    def configure_search(
        self,
        *,
        keywords: Sequence[str] | None = None,
        serper_keys_provider: Callable[[], Sequence[str]] | None = None,
    ) -> None:
        """Configure optional Google/Serper search keys (approval-gated) and keywords for SourceFinder."""
        if self.source_finder is None:
            return
        if keywords is not None:
            saved_kw = load_search_keywords(self.output_dir / "search_keywords.json")
            merged_kw = list(dict.fromkeys(
                str(k).strip() for k in [*keywords, *saved_kw] if str(k).strip()
            ))
            self.source_finder.keywords = tuple(merged_kw)
        if serper_keys_provider is not None:
            def _gated_serper_keys() -> list[str]:
                self.approval_gate.require_approved(self._active_run_id)
                return [str(k).strip() for k in (serper_keys_provider() or ()) if str(k).strip()]

            self.source_finder.serper_client = SerperSearchClient(_gated_serper_keys)

    def synthesize_profile_for_confirmation(self, *, approval_run_id: str = "*") -> dict[str, Any]:
        """Step 0: Synthesize profile documents and wait for explicit user confirmation."""
        self._active_run_id = approval_run_id
        self.approval_gate.require_approved(approval_run_id)
        return self.profile_store.synthesize(
            self.profile_dir,
            self.llm_client,
            self.config.models.for_role("matcher"),
        )

    def confirm_profile(self, *, expected_digest: str | None = None, user_notes: str = "") -> dict[str, Any]:
        return self.profile_store.confirm(expected_digest=expected_digest, user_notes=user_notes)

    def _catalog_path(self) -> Path:
        return self.state_dir / "jobs_catalog.json"

    def load_saved_jobs(self) -> list[dict[str, Any]]:
        path = self._catalog_path()
        if not path.is_file():
            return []
        data = json.loads(path.read_text(encoding="utf-8"))
        jobs = data.get("jobs") or {}
        if isinstance(jobs, dict):
            return list(jobs.values())
        if isinstance(jobs, list):
            return list(jobs)
        return []

    def _save_jobs_catalog(self, jobs: Sequence[dict[str, Any]]) -> None:
        by_uid: dict[str, dict[str, Any]] = {}
        for job in jobs:
            uid = str(job.get("job_uid") or "").strip()
            if uid:
                by_uid[uid] = dict(job)
        _atomic_write_json(
            self._catalog_path(),
            {
                "jobs": by_uid,
                "count": len(by_uid),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            },
        )

    def run(
        self,
        *,
        run_id: str | None = None,
        resume_run_id: str | None = None,
        today: date | None = None,
        existing_jobs: Sequence[dict[str, Any]] | None = None,
        stop_after_stage: str | None = None,
    ) -> dict[str, Any]:
        """Execute or resume the 5-agent pipeline with checkpoint persistence after each step."""
        ref_date = today or date.today()
        active_id = resume_run_id or run_id or f"run_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        self._active_run_id = active_id

        self.approval_gate.require_approved(active_id)
        confirmed_profile = self.profile_store.require_confirmed(profile_dir=self.profile_dir)

        prior_jobs = list(self.load_saved_jobs()) if existing_jobs is None else list(existing_jobs)

        history = self.history_store.load()
        is_first_run = self.history_store.is_first_run()
        state = self.checkpoint_mgr.create_or_load(
            active_id,
            is_first_run=is_first_run,
            run_date=ref_date.isoformat(),
        )
        # Preserve prior api_calls/usage_totals when resuming an interrupted run across processes.
        self._usage_base_calls = int(state.get("api_calls", 0) or 0)
        prior_usage = state.get("usage_totals") or {}
        self._usage_base_totals = {
            k: int(prior_usage.get(k, 0) or 0)
            for k in ("prompt_tokens", "completion_tokens", "total_tokens")
        }
        self._usage_session_start_calls = self.llm_client.call_count
        self._usage_session_start_totals = dict(self.llm_client.usage_totals)

        try:
            # 1. Discovery (resumable per source seed)
            if not state["stages"]["discovery_done"]:
                completed_sources = list(state.get("completed_discovery_sources", []))
                initial_candidates = list(state.get("discovered_candidates", []))
                initial_sources_checked = list(state.get("discovery_sources_checked", []))
                total_sources = len(self.scout.connectors)
                _safe_print(
                    f"[1/5 Discovery] Bắt đầu quét {total_sources} nguồn "
                    f"(đã xong trước đó: {len(completed_sources)})..."
                )

                def on_source_done(
                    source_summary: dict[str, Any],
                    candidates_so_far: list[dict[str, Any]],
                    checked_so_far: list[dict[str, Any]],
                ) -> None:
                    completed_sources.append(source_summary["source_id"])
                    state["completed_discovery_sources"] = list(dict.fromkeys(completed_sources))
                    state["discovered_candidates"] = candidates_so_far
                    state["discovery_sources_checked"] = checked_so_far
                    self._sync_usage(state)
                    self.checkpoint_mgr.save(state)
                    _safe_print(
                        f"  [Discovery {len(checked_so_far)}/{len(self.scout.connectors)}] "
                        f"{source_summary['source_id']}: fetched={source_summary['fetched']}, "
                        f"accepted_new={source_summary['accepted_new']}, "
                        f"pages={source_summary.get('pages_visited', 0)}, "
                        f"http={source_summary.get('http_status_counts', {})} "
                        f"(tổng={len(candidates_so_far)})"
                    )

                finder_rejected: list[dict[str, Any]] = []
                if self._use_source_finder and self.source_finder is not None:
                    stream_queue: queue.Queue[SourceConnector | None] = queue.Queue()
                    existing_urls = [c.seed.url for c in self.scout.connectors]

                    def _run_finder() -> None:
                        try:
                            report = self.source_finder.discover_sources(
                                existing_urls=existing_urls,
                                seeds_file=self.seeds_path,
                                on_seed_found=lambda seed, _rec: stream_queue.put(build_connector(seed)),
                            )
                            finder_rejected.extend(
                                r for r in report.source_records if r.get("status") == "rejected"
                            )
                            _safe_print(
                                f"  [SourceFinder] Tìm thấy {len(report.discovered_seeds)} nguồn mới "
                                f"(đã kiểm tra {report.candidates_probed} ứng viên)."
                            )
                        except Exception as exc:
                            _safe_print(f"  [SourceFinder] Cảnh báo lỗi tìm nguồn: {type(exc).__name__}")
                        finally:
                            stream_queue.put(None)

                    with ThreadPoolExecutor(max_workers=1) as finder_pool:
                        finder_future = finder_pool.submit(_run_finder)
                        disc = self.scout.run(
                            is_first_run=state["is_first_run"],
                            known_fingerprints=history.get("seen_fingerprints", []),
                            first_day_target=self.config.limits.first_day_target_jobs,
                            daily_target=self.config.limits.daily_new_target_jobs,
                            completed_source_ids=completed_sources,
                            initial_candidates=initial_candidates,
                            initial_sources_checked=initial_sources_checked,
                            on_source_complete=on_source_done,
                            max_workers=4,
                            extra_connectors_queue=stream_queue,
                        )
                        finder_future.result()
                else:
                    disc = self.scout.run(
                        is_first_run=state["is_first_run"],
                        known_fingerprints=history.get("seen_fingerprints", []),
                        first_day_target=self.config.limits.first_day_target_jobs,
                        daily_target=self.config.limits.daily_new_target_jobs,
                        completed_source_ids=completed_sources,
                        initial_candidates=initial_candidates,
                        initial_sources_checked=initial_sources_checked,
                        on_source_complete=on_source_done,
                        max_workers=4,
                    )
                state["discovered_candidates"] = disc.candidates
                state["discovery_sources_checked"] = disc.sources_checked + finder_rejected
                state["discovery_summary"] = {
                    "target_count": disc.target_count,
                    "new_verified_count": disc.new_verified_count,
                    "duplicates_skipped": disc.duplicates_skipped,
                    "unverified_skipped": disc.unverified_skipped,
                    "unverified_reasons": disc.unverified_reasons,
                    "shortfall": disc.shortfall,
                    "shortfall_reported": disc.shortfall_reported,
                    "listing_pages_rejected": disc.listing_pages_rejected,
                    "sources_checked": disc.sources_checked,
                }
                state["stages"]["discovery_done"] = True
                self._sync_usage(state)
                self.checkpoint_mgr.save(state)
                _safe_print(
                    f"[1/5 Discovery] Hoàn tất: {disc.new_verified_count}/{disc.target_count} vị trí mới."
                )
            if stop_after_stage == "discovery":
                state["status"] = "PARTIAL"
                return self.checkpoint_mgr.save(state)

            # 2. Curator
            if not state["stages"]["curator_done"]:
                curated = self.curator.curate(
                    state["discovered_candidates"],
                    today=ref_date,
                    existing_jobs=prior_jobs,
                )
                state["curated_jobs"] = curated.jobs
                state["curator_duplicates"] = curated.duplicates
                state["stages"]["curator_done"] = True
                self.checkpoint_mgr.save(state)
                _safe_print(
                    f"[2/5 Curator] Hoàn tất: {len(curated.jobs)} job chuẩn hóa, "
                    f"loại trùng={len(curated.duplicates)}, đã đóng={curated.closed_count}."
                )
            if stop_after_stage == "curator":
                state["status"] = "PARTIAL"
                return self.checkpoint_mgr.save(state)

            # 3. Matcher (resumable per job_uid)
            if not state["stages"]["matcher_done"]:
                assessed_map: dict[str, dict[str, Any]] = dict(state.get("assessed_jobs", {}))
                total_jobs = len(state["curated_jobs"])
                _safe_print(
                    f"[3/5 Matcher] Đánh giá {total_jobs} vị trí "
                    f"(đã chấm trước đó: {len(assessed_map)})..."
                )
                for idx, job in enumerate(state["curated_jobs"], start=1):
                    uid = job["job_uid"]
                    if uid in assessed_map:
                        continue
                    assessed = self.matcher.evaluate_job(job, confirmed_profile)
                    assessed_map[uid] = assessed
                    state["assessed_jobs"] = assessed_map
                    self._sync_usage(state)
                    self.checkpoint_mgr.save(state)
                    _safe_print(
                        f"  [Matcher {idx}/{total_jobs}] {job.get('title', uid)[:50]} "
                        f"-> {assessed['fit_score']}% (shortlist={assessed['shortlisted']})"
                    )
                state["stages"]["matcher_done"] = True
                self.checkpoint_mgr.save(state)
            if stop_after_stage == "matcher":
                state["status"] = "PARTIAL"
                return self.checkpoint_mgr.save(state)

            # 4. Writer <-> Reviewer for every shortlisted job (isolated & resumable per job_uid)
            if not state["stages"]["writer_reviewer_done"]:
                outcomes: dict[str, dict[str, Any]] = dict(state.get("package_outcomes", {}))
                shortlisted_jobs = [
                    job for job in state["assessed_jobs"].values() if job.get("shortlisted")
                ]
                total_short = len(shortlisted_jobs)
                _safe_print(f"[4/5 Writer–Reviewer] Soạn & phản biện {total_short} bộ hồ sơ shortlist...")
                for idx, job in enumerate(shortlisted_jobs, start=1):
                    uid = job["job_uid"]
                    if uid in outcomes and outcomes[uid].get("package_status") in {"Đạt", "Chưa đạt", "Tạm dừng"}:
                        continue
                    outcome = self.writer_reviewer.run_for_job(
                        job,
                        confirmed_profile,
                        self.output_dir,
                    )
                    outcomes[uid] = {
                        "package_status": outcome.package_status,
                        "rounds_completed": outcome.rounds_completed,
                        "reviewer_verdict": outcome.reviewer_verdict,
                        "remaining_issues": outcome.remaining_issues,
                        "paused_questions": outcome.paused_questions,
                        "package_dir": outcome.package_dir,
                    }
                    state["package_outcomes"] = outcomes
                    self._sync_usage(state)
                    self.checkpoint_mgr.save(state)
                    _safe_print(
                        f"  [Writer–Reviewer {idx}/{total_short}] {job.get('title', uid)[:45]} "
                        f"-> {outcome.package_status} ({outcome.rounds_completed} vòng)"
                    )
                    if stop_after_stage == "writer_first_job":
                        state["status"] = "PARTIAL"
                        return self.checkpoint_mgr.save(state)
                state["stages"]["writer_reviewer_done"] = True
                self.checkpoint_mgr.save(state)

            # 5. Merge cumulative prior jobs + new run outcomes into All_Jobs and export Excel
            merged_by_uid: dict[str, dict[str, Any]] = {
                str(job["job_uid"]): dict(job)
                for job in prior_jobs
                if job.get("job_uid")
            }
            for job in state["assessed_jobs"].values():
                uid = job["job_uid"]
                pkg = state["package_outcomes"].get(uid)
                merged = dict(job)
                if pkg:
                    merged["package_status"] = pkg["package_status"]
                    merged["review_rounds"] = pkg["rounds_completed"]
                    merged["reviewer_verdict"] = pkg["reviewer_verdict"]
                    merged["package_dir"] = pkg["package_dir"]
                merged_by_uid[uid] = merged

            combined_jobs = list(merged_by_uid.values())
            self._sync_usage(state)
            report = write_or_refresh_workbook(
                self.output_dir,
                combined_jobs,
                today=ref_date,
                run_summary={
                    "run_id": active_id,
                    "api_completion_calls": state["api_calls"],
                    "usage_totals": dict(state["usage_totals"]),
                    "discovery_summary": state["discovery_summary"],
                },
                sources=state.get("discovery_sources_checked", []),
                workbook_name=self.config.paths.workbook_filename,
            )
            self._save_jobs_catalog(combined_jobs)
            state["stages"]["excel_exported"] = True
            state["excel_report"] = report
            state["status"] = "COMPLETED"
            state["last_error"] = None
            self._sync_usage(state)
            self.checkpoint_mgr.save(state)

            all_new_fingerprints = list(dict.fromkeys(
                fp for fp in (
                    [c.get("discovery_fingerprint", "") for c in state["discovered_candidates"]]
                    + [c.get("discovery_alt_key", "") for c in state["discovered_candidates"]]
                    + [j.get("fingerprint", "") for j in state["curated_jobs"]]
                    + [j.get("alt_identity_key", "") for j in state["curated_jobs"]]
                )
                if fp
            ))
            self.history_store.record_run(
                run_id=active_id,
                new_fingerprints=all_new_fingerprints,
                new_job_ids=[j["job_uid"] for j in state["curated_jobs"]],
                summary=state["discovery_summary"],
            )
            return state
        except Exception as exc:
            err_text = f"{type(exc).__name__}: {exc}"
            state["status"] = "INTERRUPTED"
            state["last_error"] = err_text
            history_errs = list(state.get("error_history") or [])
            history_errs.append({
                "error": err_text,
                "at": datetime.now(timezone.utc).isoformat(),
            })
            state["error_history"] = history_errs
            self._sync_usage(state)
            self.checkpoint_mgr.save(state)
            raise

    def _sync_usage(self, state: dict[str, Any]) -> None:
        base_calls = getattr(self, "_usage_base_calls", 0)
        start_calls = getattr(self, "_usage_session_start_calls", 0)
        base_totals = getattr(
            self,
            "_usage_base_totals",
            {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        )
        start_totals = getattr(
            self,
            "_usage_session_start_totals",
            {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        )
        state["api_calls"] = base_calls + max(0, self.llm_client.call_count - start_calls)
        state["usage_totals"] = {
            k: base_totals.get(k, 0) + max(0, int(self.llm_client.usage_totals.get(k, 0)) - int(start_totals.get(k, 0)))
            for k in ("prompt_tokens", "completion_tokens", "total_tokens")
        }
