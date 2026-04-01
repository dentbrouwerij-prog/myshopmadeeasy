# src/prodlink/importers/taxonomy_infer.py
from __future__ import annotations
import re, sqlite3
from typing import Dict, List, Optional, Tuple

# ------------ token helpers -----------------

_STOP = {
    "the","a","an","and","of","for","with","at","on","in","to","by","from","or","&",
    # mode-ruis
    "women","woman","womens","mens","men","kids","kid","unisex",
    # marketing
    "new","sale","shop","store","collection"
}

def _norm_text(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())

def _tokens(*parts: str, minlen: int = 2) -> List[str]:
    txt = " ".join(_norm_text(p) for p in parts if p)
    raw = re.split(r"[^a-z0-9]+", txt)
    out = []
    for t in raw:
        if not t or t in _STOP or len(t) < minlen:
            continue
        out.append(t)
    return out

def _token_set(*parts: str) -> set:
    return set(_tokens(*parts))

# ------------ scorers -----------------------

def _jaccard(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    union = len(a | b)
    return inter / union if union else 0.0

def _score_candidate(name_tokens: set, path_tokens: set, q_tokens: set, leaf_bonus: float = 0.0) -> float:
    # pad-overlap iets zwaarder
    s = 0.6 * _jaccard(path_tokens, q_tokens) + 0.4 * _jaccard(name_tokens, q_tokens)
    return s + leaf_bonus

# ------------ SQL fetch helpers --------------

def _shopify_candidates(conn: sqlite3.Connection, q_like: List[str], limit: int = 400) -> List[Tuple]:
    # beperkte preselectie via LIKE, active=1
    if not q_like:
        return []
    wh = ["(name LIKE ? OR path LIKE ?)"] * len(q_like)
    sql = f"""
        SELECT id, name, path, COALESCE(level, 0) AS level
          FROM shopify_taxonomy_nodes
         WHERE COALESCE(active,1)=1 AND ({' OR '.join(wh)})
         LIMIT {int(limit)}
    """
    args: List[str] = []
    for t in q_like:
        args.extend((f"%{t}%", f"%{t}%"))
    return conn.execute(sql, args).fetchall()

def _gpc_candidates(conn: sqlite3.Connection, q_like: List[str], locale: str = "en-US", limit: int = 400) -> List[Tuple]:
    if not q_like:
        return []
    wh = ["(name LIKE ? OR path LIKE ?)"] * len(q_like)
    sql = f"""
        SELECT id, name, path
          FROM gpc_nodes
         WHERE locale=? AND COALESCE(active,1)=1 AND ({' OR '.join(wh)})
         LIMIT {int(limit)}
    """
    args: List[str] = [locale]
    for t in q_like:
        args.extend((f"%{t}%", f"%{t}%"))
    return conn.execute(sql, args).fetchall()

# ------------ core infer ---------------------

def infer_shopify_from_json(conn: sqlite3.Connection, *, json_item: dict, shop_display: str = "") -> Optional[Tuple[str,str]]:
    """
    Retourneert (shopify_id, shopify_path) of None.
    """
    title = json_item.get("title") or ""
    ptype = json_item.get("product_type") or ""
    tags  = json_item.get("tags") or []
    opts  = json_item.get("options") or []

    tag_text = " ".join(tags) if isinstance(tags, list) else str(tags)
    opt_names = " ".join(o.get("name","") for o in (opts if isinstance(opts,list) else []))
    opt_vals  = " ".join(" ".join((o.get("values") or [])) for o in (opts if isinstance(opts,list) else []))

    q_tokens  = _token_set(title, ptype, tag_text, opt_names, opt_vals, shop_display)
    if not q_tokens:
        return None

    q_like = list(q_tokens)[:15]

    rows = _shopify_candidates(conn, q_like=q_like, limit=500)
    best = None
    best_score = 0.0
    for rid, name, path, level in rows:
        name_t = _token_set(name)
        path_t = _token_set(path)
        leaf_bonus = 0.02 * float(level or 0)  # lichte voorkeur voor diepte
        s = _score_candidate(name_t, path_t, q_tokens, leaf_bonus)
        if s > best_score:
            best_score = s
            best = (rid, path)
    # drempel tunable
    return best if best_score >= 0.15 else None

def infer_gpc_from_json(conn: sqlite3.Connection, *, json_item: dict, locale: str = "en-US") -> Optional[Tuple[str,str]]:
    """
    Retourneert (gpc_id, gpc_path) of None.
    """
    title = json_item.get("title") or ""
    ptype = json_item.get("product_type") or ""
    tags  = json_item.get("tags") or []
    opts  = json_item.get("options") or []

    tag_text = " ".join(tags) if isinstance(tags, list) else str(tags)
    opt_names = " ".join(o.get("name","") for o in (opts if isinstance(opts,list) else []))
    opt_vals  = " ".join(" ".join((o.get("values") or [])) for o in (opts if isinstance(opts,list) else []))

    q_tokens  = _token_set(title, ptype, tag_text, opt_names, opt_vals)
    if not q_tokens:
        return None

    q_like = list(q_tokens)[:15]

    rows = _gpc_candidates(conn, q_like=q_like, locale=locale, limit=500)
    best = None
    best_score = 0.0
    for rid, name, path in rows:
        name_t = _token_set(name)
        path_t = _token_set(path)
        leaf_bonus = 0.01 * path.count(">")  # iets meer voor langere paden
        s = _score_candidate(name_t, path_t, q_tokens, leaf_bonus)
        if s > best_score:
            best_score = s
            best = (rid, path)
    return best if best_score >= 0.15 else None

# ------------ write helpers -----------------

def upsert_taxonomy_metafields(
    conn: sqlite3.Connection,
    *,
    product_id: int,
    shopify: Optional[Tuple[str,str]],
    gpc: Optional[Tuple[str,str]],
) -> None:
    """
    Schrijft taxonomy.shopify_id/path & taxonomy.gpc_id/path metafields (single_line_text_field).
    """
    if shopify:
        sid, spath = shopify
        conn.execute("""
            INSERT INTO product_metafields (product_id, namespace, key, type, value, created_at, updated_at)
            VALUES (?, 'taxonomy', 'shopify_id', 'single_line_text_field', ?, datetime('now'), datetime('now'))
            ON CONFLICT(product_id, namespace, key) DO UPDATE SET value=excluded.value, updated_at=datetime('now')
        """, (product_id, str(sid)))
        conn.execute("""
            INSERT INTO product_metafields (product_id, namespace, key, type, value, created_at, updated_at)
            VALUES (?, 'taxonomy', 'shopify_path', 'single_line_text_field', ?, datetime('now'), datetime('now'))
            ON CONFLICT(product_id, namespace, key) DO UPDATE SET value=excluded.value, updated_at=datetime('now')
        """, (product_id, spath))
    if gpc:
        gid, gpath = gpc
        conn.execute("""
            INSERT INTO product_metafields (product_id, namespace, key, type, value, created_at, updated_at)
            VALUES (?, 'taxonomy', 'gpc_id', 'single_line_text_field', ?, datetime('now'), datetime('now'))
            ON CONFLICT(product_id, namespace, key) DO UPDATE SET value=excluded.value, updated_at=datetime('now')
        """, (product_id, str(gid)))
        conn.execute("""
            INSERT INTO product_metafields (product_id, namespace, key, type, value, created_at, updated_at)
            VALUES (?, 'taxonomy', 'gpc_path', 'single_line_text_field', ?, datetime('now'), datetime('now'))
            ON CONFLICT(product_id, namespace, key) DO UPDATE SET value=excluded.value, updated_at=datetime('now')
        """, (product_id, gpath))

# ------------ public entrypoint -------------

def compute_taxonomy_from_json(
    conn: sqlite3.Connection,
    *,
    product_id: int,
    json_item: dict,
    shop_display: str = "",
    gpc_locale: str = "en-US",
    only_empty: bool = True,
) -> Dict[str, Optional[str]]:
    """
    Bepaal & schrijf taxonomy.metafields uit JSON + shop context.
    Returns dict {'shopify_id','shopify_path','gpc_id','gpc_path'} (waarden kunnen None zijn).
    """
    # respecteer only_empty
    if only_empty:
        row = conn.execute("""
            SELECT
              MAX(CASE WHEN key='shopify_id'  THEN value END) AS shopify_id,
              MAX(CASE WHEN key='shopify_path'THEN value END) AS shopify_path,
              MAX(CASE WHEN key='gpc_id'      THEN value END) AS gpc_id,
              MAX(CASE WHEN key='gpc_path'    THEN value END) AS gpc_path
            FROM product_metafields
            WHERE product_id=? AND namespace='taxonomy'
        """, (product_id,)).fetchone()
        if row and (row["shopify_id"] or row["gpc_id"]):
            return {
                "shopify_id":   row["shopify_id"],
                "shopify_path": row["shopify_path"],
                "gpc_id":       row["gpc_id"],
                "gpc_path":     row["gpc_path"],
            }

    s_res = infer_shopify_from_json(conn, json_item=json_item, shop_display=shop_display)
    g_res = infer_gpc_from_json(conn, json_item=json_item, locale=gpc_locale)

    upsert_taxonomy_metafields(conn, product_id=product_id, shopify=s_res, gpc=g_res)

    return {
        "shopify_id":   s_res[0] if s_res else None,
        "shopify_path": s_res[1] if s_res else None,
        "gpc_id":       g_res[0] if g_res else None,
        "gpc_path":     g_res[1] if g_res else None,
    }

# ============== DEBUG / PREVIEW RANKERS ===================

def rank_shopify_from_json(
    conn: sqlite3.Connection,
    *,
    json_item: dict,
    shop_display: str = "",
    top_k: int = 10
) -> list[dict]:
    """Geef top-k Shopify-kandidaten met score."""
    title = json_item.get("title") or ""
    ptype = json_item.get("product_type") or ""
    tags  = json_item.get("tags") or []
    opts  = json_item.get("options") or []

    tag_text = " ".join(tags) if isinstance(tags, list) else str(tags)
    opt_names = " ".join(o.get("name","") for o in (opts if isinstance(opts,list) else []))
    opt_vals  = " ".join(" ".join((o.get("values") or [])) for o in (opts if isinstance(opts,list) else []))
    q_tokens  = _token_set(title, ptype, tag_text, opt_names, opt_vals, shop_display)
    q_like    = list(q_tokens)[:15]
    rows = _shopify_candidates(conn, q_like=q_like, limit=600)

    scored = []
    for rid, name, path, level in rows:
        name_t = _token_set(name)
        path_t = _token_set(path)
        s = _score_candidate(name_t, path_t, q_tokens, leaf_bonus=0.02*float(level or 0))
        scored.append({"id": rid, "name": name, "path": path, "level": int(level or 0), "score": round(s, 4)})
    scored.sort(key=lambda x: x["score"], reverse=True)
    return scored[:top_k]

def rank_gpc_from_json(
    conn: sqlite3.Connection,
    *,
    json_item: dict,
    locale: str = "en-US",
    top_k: int = 10
) -> list[dict]:
    """Geef top-k GPC-kandidaten met score."""
    title = json_item.get("title") or ""
    ptype = json_item.get("product_type") or ""
    tags  = json_item.get("tags") or []
    opts  = json_item.get("options") or []

    tag_text = " ".join(tags) if isinstance(tags, list) else str(tags)
    opt_names = " ".join(o.get("name","") for o in (opts if isinstance(opts,list) else []))
    opt_vals  = " ".join(" ".join((o.get("values") or [])) for o in (opts if isinstance(opts,list) else []))
    q_tokens  = _token_set(title, ptype, tag_text, opt_names, opt_vals)
    q_like    = list(q_tokens)[:15]
    rows = _gpc_candidates(conn, q_like=q_like, locale=locale, limit=600)

    scored = []
    for rid, name, path in rows:
        name_t = _token_set(name)
        path_t = _token_set(path)
        s = _score_candidate(name_t, path_t, q_tokens, leaf_bonus=0.01*path.count(">"))
        scored.append({"id": rid, "name": name, "path": path, "score": round(s, 4)})
    scored.sort(key=lambda x: x["score"], reverse=True)
    return scored[:top_k]