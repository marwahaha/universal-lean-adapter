#!/usr/bin/env python3
"""OpenAI-compatible LLM API client reading gitignored secrets.json (OpenMath / nrp.ai)."""
import email.utils
import http.client
import json
import os
import random
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
DEFAULT_SECRETS = REPO / "secrets.json"

# HTTP statuses worth retrying (rate limits, timeouts, server errors). Other 4xx fail immediately.
RETRYABLE_HTTP = {408, 409, 425, 429}
RATE_LIMIT_BACKOFF_CAP_S = 300.0
NETWORK_BACKOFF_CAP_S = 60.0
MAX_READ_TIMEOUTS = 2   # a reply slower than timeout_s twice will not be faster a third time


class LLMError(RuntimeError):
    """LLM call failed; `retryable` is False for non-retryable HTTP 4xx (bad request, auth, ...)."""

    def __init__(self, msg: str, *, retryable: bool = True, status: int | None = None):
        super().__init__(msg)
        self.retryable = retryable
        self.status = status


def _retry_after_s(headers) -> float | None:
    """Parse a Retry-After header (delta-seconds or HTTP-date)."""
    val = headers.get("Retry-After") if headers is not None else None
    if not val:
        return None
    val = str(val).strip()
    try:
        return max(0.0, float(val))
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(val)
        return max(0.0, dt.timestamp() - time.time())
    except (TypeError, ValueError, IndexError, OverflowError):
        return None


@dataclass
class EndpointConfig:
    profile: str
    base_url: str
    api_key: str
    model: str
    temperature: float = 0.2
    max_tokens: int = 4096
    timeout_s: float = 180.0
    price_per_1m_prompt: float = 0.0
    price_per_1m_completion: float = 0.0
    # "low" / "medium" / "high" / ...: how much a reasoning model thinks before answering (sent as
    # `reasoning_effort`; accepted values depend on the model). None = the provider's default.
    reasoning_effort: str | None = None
    # Other provider-specific request fields, merged into the request as-is.
    extra_body: dict = field(default_factory=dict)


def _is_timeout(exc: BaseException) -> bool:
    """A read/connect timeout (socket.timeout is TimeoutError; urllib may wrap it in URLError)."""
    return isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError)


def _normalize_url(base_url: str) -> str:
    url = base_url.rstrip("/")
    if url.endswith("/chat/completions"):
        return url
    if url.endswith("/v1"):
        return f"{url}/chat/completions"
    return f"{url}/v1/chat/completions"


def load_endpoint(secrets_path: Path | None, profile: str) -> EndpointConfig:
    """Load an endpoint profile ('fixer', 'rule_gen', 'openmath', 'nrp', etc.) from secrets.json."""
    path = secrets_path or DEFAULT_SECRETS
    if not path.is_file():
        raise FileNotFoundError(
            f"Secrets file not found: {path}. Copy secrets.example.json to secrets.json and fill in your API keys."
        )
    raw = json.loads(path.read_text(encoding="utf-8"))
    if profile in raw and isinstance(raw[profile], dict):
        cfg = raw[profile]
    elif "api_key" in raw and "base_url" in raw:
        cfg = raw
    else:
        raise KeyError(f"Profile {profile!r} not found in {path} (keys: {sorted(raw)})")

    api_key = cfg.get("api_key") or os.environ.get(cfg.get("api_key_env", ""), "")
    if not api_key or "REPLACE_WITH" in api_key:
        raise ValueError(f"Invalid or placeholder api_key for profile {profile!r} in {path}")
    return EndpointConfig(
        profile=profile,
        base_url=cfg["base_url"],
        api_key=api_key,
        model=cfg["model"],
        temperature=float(cfg.get("temperature", 0.2)),
        max_tokens=int(cfg.get("max_tokens", 4096)),
        timeout_s=float(cfg.get("timeout_s", 180.0)),
        price_per_1m_prompt=float(cfg.get("price_per_1m_prompt", 0.0)),
        price_per_1m_completion=float(cfg.get("price_per_1m_completion", 0.0)),
        reasoning_effort=cfg.get("reasoning_effort") or None,
        extra_body=dict(cfg.get("extra_body") or {}),
    )


class LLMClient:
    """Thin OpenAI-compatible chat completions client with token, latency, and cost tracking."""

    def __init__(self, config: EndpointConfig, *, max_retries: int = 6, sleep_fn=time.sleep):
        self.config = config
        self.url = _normalize_url(config.base_url)
        self.max_retries = max(1, max_retries)
        self._sleep = sleep_fn

    def _check_redirect(self, final_url: str) -> None:
        """A redirected POST arrives as a GET elsewhere (often a docs page or a firewall 403): fail clearly."""
        if isinstance(final_url, str) and final_url.startswith("http") and final_url != self.url:
            raise LLMError(f"profile {self.config.profile!r}: {self.url} redirects to {final_url}; "
                           f"base_url in secrets.json is outdated, set it to the provider's current API address",
                           retryable=False)

    def chat(self, messages: list[dict], *, temperature: float | None = None,
             max_tokens: int | None = None) -> dict:
        """POST a chat completion. Raises LLMError after retries or on a non-retryable HTTP 4xx."""
        req = {
            "model": self.config.model,
            "messages": messages,
            "temperature": self.config.temperature if temperature is None else temperature,
            "max_tokens": self.config.max_tokens if max_tokens is None else max_tokens,
        }
        if self.config.reasoning_effort:
            req["reasoning_effort"] = self.config.reasoning_effort
        req.update(self.config.extra_body)
        payload = json.dumps(req).encode("utf-8")

        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.config.api_key}",
            "User-Agent": "universal-lean-adapter/1.0",   # bare Python-urllib is blocked by some firewalls
        }
        last_err: Exception | None = None
        timeouts = 0
        t0 = time.monotonic()
        for attempt in range(self.max_retries):
            req = urllib.request.Request(self.url, data=payload, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=self.config.timeout_s) as resp:
                    self._check_redirect(getattr(resp, "geturl", lambda: self.url)())
                    raw = resp.read()
                body = json.loads(raw.decode("utf-8"))
                if not isinstance(body, dict):
                    raise ValueError("LLM response is not a JSON object")
                break
            except urllib.error.HTTPError as exc:
                self._check_redirect(getattr(exc, "url", None) or self.url)
                try:
                    detail = exc.read().decode("utf-8", errors="replace")[:500]
                except Exception:
                    detail = ""
                if exc.code not in RETRYABLE_HTTP and exc.code < 500:
                    raise LLMError(f"LLM API error HTTP {exc.code}: {detail}", retryable=False,
                                   status=exc.code) from exc
                last_err = exc
                delay = _retry_after_s(exc.headers)
                if delay is None:
                    delay = min(RATE_LIMIT_BACKOFF_CAP_S, 5.0 * (2 ** attempt))
                delay = min(delay, RATE_LIMIT_BACKOFF_CAP_S)
            except (urllib.error.URLError, http.client.HTTPException, ConnectionError, TimeoutError,
                    OSError, ValueError) as exc:
                # URLError, RemoteDisconnected, IncompleteRead, ConnectionResetError, socket timeouts,
                # truncated/invalid JSON bodies (json.JSONDecodeError / UnicodeDecodeError are ValueErrors).
                last_err = exc
                if _is_timeout(exc):
                    timeouts += 1
                    if timeouts >= MAX_READ_TIMEOUTS:
                        raise LLMError(f"LLM API timed out {timeouts} times (timeout_s={self.config.timeout_s:g}); "
                                       f"the reply takes longer than that: raise timeout_s, lower max_tokens or use "
                                       f"a faster model", retryable=False) from exc
                delay = min(NETWORK_BACKOFF_CAP_S, 2.0 * (2 ** attempt))
            if attempt < self.max_retries - 1:
                self._sleep(delay + random.uniform(0, 0.25 * delay))
        else:
            status = getattr(last_err, "code", None)
            raise LLMError(f"LLM API failed after {self.max_retries} attempts: {last_err!r}", status=status)

        latency_s = round(time.monotonic() - t0, 3)
        choices = body.get("choices") or []
        content = ""
        finish_reason = None
        if choices:
            msg = choices[0].get("message") or {}
            content = msg.get("content") or ""
            # "length" = cut off at max_tokens (a reasoning model may spend them all thinking)
            finish_reason = choices[0].get("finish_reason")
        usage = body.get("usage") or {}
        pt = int(usage.get("prompt_tokens", 0))
        ct = int(usage.get("completion_tokens", 0))
        tt = int(usage.get("total_tokens", pt + ct))
        cost = round(
            (pt * self.config.price_per_1m_prompt + ct * self.config.price_per_1m_completion) / 1_000_000.0,
            8,
        )
        return {
            "content": content,
            "prompt_tokens": pt,
            "completion_tokens": ct,
            "total_tokens": tt,
            "cost_usd": cost,
            "latency_s": latency_s,
            "finish_reason": finish_reason,
            "model": self.config.model,
            "profile": self.config.profile,
        }


_THINK_RE = re.compile(r"<think>.*?(?:</think>|\Z)", re.S)


def strip_thinking(text: str) -> str:
    """Drop <think>...</think> reasoning that some models put inline in the reply (an unclosed one
    runs to the end: the reply was cut off while thinking)."""
    return _THINK_RE.sub("", text or "")


def extract_lean_code(text: str) -> str:
    """Extract Lean source from fenced code blocks, or return stripped text."""
    text = strip_thinking(text)
    blocks = re.findall(r"```(?:lean4?|lean)?\s*\n(.*?)```", text, re.S)
    if blocks:
        return max(blocks, key=len).rstrip() + "\n"
    return text.strip() + ("\n" if text.strip() else "")


def extract_json_payload(text: str) -> dict:
    """Extract a JSON object from raw or markdown-fenced LLM output."""
    text = strip_thinking(text)
    fenced = re.findall(r"```(?:json)?\s*\n(.*?)```", text, re.S)
    for cand in [*fenced, text]:
        cand = cand.strip()
        if not cand:
            continue
        try:
            obj = json.loads(cand)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            start, end = cand.find("{"), cand.rfind("}")
            if start >= 0 and end > start:
                try:
                    obj = json.loads(cand[start:end + 1])
                    if isinstance(obj, dict):
                        return obj
                except json.JSONDecodeError:
                    pass
    raise ValueError("Could not parse JSON object from LLM response")
