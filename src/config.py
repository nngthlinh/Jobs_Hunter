"""Central configuration for AI Job Hunter (SPEC.md & Teamsoclo API contract)."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from typing import Any, Mapping


# --- Teamsoclo OpenAI-compatible Chat Completions API ---
SERVICE_BASE_URL = "https://gpt.teamsoclo.site/"
CHAT_COMPLETIONS_ENDPOINT = "https://gpt.teamsoclo.site/v1/chat/completions"
API_PROTOCOL = "openai_chat_completions"
SECRET_NAME = "TEAMSOCLO_API_KEY"
FOLLOW_REDIRECTS = False  # Never forward Authorization header across HTTP redirects.
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# --- Fixed 5-agent roles & default model (SPEC.md Section 2 & 6) ---
AGENT_ROLES = ("discovery", "curator", "matcher", "writer", "reviewer")
DEFAULT_MODEL = "claude-opus-5"

# --- Operational limits (SPEC.md Sections 2, 4, 5) ---
FIRST_DAY_TARGET_JOBS = 500
DAILY_NEW_TARGET_JOBS = 200
MAX_WRITER_REVIEWER_ROUNDS = 30
LOW_MATCH_MIN_SCORE = 0
LOW_MATCH_MAX_SCORE = 15

# --- Shared Excel workbook & 3-sheet contract (SPEC.md Section 5) ---
DEFAULT_WORKBOOK_FILENAME = "Job_Review.xlsx"
SHEET_ALL_JOBS = "All_Jobs"
SHEET_SHORTLIST = "Shortlist"
SHEET_LOW_MATCH = "Low_Match"
SHEET_SOURCES = "Sources"
WORKBOOK_SHEETS = (SHEET_ALL_JOBS, SHEET_SHORTLIST, SHEET_LOW_MATCH)

# --- Local & Colab Drive paths (SPEC.md Sections 5 & 7) ---
LOCAL_PROFILE_DIR = r"G:\My Drive\AI_Agents(2)\Profile"
COLAB_DRIVE_ROOT = "/content/drive/MyDrive/AI_Agents(2)"
COLAB_PROFILE_DIR = "/content/drive/MyDrive/AI_Agents(2)/Profile"
COLAB_OUTPUT_DIR = "/content/drive/MyDrive/AI_Agents(2)/output"
MAIN_NOTEBOOK_NAME = "AI_Job_Hunter_Colab_Agent.ipynb"


@dataclass(frozen=True)
class ApiConfig:
    """HTTP/protocol settings for Teamsoclo Chat Completions."""

    base_url: str = SERVICE_BASE_URL
    chat_completions_url: str = CHAT_COMPLETIONS_ENDPOINT
    protocol: str = API_PROTOCOL
    secret_name: str = SECRET_NAME
    follow_redirects: bool = FOLLOW_REDIRECTS
    timeout_seconds: int = 600
    max_tokens: int = 4096
    temperature: float = 0.2


@dataclass(frozen=True)
class ModelConfig:
    """Configurable model mapping per fixed agent without hard-coding prefixes."""

    default_model: str = DEFAULT_MODEL
    model_prefix: str = ""
    role_models: dict[str, str] = field(
        default_factory=lambda: {role: DEFAULT_MODEL for role in AGENT_ROLES}
    )

    def for_role(self, role: str, *, override: str | None = None) -> str:
        """Resolve the configured model ID for a fixed agent role."""
        key = role.strip().lower()
        if key not in AGENT_ROLES:
            raise ValueError(f"Unknown agent role: {role!r}. Expected one of {AGENT_ROLES}.")
        model_id = (override or self.role_models.get(key) or self.default_model).strip()
        if not model_id:
            raise ValueError(f"Empty model ID configured for role {role!r}.")
        prefix = self.model_prefix.strip().strip("/")
        if prefix and "/" not in model_id:
            return f"{prefix}/{model_id}"
        return model_id


@dataclass(frozen=True)
class PathsConfig:
    """Filesystem & Google Drive paths separated by runtime environment."""

    local_profile_dir: str = LOCAL_PROFILE_DIR
    colab_drive_root: str = COLAB_DRIVE_ROOT
    colab_profile_dir: str = COLAB_PROFILE_DIR
    colab_output_dir: str = COLAB_OUTPUT_DIR
    workbook_filename: str = DEFAULT_WORKBOOK_FILENAME


@dataclass(frozen=True)
class LimitsConfig:
    """Operational limits defined by SPEC.md."""

    first_day_target_jobs: int = FIRST_DAY_TARGET_JOBS
    daily_new_target_jobs: int = DAILY_NEW_TARGET_JOBS
    max_writer_reviewer_rounds: int = MAX_WRITER_REVIEWER_ROUNDS
    low_match_min_score: int = LOW_MATCH_MIN_SCORE
    low_match_max_score: int = LOW_MATCH_MAX_SCORE


@dataclass(frozen=True)
class AppConfig:
    """Complete immutable runtime configuration."""

    api: ApiConfig = field(default_factory=ApiConfig)
    models: ModelConfig = field(default_factory=ModelConfig)
    paths: PathsConfig = field(default_factory=PathsConfig)
    limits: LimitsConfig = field(default_factory=LimitsConfig)
    workbook_sheets: tuple[str, str, str] = WORKBOOK_SHEETS


def build_chat_headers(api_key: str) -> dict[str, str]:
    """Build OpenAI-compatible Bearer headers without storing or logging the key."""
    token = (api_key or "").strip()
    if not token:
        raise ValueError(f"Missing {SECRET_NAME} value.")
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": DEFAULT_USER_AGENT,
    }


def _env_int(env: Mapping[str, str], key: str, default: int) -> int:
    raw = env.get(key)
    if raw is None or not str(raw).strip():
        return default
    return int(str(raw).strip())


def _env_float(env: Mapping[str, str], key: str, default: float) -> float:
    raw = env.get(key)
    if raw is None or not str(raw).strip():
        return default
    return float(str(raw).strip())


def load_config(
    env: Mapping[str, str] | None = None,
    overrides: Mapping[str, Any] | None = None,
) -> AppConfig:
    """Load configuration from defaults, optional env vars, and explicit overrides.

    Does NOT read or store TEAMSOCLO_API_KEY value; secret lookup stays behind
    the runtime approval gate.
    """
    environ = os.environ if env is None else env
    extra = dict(overrides or {})

    base_url = str(
        extra.get("base_url") or environ.get("TEAMSOCLO_BASE_URL") or SERVICE_BASE_URL
    ).strip()
    endpoint = str(
        extra.get("chat_completions_url")
        or environ.get("TEAMSOCLO_CHAT_COMPLETIONS_URL")
        or CHAT_COMPLETIONS_ENDPOINT
    ).strip()

    api = ApiConfig(
        base_url=base_url,
        chat_completions_url=endpoint,
        protocol=API_PROTOCOL,
        secret_name=SECRET_NAME,
        follow_redirects=FOLLOW_REDIRECTS,
        timeout_seconds=int(
            extra.get("timeout_seconds")
            or _env_int(environ, "TEAMSOCLO_TIMEOUT_SECONDS", 120)
        ),
        max_tokens=int(
            extra.get("max_tokens")
            or _env_int(environ, "TEAMSOCLO_MAX_TOKENS", 4096)
        ),
        temperature=float(
            extra["temperature"]
            if "temperature" in extra
            else _env_float(environ, "TEAMSOCLO_TEMPERATURE", 0.2)
        ),
    )

    default_model = str(
        extra.get("default_model")
        or environ.get("AI_JOB_HUNTER_MODEL")
        or DEFAULT_MODEL
    ).strip()
    model_prefix = str(
        extra.get("model_prefix")
        if "model_prefix" in extra
        else (environ.get("AI_JOB_HUNTER_MODEL_PREFIX") or "")
    ).strip()

    role_overrides = extra.get("role_models") or {}
    role_models: dict[str, str] = {}
    for role in AGENT_ROLES:
        env_key = f"AI_JOB_HUNTER_MODEL_{role.upper()}"
        chosen = role_overrides.get(role) or environ.get(env_key) or default_model
        role_models[role] = str(chosen).strip()

    models = ModelConfig(
        default_model=default_model,
        model_prefix=model_prefix,
        role_models=role_models,
    )

    drive_root = str(
        extra.get("colab_drive_root")
        or environ.get("AI_JOB_HUNTER_DRIVE_ROOT")
        or COLAB_DRIVE_ROOT
    ).rstrip("/")
    paths = PathsConfig(
        local_profile_dir=str(
            extra.get("local_profile_dir")
            or environ.get("AI_JOB_HUNTER_LOCAL_PROFILE_DIR")
            or LOCAL_PROFILE_DIR
        ),
        colab_drive_root=drive_root,
        colab_profile_dir=str(
            extra.get("colab_profile_dir")
            or environ.get("AI_JOB_HUNTER_PROFILE_DIR")
            or COLAB_PROFILE_DIR
        ),
        colab_output_dir=str(
            extra.get("colab_output_dir")
            or environ.get("AI_JOB_HUNTER_OUTPUT_DIR")
            or f"{drive_root}/output"
        ),
        workbook_filename=str(
            extra.get("workbook_filename")
            or environ.get("AI_JOB_HUNTER_WORKBOOK")
            or DEFAULT_WORKBOOK_FILENAME
        ),
    )

    return AppConfig(api=api, models=models, paths=paths)
