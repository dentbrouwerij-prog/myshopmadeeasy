from __future__ import annotations

import json
from typing import Any, Dict, List

import requests


_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "category_id": {"type": "string"},
        "confidence": {"type": "number"},
        "reason": {"type": "string"},
    },
    "required": ["category_id", "confidence", "reason"],
    "additionalProperties": False,
}

_SYSTEM_PROMPT = (
    "You select the best Shopify product taxonomy category for a product. "
    "Choose only from the provided candidate list. "
    "Return strict JSON only."
)


def _normalize_json_text(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return "{}"
    if text.startswith("```"):
        parts = text.split("```")
        if len(parts) >= 2:
            core = parts[1].strip()
            if core.lower().startswith("json"):
                core = core.split("\n", 1)[1] if "\n" in core else ""
            return core.strip() or "{}"
    return text


def _build_prompt(*, product: Dict[str, Any], candidates: List[Dict[str, Any]]) -> str:
    tags = product.get("tags") or []
    options = product.get("options") or []
    option_lines: List[str] = []
    for rec in options:
        option_lines.append(
            f"- {str(rec.get('name') or '').strip()}: {', '.join([str(v) for v in (rec.get('values') or []) if str(v).strip()])}"
        )
    candidate_lines = [
        f"- {str(rec.get('id') or '').strip()} | {str(rec.get('full_name') or rec.get('name') or '').strip()}"
        for rec in candidates
    ]
    return (
        "Product:\n"
        f"- title: {str(product.get('title') or '').strip()}\n"
        f"- vendor: {str(product.get('vendor') or '').strip()}\n"
        f"- product_type: {str(product.get('product_type') or '').strip()}\n"
        f"- tags: {', '.join([str(t) for t in tags if str(t).strip()])}\n"
        "- options:\n"
        f"{chr(10).join(option_lines) if option_lines else '- (none)'}\n\n"
        "Candidates:\n"
        f"{chr(10).join(candidate_lines)}\n\n"
        "Return strict JSON with this shape:\n"
        '{"category_id":"<candidate id or empty string>","confidence":0.0,"reason":"short explanation"}'
    )


def _validate_choice(parsed: Dict[str, Any], candidates: List[Dict[str, Any]]) -> Dict[str, Any] | None:
    candidate_by_id = {
        str(rec.get("id") or "").strip(): rec
        for rec in candidates
        if str(rec.get("id") or "").strip()
    }
    category_id = str(parsed.get("category_id") or "").strip()
    if not category_id or category_id not in candidate_by_id:
        return None
    rec = dict(candidate_by_id[category_id])
    rec["confidence"] = float(parsed.get("confidence") or 0.0)
    rec["reason"] = str(parsed.get("reason") or "").strip()
    return rec


def _normalize_ollama_url(url: str) -> str:
    out = str(url or "").strip() or "http://localhost:11434"
    if out.endswith("/api/generate"):
        return out
    return out.rstrip("/") + "/api/generate"


def _normalize_server_url(url: str) -> str:
    out = str(url or "").strip() or "https://api.openai.com/v1/chat/completions"
    if out.endswith("/chat/completions"):
        return out
    if out.endswith("/v1"):
        return out.rstrip("/") + "/chat/completions"
    return out.rstrip("/") + "/v1/chat/completions"


def suggest_category_with_ollama(
    *,
    base_url: str,
    model: str,
    product: Dict[str, Any],
    candidates: List[Dict[str, Any]],
    timeout: int = 90,
) -> Dict[str, Any] | None:
    if not str(model or "").strip():
        raise RuntimeError("No Ollama model configured.")
    resp = requests.post(
        _normalize_ollama_url(base_url),
        json={
            "model": str(model).strip(),
            "system": _SYSTEM_PROMPT,
            "prompt": _build_prompt(product=product, candidates=candidates),
            "format": _SCHEMA,
            "stream": False,
        },
        timeout=timeout,
    )
    resp.raise_for_status()
    payload = resp.json() or {}
    parsed = json.loads(_normalize_json_text(str(payload.get("response") or "")))
    if not isinstance(parsed, dict):
        return None
    return _validate_choice(parsed, candidates)


def suggest_category_with_server_ai(
    *,
    endpoint: str,
    api_key: str,
    model: str,
    product: Dict[str, Any],
    candidates: List[Dict[str, Any]],
    timeout: int = 90,
) -> Dict[str, Any] | None:
    if not str(model or "").strip():
        raise RuntimeError("No server AI model configured.")
    headers = {"Content-Type": "application/json"}
    if str(api_key or "").strip():
        headers["Authorization"] = f"Bearer {str(api_key).strip()}"
    resp = requests.post(
        _normalize_server_url(endpoint),
        headers=headers,
        json={
            "model": str(model).strip(),
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": _build_prompt(product=product, candidates=candidates)},
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "category_pick",
                    "strict": True,
                    "schema": _SCHEMA,
                },
            },
        },
        timeout=timeout,
    )
    resp.raise_for_status()
    payload = resp.json() or {}
    choices = payload.get("choices") or []
    message = ((choices[0] or {}).get("message") or {}) if choices else {}
    content = str(message.get("content") or "")
    parsed = json.loads(_normalize_json_text(content))
    if not isinstance(parsed, dict):
        return None
    return _validate_choice(parsed, candidates)
