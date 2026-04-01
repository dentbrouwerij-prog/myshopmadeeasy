from __future__ import annotations
import sqlite3, re
from typing import Optional, Tuple, Dict, Any, List

from productlink.importers.map_gpc_to_shopify import get_shopify_for_gpc
from productlink.importers.shopify_update_helpers import update_shopify_metafield

# =========================================
# Manifesten: GPC + Shopify taxonomy
# =========================================

PLUGIN_GPC = {
    "column": "google_product_category",   # numerieke GPC-id (bv. '187')
    "compute": [
        {"name": "json", "priority": 1, "min_conf": 0.70, "enabled": 1,
         "func_callable": "taxonomy_combo.run_json_gpc"},
    ],
    "mapping": {
        "destination_kind": "metafield",
        "mf_namespace": "google",
        "mf_key": "product_category",
        "mf_type": "number_integer",
        "push_enabled": 1,
        "pull_enabled": 1,
        "required": 0,
        "active": 1,
        "push_callable": "taxonomy_combo.run_push_gpc",
        "pull_callable": "taxonomy_combo.run_pull_gpc",
    }
}

PLUGIN_SHOPIFY = {
    "column": "shopify_taxonomy_id",
    "compute": [
        {"name": "json", "priority": 1, "min_conf": 0.70, "enabled": 1,
         "func_callable": "taxonomy_combo.run_json_shopify"},
    ],
    "mapping": {
        "destination_kind": "product",   # via productUpdate(...)
        "push_enabled": 1,
        "pull_enabled": 1,
        "required": 0,
        "active": 1,
        "push_callable": "taxonomy_combo.run_push_shopify",
        "pull_callable": "taxonomy_combo.run_pull_shopify",
    }
}

# Loader-compat: sommige loaders verwachten één PLUGIN; anderen kunnen PLUGINS verwerken
PLUGINS = [PLUGIN_GPC, PLUGIN_SHOPIFY]
PLUGIN  = PLUGIN_SHOPIFY   # laat deze staan als back-compat
PLUGIN2 = PLUGIN_GPC       # voor loaders die meerdere symboolnamen scannen

# =========================================
# Helpers
# =========================================

_WORD_RE = re.compile(r"[A-Za-z0-9]+")

def _norm(s: Optional[str]) -> str:
    return (s or "").strip()

def _tok(s: str) -> List[str]:
    return [t.lower() for t in _WORD_RE.findall(s or "")]

def _is_numeric_id(s: str) -> bool:
    return s.isdigit()

def _gpc_exists(conn: sqlite3.Connection, gpc_id: str) -> bool:
    row = conn.execute("SELECT 1 FROM gpc_nodes WHERE id=? LIMIT 1", (gpc_id,)).fetchone()
    return bool(row)

def _gpc_by_path(conn: sqlite3.Connection, path: str) -> Optional[str]:
    if not path:
        return None
    row = conn.execute(
        "SELECT id FROM gpc_nodes WHERE LOWER(TRIM(path)) = LOWER(TRIM(?)) LIMIT 1",
        (path,)
    ).fetchone()
    return row[0] if row else None

def _as_tags(obj) -> List[str]:
    if obj is None: return []
    if isinstance(obj, list): return [str(t).strip() for t in obj if str(t).strip()]
    if isinstance(obj, str):  return [t.strip() for t in obj.split(",") if t.strip()]
    return []

def _guess_gpc_by_tokens(conn: sqlite3.Connection, name_or_path: str) -> Optional[Tuple[str, float]]:
    """Eenvoudige token-overlap heuristiek tegen gpc_nodes.path/name."""
    q = "%{}%".format(name_or_path.replace("%", "").strip())
    cands = conn.execute(
        "SELECT id, name, path FROM gpc_nodes WHERE path LIKE ? OR name LIKE ? LIMIT 200",
        (q, q)
    ).fetchall()

    if not cands:
        toks = _tok(name_or_path)
        if toks:
            q2 = f"%{toks[-1]}%"
            cands = conn.execute(
                "SELECT id, name, path FROM gpc_nodes WHERE path LIKE ? OR name LIKE ? LIMIT 200",
                (q2, q2)
            ).fetchall()

    src = set(_tok(name_or_path))
    if not src:
        return None

    best_id, best_score, best_len = None, 0.0, 10**9
    for r in cands:
        rid  = r["id"]   if isinstance(r, sqlite3.Row) else r[0]
        name = r["name"] if isinstance(r, sqlite3.Row) else r[1]
        path = r["path"] if isinstance(r, sqlite3.Row) else r[2]
        tgt  = set(_tok(name + " " + path))
        if not tgt: continue
        inter = src & tgt
        score = len(inter) / max(1, len(src))
        plen  = len(path or "")
        if score > best_score or (score == best_score and plen < best_len):
            best_id, best_score, best_len = str(rid), score, plen

    if not best_id:
        return None
    conf = 0.70 + 0.15 * min(1.0, best_score)   # 0.70..0.85
    return (best_id, conf)

# =========================================
# Compute GPC
# =========================================

def run_json_gpc(*, conn: sqlite3.Connection, product_id: int, context: Dict[str, Any]) -> Tuple[Optional[str], float]:
    """
    Vind GPC-id:
      1) feed (json_product.google_product_category / gpc): id of path
      2) heuristiek: product_type → title → tags
      3) DB-fallback (bestaande geldige waarde)
      4) config default (optioneel)
      Schrijf DB: products.google_product_category (bijvullen).
    """
    jp   = (context or {}).get("json_product") or {}
    rowc = (context or {}).get("row") or {}

    # 1) feed
    feed_val = _norm(str(jp.get("google_product_category") or jp.get("gpc") or ""))
    if feed_val:
        if _is_numeric_id(feed_val) and _gpc_exists(conn, feed_val):
            gpc_id, conf = feed_val, 1.0
        else:
            gid = _gpc_by_path(conn, feed_val)
            if gid:
                gpc_id, conf = gid, 0.95
            else:
                gpc_id, conf = None, 0.0
        if gpc_id:
            try:
                conn.execute(
                    "UPDATE products SET google_product_category = COALESCE(google_product_category, ?) WHERE id=?",
                    (gpc_id, product_id)
                )
            except Exception:
                pass
            return (gpc_id, conf)

    # 2) heuristiek
    title = _norm(jp.get("title")) or _norm(rowc.get("title"))
    ptype = _norm(jp.get("product_type")) or _norm(rowc.get("product_type"))
    tags  = _as_tags(jp.get("tags"))

    for src in (ptype, title, " ".join(tags) if tags else ""):
        if not src: continue
        hit = _guess_gpc_by_tokens(conn, src)
        if hit:
            gpc_id, conf = hit
            try:
                conn.execute(
                    "UPDATE products SET google_product_category = COALESCE(google_product_category, ?) WHERE id=?",
                    (gpc_id, product_id)
                )
            except Exception:
                pass
            return (gpc_id, conf)

    # 3) DB-fallback
    row = conn.execute(
        "SELECT google_product_category FROM products WHERE id=?",
        (product_id,)
    ).fetchone()
    val = _norm(str(row[0])) if row and row[0] is not None else ""
    if val and _is_numeric_id(val) and _gpc_exists(conn, val):
        return (val, 1.0)

    # 4) config default (optioneel)
    try:
        from productlink.config import DEFAULT_GPC_CATEGORY
        if DEFAULT_GPC_CATEGORY and _is_numeric_id(DEFAULT_GPC_CATEGORY) and _gpc_exists(conn, DEFAULT_GPC_CATEGORY):
            return (DEFAULT_GPC_CATEGORY, 0.50)
    except Exception:
        pass

    return (None, 0.0)

# =========================================
# Compute Shopify taxonomy (via GPC mapping)
# =========================================

def run_json_shopify(*, conn: sqlite3.Connection, product_id: int, context: Dict[str, Any]) -> Tuple[Optional[str], float]:
    """
    1) Zorg voor GPC (via run_json_gpc → bijvullen products.google_product_category).
    2) Map GPC → Shopify met get_shopify_for_gpc.
    3) Schrijf products.shopify_taxonomy_id (+ path) bijvullend.
    """
    # stap 1: GPC
    gpc_id, gpc_conf = run_json_gpc(conn=conn, product_id=product_id, context=context)

    if not gpc_id:
        return (None, 0.0)

    # stap 2: mapping
    res = get_shopify_for_gpc(conn, gpc_id)
    if not res:
        return (None, gpc_conf or 0.70)

    shop_id   = res.get("shopify_id")
    shop_path = res.get("path") or None
    shop_conf = float(res.get("confidence") or 0.70)

    if not shop_id:
        return (None, gpc_conf or 0.70)

    # stap 3: bijvullen in DB
    try:
        conn.execute(
            "UPDATE products SET shopify_taxonomy_id = COALESCE(shopify_taxonomy_id, ?), "
            "shopify_taxonomy_path = COALESCE(shopify_taxonomy_path, ?)"
            " WHERE id=?",
            (shop_id, shop_path, product_id)
        )
    except Exception:
        pass

    conf = min(gpc_conf or 0.70, shop_conf)
    return (shop_id, conf)

# =========================================
# Push/Pull GPC
# =========================================

def run_push_gpc(*, conn: sqlite3.Connection, product_id: int, value: str, gql_post, product_gid: str) -> None:
    """Push GPC naar metafield google:product_category (number_integer)."""
    gpc_id = (value or "").strip()
    if not gpc_id:
        # neem DB als value niet is meegegeven
        row = conn.execute("SELECT google_product_category FROM products WHERE id=?", (product_id,)).fetchone()
        gpc_id = (str(row[0]).strip() if row and row[0] is not None else "")
    if not gpc_id:
        return

    update_shopify_metafield(
        conn,
        product_id=product_id,
        namespace="google",
        key="product_category",
        mftype="number_integer",
        value=gpc_id,
        gql_post=gql_post,
        product_gid=product_gid,
    )

def run_pull_gpc(*, conn: sqlite3.Connection, product_id: int, value: str | None = None) -> str | None:
    """
    Pull voor GPC (lokaal): als waarde is meegegeven → schrijf naar DB.
    Anders lees uit lokale mirror (product_metafields).
    """
    if value is not None:
        conn.execute("UPDATE products SET google_product_category=? WHERE id=?", (str(value).strip(), product_id))
        return str(value).strip()

    row = conn.execute(
        "SELECT value FROM product_metafields WHERE product_id=? AND namespace='google' AND key='product_category' LIMIT 1",
        (product_id,)
    ).fetchone()
    return (str(row[0]).strip() if row and row[0] else None)

# =========================================
# Push/Pull Shopify taxonomy
# =========================================

def run_push_shopify(*, conn: sqlite3.Connection, product_id: int, value: str, gql_post, product_gid: str) -> None:
    """
    Push Shopify taxonomy via productUpdate(input: { id, productTaxonomyNodeId }).
    Lees daarna pad terug en spiegel naar DB.
    """
    shop_id = (value or "").strip()
    if not shop_id:
        row = conn.execute("SELECT shopify_taxonomy_id FROM products WHERE id=?", (product_id,)).fetchone()
        shop_id = (str(row[0]).strip() if row and row[0] is not None else "")
    if not shop_id or not product_gid:
        return

    # push
    resp = gql_post("productUpdate", {"input": {"id": product_gid, "productTaxonomyNodeId": shop_id}})
    node = ((resp.get("data") or {}).get("productUpdate") or {})
    uerrs = node.get("userErrors") or []
    if uerrs:
        # laat higher layer loggen
        return

    # read-back path
    try:
        resp2 = gql_post("ProductWithCategory", {"id": product_gid})
        prod  = ((resp2.get("data") or {}).get("product") or {})
        tc    = (prod.get("productCategory") or {})
        tnode = (tc.get("productTaxonomyNode") or {})
        full  = (tnode.get("fullName") or "")
        conn.execute(
            "UPDATE products SET shopify_taxonomy_id=?, shopify_taxonomy_path=?, last_changed_db=datetime('now') WHERE id=?",
            (shop_id, (full or None), product_id)
        )
    except Exception:
        try:
            conn.execute(
                "UPDATE products SET shopify_taxonomy_id=?, last_changed_db=datetime('now') WHERE id=?",
                (shop_id, product_id)
            )
        except Exception:
            pass

def run_pull_shopify(*, conn: sqlite3.Connection, product_id: int, value: str | None, gql_post, product_gid: str) -> str | None:
    """
    Lees Shopify taxonomy id+path terug en spiegel naar DB.
    """
    if not product_gid:
        return None
    try:
        resp = gql_post("ProductWithCategory", {"id": product_gid})
        prod  = ((resp.get("data") or {}).get("product") or {})
        tc    = (prod.get("productCategory") or {})
        tnode = (tc.get("productTaxonomyNode") or {})
        shop_id  = tnode.get("id")
        full     = tnode.get("fullName")
        if shop_id:
            conn.execute(
                "UPDATE products SET shopify_taxonomy_id=?, shopify_taxonomy_path=COALESCE(?, shopify_taxonomy_path), last_changed_db=datetime('now') WHERE id=?",
                (shop_id, (full or None), product_id)
            )
        return shop_id
    except Exception:
        return None