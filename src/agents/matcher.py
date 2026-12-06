"""Profile & Match Expert: profile confirmation gate and substantive PhD/Industry matching."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Iterable

from src.config import LOW_MATCH_MAX_SCORE, LOW_MATCH_MIN_SCORE
from src.core.export import parse_match_score
from .llm_client import ChatCompletionsClient, InvalidModelJsonError

SUPPORTED_PROFILE_SUFFIXES = {".txt", ".md", ".json", ".pdf"}


class ProfileConfirmationRequiredError(RuntimeError):
    """Raised when matching runs before user confirms the synthesized profile."""


class PendingProfileApprovalError(RuntimeError):
    """Raised when an unapproved profile mutation is attempted."""


@dataclass(frozen=True)
class ProfileDocument:
    relative_path: str
    sha256: str
    text: str


def _read_pdf_text(path: Path) -> str:
    import pymupdf

    with pymupdf.open(path) as doc:
        return "\n".join(page.get_text() for page in doc)


def compute_profile_digest(profile_dir: str | Path) -> str:
    """Compute a fast deterministic digest over supported files in profile_dir."""
    root = Path(profile_dir)
    if not root.is_dir():
        raise FileNotFoundError(f"Profile directory not found: {root}")
    hasher = hashlib.sha256()
    count = 0
    for file_path in sorted(p for p in root.rglob("*") if p.is_file()):
        if file_path.suffix.lower() not in SUPPORTED_PROFILE_SUFFIXES:
            continue
        rel = file_path.relative_to(root).as_posix()
        file_hash = hashlib.sha256(file_path.read_bytes()).hexdigest()
        hasher.update(f"{rel}:{file_hash}\n".encode("utf-8"))
        count += 1
    if count == 0:
        raise ValueError(f"No readable profile documents found in {root}")
    return hasher.hexdigest()


def load_profile_documents(profile_dir: str | Path) -> tuple[list[ProfileDocument], str]:
    """Read all supported files under profile_dir and compute a deterministic digest."""
    root = Path(profile_dir)
    if not root.is_dir():
        raise FileNotFoundError(f"Profile directory not found: {root}")
    docs: list[ProfileDocument] = []
    hasher = hashlib.sha256()
    for file_path in sorted(p for p in root.rglob("*") if p.is_file()):
        if file_path.suffix.lower() not in SUPPORTED_PROFILE_SUFFIXES:
            continue
        rel = file_path.relative_to(root).as_posix()
        raw_bytes = file_path.read_bytes()
        file_hash = hashlib.sha256(raw_bytes).hexdigest()
        if file_path.suffix.lower() == ".pdf":
            text = _read_pdf_text(file_path)
        else:
            text = raw_bytes.decode("utf-8", errors="replace")
        docs.append(ProfileDocument(relative_path=rel, sha256=file_hash, text=text))
        hasher.update(f"{rel}:{file_hash}\n".encode("utf-8"))
    if not docs:
        raise ValueError(f"No readable profile documents found in {root}")
    return docs, hasher.hexdigest()


class ProfileStore:
    """Persists synthesized profile summary and enforces user approval before saving changes."""

    def __init__(self, state_dir: str | Path):
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.state_dir / "profile_summary.json"

    def load(self) -> dict[str, Any] | None:
        if not self.path.is_file():
            return None
        return json.loads(self.path.read_text(encoding="utf-8"))

    def _save(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return payload

    def synthesize(
        self,
        profile_dir: str | Path,
        llm_client: ChatCompletionsClient,
        model: str,
    ) -> dict[str, Any]:
        """Synthesize profile summary and hold it unconfirmed for user verification."""
        docs, profile_digest = load_profile_documents(profile_dir)
        existing = self.load()
        if (
            existing
            and existing.get("profile_digest") == profile_digest
            and existing.get("confirmed_by_user") is True
            and not existing.get("pending_changes")
        ):
            return existing

        joined = "\n\n".join(
            f"=== FILE: {d.relative_path} ===\n{d.text[:15000]}" for d in docs
        )
        parsed, _ = llm_client.complete_json(
            model=model,
            expected_type=dict,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "You are Profile & Match Expert. Read the candidate's Profile documents and "
                        "synthesize strictly grounded facts without inventing anything. Return JSON with keys: "
                        "disciplines (list), core_knowledge (list), specializations (list), "
                        "strengths (list), gaps (list), verified_facts (dict), profile_policies (dict)."
                    ),
                },
                {"role": "user", "content": joined},
            ],
        )
        if not isinstance(parsed, dict):
            raise ValueError("Profile synthesis response must be a JSON object.")

        summary = {
            "profile_digest": profile_digest,
            "source_files": [{"path": d.relative_path, "sha256": d.sha256} for d in docs],
            "disciplines": list(parsed.get("disciplines") or []),
            "core_knowledge": list(parsed.get("core_knowledge") or []),
            "specializations": list(parsed.get("specializations") or []),
            "strengths": list(parsed.get("strengths") or []),
            "gaps": list(parsed.get("gaps") or []),
            "verified_facts": dict(parsed.get("verified_facts") or {}),
            "profile_policies": dict(parsed.get("profile_policies") or {}),
            "confirmed_by_user": False,
            "confirmed_at": None,
            "user_notes": "",
            "pending_changes": [],
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        return self._save(summary)

    def confirm(self, *, expected_digest: str | None = None, user_notes: str = "") -> dict[str, Any]:
        """User confirms the synthesized profile before the first search/matching run."""
        data = self.load()
        if not data:
            raise ValueError("No synthesized profile found to confirm.")
        if expected_digest and data.get("profile_digest") != expected_digest:
            raise ValueError("Profile digest mismatch; re-read profile summary before confirming.")
        data["confirmed_by_user"] = True
        data["confirmed_at"] = datetime.now(timezone.utc).isoformat()
        if user_notes:
            data["user_notes"] = user_notes
        return self._save(data)

    def propose_change(self, patch: dict[str, Any], *, reason: str) -> dict[str, Any]:
        """Stage a proposed profile change; never overwrites confirmed profile without approval."""
        data = self.load()
        if not data:
            raise ValueError("No profile summary exists.")
        change_id = hashlib.sha256(
            json.dumps({"patch": patch, "reason": reason}, sort_keys=True).encode("utf-8")
        ).hexdigest()[:12]
        pending = list(data.get("pending_changes") or [])
        pending.append({
            "change_id": change_id,
            "patch": patch,
            "reason": reason,
            "status": "PENDING",
            "created_at": datetime.now(timezone.utc).isoformat(),
        })
        data["pending_changes"] = pending
        return self._save(data)

    def approve_change(self, change_id: str, *, approved: bool) -> dict[str, Any]:
        """Apply or reject a pending profile change based on explicit user decision."""
        data = self.load()
        if not data:
            raise ValueError("No profile summary exists.")
        pending = list(data.get("pending_changes") or [])
        target = next((c for c in pending if c.get("change_id") == change_id), None)
        if target is None:
            raise ValueError(f"Unknown pending change_id: {change_id}")
        if target["status"] != "PENDING":
            raise ValueError(f"Change {change_id} already decided: {target['status']}")
        if approved:
            allowed_keys = {
                "disciplines", "core_knowledge", "specializations",
                "strengths", "gaps", "verified_facts", "profile_policies",
            }
            for key, val in target["patch"].items():
                if key not in allowed_keys:
                    raise PendingProfileApprovalError(f"Unsupported profile field: {key}")
                data[key] = val
            target["status"] = "APPROVED"
        else:
            target["status"] = "REJECTED"
        target["decided_at"] = datetime.now(timezone.utc).isoformat()
        data["updated_at"] = datetime.now(timezone.utc).isoformat()
        return self._save(data)

    def require_confirmed(
        self,
        expected_digest: str | None = None,
        *,
        profile_dir: str | Path | None = None,
    ) -> dict[str, Any]:
        data = self.load()
        if not data or not data.get("confirmed_by_user"):
            raise ProfileConfirmationRequiredError(
                "Profile summary must be confirmed by the user before matching. Hãy chạy lại Cell 3 để xác nhận."
            )
        digest_to_check = expected_digest
        if digest_to_check is None and profile_dir is not None:
            digest_to_check = compute_profile_digest(profile_dir)
        if digest_to_check and data.get("profile_digest") != digest_to_check:
            raise ProfileConfirmationRequiredError(
                "Thư mục Profile vừa có thay đổi so với bản đã xác nhận. Hãy chạy lại Cell 3 để tổng hợp và xác nhận lại Profile."
            )
        return data


def _extract_fit_score(parsed: dict[str, Any]) -> float | None:
    """Extract numeric 0-100 fit_score from common LLM output variants."""
    for key in ("fit_score", "score", "match_score", "fit_percentage"):
        raw = parsed.get(key)
        if isinstance(raw, dict):
            raw = raw.get("value") if raw.get("value") is not None else raw.get("score")
        direct = parse_match_score(raw)
        if direct is not None:
            return direct
        if isinstance(raw, str):
            text = raw.strip()
            range_match = re.search(r"(\d+(?:\.\d+)?)\s*[-–]\s*(\d+(?:\.\d+)?)", text)
            if range_match:
                lo, hi = float(range_match.group(1)), float(range_match.group(2))
                return (lo + hi) / 2.0
            ratio_match = re.search(r"(\d+(?:\.\d+)?)\s*/\s*100\b", text)
            if ratio_match:
                return float(ratio_match.group(1))
            num_match = re.search(r"\b(\d+(?:\.\d+)?)\s*%?", text)
            if num_match:
                return float(num_match.group(1))
    return None


class ProfileMatchExpert:
    """Evaluates curated jobs against confirmed profile using PhD/Industry criteria."""

    def __init__(self, llm_client: ChatCompletionsClient, model: str):
        self.llm_client = llm_client
        self.model = model

    def evaluate_job(self, job: dict[str, Any], confirmed_profile: dict[str, Any]) -> dict[str, Any]:
        if not confirmed_profile.get("confirmed_by_user"):
            raise ProfileConfirmationRequiredError("Cannot match with unconfirmed profile.")

        role_type = str(job.get("role_type") or "")
        is_phd = "phd" in role_type.casefold() or "research" in role_type.casefold()
        rubric_note = (
            "Apply PhD academic/fellowship evaluation criteria (research fit, advisor/lab alignment, "
            "methods, thesis/publications, academic eligibility)."
            if is_phd
            else "Apply Industry HR/hiring-manager evaluation criteria (core engineering/domain skills, "
            "practical impact, seniority fit, required stack)."
        )

        last_valid_dict: dict[str, Any] | None = None

        def _validate_match(obj: Any) -> str | None:
            nonlocal last_valid_dict
            if not isinstance(obj, dict):
                return "Matcher response must be a JSON object."
            last_valid_dict = obj
            if _extract_fit_score(obj) is None:
                return (
                    "fit_score must be a numeric value 0-100 (even for incomplete JDs, "
                    "estimate a provisional score and state missing_info/uncertainty)."
                )
            return None

        messages = [
            {
                "role": "system",
                "content": (
                    "You are Profile & Match Expert. Evaluate JD fit by core knowledge and specialization, "
                    "NOT mere keywords or title. " + rubric_note + " "
                    "Distinguish published_criteria from expert_assessment. "
                    "Score 0-100 as an integer or float fit_score (NOT admission probability; 0-15 is lowest match; NEVER return null). "
                    "Decide shortlisted (boolean) with clear match_reason; do NOT use a fixed score cutoff. "
                    "If JD lacks details, provide a numeric provisional fit_score (e.g. 0-15) and state missing_info and uncertainty. "
                    "Return ONLY a single JSON object (no prose or bracketed notes): "
                    "{fit_score, shortlisted, match_reason, uncertainty, missing_info, "
                    "published_criteria, expert_assessment}."
                ),
            },
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "confirmed_profile": {
                            "disciplines": confirmed_profile.get("disciplines", []),
                            "core_knowledge": confirmed_profile.get("core_knowledge", []),
                            "specializations": confirmed_profile.get("specializations", []),
                            "strengths": confirmed_profile.get("strengths", []),
                            "gaps": confirmed_profile.get("gaps", []),
                            "verified_facts": confirmed_profile.get("verified_facts", {}),
                        },
                        "job": {
                            "job_uid": job.get("job_uid"),
                            "employer": job.get("employer"),
                            "title": job.get("title"),
                            "role_type": role_type,
                            "professor_or_group": job.get("professor_or_group"),
                            "posting_status": job.get("posting_status"),
                            "description": job.get("description", ""),
                        },
                    },
                    ensure_ascii=False,
                ),
            },
        ]

        provisional_fallback = False
        try:
            parsed, _ = self.llm_client.complete_json(
                model=self.model,
                expected_type=dict,
                validator=_validate_match,
                messages=messages,
            )
        except InvalidModelJsonError:
            if last_valid_dict is None:
                raise
            parsed = last_valid_dict
            provisional_fallback = True

        if not isinstance(parsed, dict):
            raise ValueError("Matcher response must be a JSON object.")

        parsed_score = _extract_fit_score(parsed)
        if parsed_score is None:
            parsed_score = 0.0
            provisional_fallback = True

        score = max(0.0, min(100.0, parsed_score))
        if score.is_integer():
            score_val: int | float = int(score)
        else:
            score_val = round(score, 1)

        shortlisted = False if provisional_fallback else bool(parsed.get("shortlisted"))
        match_reason = str(
            parsed.get("match_reason")
            or parsed.get("expert_assessment")
            or "Thiếu thông tin JD để đối chiếu chi tiết; đánh giá tạm thời."
        ).strip()
        uncertainty = str(parsed.get("uncertainty") or ("Rất cao" if provisional_fallback else "Thấp")).strip()
        missing_info = str(parsed.get("missing_info") or "").strip()
        if provisional_fallback and "thiếu thông tin" not in missing_info.casefold():
            missing_info = (
                f"{missing_info}; Thiếu dữ kiện định lượng từ JD để chấm điểm chính xác."
                if missing_info
                else "Thiếu dữ kiện định lượng từ JD để chấm điểm chính xác."
            )

        if str(job.get("posting_status", "")).strip().casefold() == "đã đóng":
            shortlisted = False
            if "đã đóng" not in match_reason.casefold():
                match_reason = f"{match_reason} (Vị trí đã đóng nên không shortlist.)"

        return {
            **job,
            "fit_score": score_val,
            "shortlisted": shortlisted,
            "in_low_match": LOW_MATCH_MIN_SCORE <= score <= LOW_MATCH_MAX_SCORE,
            "match_reason": match_reason,
            "uncertainty": uncertainty,
            "missing_info": missing_info,
            "published_criteria": str(parsed.get("published_criteria") or "").strip(),
            "expert_assessment": str(parsed.get("expert_assessment") or "").strip(),
        }

    def evaluate_batch(
        self,
        jobs: Iterable[dict[str, Any]],
        confirmed_profile: dict[str, Any],
    ) -> list[dict[str, Any]]:
        return [self.evaluate_job(job, confirmed_profile) for job in jobs]
