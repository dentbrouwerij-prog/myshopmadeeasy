from __future__ import annotations

from typing import List


def collection_mf_namespace() -> str:
    return "mse_collections"


def collection_mf_key(handle: str) -> str:
    return str(handle or "").strip().lower()


def is_collection_mf(namespace: str, key: str) -> bool:
    return str(namespace or "").strip().lower() == collection_mf_namespace()


def collection_mf_legacy_keys(handle: str) -> List[str]:
    base = collection_mf_key(handle)
    if not base:
        return []
    out: List[str] = []
    for candidate in (f"{base}-1", f"col_{base}", f"{base}_1"):
        if candidate not in out:
            out.append(candidate)
    return out
