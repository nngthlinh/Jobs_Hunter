"""FCC setup in the SAME Colab runtime as Job Hunter; no work at import time."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import os
import subprocess
import sys
import time
import urllib.request

from src.config import AGENT_ROLES, AppConfig, ModelConfig
from .checkpoint import ApprovalGate, ApprovalGateError
from .llm_client import ChatCompletionsClient, extract_json_object
from .pipeline import JobHunterPipeline

FCC_URL = "http://127.0.0.1:8082"
FCC_VERSION = "6.19.58"  # Version supplied in the user's FCC setup notebook.
PROVIDERS = {
    "nvidia": ("NVIDIA_NIM_API_KEY", "nvidia_nim/"),
    "openrouter": ("OPENROUTER_API_KEY", "open_router/"),
    "gemini": ("GEMINI_API_KEY", "gemini/"),
}
# These are user-supplied configuration IDs, NOT verified availability claims.
SUGGESTED_MODELS = {
    "nvidia": "nvidia_nim/nvidia/nemotron-3-ultra-550b-a55b",
    "openrouter": "open_router/openrouter/free",
    "gemini": "gemini/models/gemini-3.1-flash-lite",
}
_process = None


def fcc_config(base: AppConfig, provider: str, model: str) -> AppConfig:
    """Explicitly route all five roles to FCC, ignoring legacy model overrides."""
    if provider not in PROVIDERS:
        raise ValueError("Provider must be nvidia, openrouter or gemini.")
    model = model.strip()
    if not model.startswith(PROVIDERS[provider][1]) or model == PROVIDERS[provider][1]:
        raise ValueError(f"Model must use FCC prefix {PROVIDERS[provider][1]}")
    return replace(
        base,
        api=replace(base.api, base_url=FCC_URL,
                    chat_completions_url=FCC_URL + "/v1/chat/completions",
                    secret_name="FCC_PROXY_TOKEN", follow_redirects=False),
        models=ModelConfig(default_model=model, model_prefix="",
                           role_models={role: model for role in AGENT_ROLES}),
    )


def _healthy() -> bool:
    try:
        # Local requests must not pass through a system HTTP proxy.
        from .llm_client import _NoRedirectHandler
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
        with opener.open(FCC_URL + "/health", timeout=2) as response:
            return response.status == 200
    except Exception:
        return False


def start_fcc(provider: str, model: str, secret_reader, gate: ApprovalGate, *, install=True) -> str:
    """Read only the selected upstream secret after approval; restart owned server."""
    global _process
    gate.require_approved("*")
    if provider not in PROVIDERS or not model.startswith(PROVIDERS[provider][1]):
        raise ValueError("Invalid FCC provider/model.")
    secret_name = PROVIDERS[provider][0]
    try:
        key = secret_reader(secret_name)
    except Exception:
        raise RuntimeError(f"Cannot read {secret_name}. Enable Notebook access in Colab Secrets.") from None
    if not isinstance(key, str) or not key.strip():
        raise RuntimeError(f"Missing Colab Secret: {secret_name}")

    binary = Path.home() / ".local/bin/fcc-server"
    if install:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "uv"], check=True)
        subprocess.run([sys.executable, "-m", "uv", "tool", "install", "--python", "3.14",
                        f"free-claude-code=={FCC_VERSION}"], check=True)
    if not binary.is_file():
        raise RuntimeError("FCC binary missing; run setup with install=True on Colab.")
    if _process is not None and _process.poll() is None:
        _process.terminate()
        try:
            _process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            _process.kill()
            _process.wait(timeout=10)
    if _healthy():
        raise RuntimeError("Port 8082 already has a server not owned by this setup. Restart Colab runtime and run the main notebook only.")

    child_env = os.environ.copy()
    for name in [entry[0] for entry in PROVIDERS.values()] + ["TEAMSOCLO_API_KEY"]:
        child_env.pop(name, None)
    child_env[secret_name] = key.strip()
    child_env["MODEL"] = model
    proxy_token = child_env.get("FCC_PROXY_TOKEN") or "fcc-local"
    with open("/tmp/fcc_job_hunter.log", "w", encoding="utf-8") as log:
        _process = subprocess.Popen([str(binary)], env=child_env, stdout=log,
                                    stderr=subprocess.STDOUT, start_new_session=True)
    for _ in range(60):
        if _process.poll() is not None:
            break
        if _healthy():
            return proxy_token
        time.sleep(1)
    if _process.poll() is None:
        _process.terminate()
        try:
            _process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            _process.kill()
            _process.wait(timeout=10)
    raise RuntimeError("FCC failed to become ready. Inspect /tmp/fcc_job_hunter.log privately; redact keys before sharing.")


def preflight(config: AppConfig, key_provider, *, transport=None) -> dict:
    """One synthetic request; no retry/fallback, profile access or job search."""
    client = ChatCompletionsClient(config.api, key_provider, transport=transport,
                                  max_json_retries=0, max_transport_retries=0)
    try:
        result = client.complete(
            model=config.models.default_model,
            messages=[{"role": "user", "content": 'Return ONLY this JSON object: {"company":"Example Energy","title":"GIS Analyst"}'}],
            max_tokens=1024, temperature=0,
        )
        if result.finish_reason != "stop":
            raise ValueError("Incomplete response")
        data = extract_json_object(result.content, expected_type=dict)
        if data != {"company": "Example Energy", "title": "GIS Analyst"}:
            raise ValueError("Unexpected JSON")
    except Exception as exc:
        status = getattr(exc, "status_code", None)
        hint = {
            401: "Check the selected provider key.",
            403: "Check provider permissions, model access and region.",
            404: "Check the FCC model ID and route.",
            429: "Quota/rate limit: wait, add quota or explicitly choose another provider.",
        }.get(status, "Check FCC health, model support, timeout and complete JSON output.")
        # Never echo upstream error bodies, which can contain credentials.
        raise RuntimeError(f"FCC preflight FAILED ({type(exc).__name__}, HTTP {status or 'unknown'}). {hint} Pipeline has not started.") from None
    return {"status": "PREFLIGHT_OK", "requested_model": config.models.default_model,
            "reported_model": result.model, "usage": result.usage}


def prepare_fcc_pipeline(base: AppConfig, *, provider: str, model: str,
                         approval: str, secret_reader, install=True):
    """Called by the thin notebook only after the user explicitly types APPROVE."""
    if approval.strip() != "APPROVE":
        raise ApprovalGateError("Type APPROVE before installing FCC, reading Secrets or calling APIs.")
    config = fcc_config(base, provider, model)
    gate = ApprovalGate(Path(config.paths.colab_output_dir) / "state")
    gate.record_approval(run_id="*", approved=True,
                         note=f"User approved FCC {provider}, model {model}, in Colab")
    token = start_fcc(provider, model, secret_reader, gate, install=install)

    def key_provider():
        gate.require_approved("*")
        return token

    report = preflight(config, key_provider)
    pipeline = JobHunterPipeline(config=config, output_dir=config.paths.colab_output_dir,
                                profile_dir=config.paths.colab_profile_dir,
                                api_key_provider=key_provider)
    return pipeline, report
