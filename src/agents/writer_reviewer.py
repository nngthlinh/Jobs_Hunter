"""Writer Mentor <-> Expert Reviewer loop (max 30 rounds, per-job isolation)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any, Callable

from src.config import MAX_WRITER_REVIEWER_ROUNDS
from src.core.profile_usage_policy import check_text
from .llm_client import ChatCompletionsClient

WRITER_MAX_TOKENS = 12288
REVIEWER_MAX_TOKENS = 6144


@dataclass(frozen=True)
class PackageOutcome:
    """Result of the Writer-Reviewer loop for one shortlisted job."""

    job_uid: str
    package_status: str  # "Đạt" | "Chưa đạt" | "Tạm dừng"
    rounds_completed: int
    reviewer_verdict: str
    remaining_issues: list[str]
    paused_questions: list[str]
    package_dir: str
    documents: dict[str, str]
    log_entries: list[dict[str, Any]]


def _check_policy_violations(profile: dict[str, Any], documents: dict[str, str]) -> list[str]:
    if not profile.get("profile_policies"):
        return []
    violations: list[str] = []
    surface_map = {
        "cv.md": "cv",
        "cv.txt": "cv",
        "cover_letter.md": "cover_letter",
        "letter.md": "cover_letter",
        "motivation_letter.md": "motivation_letter",
    }
    for fname, content in documents.items():
        surface = surface_map.get(fname.lower())
        if not surface or not isinstance(content, str):
            continue
        res = check_text(profile, content, surface)
        for item in res.get("violations", []):
            violations.append(
                f"{fname}: forbidden {item['kind']} {item['match']!r} ({item.get('reason') or ''})"
            )
    return violations


def _as_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, (list, tuple)):
        return [str(x).strip() for x in value if str(x).strip()]
    text = str(value).strip()
    return [text] if text else []


def _sanitize_filename(name: str) -> str:
    clean = Path(name).name.strip()
    if not clean or clean in {".", ".."}:
        return "document.md"
    if "." not in clean:
        clean += ".md"
    return clean


def _render_log_markdown(job: dict[str, Any], log_entries: list[dict[str, Any]], verdict: dict[str, Any]) -> str:
    lines = [
        f"# Writer–Reviewer Log: {job.get('employer', '')} — {job.get('title', '')}",
        f"- Job ID: `{job.get('job_uid', '')}`",
        f"- Status: **{verdict.get('status', '')}** ({verdict.get('rounds_completed', 0)} rounds)",
        "",
    ]
    for entry in log_entries:
        rnd = entry["round"]
        lines.append(f"## Round {rnd}")
        lines.append("### Writer Mentor")
        if entry["writer"].get("rebuttal"):
            lines.append(f"- Rebuttal: {entry['writer']['rebuttal']}")
        for ev in entry["writer"].get("why_me_evidence", []):
            lines.append(f"- Why-me evidence: {ev}")
        if entry["writer"].get("missing_user_facts"):
            lines.append(f"- Missing user facts: {', '.join(entry['writer']['missing_user_facts'])}")
        lines.append("### Expert Reviewer")
        rev = entry["reviewer"]
        if rev:
            lines.append(f"- Persona: {rev.get('reviewer_persona', '')}")
            lines.append(f"- Approved: {rev.get('approved', False)}")
            lines.append(f"- Verdict: {rev.get('verdict_summary', '')}")
            for issue in rev.get("critical_issues", []):
                lines.append(f"- Critical issue: {issue}")
            for req in rev.get("revision_requests", []):
                lines.append(f"- Revision request: {req}")
            for lim in rev.get("remaining_limitations", []):
                lines.append(f"- Remaining limitation: {lim}")
        lines.append("")
    return "\n".join(lines)


class WriterReviewerRunner:
    """Runs bounded Writer Mentor <-> Expert Reviewer negotiation for one shortlisted job."""

    def __init__(
        self,
        llm_client: ChatCompletionsClient,
        *,
        writer_model: str,
        reviewer_model: str,
        max_rounds: int = MAX_WRITER_REVIEWER_ROUNDS,
    ):
        if not 1 <= max_rounds <= MAX_WRITER_REVIEWER_ROUNDS:
            raise ValueError(f"max_rounds must be 1..{MAX_WRITER_REVIEWER_ROUNDS}")
        self.llm_client = llm_client
        self.writer_model = writer_model
        self.reviewer_model = reviewer_model
        self.max_rounds = max_rounds

    def run_for_job(
        self,
        job: dict[str, Any],
        confirmed_profile: dict[str, Any],
        output_dir: str | Path,
        *,
        on_round_complete: Callable[[int, list[dict[str, Any]]], None] | None = None,
    ) -> PackageOutcome:
        uid = str(job["job_uid"])
        out_root = Path(output_dir)
        rel_dir = f"applications/{uid}"
        job_dir = out_root / rel_dir
        job_dir.mkdir(parents=True, exist_ok=True)

        # Save job & submission metadata immediately (no auto-submission).
        submission_info = {
            "job_uid": uid,
            "employer": job.get("employer", ""),
            "title": job.get("title", ""),
            "role_type": job.get("role_type", ""),
            "professor_or_group": job.get("professor_or_group", ""),
            "deadline": job.get("deadline", ""),
            "source_url": job.get("source_url", ""),
            "application_method": job.get("application_method", ""),
            "application_url": job.get("application_url", ""),
            "auto_submit": False,
        }
        (job_dir / "submission_info.json").write_text(
            json.dumps(submission_info, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        # Resume partially completed rounds for this job if saved on Drive.
        state_file = job_dir / "loop_state.json"
        log_entries: list[dict[str, Any]] = []
        current_docs: dict[str, str] = {}
        start_round = 1
        if state_file.is_file():
            saved = json.loads(state_file.read_text(encoding="utf-8"))
            if saved.get("status") in {"Đạt", "Chưa đạt", "Tạm dừng"}:
                return PackageOutcome(
                    job_uid=uid,
                    package_status=saved["status"],
                    rounds_completed=int(saved.get("rounds_completed", 0)),
                    reviewer_verdict=saved.get("reviewer_verdict", ""),
                    remaining_issues=list(saved.get("remaining_issues", [])),
                    paused_questions=list(saved.get("paused_questions", [])),
                    package_dir=rel_dir,
                    documents=dict(saved.get("documents", {})),
                    log_entries=list(saved.get("log_entries", [])),
                )
            log_entries = list(saved.get("log_entries", []))
            current_docs = dict(saved.get("documents", {}))
            start_round = len(log_entries) + 1

        role_type = str(job.get("role_type") or "")
        reviewer_role_hint = (
            "Professor / Principal Investigator"
            if any(tok in role_type.casefold() for tok in ("phd", "research", "fellow"))
            else "Hiring Manager / Technical Lead"
        )

        last_review: dict[str, Any] = {}
        if log_entries:
            last_review = log_entries[-1].get("reviewer") or {}

        final_status = "Chưa đạt"
        final_verdict = ""
        remaining_issues: list[str] = []
        paused_questions: list[str] = []
        rounds_completed = len(log_entries)

        for rnd in range(start_round, self.max_rounds + 1):
            writer_max_tokens = max(self.llm_client.api_config.max_tokens, WRITER_MAX_TOKENS)
            writer_payload, _ = self.llm_client.complete_json(
                model=self.writer_model,
                expected_type=dict,
                max_tokens=writer_max_tokens,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "You are Writer Mentor. Draft or revise the complete application package for the "
                            "shortlisted JD using ONLY facts grounded in confirmed_profile. Never fabricate, "
                            "exaggerate, or force-fit facts. Demonstrate 'why me' with concrete evidence. "
                            "Use the language required by the JD (default English). Create cv.md, "
                            "cover_letter.md, answers.md and any other JD-requested documents. "
                            "Keep each document crisp and focused (typically 350-700 words per file) so the "
                            "entire JSON object fits cleanly without truncation. "
                            "If critical personal facts that only the user can supply are missing, list them "
                            "in missing_user_facts instead of guessing. "
                            "Return JSON: {language, documents: {filename: content}, why_me_evidence: list, "
                            "rebuttal: string, missing_user_facts: list}."
                        ),
                    },
                    {
                        "role": "user",
                        "content": json.dumps(
                            {
                                "round": rnd,
                                "confirmed_profile": {
                                    "disciplines": confirmed_profile.get("disciplines", []),
                                    "core_knowledge": confirmed_profile.get("core_knowledge", []),
                                    "specializations": confirmed_profile.get("specializations", []),
                                    "strengths": confirmed_profile.get("strengths", []),
                                    "gaps": confirmed_profile.get("gaps", []),
                                    "verified_facts": confirmed_profile.get("verified_facts", {}),
                                },
                                "job": job,
                                "previous_documents": current_docs,
                                "previous_review": last_review,
                            },
                            ensure_ascii=False,
                        ),
                    },
                ],
            )
            if not isinstance(writer_payload, dict):
                raise ValueError("Writer Mentor response must be a JSON object.")

            raw_docs = writer_payload.get("documents") or {}
            if isinstance(raw_docs, dict) and raw_docs:
                current_docs = {
                    _sanitize_filename(k): str(v) for k, v in raw_docs.items()
                }
            writer_missing = _as_str_list(writer_payload.get("missing_user_facts"))
            writer_record = {
                "language": str(writer_payload.get("language") or "English"),
                "why_me_evidence": _as_str_list(writer_payload.get("why_me_evidence")),
                "rebuttal": str(writer_payload.get("rebuttal") or ""),
                "missing_user_facts": writer_missing,
            }

            if writer_missing:
                rounds_completed = rnd
                log_entries.append({
                    "round": rnd,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "writer": writer_record,
                    "reviewer": None,
                    "policy_violations": [],
                })
                final_status = "Tạm dừng"
                paused_questions = writer_missing
                final_verdict = "Tạm dừng do thiếu dữ kiện chỉ người dùng cung cấp được."
                remaining_issues = [f"Thiếu dữ kiện người dùng: {q}" for q in writer_missing]
                break

            policy_violations = _check_policy_violations(confirmed_profile, current_docs)

            reviewer_max_tokens = max(self.llm_client.api_config.max_tokens, REVIEWER_MAX_TOKENS)
            reviewer_payload, _ = self.llm_client.complete_json(
                model=self.reviewer_model,
                expected_type=dict,
                max_tokens=reviewer_max_tokens,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            f"You are Expert Reviewer acting as {reviewer_role_hint}. "
                            "Audit the Writer's package for factual grounding (no fabrication/exaggeration), "
                            "fit & evidence-backed 'why me', completeness for the JD, consistency, and address "
                            "the Writer's rebuttal with evidence. "
                            "Approve early ONLY when all 5 criteria hold: grounded facts, strong evidence-based "
                            "why-me, complete & consistent docs, no unresolved critical/important issues, "
                            "and clear acceptance verdict with remaining_limitations. "
                            "If facts only the user can provide are missing, list them in missing_user_facts. "
                            "Return JSON: {reviewer_persona, approved, missing_user_facts, verdict_summary, "
                            "critical_issues, revision_requests, remaining_limitations}."
                        ),
                    },
                    {
                        "role": "user",
                        "content": json.dumps(
                            {
                                "round": rnd,
                                "confirmed_profile": confirmed_profile,
                                "job": job,
                                "documents": current_docs,
                                "writer_rebuttal": writer_record["rebuttal"],
                                "why_me_evidence": writer_record["why_me_evidence"],
                                "policy_violations": policy_violations,
                            },
                            ensure_ascii=False,
                        ),
                    },
                ],
            )
            if not isinstance(reviewer_payload, dict):
                raise ValueError("Expert Reviewer response must be a JSON object.")

            rev_missing = _as_str_list(reviewer_payload.get("missing_user_facts"))
            critical_issues = _as_str_list(reviewer_payload.get("critical_issues"))
            revision_requests = _as_str_list(reviewer_payload.get("revision_requests"))
            remaining_limitations = _as_str_list(reviewer_payload.get("remaining_limitations"))
            approved = bool(reviewer_payload.get("approved"))

            last_review = {
                "reviewer_persona": str(reviewer_payload.get("reviewer_persona") or reviewer_role_hint),
                "approved": approved,
                "missing_user_facts": rev_missing,
                "verdict_summary": str(reviewer_payload.get("verdict_summary") or "").strip(),
                "critical_issues": critical_issues + policy_violations,
                "revision_requests": revision_requests,
                "remaining_limitations": remaining_limitations,
            }

            rounds_completed = rnd
            log_entries.append({
                "round": rnd,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "writer": writer_record,
                "reviewer": last_review,
                "policy_violations": policy_violations,
            })

            # Save intermediate round state so Colab disconnect can resume mid-job.
            state_file.write_text(
                json.dumps(
                    {
                        "job_uid": uid,
                        "status": "IN_PROGRESS",
                        "rounds_completed": rounds_completed,
                        "documents": current_docs,
                        "log_entries": log_entries,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            if on_round_complete is not None:
                on_round_complete(rnd, log_entries)

            if rev_missing:
                final_status = "Tạm dừng"
                paused_questions = rev_missing
                final_verdict = last_review["verdict_summary"] or "Tạm dừng để hỏi người dùng."
                remaining_issues = [f"Thiếu dữ kiện người dùng: {q}" for q in rev_missing]
                break

            if approved and not last_review["critical_issues"] and not revision_requests:
                final_status = "Đạt"
                final_verdict = last_review["verdict_summary"] or "Đạt yêu cầu."
                remaining_issues = remaining_limitations
                break

            remaining_issues = last_review["critical_issues"] + revision_requests + remaining_limitations
            final_verdict = last_review["verdict_summary"] or "Chưa đạt sau tối đa số vòng."

        # Write all application documents + log + verdict to the job's dedicated folder.
        for fname, content in current_docs.items():
            (job_dir / fname).write_text(content, encoding="utf-8")

        verdict_payload = {
            "job_uid": uid,
            "status": final_status,
            "rounds_completed": rounds_completed,
            "max_rounds": self.max_rounds,
            "reviewer_verdict": final_verdict,
            "remaining_issues": remaining_issues,
            "paused_questions": paused_questions,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        (job_dir / "reviewer_verdict.json").write_text(
            json.dumps(verdict_payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        (job_dir / "writer_reviewer_log.json").write_text(
            json.dumps(log_entries, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        (job_dir / "writer_reviewer_log.md").write_text(
            _render_log_markdown(job, log_entries, verdict_payload),
            encoding="utf-8",
        )
        if paused_questions:
            (job_dir / "paused_questions.json").write_text(
                json.dumps({"job_uid": uid, "questions": paused_questions}, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )

        state_file.write_text(
            json.dumps(
                {
                    **verdict_payload,
                    "documents": current_docs,
                    "log_entries": log_entries,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        return PackageOutcome(
            job_uid=uid,
            package_status=final_status,
            rounds_completed=rounds_completed,
            reviewer_verdict=final_verdict,
            remaining_issues=remaining_issues,
            paused_questions=paused_questions,
            package_dir=rel_dir,
            documents=current_docs,
            log_entries=log_entries,
        )
