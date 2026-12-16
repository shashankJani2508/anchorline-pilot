"""Claude API wrapper: schema-validated JSON out, tokens and cost logged for every call."""
from __future__ import annotations

import json
from typing import Any

import anthropic
import jsonschema

from .. import db
from ..settings import get_settings
from ..util import log

# USD per 1M tokens (input, output)
PRICES = {
    "claude-opus-5-5": (4.00, 20.00),
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-opus-4-8": (5.00, 25.00),
}

_client: anthropic.Anthropic | None = None


class LLMError(RuntimeError):
    pass


def client() -> anthropic.Anthropic:
    global _client
    if _client is None:
        _client = anthropic.Anthropic(api_key=get_settings().anthropic_key or None, max_retries=3, timeout=300)
    return _client


def cost_usd(model: str, input_tokens: int, output_tokens: int, cache_read: int = 0, cache_write: int = 0) -> float:
    pin, pout = PRICES.get(model, (4.0, 20.0))
    return (input_tokens * pin + cache_write * pin * 1.25 + cache_read * pin * 0.1 + output_tokens * pout) / 1_000_000


def log_cost(model: str, purpose: str, usage: Any) -> float:
    it = int(getattr(usage, "input_tokens", 0) or 0)
    ot = int(getattr(usage, "output_tokens", 0) or 0)
    cr = int(getattr(usage, "cache_read_input_tokens", 0) or 0)
    cw = int(getattr(usage, "cache_creation_input_tokens", 0) or 0)
    usd = cost_usd(model, it, ot, cr, cw)
    db.execute(
        "INSERT INTO costs(ts,date_et,kind,model,purpose,input_tokens,output_tokens,usd) VALUES(?,?,?,?,?,?,?,?)",
        (db.iso(), db.today_et(), "llm", model, purpose, it + cr + cw, ot, usd),
    )
    return usd


def _strip_bounds(schema: Any) -> Any:
    """Structured outputs accept a subset of JSON Schema; bounds are re-checked locally afterwards."""
    if isinstance(schema, dict):
        return {k: _strip_bounds(v) for k, v in schema.items()
                if k not in ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "maxLength",
                             "minLength", "maxItems", "pattern")}
    if isinstance(schema, list):
        return [_strip_bounds(x) for x in schema]
    return schema


def call_json(*, model: str, system: str, user: str, schema: dict, purpose: str,
              effort: str = "medium", max_tokens: int = 16000) -> dict:
    """One Claude call returning JSON that validates against `schema`."""
    params: dict[str, Any] = dict(
        model=model,
        max_tokens=max_tokens,
        system=system,
        messages=[{"role": "user", "content": user}],
        output_config={"effort": effort, "format": {"type": "json_schema", "schema": _strip_bounds(schema)}},
    )
    c = client()
    resp = None
    if model.startswith("claude-opus-5") or model.startswith("claude-fable"):
        # server-side fallback model if a safety classifier declines the request
        try:
            resp = c.beta.messages.create(betas=["server-side-fallback-2026-07-01"], fallbacks="default", **params)
        except (TypeError, anthropic.BadRequestError) as e:
            log.info("fallbacks unavailable (%s); plain request", str(e)[:120])
            resp = None
    if resp is None:
        resp = c.messages.create(**params)
    used_model = getattr(resp, "model", model) or model
    log_cost(used_model if used_model in PRICES else model, purpose, resp.usage)
    if resp.stop_reason == "refusal":
        raise LLMError(f"model declined ({purpose})")
    if resp.stop_reason == "max_tokens":
        raise LLMError(f"output truncated ({purpose})")
    text = next((b.text for b in resp.content if getattr(b, "type", "") == "text"), "")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise LLMError(f"invalid JSON from model ({purpose}): {e}") from e
    jsonschema.validate(data, schema)
    return data
