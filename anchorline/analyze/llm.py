"""LLM wrapper (Google Gemini API, free tier): schema-validated JSON out, tokens and cost logged for every call.

Several API keys can be configured (GEMINI_API_KEYS, comma-separated). On a rate limit (429) or
server error the call moves to the next key; a key that is rejected as invalid is dropped.
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any

import jsonschema
import requests

from .. import db
from ..settings import get_settings
from ..util import log

API = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

# USD per 1M tokens (input, output). Free tier = $0; set GEMINI_PRICE_IN/OUT env vars if on a paid tier.
FREE_TIER = (0.0, 0.0)


class LLMError(RuntimeError):
    pass


_lock = threading.Lock()
_key_idx = 0
_bad_keys: set[str] = set()


def _keys() -> list[str]:
    ks = [k.strip() for k in get_settings().gemini_keys if k.strip()]
    return [k for k in ks if k not in _bad_keys]


def _prices() -> tuple[float, float]:
    import os
    try:
        return float(os.getenv("GEMINI_PRICE_IN", "0")), float(os.getenv("GEMINI_PRICE_OUT", "0"))
    except ValueError:
        return FREE_TIER


def cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    pin, pout = _prices()
    return (input_tokens * pin + output_tokens * pout) / 1_000_000


def log_cost(model: str, purpose: str, usage: dict) -> float:
    it = int(usage.get("promptTokenCount", 0) or 0)
    ot = int(usage.get("candidatesTokenCount", 0) or 0) + int(usage.get("thoughtsTokenCount", 0) or 0)
    usd = cost_usd(model, it, ot)
    db.execute(
        "INSERT INTO costs(ts,date_et,kind,model,purpose,input_tokens,output_tokens,usd) VALUES(?,?,?,?,?,?,?,?)",
        (db.iso(), db.today_et(), "llm", model, purpose, it, ot, usd),
    )
    return usd


_ALLOWED = {"type", "properties", "required", "items", "enum", "description", "additionalProperties", "anyOf",
            "format", "nullable"}


def _clean_schema(schema: Any) -> Any:
    """Keep the JSON-Schema subset the API accepts; bounds are re-checked locally afterwards."""
    if isinstance(schema, dict):
        out = {}
        for k, v in schema.items():
            if k == "properties" and isinstance(v, dict):
                out[k] = {pk: _clean_schema(pv) for pk, pv in v.items()}
            elif k in _ALLOWED:
                out[k] = _clean_schema(v)
            elif k == "const":
                out["enum"] = [v]
        return out
    if isinstance(schema, list):
        return [_clean_schema(x) for x in schema]
    return schema


def _post(model: str, body: dict) -> dict:
    global _key_idx
    keys = _keys()
    if not keys:
        raise LLMError("no valid GEMINI_API_KEYS configured")
    last = ""
    attempts = max(4, len(keys) * 2)
    for attempt in range(attempts):
        keys = _keys()
        if not keys:
            break
        with _lock:
            key = keys[_key_idx % len(keys)]
            _key_idx += 1
        try:
            r = requests.post(API.format(model=model), json=body, timeout=180,
                              headers={"x-goog-api-key": key, "Content-Type": "application/json"})
        except requests.RequestException as e:
            last = str(e)
            time.sleep(min(30, 2 ** attempt))
            continue
        if r.status_code == 200:
            return r.json()
        last = f"HTTP {r.status_code}: {r.text[:300]}"
        if r.status_code in (401, 403) or "API_KEY_INVALID" in r.text or "ACCESS_TOKEN_TYPE_UNSUPPORTED" in r.text:
            log.warning("Gemini key ...%s rejected; dropping it", key[-4:])
            _bad_keys.add(key)
            continue
        if r.status_code == 429 or r.status_code >= 500:
            log.info("Gemini %s on key ...%s; rotating", r.status_code, key[-4:])
            time.sleep(min(30, 2 + 2 ** attempt))
            continue
        raise LLMError(last)  # 400 etc.: not retryable
    raise LLMError(f"Gemini call failed after retries: {last}")


def _text(resp: dict) -> str:
    cands = resp.get("candidates") or []
    if not cands:
        fb = resp.get("promptFeedback", {})
        raise LLMError(f"no candidates (blocked? {fb})")
    c = cands[0]
    if c.get("finishReason") in ("SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "RECITATION"):
        raise LLMError(f"response blocked: {c.get('finishReason')}")
    if c.get("finishReason") == "MAX_TOKENS":
        raise LLMError("output truncated (MAX_TOKENS)")
    parts = (c.get("content") or {}).get("parts") or []
    texts = [p["text"] for p in parts if "text" in p and not p.get("thought")]
    return "".join(texts).strip()


def call_json(*, model: str, system: str, user: str, schema: dict, purpose: str,
              effort: str = "medium", max_tokens: int = 16000) -> dict:
    """One model call returning JSON that validates against `schema` (one repair retry on invalid output)."""
    gen: dict[str, Any] = {
        "responseMimeType": "application/json",
        "responseJsonSchema": _clean_schema(schema),
        "maxOutputTokens": max(4096, max_tokens),
    }
    if effort == "low":
        gen["temperature"] = 0.2
    body = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": user}]}],
        "generationConfig": gen,
    }
    err = None
    for attempt in range(2):
        try:
            resp = _post(model, body)
        except LLMError as e:
            if "responseJsonSchema" in str(e) and "responseJsonSchema" in gen:
                # older model without JSON-schema support: ask for JSON and validate locally
                gen.pop("responseJsonSchema")
                body["systemInstruction"]["parts"][0]["text"] = system + "\n\nReturn ONLY JSON matching this schema:\n" + \
                    json.dumps(_clean_schema(schema))
                continue
            raise
        log_cost(model, purpose, resp.get("usageMetadata") or {})
        text = _text(resp)
        if text.startswith("```"):
            text = text.strip("`").removeprefix("json").strip()
        try:
            data = json.loads(text)
            jsonschema.validate(data, schema)
            return data
        except (json.JSONDecodeError, jsonschema.ValidationError) as e:
            err = e
            log.warning("invalid JSON from model (%s), attempt %d: %s", purpose, attempt + 1, str(e)[:200])
    raise LLMError(f"invalid JSON from model ({purpose}): {err}")
