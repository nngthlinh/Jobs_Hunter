"""OpenAI Chat Completions client for Teamsoclo with redirect blocking & injected transport."""

from __future__ import annotations

from dataclasses import dataclass
import http.client
import json
import re
import time
from typing import Any, Callable, Mapping, Sequence
import urllib.error
import urllib.request

from src.config import ApiConfig, build_chat_headers

TransportFn = Callable[[str, dict[str, str], dict[str, Any], int, bool], tuple[int, Any]]


class RedirectBlockedError(RuntimeError):
    """Raised when an HTTP redirect is encountered while Authorization headers are disabled from redirecting."""


class LLMClientError(RuntimeError):
    """Raised when the Chat Completions API returns an invalid or error response."""


class LLMTimeoutError(LLMClientError):
    """Raised when a Chat Completions HTTP request or socket read times out."""


class LLMHttpStatusError(LLMClientError):
    """Raised when the Chat Completions API returns an HTTP error status."""

    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = int(status_code)


class InvalidModelJsonError(LLMClientError):
    """Raised when the model returns empty or non-JSON content after retries."""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RedirectBlockedError(
            f"HTTP redirect ({code}) blocked to protect Authorization header."
        )


@dataclass(frozen=True)
class CompletionResult:
    """Normalized OpenAI Chat Completions response fields."""

    content: str
    finish_reason: str | None
    usage: dict[str, Any]
    model: str


def _default_transport(
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    timeout_seconds: int,
    follow_redirects: bool,
) -> tuple[int, dict[str, Any]]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    handlers = [] if follow_redirects else [_NoRedirectHandler()]
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(req, timeout=timeout_seconds) as resp:
            status = getattr(resp, "status", resp.getcode())
            raw_bytes = resp.read()
    except RedirectBlockedError:
        raise
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")[:500]
        raise LLMHttpStatusError(exc.code, f"Chat Completions HTTP {exc.code}: {err_body}") from None
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise LLMTimeoutError(f"Chat Completions request timed out after {timeout_seconds}s") from None
        raise LLMClientError(f"Chat Completions network error: {exc.reason}") from None
    except TimeoutError:
        raise LLMTimeoutError(f"Chat Completions read timed out after {timeout_seconds}s") from None
    except (http.client.HTTPException, OSError) as exc:
        raise LLMClientError(f"Chat Completions transport error: {exc}") from None

    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise LLMClientError(f"Invalid JSON from Chat Completions endpoint: {exc}") from None
    return status, parsed


def _unwrap_if_expected(obj: Any, expected_type: type | None) -> Any:
    if expected_type is dict and isinstance(obj, list) and len(obj) == 1 and isinstance(obj[0], dict):
        return obj[0]
    return obj


def _matches_expected(obj: Any, expected_type: type | None) -> bool:
    if expected_type is None:
        return True
    return isinstance(obj, expected_type)


def extract_json_object(text: str, *, expected_type: type | None = None) -> Any:
    """Parse JSON from raw model output, tolerating prose, brackets, and ```json fences."""
    cleaned = (text or "").strip()
    if not cleaned:
        raise json.JSONDecodeError("Empty response", "", 0)

    # 1. Prefer fenced code blocks anywhere in the response (models often add prose before ```json).
    fenced_blocks = re.findall(r"```(?:json)?\s*([\s\S]*?)\s*```", cleaned, flags=re.IGNORECASE)
    for block in fenced_blocks:
        try:
            candidate = _unwrap_if_expected(json.loads(block.strip()), expected_type)
            if _matches_expected(candidate, expected_type):
                return candidate
        except json.JSONDecodeError:
            continue

    stripped = cleaned
    if stripped.startswith("```"):
        stripped = re.sub(r"^```(?:json)?\s*", "", stripped, flags=re.IGNORECASE)
        stripped = re.sub(r"\s*```$", "", stripped).strip()

    # 2. Direct parse of full text.
    try:
        candidate = _unwrap_if_expected(json.loads(stripped), expected_type)
        if _matches_expected(candidate, expected_type):
            return candidate
    except json.JSONDecodeError as initial_exc:
        pass_exc: json.JSONDecodeError | None = initial_exc
    else:
        pass_exc = None

    # 3. Scan for embedded JSON values; when expected_type is dict, prioritize '{' over '[...]' prose tags.
    decoder = json.JSONDecoder()
    openers = ("{",) if expected_type is dict else ("[",) if expected_type is list else ("{", "[")
    fallback_obj: Any = None
    has_fallback = False

    for target_ch in (openers if expected_type is None else (openers[0], "{[" if expected_type is not None else "")):
        if not target_ch:
            continue
        for idx, ch in enumerate(stripped):
            if ch not in target_ch:
                continue
            try:
                obj, _ = decoder.raw_decode(stripped, idx)
            except json.JSONDecodeError:
                continue
            unwrapped = _unwrap_if_expected(obj, expected_type)
            if _matches_expected(unwrapped, expected_type):
                return unwrapped
            if not has_fallback:
                fallback_obj = unwrapped
                has_fallback = True

    if has_fallback:
        return fallback_obj
    if pass_exc is not None:
        raise pass_exc
    return json.loads(stripped)


class ChatCompletionsClient:
    """Client for https://gpt.teamsoclo.site/v1/chat/completions."""

    def __init__(
        self,
        api_config: ApiConfig,
        api_key_provider: Callable[[], str],
        *,
        transport: TransportFn | None = None,
        max_json_retries: int = 2,
        max_transport_retries: int = 2,
        retry_backoff_seconds: float = 2.0,
    ):
        self.api_config = api_config
        self._api_key_provider = api_key_provider
        self._transport = transport or _default_transport
        self.max_json_retries = max(0, int(max_json_retries))
        self.max_transport_retries = max(0, int(max_transport_retries))
        self.retry_backoff_seconds = max(0.0, float(retry_backoff_seconds))
        self.call_count = 0
        self.usage_totals: dict[str, int] = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
        }

    def complete(
        self,
        *,
        model: str,
        messages: Sequence[Mapping[str, str]],
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> CompletionResult:
        if self.api_config.follow_redirects:
            raise ValueError("FOLLOW_REDIRECTS must remain False when sending Authorization headers.")
        api_key = self._api_key_provider()
        headers = build_chat_headers(api_key)
        payload = {
            "model": model,
            "messages": [dict(m) for m in messages],
            "max_tokens": self.api_config.max_tokens if max_tokens is None else max_tokens,
            "temperature": self.api_config.temperature if temperature is None else temperature,
        }

        retryable_statuses = {429, 502, 503, 504}
        status: int | None = None
        data: Any = None
        for attempt in range(self.max_transport_retries + 1):
            try:
                status, data = self._transport(
                    self.api_config.chat_completions_url,
                    headers,
                    payload,
                    self.api_config.timeout_seconds,
                    self.api_config.follow_redirects,
                )
                if int(status) in retryable_statuses and attempt < self.max_transport_retries:
                    if self.retry_backoff_seconds > 0:
                        time.sleep(self.retry_backoff_seconds * (attempt + 1))
                    continue
                break
            except LLMTimeoutError:
                if attempt >= self.max_transport_retries:
                    raise
                if self.retry_backoff_seconds > 0:
                    time.sleep(self.retry_backoff_seconds * (attempt + 1))
            except LLMHttpStatusError as exc:
                if exc.status_code not in retryable_statuses or attempt >= self.max_transport_retries:
                    raise
                if self.retry_backoff_seconds > 0:
                    time.sleep(self.retry_backoff_seconds * (attempt + 1))
        if isinstance(data, (bytes, bytearray)):
            data = json.loads(data.decode("utf-8"))
        elif isinstance(data, str):
            data = json.loads(data)

        if not 200 <= int(status) < 300:
            raise LLMClientError(f"Chat Completions returned HTTP {status}")
        if not isinstance(data, dict) or not isinstance(data.get("choices"), list) or not data["choices"]:
            raise LLMClientError("Chat Completions response missing choices[0].")

        choice = data["choices"][0]
        message = choice.get("message") if isinstance(choice, dict) else None
        if not isinstance(message, dict) or "content" not in message:
            raise LLMClientError("Chat Completions response missing choices[0].message.content.")

        content = message["content"]
        if content is None:
            content = ""
        finish_reason = choice.get("finish_reason")
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}

        self.call_count += 1
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            val = usage.get(key)
            if isinstance(val, int) and not isinstance(val, bool):
                self.usage_totals[key] += val

        return CompletionResult(
            content=str(content),
            finish_reason=finish_reason,
            usage=dict(usage),
            model=str(data.get("model") or model),
        )

    def complete_json(
        self,
        *,
        model: str,
        messages: Sequence[Mapping[str, str]],
        max_tokens: int | None = None,
        temperature: float | None = None,
        expected_type: type | None = None,
        validator: Callable[[Any], str | None] | None = None,
    ) -> tuple[Any, CompletionResult]:
        attempt_messages = [dict(m) for m in messages]
        attempt_max_tokens = self.api_config.max_tokens if max_tokens is None else max_tokens
        last_error_msg = ""
        last_result: CompletionResult | None = None

        for attempt in range(self.max_json_retries + 1):
            result = self.complete(
                model=model,
                messages=attempt_messages,
                max_tokens=attempt_max_tokens,
                temperature=temperature,
            )
            last_result = result
            try:
                parsed = extract_json_object(result.content, expected_type=expected_type)
                if expected_type is not None and not isinstance(parsed, expected_type):
                    raise InvalidModelJsonError(
                        f"Expected JSON {expected_type.__name__}, got {type(parsed).__name__}"
                    )
                if validator is not None:
                    validation_err = validator(parsed)
                    if validation_err:
                        raise InvalidModelJsonError(validation_err)
                return parsed, result
            except (json.JSONDecodeError, InvalidModelJsonError) as exc:
                last_error_msg = str(exc)
                if attempt >= self.max_json_retries:
                    break
                schema_hint = (
                    "a single JSON object {...}" if expected_type is dict
                    else "a JSON array [...]" if expected_type is list
                    else "valid JSON"
                )
                if result.finish_reason == "length":
                    attempt_max_tokens = min(16384, max(int(attempt_max_tokens or 4096), 4096) * 2)
                    attempt_messages = [
                        *[dict(m) for m in messages],
                        {
                            "role": "user",
                            "content": (
                                f"Your previous response was truncated due to length (finish_reason='length') "
                                f"before closing the JSON. Return a MORE CONCISE, complete and valid {schema_hint} "
                                "matching the requested schema, with no prose or markdown fences."
                            ),
                        },
                    ]
                else:
                    attempt_messages = [
                        *attempt_messages,
                        {"role": "assistant", "content": result.content or ""},
                        {
                            "role": "user",
                            "content": (
                                f"Your previous response was invalid ({last_error_msg}). "
                                f"Respond with ONLY {schema_hint} matching the requested schema, "
                                "with no prose, bracketed notes, or markdown fences."
                            ),
                        },
                    ]

        preview = (last_result.content if last_result else "")[:200]
        finish = last_result.finish_reason if last_result else None
        raise InvalidModelJsonError(
            f"Model response was not valid JSON (finish_reason={finish!r}, preview={preview!r}): {last_error_msg}"
        ) from None
