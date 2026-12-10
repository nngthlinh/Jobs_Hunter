"""Curator agent: normalizes jobs, enforces granular dedup, preserves closed postings."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import hashlib
import re
from typing import Any, Iterable

from .llm_client import ChatCompletionsClient
from src.core.url_rules import alt_identity_key

CLOSED_TOKENS = (
    "đã đóng",
    "da dong",
    "closed",
    "expired",
    "filled",
    "hết hạn",
    "ngừng tuyển",
    "no longer accepting",
    "position has been filled",
)


def _norm(value: Any) -> str:
    return " ".join(str(value or "").casefold().split())


# "Open until the position is filled" means OPEN; strip it before matching closed tokens.
_OPEN_UNTIL_FILLED = re.compile(
    r"until\s+(?:the\s+)?(?:position|vacancy|role|post|job|place)?\s*(?:is|has\s+been|are|have\s+been)?\s*filled"
)


def _extract_iso_date(raw: str) -> date | None:
    match = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", str(raw or ""))
    if not match:
        return None
    try:
        return date.fromisoformat(match.group(1))
    except ValueError:
        return None


def compute_job_identity(item: dict[str, Any]) -> tuple[str, str]:
    """Compute granular job identity so distinct PIs/labs/JDs/apply routes stay separate.

    SPEC.md rule: Do not merge solely due to same institution or similar title.
    Keep separate when professor, JD, or hiring group/team differs.
    """
    org = _norm(item.get("employer") or item.get("organization"))
    title = _norm(item.get("title"))
    prof = _norm(item.get("professor_or_group") or item.get("professor") or item.get("lab"))
    team = _norm(item.get("team"))
    desc = _norm(item.get("description"))
    apply_url = str(item.get("application_url") or item.get("canonical_apply_url") or "").strip()

    parts = [org, title, prof, team, desc, apply_url]
    fingerprint = hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()
    job_uid = f"job_{fingerprint[:16]}"
    return job_uid, fingerprint


def determine_posting_status(item: dict[str, Any], today: date) -> str:
    """Keep expired/closed postings with explicit status 'đã đóng'."""
    raw_status = _norm(item.get("posting_status") or item.get("current_availability"))
    desc = _norm(item.get("description"))
    status_for_tokens = _OPEN_UNTIL_FILLED.sub(" ", raw_status)
    if any(tok in status_for_tokens for tok in CLOSED_TOKENS) or any(
        tok in desc for tok in ("position has been filled", "no longer accepting applications", "vacancy closed")
    ):
        return "đã đóng"
    deadline_date = _extract_iso_date(str(item.get("deadline") or item.get("deadline_at") or ""))
    if deadline_date is not None and deadline_date < today:
        return "đã đóng"
    if raw_status in {"chưa rõ", "unknown"}:
        return "Chưa rõ"
    return "Đang tuyển"


@dataclass(frozen=True)
class CuratorOutput:
    """Curated normalized jobs and duplicate audit log."""

    jobs: list[dict[str, Any]]
    duplicates: list[dict[str, Any]]
    closed_count: int


class OpportunityCurator:
    """Curator agent normalizing jobs without over-merging distinct groups/PIs/JDs."""

    def __init__(
        self,
        *,
        llm_client: ChatCompletionsClient | None = None,
        model: str | None = None,
    ):
        self.llm_client = llm_client
        self.model = model

    def curate(
        self,
        candidates: Iterable[dict[str, Any]],
        *,
        today: date | None = None,
        existing_jobs: Iterable[dict[str, Any]] = (),
    ) -> CuratorOutput:
        ref_date = today or date.today()
        seen_by_fp: dict[str, str] = {}
        seen_by_alt: dict[str, str] = {}
        for prev in existing_jobs:
            prev_uid, prev_fp = compute_job_identity(prev)
            seen_by_fp[prev_fp] = str(prev.get("job_uid") or prev_uid)
            prev_alt = alt_identity_key(prev)
            if prev_alt:
                seen_by_alt.setdefault(prev_alt, str(prev.get("job_uid") or prev_uid))

        curated: list[dict[str, Any]] = []
        duplicates: list[dict[str, Any]] = []
        closed_count = 0

        for item in candidates:
            job_uid, fp = compute_job_identity(item)
            alt = alt_identity_key(item)
            if fp in seen_by_fp:
                duplicates.append({
                    "duplicate_of": seen_by_fp[fp],
                    "title": item.get("title", ""),
                    "employer": item.get("employer") or item.get("organization") or "",
                    "source_url": item.get("source_url", ""),
                    "reason": "exact match on employer, title, professor/group, team, JD, and apply route",
                })
                continue
            if alt and alt in seen_by_alt:
                duplicates.append({
                    "duplicate_of": seen_by_alt[alt],
                    "title": item.get("title", ""),
                    "employer": item.get("employer") or item.get("organization") or "",
                    "source_url": item.get("source_url", ""),
                    "reason": (
                        "same posting URL (normalized), normalized title, professor/group and team; "
                        "only URL variant or description wording differs"
                    ),
                })
                continue

            seen_by_fp[fp] = job_uid
            if alt:
                seen_by_alt[alt] = job_uid
            status = determine_posting_status(item, ref_date)
            if status == "đã đóng":
                closed_count += 1

            tracks = item.get("tracks") or []
            if isinstance(tracks, str):
                tracks = [p.strip() for p in tracks.split(";") if p.strip()]

            curated.append({
                "job_uid": job_uid,
                "fingerprint": fp,
                "employer": str(item.get("employer") or item.get("organization") or "").strip(),
                "title": str(item.get("title") or "").strip(),
                "role_type": str(item.get("role_type") or item.get("opportunity_type") or "PhD / Industry").strip(),
                "tracks": list(tracks),
                "country": str(item.get("country") or item.get("location") or "").strip(),
                "professor_or_group": str(
                    item.get("professor_or_group") or item.get("professor") or item.get("lab") or ""
                ).strip(),
                "team": str(item.get("team") or "").strip(),
                "description": str(item.get("description") or "").strip(),
                "posting_status": status,
                "deadline": str(item.get("deadline") or item.get("deadline_at") or "").strip(),
                "source_url": str(item.get("source_url") or "").strip(),
                "application_method": str(item.get("application_method") or "Online portal").strip(),
                "application_url": str(
                    item.get("application_url") or item.get("canonical_apply_url") or item.get("source_url") or ""
                ).strip(),
                "checked_date": str(item.get("checked_date") or ref_date.isoformat()),
                "alt_identity_key": alt or "",
            })

        return CuratorOutput(jobs=curated, duplicates=duplicates, closed_count=closed_count)
