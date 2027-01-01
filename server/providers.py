"""Provider-neutral text generation adapters for Agent Bridge.

This module is an integration foundation. It does not replace the existing
Claude Code read-only responder until provider-specific tool execution and
repository confinement have equivalent security guarantees.
"""
from __future__ import annotations

import http.client
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from server.http_client import _NoRedirectHandler

# Redirects are refused, so a key never reaches another host.
_REMOTE = urllib.request.build_opener(_NoRedirectHandler())
_LOCAL = urllib.request.build_opener(_NoRedirectHandler(), urllib.request.ProxyHandler({}))


class ProviderError(RuntimeError):
    """Safe, user-facing provider failure (never includes request headers)."""


@dataclass(frozen=True)
class ProviderSpec:
    name: str
    default_model: str
    default_base_url: str
    api_key_env: str | None
    kind: str


PROVIDERS: dict[str, ProviderSpec] = {
    "gemini": ProviderSpec("gemini", "gemini-3.5-flash-lite", "https://generativelanguage.googleapis.com/v1beta", "GEMINI_API_KEY", "gemini"),
    "claude": ProviderSpec("claude", "claude-sonnet-5-6", "https://api.anthropic.com/v1", "ANTHROPIC_API_KEY", "anthropic"),
    "grok": ProviderSpec("grok", "grok-4.7", "https://api.x.ai/v1", "XAI_API_KEY", "openai"),
    "ollama": ProviderSpec("ollama", "qwen2.5:3b", "http://127.0.0.1:11434/v1", None, "openai"),
    "deepseek": ProviderSpec("deepseek", "deepseek-flash", "https://api.deepseek.com/v1", "DEEPSEEK_API_KEY", "openai"),
}


def available_providers(environ: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
    """List configured providers without returning credential values."""
    env = os.environ if environ is None else environ
    result = []
    for key, spec in PROVIDERS.items():
        configured = spec.api_key_env is None or bool(env.get(spec.api_key_env))
        result.append({"name": key, "model": spec.default_model, "configured": configured, "local": key == "ollama"})
    return result


def _validate_messages(messages: Sequence[Mapping[str, str]]) -> list[dict[str, str]]:
    if not isinstance(messages, Sequence) or isinstance(messages, (str, bytes)) or not messages:
        raise ProviderError("messages must be a non-empty sequence")
    clean = []
    for item in messages:
        if not isinstance(item, Mapping) or item.get("role") not in ("system", "user", "assistant") or not isinstance(item.get("content"), str):
            raise ProviderError("each message must have a supported role and string content")
        clean.append({"role": item["role"], "content": item["content"]})
    return clean


def _safe_url(base_url: str, provider: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(base_url)
        parsed.port  # raises ValueError when it is not a number
    except ValueError:
        raise ProviderError("invalid provider endpoint") from None
    if not re.fullmatch(r"[!-~]+", base_url) or "@" in parsed.netloc or "?" in base_url:
        raise ProviderError("invalid provider endpoint")
    if parsed.scheme != "https" and not (provider == "ollama" and parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost", "::1")):
        raise ProviderError("provider endpoint must use HTTPS (Ollama may use loopback HTTP)")
    if not parsed.hostname or parsed.fragment:
        raise ProviderError("invalid provider endpoint")
    return base_url.rstrip("/")


def _request_parts(provider: str, messages: list[dict[str, str]], model: str, api_key: str | None, base_url: str) -> tuple[str, dict[str, str], dict[str, Any]]:
    spec = PROVIDERS[provider]
    headers = {"Content-Type": "application/json"}
    if spec.kind == "gemini":
        system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
        contents = [{"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": m["content"]}]} for m in messages if m["role"] != "system"]
        body: dict[str, Any] = {"contents": contents, "generationConfig": {"temperature": 0.2}}
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        url = f"{base_url}/models/{urllib.parse.quote(model, safe='')}:generateContent"
        headers["x-goog-api-key"] = api_key or ""
        return url, headers, body
    if spec.kind == "anthropic":
        system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
        body = {"model": model, "max_tokens": 2048, "messages": [{"role": m["role"], "content": m["content"]} for m in messages if m["role"] != "system"]}
        if system:
            body["system"] = system
        headers.update({"x-api-key": api_key or "", "anthropic-version": "2023-06-01"})
        return f"{base_url}/messages", headers, body
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return f"{base_url}/chat/completions", headers, {"model": model, "messages": messages, "temperature": 0.2}


def _extract(provider: str, payload: Mapping[str, Any]) -> str:
    try:
        if provider == "gemini":
            parts = payload["candidates"][0]["content"]["parts"]
            answer = "".join(part.get("text", "") for part in parts if isinstance(part, dict))
        elif provider == "claude":
            answer = "".join(block.get("text", "") for block in payload["content"] if isinstance(block, dict) and block.get("type") == "text")
        else:
            answer = payload["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ProviderError("provider returned an unexpected response format") from exc
    if not isinstance(answer, str) or not answer.strip():
        raise ProviderError("provider returned an empty response")
    return answer.strip()


def complete(
    provider: str,
    messages: Sequence[Mapping[str, str]],
    *,
    model: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    timeout: float = 45.0,
    environ: Mapping[str, str] | None = None,
    opener: Any = None,
) -> str:
    """Generate text using Gemini, Claude, Grok, Ollama, or DeepSeek.

    Credentials are read from environment variables by default and are never
    written to disk or included in raised error messages. Only loopback HTTP
    is permitted for Ollama; all remote providers require HTTPS.
    """
    if provider not in PROVIDERS:
        raise ProviderError(f"unsupported provider: {provider}")
    if not isinstance(timeout, (int, float)) or not 0 < timeout <= 180:
        raise ProviderError("timeout must be between 0 and 180 seconds")
    env = os.environ if environ is None else environ
    spec = PROVIDERS[provider]
    secret = api_key if api_key is not None else (env.get(spec.api_key_env) if spec.api_key_env else None)
    if spec.api_key_env and not secret:
        raise ProviderError(f"missing credential; set {spec.api_key_env}")
    if secret and not re.fullmatch(r"[!-~]+", secret):
        raise ProviderError("the API key contains spaces, line breaks or other characters that do not belong in a key")
    endpoint = _safe_url(base_url or spec.default_base_url, provider)
    model_name = model or spec.default_model
    if not isinstance(model_name, str) or not model_name.strip():
        raise ProviderError("model must be a non-empty string")
    clean_messages = _validate_messages(messages)
    url, headers, body = _request_parts(provider, clean_messages, model_name, secret, endpoint)
    request = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
    send = opener or (_LOCAL if endpoint.startswith("http://") else _REMOTE).open
    try:
        with send(request, timeout=timeout) as response:
            raw = response.read(4 * 1024 * 1024 + 1)
        if len(raw) > 4 * 1024 * 1024:
            raise ProviderError("provider response exceeded the 4 MiB limit")
        payload = json.loads(raw.decode("utf-8"))
    except ProviderError:
        raise
    except urllib.error.HTTPError as exc:
        # Do not include provider response bodies: they may echo request data.
        exc.close()
        raise ProviderError(f"{provider} request failed with HTTP {exc.code}") from None
    except (http.client.HTTPException, OSError) as exc:
        raise ProviderError(f"{provider} connection failed ({type(exc).__name__})") from None
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ProviderError(f"{provider} returned invalid JSON") from None
    return _extract(provider, payload)
