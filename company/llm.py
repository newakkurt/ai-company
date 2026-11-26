"""Gemini Flash-Lite provider with bounded retries and secret-safe errors."""
import json
import os
import re
import time
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from company import usage


DEFAULT_MAX_OUTPUT_TOKENS = 2048   # analysis reports
GEMINI_MAX_OUTPUT_TOKENS = 65536   # upper bound accepted for Gemini Flash-class models
GROQ_MAX_OUTPUT_TOKENS = 2048      # default output cap; TPM overflow is handled by bounded backoff


def normalize_api_key(value: object) -> str:
    """Trim whitespace and accidental matching quotes around copied provider secrets."""
    key = str(value or "").strip()
    if len(key) >= 2 and key[0] == key[-1] and key[0] in {"'", '"'}:
        key = key[1:-1].strip()
    return key


def clamp_max_tokens(requested, ceiling: int) -> int:
    """Return a safe output-token budget: default when unset, never above the provider ceiling."""
    if requested is None:
        return min(DEFAULT_MAX_OUTPUT_TOKENS, ceiling)
    return max(1, min(int(requested), ceiling))


class GeminiAPIError(RuntimeError):
    """Safe provider error containing an HTTP status, never an API key."""


class GeminiProvider:
    """Google Gemini API provider. The API key is read only from the environment."""

    DEFAULT_MODEL = "gemini-3.5-flash-lite"
    RETRYABLE_STATUS = {429, 500, 502, 503, 504}
    RETRY_DELAYS = (5, 15)
    MAX_RETRY_AFTER_SECONDS = 90
    supports_search = True

    def __init__(self, api_key=None, model=None, timeout=45):
        self.api_key = normalize_api_key(api_key if api_key is not None else os.getenv("GEMINI_API_KEY", ""))
        self.model = model or os.getenv("AI_COMPANY_GEMINI_MODEL", self.DEFAULT_MODEL)
        self.timeout = timeout

    @staticmethod
    def _format_sources(candidate: dict) -> str:
        """Render Google Search grounding sources with the access date (constitution: cite sources)."""
        chunks = (candidate.get("groundingMetadata") or {}).get("groundingChunks") or []
        seen, lines = set(), []
        for chunk in chunks:
            web = chunk.get("web") or {}
            uri = str(web.get("uri") or "").strip()
            if not uri or uri in seen:
                continue
            seen.add(uri)
            title = " ".join(str(web.get("title") or uri).split())[:100]
            lines.append(f"- {title}: {uri}")
            if len(lines) >= 8:
                break
        if not lines:
            return ""
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        return f"\n\nKaynaklar (Google Search grounding, erişim {today}):\n" + "\n".join(lines)

    def generate(self, system_prompt: str, user_prompt: str, use_search: bool = False,
                 max_tokens: int | None = None) -> str:
        if not self.api_key:
            raise RuntimeError("GEMINI_API_KEY is not configured")

        endpoint = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.model}:generateContent"
        )
        payload = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {"maxOutputTokens": clamp_max_tokens(max_tokens, GEMINI_MAX_OUTPUT_TOKENS)},
        }
        if use_search:
            payload["tools"] = [{"google_search": {}}]
        body = json.dumps(payload).encode("utf-8")

        for attempt in range(3):
            request = Request(
                endpoint,
                data=body,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "x-goog-api-key": self.api_key,
                },
                method="POST",
            )
            try:
                with urlopen(request, timeout=self.timeout) as response:
                    data = json.loads(response.read().decode("utf-8"))
                break
            except HTTPError as exc:
                status = int(exc.code)
                raw_error = exc.read(8192)
                try:
                    error_payload = json.loads(raw_error.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    error_payload = {}
                error_data = error_payload.get("error") or {}
                safe_message = " ".join(str(error_data.get("message") or "").split())[:180]
                safe_description = " ".join(
                    str(error_data.get("description") or error_payload.get("description") or "").split()
                )[:180]
                provider_status = str(error_data.get("status") or "")[:40]
                detail_types = []
                quota_ids = []
                for detail in error_data.get("details") or []:
                    detail_type = str(detail.get("@type") or "").rsplit(".", 1)[-1]
                    if detail_type and detail_type not in detail_types:
                        detail_types.append(detail_type[:40])
                    quota_failure = detail.get("quotaFailure") or {}
                    for violation in quota_failure.get("violations") or []:
                        quota_id = violation.get("quotaId") or violation.get("quotaMetric")
                        if quota_id and quota_id not in quota_ids:
                            quota_ids.append(str(quota_id)[:100])
                retry_after = (exc.headers or {}).get("Retry-After", "")

                # A 429 may be a per-minute or per-day quota. Do not burn more
                # requests with blind retries; retry only when Google gives a hint.
                if status == 429 and retry_after and attempt < 2:
                    try:
                        delay = max(int(retry_after), 1)
                    except (TypeError, ValueError):
                        delay = 60
                    # Long quota waits would outlive the task lease and let another
                    # worker re-claim the task; fail fast so the Groq fallback can run.
                    if delay <= self.MAX_RETRY_AFTER_SECONDS:
                        time.sleep(delay)
                        continue
                if status in {500, 502, 503, 504} and attempt < 2:
                    time.sleep(self.RETRY_DELAYS[attempt])
                    continue

                summary = f"Gemini API returned HTTP {status}"
                if provider_status:
                    summary += "; provider_status=" + provider_status
                if quota_ids:
                    summary += "; quota=" + ",".join(quota_ids)
                if detail_types:
                    summary += "; details=" + ",".join(detail_types)
                if safe_description:
                    summary += "; description=" + safe_description
                elif safe_message:
                    summary += "; " + safe_message
                if status == 429:
                    summary += "; check Google AI Studio Usage and Rate Limits"
                else:
                    summary += "; check key access, model, and quota"
                raise GeminiAPIError(summary) from exc
            except (URLError, TimeoutError) as exc:
                if attempt < 2:
                    time.sleep(self.RETRY_DELAYS[attempt])
                    continue
                raise GeminiAPIError(
                    f"Gemini API network request failed ({type(exc).__name__})."
                ) from exc
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise GeminiAPIError("Gemini API returned an invalid JSON response.") from exc
        else:
            raise GeminiAPIError("Gemini API request attempts were exhausted.")

        usage.add_from_gemini(self.model, data)
        candidates = data.get("candidates") or []
        parts = (candidates[0].get("content") or {}).get("parts") or [] if candidates else []
        content = "\n".join(part.get("text", "") for part in parts).strip()
        if not content:
            raise GeminiAPIError("Gemini API returned an empty response.")
        if use_search and candidates:
            content += self._format_sources(candidates[0])
        return content


class GroqAPIError(RuntimeError):
    """Safe Groq provider error that never contains an API key."""


class GroqProvider:
    """OpenAI-compatible Groq provider, enabled only when GROQ_API_KEY is configured."""

    DEFAULT_MODEL = "openai/gpt-oss-20b"
    ENDPOINT = "https://api.groq.com/openai/v1/chat/completions"

    def __init__(self, api_key=None, model=None, timeout=45):
        self.api_key = normalize_api_key(api_key if api_key is not None else os.getenv("GROQ_API_KEY", ""))
        self.model = model or os.getenv("GROQ_MODEL", self.DEFAULT_MODEL)
        self.timeout = timeout

    supports_search = False

    # gpt-oss models sometimes emit a phantom tool call when a prompt says "research the web";
    # Groq then rejects the whole request with HTTP 400. State plainly that no tools exist.
    NO_TOOLS_NOTE = (
        "No tools, browsing or function calls are available in this conversation. "
        "Never emit a tool call; answer in plain text only and state clearly what you "
        "could not verify."
    )

    def generate(self, system_prompt: str, user_prompt: str, use_search: bool = False,
                 max_tokens: int | None = None) -> str:
        # use_search is accepted for interface parity; Groq has no grounding tool.
        if not self.api_key:
            raise RuntimeError("GROQ_API_KEY is not configured")
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt + "\n\n" + self.NO_TOOLS_NOTE},
                {"role": "user", "content": user_prompt},
            ],
            "max_tokens": clamp_max_tokens(max_tokens, GROQ_MAX_OUTPUT_TOKENS),
            "temperature": 0.2,
        }
        body = json.dumps(payload).encode("utf-8")
        for attempt in range(3):
            request = Request(
                self.ENDPOINT,
                data=body,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "User-Agent": "AICompanyWorker/1.0",
                    "Authorization": "Bearer " + self.api_key,
                },
                method="POST",
            )
            try:
                with urlopen(request, timeout=self.timeout) as response:
                    data = json.loads(response.read().decode("utf-8"))
                break
            except HTTPError as exc:
                raw_body = exc.read(2048).decode("utf-8", errors="replace").strip()
                detail = ""
                try:
                    error_body = json.loads(raw_body)
                    error_object = error_body.get("error") if isinstance(error_body, dict) else None
                    if isinstance(error_object, dict):
                        detail = str(error_object.get("message") or error_object.get("type") or "")
                    elif isinstance(error_object, str):
                        detail = error_object
                except (ValueError, TypeError, AttributeError):
                    detail = raw_body
                detail = re.sub(r"(?i)bearer\s+[A-Za-z0-9._~-]+", "Bearer [redacted]", detail)
                detail = re.sub(r"(?i)(api[_ -]?key\s*[:=]\s*)[^\s,;]+", r"\1[redacted]", detail)
                detail = re.sub(r"gsk_[A-Za-z0-9_-]{12,}", "[redacted]", detail)
                detail = re.sub(r"\s+", " ", detail).strip()
                status = int(exc.code)
                retry_after = (exc.headers or {}).get("Retry-After", "")
                is_tpm_limit = any(
                    marker in detail.lower()
                    for marker in ("tokens per minute", "requests per minute", "rate limit reached")
                )
                if status == 413 and is_tpm_limit and attempt < 2:
                    # A request larger than the TPM budget will not succeed unchanged.
                    # Reduce the user context progressively while preserving its beginning
                    # (task instructions) and ending (latest specialist context).
                    current = payload["messages"][1]["content"]
                    target = max(4000, int(len(current) * 0.65))
                    if len(current) > target + 500:
                        head = int(target * 0.65)
                        tail = target - head
                        payload["messages"][1]["content"] = (
                            current[:head].rstrip()
                            + "\n\n[Middle context excerpt omitted to fit provider TPM budget]\n\n"
                            + current[-tail:].lstrip()
                        )
                        body = json.dumps(payload).encode("utf-8")
                        print(
                            "agent_worker: Groq TPM 413; reducing user context and retrying "
                            f"(attempt={attempt + 1}/3, chars={len(current)}->{len(payload['messages'][1]['content'])})",
                            flush=True,
                        )
                        continue
                if status in {413, 429} and attempt < 2 and (retry_after or is_tpm_limit):
                    delay = 60
                    if retry_after:
                        try:
                            delay = max(1, min(int(float(retry_after)), 90))
                        except (TypeError, ValueError):
                            delay = 60
                    else:
                        match = re.search(r"try again in\s+(\d+(?:\.\d+)?)\s*s", detail, re.I)
                        if match:
                            delay = max(1, min(int(float(match.group(1)) + 1), 90))
                    print(
                        f"agent_worker: Groq TPM/rate limit reached; retrying after {delay}s "
                        f"(attempt={attempt + 1}/3)",
                        flush=True,
                    )
                    time.sleep(delay)
                    continue
                if status == 400 and attempt < 2 and "tool choice is none" in detail.lower():
                    # Sampling quirk, not a bad request: bounded retry (max 2 extra attempts).
                    print(
                        "agent_worker: Groq phantom tool call rejected; retrying "
                        f"(attempt={attempt + 1}/3)",
                        flush=True,
                    )
                    continue
                if not detail:
                    content_type = (exc.headers.get("Content-Type", "") if exc.headers else "")[:80]
                    detail = f"reason={str(exc.reason)[:80]}; content_type={content_type}"
                suffix = f"; provider_message={detail[:180]}" if detail else ""
                raise GroqAPIError(f"Groq API returned HTTP {status}{suffix}") from exc
            except (URLError, TimeoutError) as exc:
                raise GroqAPIError(
                    f"Groq API network request failed ({type(exc).__name__})."
                ) from exc
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise GroqAPIError("Groq API returned an invalid JSON response.") from exc
        else:
            raise GroqAPIError("Groq API retry attempts were exhausted.")

        usage.add_from_groq(self.model, data)
        choices = data.get("choices") or []
        message = (choices[0].get("message") or {}) if choices else {}
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            raise GroqAPIError("Groq API returned an empty response.")
        return content.strip()


class FallbackProvider:
    """Use Groq only when Gemini is temporarily unavailable or quota-limited."""

    supports_search = True

    def __init__(self, primary, fallback):
        self.primary = primary
        self.fallback = fallback

    def generate(self, system_prompt: str, user_prompt: str, use_search: bool = False,
                 max_tokens: int | None = None) -> str:
        # Only forward optional arguments that were actually requested, so providers
        # that predate them keep working.
        extra = {"max_tokens": max_tokens} if max_tokens is not None else {}
        try:
            if use_search:
                return self.primary.generate(system_prompt, user_prompt, use_search=True, **extra)
            return self.primary.generate(system_prompt, user_prompt, **extra)
        except GeminiAPIError as exc:
            message = str(exc)
            retryable = any(
                marker in message
                for marker in ("HTTP 429", "HTTP 500", "HTTP 502", "HTTP 503", "HTTP 504")
            )
            if not retryable:
                raise
            print(
                "agent_worker: Gemini unavailable; using configured Groq fallback",
                flush=True,
            )
            if use_search:
                # Groq has no live search. Never let a fallback invent sourced
                # companies, contacts, prices or current facts.
                safe_system = (
                    system_prompt
                    + "\n\nSEARCH LIMITATION: You do not have web search or live browsing. "
                    "Do not invent real companies, people, contact details, URLs, prices, dates, "
                    "statistics or citations. Clearly label all output SEARCH_REQUIRED / UNVERIFIED."
                )
                safe_user = (
                    user_prompt
                    + "\n\nBecause live search is unavailable, do not claim that research "
                    "was completed. Produce only reusable search queries, qualification criteria, "
                    "a source-validation checklist and draft templates with placeholders. "
                    "List the exact evidence a human must verify before outreach."
                )
                result = self.fallback.generate(safe_system, safe_user, **extra)
                return "[SEARCH FALLBACK — UNVERIFIED; NO WEB SEARCH WAS PERFORMED]\n" + result
            return self.fallback.generate(system_prompt, user_prompt, **extra)


def _get_cloud_provider():
    """Select an explicit cloud provider when configured; otherwise use Gemini with Groq fallback."""
    gemini_key = normalize_api_key(os.getenv("GEMINI_API_KEY", ""))
    groq_key = normalize_api_key(os.getenv("GROQ_API_KEY", ""))
    selected = os.getenv("AI_COMPANY_PROVIDER", "").strip().lower()

    if selected == "groq":
        return GroqProvider(api_key=groq_key) if groq_key else None
    if selected == "gemini":
        return GeminiProvider(api_key=gemini_key) if gemini_key else None
    if selected not in {"", "auto"}:
        raise ValueError("AI_COMPANY_PROVIDER must be one of: auto, gemini, groq")

    gemini = GeminiProvider(api_key=gemini_key) if gemini_key else None
    groq = GroqProvider(api_key=groq_key) if groq_key else None
    if gemini and groq:
        return FallbackProvider(gemini, groq)
    if gemini:
        return gemini
    if groq:
        return groq
    return None


def get_provider():
    """Return the model provider.

    Default (hosted, unchanged): Gemini with optional Groq fallback.
    Tiered mode (AI_COMPANY_ROUTING=tiered, or any AI_COMPANY_LOCAL_*_URL set): local-first
    routing with privacy gating, see company/harness/routing.py.
    """
    cloud = _get_cloud_provider()
    tiered = os.getenv("AI_COMPANY_ROUTING", "").strip().lower() == "tiered" or any(
        os.getenv(name) for name in ("AI_COMPANY_LOCAL_SMALL_URL", "AI_COMPANY_LOCAL_LARGE_URL"))
    if tiered:
        from .harness.routing import Tier, TieredProvider, build_local_providers
        local = build_local_providers()
        allow_cloud = os.getenv("AI_COMPANY_ALLOW_CLOUD", "true").strip().lower() in {"1", "true", "yes", "on"}
        return TieredProvider(local[Tier.SMALL_LOCAL], local[Tier.LARGE_LOCAL], cloud, allow_cloud)
    return cloud or GeminiProvider()