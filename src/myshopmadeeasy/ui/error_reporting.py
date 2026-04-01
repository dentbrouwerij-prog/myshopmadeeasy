from __future__ import annotations

import json
from typing import Any, Dict


def classify_bulk_sync_error(exc: Exception) -> dict:
    raw_text = str(exc or "").strip()
    parsed_payload: Dict[str, Any] = {}
    phase = ""
    error_type = ""
    message = raw_text
    repr_text = repr(exc)

    try:
        payload = json.loads(raw_text)
        if isinstance(payload, dict):
            parsed_payload = payload
            phase = str(payload.get("phase") or "").strip()
            error_type = str(payload.get("error_type") or "").strip()
            payload_msg = str(payload.get("message") or "").strip()
            payload_repr = str(payload.get("repr") or "").strip()
            if payload_msg:
                message = payload_msg
            if payload_repr:
                repr_text = payload_repr
    except Exception:
        parsed_payload = {}

    haystack = " ".join(
        x
        for x in [
            raw_text,
            message,
            repr_text,
            error_type,
            phase,
        ]
        if x
    ).lower()

    def _details(hint: str, *, category: str) -> str:
        lines = [
            f"Category: {category}",
            f"Phase: {phase or 'unknown'}",
            f"Error type: {error_type or exc.__class__.__name__}",
            f"Original exception: {message or raw_text or '(empty)'}",
            f"Exception repr: {repr_text}",
        ]
        if parsed_payload:
            lines.append(f"Payload: {json.dumps(parsed_payload, ensure_ascii=False)}")
        lines.append(f"Hint: {hint}")
        return "\n".join(lines)

    if "schema_v1.sql not found" in haystack:
        return {
            "title": "App installation / resources",
            "summary": "Required database schema file could not be found in this build.",
            "details": _details(
                "The packaged app is missing schema resources required to initialize a database.",
                category="schema",
            ),
            "action": "Reinstall/update the app. (Developer: ensure schema file is bundled.)",
            "category": "schema",
        }

    if (
        "shop mismatch:" in haystack
        or "not bound to a shop" in haystack
        or "advanced rebind (wipe)" in haystack
    ):
        return {
            "title": "Shop mismatch",
            "summary": message or "Credentials do not match this database binding.",
            "details": _details(
                "The selected credentials do not belong to the shop this database is bound to.",
                category="credentials",
            ),
            "action": "Use a different database, or open Settings → Shopify credentials → Advanced Rebind (wipe).",
            "category": "credentials",
        }

    if (
        "missing shopify credentials" in haystack
        or "shopify client is not configured" in haystack
        or "invalid api key or access token" in haystack
        or "unauthorized" in haystack
        or " 401" in haystack
        or " 403" in haystack
        or "403 " in haystack
        or "401 " in haystack
    ):
        return {
            "title": "Shopify credentials",
            "summary": "Shopify authentication failed or credentials are missing.",
            "details": _details(
                "The request was rejected by Shopify authentication/authorization checks.",
                category="credentials",
            ),
            "action": "Open Settings → Shopify credentials and verify shop domain + Admin token.",
            "category": "credentials",
        }

    if (
        "429" in haystack
        or "retry-after" in haystack
        or "throttled" in haystack
        or "rate limit" in haystack
    ):
        return {
            "title": "Shopify rate limit",
            "summary": "Shopify throttled the request during bulk sync.",
            "details": _details(
                "Too many requests were sent in a short period; Shopify asked the app to back off.",
                category="shopify",
            ),
            "action": "Wait a minute and retry. If it persists, reduce sync frequency.",
            "category": "shopify",
        }

    if (
        "bulk queries cannot contain more than 5 connections" in haystack
        or "bulkoperationrunquery errors" in haystack
        or "shopify graphql errors" in haystack
        or "bulkoperationrunmutation" in haystack
        or "usererrors" in haystack
    ):
        return {
            "title": "Shopify bulk query error",
            "summary": "Shopify rejected the bulk GraphQL query.",
            "details": _details(
                "The bulk operation query is not accepted by Shopify (query shape, userErrors, or API constraints).",
                category="shopify",
            ),
            "action": "Update the app or reduce bulk query complexity; then retry.",
            "category": "shopify",
        }

    if (
        "requests.get" in haystack
        or "iter_lines" in haystack
        or "jsonl" in haystack
        or "unexpected shopify graphql response" in haystack
        or "bulk completed but url missing" in haystack
    ):
        return {
            "title": "Bulk file download/import",
            "summary": "Bulk operation finished, but JSONL download or ingest failed.",
            "details": _details(
                "The result file could not be downloaded or parsed during ingest.",
                category="shopify",
            ),
            "action": "Retry bulk sync. If it persists, run Settings → Test connection.",
            "category": "shopify",
        }

    if (
        "database is locked" in haystack
        or "attempt to write a readonly database" in haystack
        or "readonly" in haystack
        or "permission denied" in haystack
    ):
        return {
            "title": "Database access",
            "summary": "The app could not write to the local database.",
            "details": _details(
                "Another process may be holding a lock, or the DB file/path has insufficient write permissions.",
                category="db",
            ),
            "action": "Close other apps using the DB. Move DB to Documents or Application Support.",
            "category": "db",
        }

    if (
        "timed out" in haystack
        or "timeout" in haystack
        or "name or service not known" in haystack
        or "connectionerror" in haystack
        or "newconnectionerror" in haystack
        or "temporary failure in name resolution" in haystack
        or "failed to establish a new connection" in haystack
    ):
        return {
            "title": "Network error",
            "summary": "The app could not reach Shopify during bulk sync.",
            "details": _details(
                "Network connectivity, DNS, VPN, proxy, or firewall interrupted API/file requests.",
                category="network",
            ),
            "action": "Check internet connection / VPN / firewall and retry.",
            "category": "network",
        }

    return {
        "title": "Bulk sync error",
        "summary": "Bulk sync failed with an unexpected error.",
        "details": _details(
            "No known classifier matched this error. Use details for diagnosis.",
            category="unknown",
        ),
        "action": "Retry once. If it persists, copy the details and contact support/developer.",
        "category": "unknown",
    }
