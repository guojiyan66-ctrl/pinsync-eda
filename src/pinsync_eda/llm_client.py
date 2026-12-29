"""Zero-dependency multi-provider LLM client for PinSync-EDA (G5 & G6).

Supports three wire protocols using Python's standard library (`urllib.request`):
1. `openai_compat`: OpenAI, DeepSeek, Alibaba Qwen (DashScope), Zhipu GLM,
   Moonshot Kimi, MiniMax, SiliconFlow, OpenRouter, Ollama, vLLM, etc.
2. `gemini`: Google Gemini Generative Language REST API.
3. `anthropic`: Anthropic Claude Messages REST API.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import os
import re
import time
from typing import Any
import urllib.error
import urllib.request


@dataclass
class ProviderConfig:
    vendor: str
    protocol: str  # openai_compat | gemini | anthropic
    model: str
    base_url: str
    api_key_env: str
    temperature: float = 0.1
    max_tokens: int = 2048
    timeout_s: int = 90

    def resolve_api_key(self) -> str:
        return os.environ.get(self.api_key_env, "").strip()

    def to_safe_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["api_key_present"] = bool(self.resolve_api_key())
        return d


@dataclass
class LlmResponse:
    vendor: str
    model: str
    text: str
    parsed_json: dict[str, Any] | None
    latency_s: float
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def extract_json_object(text: str) -> dict[str, Any] | None:
    """Robustly extract the first valid JSON object from an LLM text response."""
    raw = text.strip()
    if not raw:
        return None
    # 1) Direct JSON
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    # 2) Fenced ```json ... ``` block
    for m in re.finditer(r"```(?:json)?\s*(\{.*?\})\s*```", raw, flags=re.DOTALL | re.IGNORECASE):
        try:
            obj = json.loads(m.group(1))
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue
    # 3) Balanced outer braces fallback
    start = raw.find("{")
    end = raw.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(raw[start : end + 1])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            return None
    return None


def _http_post_json(url: str, headers: dict[str, str], payload: dict[str, Any], timeout_s: int) -> dict[str, Any]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def call_llm(
    provider: ProviderConfig,
    *,
    system_prompt: str,
    user_prompt: str,
    api_key_override: str | None = None,
) -> LlmResponse:
    """Invoke a configured LLM provider and return structured response + telemetry."""
    api_key = (api_key_override or provider.resolve_api_key()).strip()
    if not api_key and "localhost" not in provider.base_url and "127.0.0.1" not in provider.base_url:
        return LlmResponse(
            vendor=provider.vendor,
            model=provider.model,
            text="",
            parsed_json=None,
            latency_s=0.0,
            error=f"Environment variable '{provider.api_key_env}' is not set.",
        )

    t0 = time.monotonic()
    try:
        proto = provider.protocol.lower()
        if proto == "openai_compat":
            url = provider.base_url.rstrip("/")
            if not url.endswith("/chat/completions"):
                url = url + "/chat/completions"
            headers = {"Content-Type": "application/json"}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
            payload = {
                "model": provider.model,
                "temperature": provider.temperature,
                "max_tokens": provider.max_tokens,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            }
            data = _http_post_json(url, headers, payload, provider.timeout_s)
            content = data["choices"][0]["message"]["content"]
            usage = data.get("usage") or {}
            pt = usage.get("prompt_tokens")
            ct = usage.get("completion_tokens")

        elif proto == "gemini":
            base = provider.base_url.rstrip("/")
            url = f"{base}/models/{provider.model}:generateContent?key={api_key}"
            headers = {"Content-Type": "application/json"}
            payload = {
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                "generationConfig": {
                    "temperature": provider.temperature,
                    "maxOutputTokens": provider.max_tokens,
                    "responseMimeType": "application/json",
                },
            }
            data = _http_post_json(url, headers, payload, provider.timeout_s)
            parts = data["candidates"][0]["content"]["parts"]
            content = "".join(str(p.get("text", "")) for p in parts)
            usage = data.get("usageMetadata") or {}
            pt = usage.get("promptTokenCount")
            ct = usage.get("candidatesTokenCount")

        elif proto == "anthropic":
            url = provider.base_url.rstrip("/")
            if not url.endswith("/messages"):
                url = url + "/messages"
            headers = {
                "Content-Type": "application/json",
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
            }
            payload = {
                "model": provider.model,
                "max_tokens": provider.max_tokens,
                "temperature": provider.temperature,
                "system": system_prompt,
                "messages": [{"role": "user", "content": user_prompt}],
            }
            data = _http_post_json(url, headers, payload, provider.timeout_s)
            blocks = data.get("content", [])
            content = "".join(str(b.get("text", "")) for b in blocks if b.get("type") == "text")
            usage = data.get("usage") or {}
            pt = usage.get("input_tokens")
            ct = usage.get("output_tokens")
        else:
            raise ValueError(f"Unsupported protocol '{provider.protocol}'")

        elapsed = round(time.monotonic() - t0, 2)
        return LlmResponse(
            vendor=provider.vendor,
            model=provider.model,
            text=content,
            parsed_json=extract_json_object(content),
            latency_s=elapsed,
            prompt_tokens=pt,
            completion_tokens=ct,
        )
    except (urllib.error.URLError, urllib.error.HTTPError, KeyError, IndexError, ValueError, TimeoutError) as exc:
        return LlmResponse(
            vendor=provider.vendor,
            model=provider.model,
            text="",
            parsed_json=None,
            latency_s=round(time.monotonic() - t0, 2),
            error=str(exc),
        )
