# src/prodlink/importers/taxonomy.py
from __future__ import annotations

import importlib
import inspect
from typing import Any, Dict, List, Optional, Set, Tuple, Callable, Sequence, Deque
from collections import deque, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import json as _json
import re
import html as _html

# ==========================================================
# Veilige globale initialisatie voor taxonomy.py
# ==========================================================

if "TAXONOMY_MAPPING" not in globals():
    TAXONOMY_MAPPING: dict = {}
# ==========================================================
# Shopify root category identifiers
# ==========================================================
# Deze GIDs zijn stabiel per Shopify-taxonomy release
ROOT_NODES = {
    "Apparel & Accessories": "gid://shopify/TaxonomyCategory/aa",
    "Health & Beauty":       "gid://shopify/TaxonomyCategory/hb",
    "Home & Garden":         "gid://shopify/TaxonomyCategory/hg",
    "Electronics":           "gid://shopify/TaxonomyCategory/el",
    "Toys & Games":          "gid://shopify/TaxonomyCategory/tg",
    "Food & Beverage":       "gid://shopify/TaxonomyCategory/fb",
    "Arts & Entertainment":  "gid://shopify/TaxonomyCategory/ae",
    "Office Supplies":       "gid://shopify/TaxonomyCategory/os",
    "Sporting Goods":        "gid://shopify/TaxonomyCategory/sp",
    "Vehicles & Parts":      "gid://shopify/TaxonomyCategory/ve",
}


ProgressCb = Optional[Callable[[Dict[str, Any]], None]]



# ── Utilities ────────────────────────────────────────────────────────────────
_WORD_RE = re.compile(r"[a-z0-9]+", re.I)

# --- optional in-memory filter for root ids (GIDs) ---
# If non-empty, only keep these root category IDs in the built tree.
# If empty, we will fall back to active shopify_taxonomy_roots from DB.
ROOT_NODE_IDS: set[str] = set()
_SHOPIFY_CONFIG_OVERRIDE: dict[str, str] = {}

def set_active_root_ids(ids: Optional[Sequence[str]] = None) -> None:
    global ROOT_NODE_IDS
    ROOT_NODE_IDS = set(ids or [])

def set_shopify_config_override(
    *,
    shop_url: Optional[str] = None,
    api_version: Optional[str] = None,
    access_token: Optional[str] = None,
) -> None:
    global _SHOPIFY_CONFIG_OVERRIDE
    override: dict[str, str] = {}
    if shop_url:
        override["shop_url"] = str(shop_url).strip()
    if api_version:
        override["api_version"] = str(api_version).strip()
    if access_token:
        override["access_token"] = str(access_token).strip()
    _SHOPIFY_CONFIG_OVERRIDE = override

def clear_shopify_config_override() -> None:
    global _SHOPIFY_CONFIG_OVERRIDE
    _SHOPIFY_CONFIG_OVERRIDE = {}


def _shopify_config_from_conn(conn: sqlite3.Connection) -> tuple[str, str, str] | None:
    try:
        table = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='shopify_config';"
        ).fetchone()
        if not table:
            return None
        row = conn.execute(
            "SELECT shop_domain, api_version, access_token FROM shopify_config WHERE id=1;"
        ).fetchone()
    except Exception:
        return None
    if not row:
        return None
    try:
        shop = str(row["shop_domain"] if isinstance(row, sqlite3.Row) else row[0] or "").strip()
        api_version = str(row["api_version"] if isinstance(row, sqlite3.Row) else row[1] or "2025-10").strip()
        token = str(row["access_token"] if isinstance(row, sqlite3.Row) else row[2] or "").strip()
    except Exception:
        return None
    if not shop or not token:
        return None
    return shop, api_version or "2025-10", token


def set_shopify_config_override_from_db(conn: sqlite3.Connection) -> bool:
    cfg = _shopify_config_from_conn(conn)
    if not cfg:
        return False
    shop, api_version, token = cfg
    set_shopify_config_override(shop_url=shop, api_version=api_version, access_token=token)
    return True


def _shopify_config_from_db_path(db_path: Path | str | None) -> tuple[str, str, str] | None:
    if not db_path:
        return None
    path = Path(db_path).expanduser()
    if not path.exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
    except Exception:
        return None
    try:
        return _shopify_config_from_conn(conn)
    finally:
        try:
            conn.close()
        except Exception:
            pass

def _tokens(s: str) -> List[str]:
    """Tokenize to alnum words; simple plural → singular reduction."""
    s = (s or "").lower()
    toks = _WORD_RE.findall(s)
    out: List[str] = []
    for t in toks:
        if t.endswith("ies"): t = t[:-3] + "y"
        elif re.search(r"(sses|shes|ches|xes|zes)$", t): t = t[:-2]
        elif t.endswith("s") and not t.endswith("ss"): t = t[:-1]
        out.append(t)
    return out

def _join_payload_text(payload: Dict[str, Any]) -> str:
    """Join relevant textual parts from raw payload into one string (lowercased)."""

    _HTML_TAG_RE = re.compile(r"<[^>]+>")

    def _strip_html_like(s: str) -> str:
        if not s: return ""
        txt = _HTML_TAG_RE.sub(" ", s)
        txt = _html.unescape(txt)
        txt = re.sub(r"\s+", " ", txt)
        return txt.strip()

    parts: List[str] = []
    parts.append(payload.get("title") or "")
    parts.append(payload.get("vendor") or payload.get("brand") or "")
    parts.append(payload.get("product_type") or payload.get("type") or "")
    # strip HTML hier
    parts.append(_strip_html_like(payload.get("description_html") or payload.get("description") or ""))

    tg = payload.get("tags") or payload.get("tag") or []
    if isinstance(tg, list):
        parts.append(" ".join([str(x) for x in tg]))
    elif isinstance(tg, str):
        parts.append(tg)
    # options (names + values explode)
    opt = payload.get("options") or {}
    if isinstance(opt, dict):
        for k, v in opt.items():
            parts.append(str(k))
            if isinstance(v, list): parts.append(" ".join([str(x) for x in v]))
            else: parts.append(str(v))
    elif isinstance(opt, list):
        for o in opt:
            parts.append(str(o.get("name") or ""))
            vals = o.get("values") or []
            if isinstance(vals, list): parts.append(" ".join([str(x) for x in vals]))
    # variants.selectedOptions
    for var in (payload.get("variants") or []):
        sel = var.get("selectedOptions") or var.get("selected_options") or []
        if isinstance(sel, list):
            for so in sel:
                parts.append(str(so.get("name") or ""))
                parts.append(str(so.get("value") or ""))
        # include variant title
        parts.append(str(var.get("title") or ""))
    # images alt text
    for img in (payload.get("images") or []):
        if isinstance(img, dict):
            parts.append(str(img.get("alt") or img.get("altText") or ""))

    return " ".join(parts).lower()

def _count_occurrences_in_text(text: str, tokens: List[str], needle: str) -> int:
    """
    Count approximate occurrences of 'needle' in the payload text, preferring word-boundary matches.
    Handles multi-word needles and simple plural/singular via token lists.
    """
    # fast path: exact substring count (case-insensitive) with word-boundary regex if single word
    n = needle.strip().lower()
    if not n:
        return 0
    if " " not in n:
        # whole-word matches
        pat = re.compile(rf"\b{re.escape(n)}\b", re.I)
        return len(pat.findall(text))
    # multi-word: count occurrences of the full phrase (loose)
    pat = re.compile(re.escape(n), re.I)
    return len(pat.findall(text))

def _parse_json_array_or_csv(s: str) -> List[str]:
    if not s: return []
    try:
        arr = _json.loads(s)
        if isinstance(arr, list):
            return [str(x).strip() for x in arr if str(x).strip()]
    except Exception:
        pass
    # CSV fallback
    return [p.strip() for p in str(s).split(",") if p.strip()]

# ── DB access helpers ───────────────────────────────────────────────────────
def get_product_category_gid(conn: sqlite3.Connection, product_id: int) -> Optional[str]:
    col = _products_category_column(conn)
    if not col:
        return None
    row = conn.execute(f"SELECT {col} FROM products WHERE id=?", (product_id,)).fetchone()
    return (row[0] if row and row[0] else None)

def _products_category_column(conn: sqlite3.Connection) -> Optional[str]:
    try:
        cols = {str(r[1] or "") for r in conn.execute("PRAGMA table_info(products)").fetchall()}
    except Exception:
        return None
    if "category_gid" in cols:
        return "category_gid"
    if "shopify_category_id" in cols:
        return "shopify_category_id"
    return None

def get_category_metafield_definitions_from_db(
    conn: sqlite3.Connection,
    *,
    category_gid: str,
    namespace: str = "category",
) -> List[Dict[str, Any]]:
    """
    Bouw definities voor één Shopify category:
      - primair: per-category cache (category_value_cache)
      - fallback: globale union (category_attribute_values)
    Retourneert [{'namespace','key','allowed_values':[...]}, ...]
    """
    # 1) per-category cache
    rows = conn.execute("""
        SELECT attribute_name, value_name
        FROM category_value_cache
        WHERE category_gid=?
        ORDER BY attribute_name, value_name
    """, (category_gid,)).fetchall()

    per_cat: Dict[str, Set[str]] = {}
    for a, v in rows or []:
        ak = (a or "").strip().lower()
        vv = (v or "").strip()
        if not ak or not vv:
            continue
        per_cat.setdefault(ak, set()).add(vv)

    # 2) globale union
    rows2 = conn.execute("""
        SELECT attr_key, value
        FROM category_attribute_values
        WHERE is_active=1
        ORDER BY attr_key, value
    """).fetchall()
    global_union: Dict[str, Set[str]] = {}
    for k, v in rows2 or []:
        ak = (k or "").strip().lower()
        vv = (v or "").strip()
        if not ak or not vv:
            continue
        global_union.setdefault(ak, set()).add(vv)

    # 3) samenstellen + core keys forceren
    seen_keys: Set[str] = set()
    out: List[Dict[str, Any]] = []

    # per-category eerst
    for k, vals in per_cat.items():
        out.append({"namespace": namespace, "key": k, "allowed_values": sorted(vals, key=str.lower)})
        seen_keys.add(k)

    # global union voor ontbrekende keys
    for k, vals in global_union.items():
        if k in seen_keys:
            continue
        out.append({"namespace": namespace, "key": k, "allowed_values": sorted(vals, key=str.lower)})
        seen_keys.add(k)

    return out

def _load_value_plugin(namespace: str, key: str, category_gid: Optional[str]) -> Optional[callable]:
    """
    Zoek naar een value-extractor plugin met deze resolutievolgorde:
      1) prodlink.plugins.<namespace>.<key>.<category_code>
      2) prodlink.plugins.<namespace>.<key>
    Module(s) moeten een callable `extract(definition, payload, *, conn=None, category_gid=None, product_id=None)` opleveren.
    """
    parts: list[str] = []
    if category_gid:
        cat_code = _safe_category_code_from_gid(category_gid)
        if cat_code:
            parts.append(f"prodlink.plugins.{namespace}.{key}.{cat_code}")
    parts.append(f"prodlink.plugins.{namespace}.{key}")

    for modname in parts:
        try:
            mod = importlib.import_module(modname)
        except ModuleNotFoundError:
            continue
        fn = getattr(mod, "extract", None)
        if callable(fn):
            return fn
    return None



def _safe_category_code_from_gid(category_gid: str) -> str:
    """
    gid://shopify/TaxonomyCategory/aa-5-4-19 → aa_5_4_19
    """
    try:
        return category_gid.rsplit("/", 1)[-1].replace("-", "_")
    except Exception:
        return ""

def _category_code_chain(category_gid: Optional[str]) -> list[str]:
    """
    Maak hiërarchie: ['aa_5_4_19','aa_5_4','aa_5','aa'] voor fallback.
    """
    if not category_gid:
        return []
    code = _safe_category_code_from_gid(category_gid)
    if not code:
        return []
    parts = code.split("_")
    chain = []
    for i in range(len(parts), 0, -1):
        chain.append("_".join(parts[:i]))
    return chain

# Verwachte plugin-signatuur (met alleen keyword-only context args)
_REQUIRED_KWONLY = {"conn", "category_gid", "product_id", "shop"}

def _assert_plugin_signature(fn: callable, fully_qualified_name: str) -> None:
    """
    Valideer dat plugin 'extract' de juiste signatuur heeft:
      extract(definition, payload, *, conn=None, category_gid=None, product_id=None, shop=None) -> list[str]
    Bij mismatch: TypeError.
    """
    sig = inspect.signature(fn)
    params = sig.parameters

    # 1) eerste 2 posities: definition, payload (POSITIONAL_OR_KEYWORD toegestaan)
    names = list(params.keys())
    if len(names) < 2:
        raise TypeError(f"{fully_qualified_name}: expected at least 2 parameters (definition, payload)")
    p0, p1 = params[names[0]], params[names[1]]
    if p0.kind not in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD):
        raise TypeError(f"{fully_qualified_name}: first parameter must be positional (definition)")
    if p1.kind not in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD):
        raise TypeError(f"{fully_qualified_name}: second parameter must be positional (payload)")

    # 2) alle overige zijn keyword-only en bevatten onze bekende namen (al dan niet met defaults)
    kwonly = {n for n, p in params.items() if p.kind == inspect.Parameter.KEYWORD_ONLY}
    if not _REQUIRED_KWONLY.issubset(kwonly):
        missing = _REQUIRED_KWONLY - kwonly
        raise TypeError(f"{fully_qualified_name}: missing keyword-only params: {', '.join(sorted(missing))}")

    # 3) return type: list[str] (niet afdwingbaar op runtime, maar we accepteren callable)
    # (optioneel: je kan nog checken op annotations)

def _load_value_plugins_chain(namespace: str, key: str, category_gid: Optional[str]) -> list[callable]:
    """
    Laad plugins in volgorde:
      1) prodlink.plugins.<ns>.<key>.<aa_5_4_19>
      2) prodlink.plugins.<ns>.<key>.<aa_5_4>
      3) prodlink.plugins.<ns>.<key>.<aa_5>
      4) prodlink.plugins.<ns>.<key>.<aa>
      5) basis:  prodlink.plugins.<ns>.<key>        (package __init__)
                  of prodlink.plugins.<ns>.<key>.<key>  (bestandsbasis: color/color.py)
                  of prodlink.plugins.<ns>.<key>.base   (bestandsbasis: color/base.py)
    """
    order = []
    # meest-specifiek → algemeen
    for code in _category_code_chain(category_gid):  # bv. ['aa_5_4_19','aa_5_4','aa_5','aa']
        order.append(f"prodlink.plugins.{namespace}.{key}.{code}")

    # basisvarianten
    order += [
        f"prodlink.plugins.{namespace}.{key}",        # package __init__ basis
        f"prodlink.plugins.{namespace}.{key}.{key}",  # color/color.py
        f"prodlink.plugins.{namespace}.{key}.base",   # color/base.py
    ]

    fns = []
    tried = set()
    for modname in order:
        if modname in tried:
            continue
        tried.add(modname)
        try:
            mod = importlib.import_module(modname)
        except ModuleNotFoundError:
            continue
        fn = getattr(mod, "extract", None)
        if not callable(fn):
            raise TypeError(f"{modname}.extract missing or not callable")
        _assert_plugin_signature(fn, f"{modname}.extract")
        fns.append(fn)
    return fns

def _get_shop_context_for_product(conn: sqlite3.Connection, product_id: int) -> dict:
    """
    Haal een minimale shop-context op voor plugin-consumptie.
    Returned fields (strings; leeg als onbekend):
      {
        "shop_id": int|None,
        "name": str, "schermnaam": str, "domain": str,
        "currency": str, "country": str,
        "genders": str,      # CSV zoals opgeslagen in shops.genders
        "age_groups": str,   # CSV zoals opgeslagen in shops.age_groups
      }
    Resolutie:
      1) via v_products (voorkeur, 1 query)
      2) fallback: prodlink.shop_id → shops
    """
    # 1) snelle route via v_products
    try:
        row = conn.execute("""
            SELECT
              vp.shop_id,
              sh.name, sh.schermnaam, sh.domain, sh.currency, sh.country,
              COALESCE(sh.genders, '')     AS genders,
              COALESCE(sh.age_groups, '')  AS age_groups
            FROM v_products vp
            JOIN shops sh ON sh.id = vp.shop_id
            WHERE vp.id = ?
            LIMIT 1
        """, (product_id,)).fetchone()
        if row:
            return {
                "shop_id":     int(row["shop_id"]) if row["shop_id"] is not None else None,
                "name":        row["name"] or "",
                "schermnaam":  row["schermnaam"] or "",
                "domain":      (row["domain"] or "").strip(),
                "currency":    row["currency"] or "",
                "country":     row["country"] or "",
                "genders":     (row["genders"] or "").strip(),      # CSV: e.g. "female,male,unisex"
                "age_groups":  (row["age_groups"] or "").strip(),   # CSV: e.g. "adult,teen,kids"
            }
    except Exception:
        pass

    # 2) fallback via product_metafields → shops
    sid = None
    try:
        r = conn.execute("""
            SELECT CAST(value AS INTEGER) AS sid
            FROM product_metafields
            WHERE product_id=? AND namespace='prodlink' AND key='shop_id'
            LIMIT 1
        """, (product_id,)).fetchone()
        sid = int(r["sid"]) if r and r["sid"] not in (None, "") else None
    except Exception:
        sid = None

    if sid is not None:
        try:
            sh = conn.execute("""
                SELECT
                  name, schermnaam, domain, currency, country,
                  COALESCE(genders,'')     AS genders,
                  COALESCE(age_groups,'')  AS age_groups
                FROM shops
                WHERE id=?
                LIMIT 1
            """, (sid,)).fetchone()
            if sh:
                return {
                    "shop_id":     sid,
                    "name":        sh["name"] or "",
                    "schermnaam":  sh["schermnaam"] or "",
                    "domain":      (sh["domain"] or "").strip(),
                    "currency":    sh["currency"] or "",
                    "country":     sh["country"] or "",
                    "genders":     (sh["genders"] or "").strip(),
                    "age_groups":  (sh["age_groups"] or "").strip(),
                }
        except Exception:
            pass

    # 3) laatste redmiddel: lege context (plugins kunnen hierop fallbacken)
    return {
        "shop_id":    None,
        "name":       "",
        "schermnaam": "",
        "domain":     "",
        "currency":   "",
        "country":    "",
        "genders":    "",
        "age_groups": "",
    }
def _synonyms_map_for_attr(
    conn: sqlite3.Connection,
    *,
    key: str,
    category_gid: Optional[str] = None
) -> dict[str, set[str]]:
    """
    Bouw een mapping {canon_lower -> {synonym_lower, ...}} voor één attr-key.
    - Neemt zowel globale aliasen als category-specific overrides mee.
    - Include ook de canon zelf in de set (handig bij matching).
    """
    syn: dict[str, set[str]] = defaultdict(set)

    # Globaal
    rows = conn.execute("""
        SELECT alias_name, canon_name
        FROM category_value_alias
        WHERE attr_key=?
    """, (key,)).fetchall()
    for alias, canon in rows or []:
        a = (alias or "").strip().lower()
        c = (canon or "").strip().lower()
        if not a or not c:
            continue
        syn[c].add(a)
        syn[c].add(c)  # include canon zelf

    # Per category override – eerste keus voor deze category
    if category_gid:
        rows2 = conn.execute("""
            SELECT alias_name, canon_name
            FROM category_value_alias_cat
            WHERE category_gid=? AND attr_key=?
        """, (category_gid, key)).fetchall()
        for alias, canon in rows2 or []:
            a = (alias or "").strip().lower()
            c = (canon or "").strip().lower()
            if not a or not c:
                continue
            syn[c].add(a)
            syn[c].add(c)

    # Zorg dat elke canon minstens zichzelf bevat
    for c in list(syn.keys()):
        syn[c].add(c)
    return syn

# ── Core: extract values for one definition from RAW payload/row ────────────
def extract_values_for_definition_from_payload(
    *,
    definition: Dict[str, Any],
    payload: Dict[str, Any],
    top_n: Optional[int] = None,
    conn: Optional[sqlite3.Connection] = None,
    category_gid: Optional[str] = None,
    product_id: Optional[int] = None,
) -> List[str]:
    ns  = (definition.get("namespace") or "category").strip()
    key = (definition.get("key") or "").strip()
    allowed = [str(x).strip() for x in (definition.get("allowed_values") or []) if str(x).strip()]
    if not key or not allowed:
        return []

    # shop-context (optioneel) voor plugins
    shop_ctx = {}
    if conn is not None and product_id is not None:
        try:
            shop_ctx = _get_shop_context_for_product(conn, product_id)
        except Exception:
            shop_ctx = {}

    # 1+2) plugins in hiërarchie
    for plug in _load_value_plugins_chain(ns, key, category_gid):
        vals = plug(
            definition, payload,
            conn=conn, category_gid=category_gid, product_id=product_id, shop=shop_ctx
        ) or []
        if vals:
            allowed_lc_map = {a.lower(): a for a in allowed}
            vals = [allowed_lc_map[v.strip().lower()] for v in vals if v.strip().lower() in allowed_lc_map]
            seen=set(); out=[]
            for v in vals:
                s=str(v).strip()
                if not s: continue
                lc=s.lower()
                if lc in seen: continue
                seen.add(lc); out.append(s)
            if top_n is not None and top_n > 0:
                out = out[:top_n]
            if out:
                return out

    # 3) fallback: generieke teller (met synoniemen uit DB)
    text = _join_payload_text(payload)
    tokens = _tokens(text)                     # ← BELANGRIJK: tokens één keer bouwen
    counts: List[Tuple[str, int]] = []

    syn_map: dict[str, set[str]] = {}
    if conn is not None:
        try:
            syn_map = _synonyms_map_for_attr(conn, key=key, category_gid=category_gid)
        except Exception:
            syn_map = {}

    # structured exact matches
    tags = payload.get("tags") or payload.get("tag") or []
    if isinstance(tags, str):
        tags = [t.strip() for t in tags.split(",")]
    tags_lc = {str(t).strip().lower() for t in (tags or []) if str(t).strip()}

    opt_values: List[str] = []
    opts = payload.get("options") or {}
    if isinstance(opts, dict):
        for v in opts.values():
            if isinstance(v, list):
                opt_values.extend([str(x).strip() for x in v])
            else:
                opt_values.append(str(v).strip())
    elif isinstance(opts, list):
        for o in opts:
            vv = (o.get("values") or [])
            if isinstance(vv, list):
                opt_values.extend([str(x).strip() for x in vv])

    var_values: List[str] = []
    for var in (payload.get("variants") or []):
        sel = var.get("selectedOptions") or var.get("selected_options") or []
        if isinstance(sel, list):
            for so in sel:
                var_values.append(str(so.get("value") or "").strip())
        var_values.append(str(var.get("title") or "").strip())

    opt_lc = [v.lower() for v in opt_values if v]
    var_lc = [v.lower() for v in var_values if v]

    for canon in allowed:
        canon_lc = canon.lower()
        terms = syn_map.get(canon_lc, {canon_lc})  # canon + synoniemen (lowercase)
        c = 0
        # vrije tekst → gebruik tokens
        for term in terms:
            c += _count_occurrences_in_text(text, tokens, term)  # ← FIX: tokens meegeven
        # structured exact matches
        c += sum(1 for t in tags_lc if t in terms)
        c += sum(1 for v in opt_lc if v in terms)
        c += sum(1 for v in var_lc if v in terms)
        if c > 0:
            counts.append((canon, c))

    counts.sort(key=lambda x: (-x[1], allowed.index(x[0]) if x[0] in allowed else 10**6))
    vals = [v for v, c in counts]
    if top_n is not None and top_n > 0:
        vals = vals[:top_n]
    return vals

def load_category_attr_policies(conn: sqlite3.Connection) -> dict[str, dict[str, int]]:
    """
    Lees policy-vlaggen uit category_attribute_meta.
    Retour: { attr_key: {"enabled_in_db":0/1, "write_empty_db":0/1,
                         "push_to_shop":0/1, "write_empty_shop":0/1} }
    Ontbrekende keys krijgen veilige defaults (enabled=1, empty=0).
    """
    rows = conn.execute("""
        SELECT attr_key,
               COALESCE(enabled_in_db,1),
               COALESCE(write_empty_db,0),
               COALESCE(push_to_shop,1),
               COALESCE(write_empty_shop,0)
        FROM category_attribute_meta
    """).fetchall()
    pol: dict[str, dict[str,int]] = {}
    for r in rows or []:
        k = (r[0] or "").strip().lower()
        if not k:
            continue
        pol[k] = {
            "enabled_in_db":    int(r[1]),
            "write_empty_db":   int(r[2]),
            "push_to_shop":     int(r[3]),
            "write_empty_shop": int(r[4]),
        }
    return pol

def _valid_keys_for_category(conn: sqlite3.Connection, category_gid: str) -> set[str]:
    """Welke category.* keys bestaan er voor deze category in de cache? (lowercase)"""
    rows = conn.execute("""
        SELECT DISTINCT attribute_name
        FROM category_value_cache
        WHERE category_gid=?
    """, (category_gid,)).fetchall()
    return {(r[0] or "").strip().lower() for r in (rows or []) if r and r[0]}


def push_category_metafields_to_shop(
    conn: sqlite3.Connection,
    *,
    product_gid: str,
    category_gid: str,
    values_by_key: dict[str, list[str]],     # kandidaten per key (exacte keynamen; case-insensitive verwerkt)
    namespace: str = "category",
    progress: ProgressCb = None,
) -> dict:
    """
    Policy-aware DB → Shopify push van category.*:
      - Respecteert category_attribute_meta:
          push_to_shop      : 0 ⇒ skip deze key
          write_empty_shop  : 1 ⇒ leeg [] mag gezet worden (anders skip)
      - Filtert keys op geldigheid voor deze category (category_value_cache).
      - Normaliseert/alias/filtert kandidaten via ensure_and_set_category_metafield(..., conn=...)
      - Indien write_empty_shop=1 en values leeg zijn, zet een lege lijst met juiste type
        (list.single_line_text_field of list.reference).

    Retour: {"written": n, "skipped": m, "empty_pushed": e, "errors": [...]}
    """
    pol = load_category_attr_policies(conn)  # { key: {...} }
    valid = _valid_keys_for_category(conn, category_gid)

    written = 0
    skipped = 0
    empty_pushed = 0
    errors: list[dict] = []

    # normaliseer keys naar lowercase (zonder canonicalisatie)
    for raw_key, raw_vals in (values_by_key or {}).items():
        key = (raw_key or "").strip().lower()
        p   = pol.get(key, {})
        # policy: alleen pushen als toegestaan
        if p.get("push_to_shop", 1) == 0:
            skipped += 1
            continue

        # key moet voor deze category bestaan
        if key not in valid:
            skipped += 1
            continue

        # kandidaten trimmen
        vals = [str(v).strip() for v in (raw_vals or []) if str(v).strip()]

        if not vals:
            # lege set: pushen alleen als 'write_empty_shop=1'
            if p.get("write_empty_shop", 0) == 1:
                try:
                    # juiste type bepalen voor de lege set
                    mtype = get_category_metafield_type(key, namespace=namespace) or ""
                    if mtype == "list.single_line_text_field":
                        errs = set_category_metafield_text_list(product_gid, namespace, key, [])
                    elif mtype == "list.reference":
                        errs = set_category_metafield_reference_list(product_gid, namespace, key, [])
                    elif mtype == "list.metaobject_reference":
                        errs = set_category_metafield_metaobject_refs(product_gid, namespace, key, [])
                    else:
                        errs = [{"message": f"unsupported metafield type for empty set: {mtype}"}]
                    if errs:
                        errors.extend({"key": key, **e} for e in errs)
                    else:
                        empty_pushed += 1
                        _emit(progress, {"event": "metafields_pushed", "key": f"{namespace}.{key}", "values": []})
                except Exception as e:
                    errors.append({"key": key, "message": str(e)})
                    _emit(progress, {"event": "error", "stage": f"cat.{key}", "reason": str(e)})
            else:
                skipped += 1
            continue

        # niet-leeg: normaliseren/alias/filteren + zetten
        try:
            res = ensure_and_set_category_metafield(
                owner_id=product_gid,
                category_id=category_gid,
                key=key,
                candidate_values=vals,
                namespace=namespace,
                conn=conn,     # DB-aware alias & allowed filtering
            )
            if res.get("errors"):
                errors.extend({"key": key, **e} for e in (res["errors"] or []))
                _emit(progress, {"event": "warn", "stage": f"cat.{key}", "errors": res["errors"]})
            else:
                written += 1
                _emit(progress, {"event": "metafields_pushed", "key": f"{namespace}.{key}", "values": res.get("written")})
        except Exception as e:
            errors.append({"key": key, "message": str(e)})
            _emit(progress, {"event": "error", "stage": f"cat.{key}", "reason": str(e)})

    return {"written": written, "skipped": skipped, "empty_pushed": empty_pushed, "errors": errors}

# ── Convenience: write all category.* from payload for a product ────────────
def write_category_metafields_from_payload(
    conn: sqlite3.Connection,
    *,
    product_id: int,
    payload: Dict[str, Any],
    top_n_per_field: Optional[int] = None,
    write_empty_keys: bool = False,          # blijft bestaan, maar per key overschreven door policy
    force_keys: Optional[List[str]] = None,
    progress: Optional[Callable[[dict], None]] = None,
    debug: bool = False,
) -> Dict[str, Any]:
    """
    Voor de productcategorie: haal DB-backed definities op, extraheer waarden uit RAW payload
    en schrijf naar product_metafields (namespace='category') — met respect voor policy in
    category_attribute_meta:

      - enabled_in_db = 0  ⇒ skip key volledig
      - write_empty_db = 0 ⇒ sla lege sets niet weg
      - write_empty_db = 1 ⇒ schrijf lege [] voor key

    Let op:
    - Dit is puur de **DB-laag** voor category-attributen (namespace 'category' in product_metafields).
    - Het daadwerkelijke pushen naar Shopify gebeurt via taxonomy-helpers
      (set_all_category_metafields_for_product / push_category_metafields_to_shop).
    """
    cat_gid = get_product_category_gid(conn, product_id)
    if not cat_gid:
        return {"written": 0, "skipped": 0, "note": "no category on product"}

    # definities voor deze category (intern als 'category.*' in de DB)
    defs = get_category_metafield_definitions_from_db(
        conn,
        category_gid=cat_gid,
        namespace="category",
    )
    if not defs:
        return {"written": 0, "skipped": 0, "note": "no definitions in DB"}

    if force_keys:
        force_set = {k.strip().lower() for k in force_keys}
        defs = [
            d for d in defs
            if (d.get("key") or "").strip().lower() in force_set
        ]

    pol = load_category_attr_policies(conn)  # { key: {...} }

    written = 0
    skipped = 0
    matched: Dict[str, List[str]] = {}

    # 1) Extract per definitie
    for d in defs:
        key = (d.get("key") or "").strip().lower()

        # policy: enabled?
        if pol.get(key, {}).get("enabled_in_db", 1) == 0:
            matched[key] = []  # voor debug/preview
            continue

        try:
            values = extract_values_for_definition_from_payload(
                definition=d,
                payload=payload,
                top_n=top_n_per_field,
                conn=conn,
                category_gid=cat_gid,
                product_id=product_id,
            ) or []
        except Exception as e:
            if progress:
                progress({
                    "event": "warn",
                    "stage": f"category_extract.{key}",
                    "product_id": product_id,
                    "reason": str(e),
                })
            values = []
        matched[key] = values

    # 2) Debug preview
    if debug:
        try:
            keys_dbg = [(d.get("key") or "").strip().lower() for d in defs]
            preview = {
                k: (v if len(v) <= 8 else v[:8] + ["…"])
                for k, v in matched.items()
            }
            line = {
                "event": "category_preview",
                "product_id": product_id,
                "category_gid": cat_gid,
                "keys": keys_dbg,
                "matched": preview,
            }
            if progress:
                progress(line)
            else:
                print(f"[category] {line}")
        except Exception:
            pass

    # 3) Schrijf naar product_metafields (namespace='category')
    for d in defs:
        key = (d.get("key") or "").strip().lower()
        p   = pol.get(key, {})
        if p.get("enabled_in_db", 1) == 0:
            skipped += 1
            continue

        values = matched.get(key, [])
        allow_empty = bool(p.get("write_empty_db", 0)) or bool(write_empty_keys)
        if not values and not allow_empty:
            skipped += 1
            continue

        val_json = _json.dumps(values or [], ensure_ascii=False)

        conn.execute(
            """
            INSERT INTO product_metafields
                (product_id, namespace, key, type, value, created_at, updated_at)
            VALUES (?, 'category', ?, 'list.single_line_text_field', ?, datetime('now'), datetime('now'))
            ON CONFLICT(product_id, namespace, key)
              DO UPDATE SET value     = excluded.value,
                            updated_at = excluded.updated_at
            """,
            (product_id, key, val_json),
        )
        written += 1

    if progress:
        progress({
            "event": "category_write",
            "product_id": product_id,
            "written": written,
            "skipped": skipped,
        })

    return {"written": written, "skipped": skipped}
# ====== GraphQL query strings ======

_CATEGORY_DEF_SEARCH_Q = """
query CatDefSearch($first: Int!, $after: String, $query: String!) {
  metafieldDefinitions(ownerType: PRODUCT, first: $first, after: $after, query: $query) {
    pageInfo { hasNextPage endCursor }
    nodes {
      id                # ← toevoegen
      namespace
      key
      type { name }
      validations { name value }
    }
  }
}
""".strip()

# --- Children via taxonomy.categories(childrenOf: ...) with paging (API 2025-10 on your shop) ---
_TAXO_CHILDREN_Q = """
query TaxonomyChildren($parentId: ID!, $after: String) {
  taxonomy {
    categories(childrenOf: $parentId, first: 250, after: $after) {
      pageInfo { hasNextPage endCursor }
      nodes {
        id
        name
        fullName
        isLeaf
        level
      }
    }
  }
}
""".strip()

# Alle nakomelingen van één root ophalen (platte lijst)
_TAXO_DESC_Q = """
query TaxonomyDescendants($rootId: ID!, $after: String) {
  taxonomy {
    categories(descendantsOf: $rootId, first: 250, after: $after) {
      pageInfo { hasNextPage endCursor }
      nodes {
        id
        name
        fullName
        isLeaf
        level
      }
    }
  }
}
""".strip()

_TAXO_ALL_CATS_Q = """
query TaxonomyAll($after: String) {
  taxonomy {
    categories(first: 250, after: $after) {
      pageInfo { hasNextPage endCursor }
      nodes {
        id
        name
        fullName
        isRoot
        isLeaf
        level
      }
    }
  }
}
""".strip()

# Attributen + waarden per category (Taxonomy API)
_TAXO_ATTRS_Q = """
query CategoryAttributes($id: ID!) {
  node(id: $id) {
    ... on TaxonomyCategory {
      id
      attributes(first: 250) {
        nodes {
          __typename
          ... on TaxonomyChoiceListAttribute {
            id
            name
            values(first: 250) {
              nodes { id name }
            }
          }
          # Eventuele andere subtypes kun je hier toevoegen, maar voor allowed values
          # hebben we alleen ChoiceList nodig.
          # ... on TaxonomyTextAttribute { id name }
          # ... on TaxonomyMeasurementAttribute { id name }
        }
      }
    }
  }
}
""".strip()

# Per-key definitie opvragen (oude directe handle; fallback)
_DEF_BY_HANDLE_Q = """
query OneCatDef($handle: String!) {
  metafieldDefinitionByOwnerTypeAndHandle(ownerType: PRODUCT, handle: $handle) {
    namespace
    key
    type { name }
    validations { name value }
  }
}
""".strip()

# Metafields schrijven
_METAFIELDS_SET_M = """
mutation MetafieldsSet($metafields: [MetafieldsSetInput!]!) {
  metafieldsSet(metafields: $metafields) {
    userErrors { field message }
  }
}
""".strip()

_CATEGORY_DEFS_Q = """
query CatDefs($first: Int!, $after: String) {
  metafieldDefinitions(ownerType: PRODUCT, first: $first, after: $after) {
    pageInfo { hasNextPage endCursor }
    nodes {
      namespace
      key
      type { name }
      validations { name value }
    }
  }
}
""".strip()

# ── Metafield Definition create/update (shop-level) ───────────────────────────
_METADEF_CREATE = """
mutation MetafieldDefinitionCreate($definition: MetafieldDefinitionInput!) {
  metafieldDefinitionCreate(definition: $definition) {
    createdDefinition { id name namespace key type { name } }
    userErrors { field message }
  }
}
""".strip()

_METADEF_UPDATE = """
mutation MetafieldDefinitionUpdate($id: ID!, $definition: MetafieldDefinitionUpdateInput!) {
  metafieldDefinitionUpdate(id: $id, definition: $definition) {
    updatedDefinition { id name namespace key type { name } }
    userErrors { field message }
  }
}
""".strip()

def _emit(progress, ev: dict):
    if progress and callable(progress):
        try:
            progress(ev)
        except Exception:
            pass
    else:
        # fallback: console logging wanneer geen progress callback is doorgegeven
        evt = ev.get("event", "?")
        print(f"[taxonomy] {evt} :: {ev}")

def _build_list_options_validation(values: List[str]) -> List[dict]:
    """Bouw Shopify 'list.options' validatie uit namenlijst (JSON serialized)."""
    import json as _json
    opts = [{"value": v} for v in values if v]
    return [{"name": "list.options", "value": _json.dumps(opts, ensure_ascii=False)}]

# ====== Shopify Admin GraphQL transport ======
def _get_shopify_config():
    if _SHOPIFY_CONFIG_OVERRIDE:
        return (
            str(_SHOPIFY_CONFIG_OVERRIDE.get("shop_url") or "").strip(),
            str(_SHOPIFY_CONFIG_OVERRIDE.get("api_version") or "2025-10").strip(),
            str(_SHOPIFY_CONFIG_OVERRIDE.get("access_token") or "").strip(),
        )

    try:
        from myshopmadeeasy import config as app_config
        db_path = Path(app_config.DB_PATH).expanduser()
        if not db_path.is_absolute():
            db_path = Path(app_config.BASE_DIR) / db_path
        cfg = _shopify_config_from_db_path(db_path)
        if cfg:
            return cfg
        shop = str(app_config.MY_SHOP_URL or "").strip()
        ver = str(app_config.MY_API_VERSION or "2025-10").strip()
        token = str(app_config.MY_ADMIN_API_ACCESS_TOKEN or "").strip()
        if shop and token:
            return shop, ver, token
    except Exception:
        pass

    try:
        from prodlink.config import SHOPIFY_SHOP, SHOPIFY_API_VERSION, SHOPIFY_TOKEN
        return SHOPIFY_SHOP, SHOPIFY_API_VERSION, SHOPIFY_TOKEN
    except Exception as e:
        raise RuntimeError("No Shopify taxonomy credentials available.") from e

def _admin_graphql_endpoint() -> tuple[str, dict]:
    shop, ver, token = _get_shopify_config()
    endpoint = f"https://{shop}/admin/api/{ver}/graphql.json"
    headers = {
        "Content-Type": "application/json",
        "X-Shopify-Access-Token": token,
    }
    return endpoint, headers

def _run_graphql(query: str, variables: dict | None = None, *, timeout: int = 30) -> dict:
    try:
        import requests
    except Exception as e:
        raise RuntimeError("requests is vereist voor Admin GraphQL") from e

    endpoint, headers = _admin_graphql_endpoint()
    try:
        resp = requests.post(
            endpoint,
            headers=headers,
            json={"query": query, "variables": variables or {}},
            timeout=timeout,
        )
        resp.raise_for_status()
        payload = resp.json() or {}
    except Exception as e:
        qname = (query.strip().split("\n", 1)[0] or "").strip()
        raise RuntimeError(f"GraphQL transport/JSON fout bij '{qname}': {e}") from e

    if payload.get("errors"):
        qname = (query.strip().split("\n", 1)[0] or "").strip()
        raise RuntimeError(f"GraphQL errors bij '{qname}': {payload['errors']}")

    data = payload.get("data")
    if data is None:
        qname = (query.strip().split("\n", 1)[0] or "").strip()
        raise RuntimeError(f"GraphQL: geen 'data' veld ontvangen bij '{qname}'")

    return data



# ====== Taxonomy ophalen & in DB schrijven (DB-only) ======
def _extract_code_from_id(gid: str) -> str:
    """gid://shopify/TaxonomyCategory/aa-30-12 → aa-30-12"""
    return (gid.rsplit("/", 1)[-1]).strip() if gid else ""


def _fetch_children(
    parent_id: str,
    after: Optional[str] = None,
    *,
    progress: Optional[Callable[[Dict[str, Any]], None]] = None
) -> tuple[list[dict], Optional[str]]:
    """Fetch directe children via taxonomy.categories(childrenOf:...), met paginatie."""
    data = _run_graphql(_TAXO_CHILDREN_Q, {"parentId": parent_id, "after": after})
    cats = (((data.get("taxonomy") or {}).get("categories")) or {})
    nodes = cats.get('nodes') or []
    page  = cats.get('pageInfo') or {}
    next_after = page.get('endCursor') if page.get('hasNextPage') else None
    _emit(progress, {"event": "tx.children", "parent": parent_id, "count": len(nodes), "next": bool(next_after)})
    return nodes, next_after

def _fetch_all_categories(*, progress: ProgressCb = None) -> List[Dict[str, Any]]:
    """Pagineer alle categories (zonder filter); retourneer lijst van nodes met id/name/fullName/isRoot/level."""
    out: List[Dict[str, Any]] = []
    after = None
    while True:
        data = _run_graphql(_TAXO_ALL_CATS_Q, {"after": after})
        cats = (((data or {}).get("taxonomy") or {}).get("categories") or {})
        nodes = cats.get("nodes") or []
        out.extend(nodes)
        page = cats.get("pageInfo") or {}
        _emit(progress, {"event": "tx.page", "count": len(nodes), "total": len(out)})
        if not page.get("hasNextPage"):
            break
        after = page.get("endCursor")
    _emit(progress, {"event": "tx.allcats.done", "total": len(out)})
    return out

def _fetch_descendants(
    parent_id: str,
    *,
    progress: Optional[Callable[[Dict[str, Any]], None]] = None
) -> List[Dict[str, Any]]:
    """
    BFS over de taxonomy subtree vanaf parent_id; levert platte lijst nodes (id/name/level/etc.).
    Gebruikt taxonomy.categories(childrenOf: ...) met paginatie.
    """
    out: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    queue: Deque[str] = deque([parent_id])

    _emit(progress, {"event": "desc_begin", "parent": parent_id})

    while queue:
        pid = queue.popleft()
        if pid in seen:
            continue
        seen.add(pid)

        after: Optional[str] = None
        while True:
            try:
                batch, after = _fetch_children(pid, after, progress=progress)
            except Exception as e:
                _emit(progress, {"event": "warn", "stage": "fetch_children", "parent": pid, "reason": str(e)})
                break

            if not batch:
                break

            out.extend(batch)

            # enqueue children for BFS
            for n in batch:
                cid = n.get("id")
                if cid and cid not in seen:
                    queue.append(cid)

            if not after:
                break

    _emit(progress, {"event": "desc_end", "parent": parent_id, "total": len(out)})
    return out

def _fetch_descendants_flat(
    root_id: str,
    *,
    progress: ProgressCb = None
) -> list[dict]:
    """Pagineer alle nakomelingen onder één root via taxonomy.categories(descendantsOf:...)."""
    out: list[dict] = []
    after = None
    while True:
        data = _run_graphql(_TAXO_DESC_Q, {"rootId": root_id, "after": after})
        branch = (((data or {}).get("taxonomy") or {}).get("categories") or {})
        nodes = branch.get("nodes") or []
        out.extend(nodes)
        page  = branch.get("pageInfo") or {}
        has_next = bool(page.get("hasNextPage"))
        after    = page.get("endCursor")
        _emit(progress, {"event": "tx.desc_page", "root": root_id, "count": len(nodes), "total": len(out), "has_next": has_next})
        if not has_next:
            break
    return out

def _reconstruct_tree_from_fullnames(flat_nodes: list[dict], root_id: str, root_name: str) -> dict:
    """
    Bouw nested subtree uit platte lijst met velden: id, name, fullName.
    Parent = fullName zonder laatste segment. Root met eigen id/name bovenaan.
    """
    # normaliseer fullName
    def _norm_full(s: str) -> str:
        return re.sub(r"\s+", " ", (s or "")).strip()

    # maak basis map: fullName -> node dict
    by_full: Dict[str, Dict[str, Any]] = {}
    for n in flat_nodes:
        full = _norm_full(n.get("fullName") or n.get("name") or "")
        by_full[full] = {"id": n["id"], "name": n.get("name") or "", "children": []}

    # voeg expliciete root toe (sommige API’s geven hem niet terug in de lijst)
    root_full = _norm_full(root_name)
    if root_full not in by_full:
        by_full[root_full] = {"id": root_id, "name": root_name, "children": []}

    # koppel kinderen aan parents o.b.v. fullName
    roots: List[Dict[str, Any]] = []
    for full, node in by_full.items():
        if full == root_full:
            roots.append(node)
            continue
        parts = [p.strip() for p in full.split(">") if p.strip()]
        parent_full = " > ".join(parts[:-1]) if len(parts) > 1 else root_full
        parent = by_full.get(_norm_full(parent_full))
        if parent:
            parent["children"].append(node)
        else:
            # valt terug naar root als parentnaam niet gevonden is
            roots.append(node)

    return roots[0] if roots else {"id": root_id, "name": root_name, "children": []}

def _build_tree_from_fullnames(all_nodes: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Bouw nested boom uit flat lijst met velden: id, name, fullName, isRoot, level.
    Parent wordt afgeleid via fullName zonder laatste segment.
    """
    # normaliseer fullName; fallback op name
    for n in all_nodes:
        fn = n.get("fullName") or n.get("name") or ""
        n["_full"] = re.sub(r"\s+", " ", str(fn)).strip()
        n["_name"] = (n.get("name") or "").strip()

    # indexen
    by_full: Dict[str, Dict[str, Any]] = {n["_full"]: {"id": n["id"], "name": n["_name"], "children": []} for n in all_nodes}
    roots: List[Dict[str, Any]] = []

    # parent bepalen
    for n in all_nodes:
        full = n["_full"]
        if not full:
            continue
        parts = [p.strip() for p in full.split(">")]
        parts = [p for p in parts if p]
        if len(parts) <= 1 or n.get("isRoot"):
            # top-level
            roots.append(by_full[full])
            continue
        parent_full = " > ".join(parts[:-1])
        parent = by_full.get(parent_full)
        if parent:
            parent["children"].append(by_full[full])
        else:
            # geen expliciete parent gevonden → behandel als root
            roots.append(by_full[full])

    return {"name": "Shopify Product Taxonomy", "children": roots}

# ==========================================================
# Root categories ophalen en volledige taxonomy opbouwen
# ==========================================================
# --- Root categories via taxonomy.categories (API 2025-10) ---
# --- Root categories via taxonomy.categories (zonder query-arg; filter op isRoot in code) ---
# --- Paged categories (no query arg), filter on isRoot in code ---
_TAXO_ROOTS_PAGED_Q = """
query TaxonomyRootCategories($after: String) {
  taxonomy {
    categories(first: 250, after: $after) {
      pageInfo { hasNextPage endCursor }
      nodes {
        id
        name
        isRoot
        isLeaf
        level
      }
    }
  }
}
""".strip()

def fetch_root_categories_from_api(
    *,
    progress: Optional[Callable[[Dict[str, Any]], None]] = None
) -> dict[str, str]:
    """Haal top-level categorieën via paginatie; filter in code op isRoot."""
    roots: dict[str, str] = {}
    after = None
    try:
        while True:
            data = _run_graphql(_TAXO_ROOTS_PAGED_Q, {"after": after})
            cats = (((data or {}).get("taxonomy") or {}).get("categories") or {})
            for n in (cats.get("nodes") or []):
                if n.get("isRoot"):
                    nm = (n.get("name") or "").strip()
                    gid = (n.get("id") or "").strip()
                    if nm and gid:
                        roots[nm] = gid
                        _emit(progress, {"event": "root_found", "name": nm})
            page = cats.get("pageInfo") or {}
            if not page.get("hasNextPage"):
                break
            after = page.get("endCursor")
        if roots:
            _emit(progress, {"event": "roots_paged_ok", "count": len(roots)})
            return roots
    except Exception as e:
        _emit(progress, {"event": "warn", "stage": "roots_paged", "reason": str(e)})

    # Fallback op bekende codes (optioneel – je had dit al)
    fallback = {
        "Apparel & Accessories": "gid://shopify/TaxonomyCategory/aa",
        "Health & Beauty":       "gid://shopify/TaxonomyCategory/hb",
        "Home & Garden":         "gid://shopify/TaxonomyCategory/hg",
        "Electronics":           "gid://shopify/TaxonomyCategory/el",
        "Toys & Games":          "gid://shopify/TaxonomyCategory/tg",
        "Food & Beverage":       "gid://shopify/TaxonomyCategory/fb",
        "Arts & Entertainment":  "gid://shopify/TaxonomyCategory/ae",
        "Office Supplies":       "gid://shopify/TaxonomyCategory/os",
        "Sporting Goods":        "gid://shopify/TaxonomyCategory/sp",
        "Vehicles & Parts":      "gid://shopify/TaxonomyCategory/ve",
    }
    roots = {}
    for nm, gid in fallback.items():
        kids, _ = _fetch_children(gid, None, progress=progress)
        if kids:
            roots[nm] = gid
            _emit(progress, {"event": "root_valid", "name": nm})
    return roots

def build_combined_taxonomy_tree(conn: sqlite3.Connection, *, progress: ProgressCb = None) -> Dict[str, Any]:
    # 1) actieve roots uit DB:
    rows = conn.execute("SELECT name, id FROM shopify_taxonomy_roots WHERE COALESCE(active,1)=1 ORDER BY name").fetchall()
    roots_map = {r["name"]: r["id"] for r in rows} if rows else {}

    if not roots_map:
        # fallback: valideer bekende roots met één childrenOf-pagina (of laat je bestaande fallback staan)
        roots_map = fetch_root_categories_from_api(progress=progress)
        if roots_map:
            with conn:
                for nm, gid in roots_map.items():
                    conn.execute("""
                        INSERT INTO shopify_taxonomy_roots (id, name, active, fetched_at)
                        VALUES (?, ?, 1, datetime('now'))
                        ON CONFLICT(id) DO UPDATE SET name=excluded.name, active=1
                    """, (gid, nm))

    full_children: List[Dict[str, Any]] = []
    subtrees: List[Dict[str, Any]] = []

    for nm, gid in roots_map.items():
        _emit(progress, {"event": "root_begin", "name": nm, "gid": gid})
        flat = _fetch_descendants_flat(gid, progress=progress)   # << descendantsOf pad
        if not flat:
            # Root-only categories like Gift Cards have no descendants but still
            # belong in the local taxonomy table.
            _emit(progress, {"event": "root_empty", "name": nm, "mode": "root_only"})
            subtrees.append({"id": gid, "name": nm, "children": []})
            continue
        subtree = _reconstruct_tree_from_fullnames(flat, gid, nm) # << fullName reconstruct
        subtrees.append(subtree)
        _emit(progress, {"event": "root_done", "name": nm, "nodes": len(flat)})

    _emit(progress, {"event": "tx.build.done", "roots": len(subtrees)})
    return {"name": "Shopify Product Taxonomy", "children": subtrees}

def store_root_categories_in_db(conn: sqlite3.Connection, roots: dict[str, str]) -> int:
    """Sla opgehaalde root categories op in de tabel shopify_taxonomy_roots."""
    if not roots:
        return 0
    with conn:
        for name, gid in roots.items():
            code = gid.rsplit("/", 1)[-1]
            conn.execute("""
                INSERT INTO shopify_taxonomy_roots (id, name, code, fetched_at)
                VALUES (?, ?, ?, datetime('now'))
                ON CONFLICT(id) DO UPDATE SET
                    name=excluded.name,
                    code=excluded.code,
                    fetched_at=datetime('now');
            """, (gid, name, code))
    return len(roots)


def load_root_categories_from_db(conn: sqlite3.Connection) -> dict[str, str]:
    """Lees eerder opgeslagen root categories uit de database."""
    rows = conn.execute(
        "SELECT name, id FROM shopify_taxonomy_roots ORDER BY name"
    ).fetchall()
    return {r[0]: r[1] for r in rows or []}





def _utcnow_iso_z() -> str:
    """Altijd ISO8601 met Z (UTC)."""
    return datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")

def _parse_dt_utc(s: Optional[str]) -> Optional[datetime]:
    """Parseer DB-waarde als UTC (ondersteunt 'YYYY-MM-DD HH:MM:SS' en ISO8601)."""
    if not s:
        return None
    s = s.strip()
    # ISO? (met of zonder 'Z')
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        pass
    # SQLite 'YYYY-MM-DD HH:MM:SS'
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except Exception:
        return None

def _get_latest_taxonomy_update(conn: sqlite3.Connection) -> Optional[datetime]:
    row = conn.execute("SELECT MAX(updated_at) FROM shopify_taxonomy_nodes").fetchone()
    return _parse_dt_utc(row[0] if row else None)

def _is_taxonomy_stale(conn: sqlite3.Connection, *, max_age_days: int) -> bool:
    latest = _get_latest_taxonomy_update(conn)
    if latest is None:
        return True
    now_utc = datetime.now(timezone.utc)
    return (now_utc - latest) > timedelta(days=max_age_days)


def _missing_active_root_nodes(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    rows = conn.execute(
        """
        SELECT r.id, r.name
          FROM shopify_taxonomy_roots r
          LEFT JOIN shopify_taxonomy_nodes n
            ON n.id = r.id
         WHERE COALESCE(r.active, 1) = 1
           AND n.id IS NULL
         ORDER BY r.name
        """
    ).fetchall()
    return [(str(r[0] or ""), str(r[1] or "")) for r in (rows or [])]


def _traverse_nodes_for_db(node: Dict[str, Any], parent_id: Optional[str], level: int) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    nid = node.get("id")
    name = node.get("name", "")
    full_path = node.get("full_path", name) or name
    code = _extract_code_from_id(nid or "")
    out.append({
        "id": nid, "code": code, "name": name, "parent_id": parent_id,
        "level": level, "path": full_path, "is_root": 1 if parent_id is None else 0, "active": 1,
    })
    for ch in (node.get("children") or []):
        out.extend(_traverse_nodes_for_db(ch, nid, level + 1))
    return out

def enrich_taxonomy_tree(tree: Dict[str, Any]) -> Dict[str, Any]:
    def traverse(node: Dict[str, Any], prefix: str = "") -> Dict[str, Any]:
        name = node.get("name", "")
        full_path = (f"{prefix} > {name}" if prefix else name).strip()
        raw_segments = [name] + full_path.split(" > ")
        kw_flat: List[str] = []
        for seg in raw_segments:
            seg = seg or ""
            seg = re.sub(r"\s+", " ", seg).strip()
            parts = re.split(r"[^A-Za-z]+", seg.lower())
            for p in parts:
                if not p:
                    continue
                if p.endswith("ies"):
                    p = re.sub(r"ies$", "y", p)
                elif re.search(r"(sses|shes|ches|xes|zes)$", p):
                    p = re.sub(r"es$", "", p)
                elif p.endswith("s") and not p.endswith("ss"):
                    p = re.sub(r"s$", "", p)
                kw_flat.append(p)
        seen = set(); keywords: List[str] = []
        for k in kw_flat:
            if k not in seen:
                seen.add(k); keywords.append(k)
        enriched = dict(node)
        enriched["full_path"] = full_path
        enriched["keywords"] = keywords
        if node.get("children"):
            enriched["children"] = [traverse(ch, full_path) for ch in node["children"]]
        return enriched

    root = dict(tree)
    if root.get("children"):
        root["children"] = [traverse(ch) for ch in root["children"]]
    return root

def _filter_roots(tree: Dict[str, Any], conn: Optional[sqlite3.Connection] = None) -> Dict[str, Any]:
    """
    Beperk de top-level children van de taxonomy-boom tot een expliciete set root-ids.
    Resolutie van te behouden ids:
      1) Als globale ROOT_NODE_IDS is gezet en niet leeg → gebruik die.
      2) Anders, als conn is meegegeven → lees actieve roots uit shopify_taxonomy_roots (active=1).
      3) Als er geen filter bekend is → geef tree ongewijzigd terug.
    """
    # 1) start met in-memory filter als aanwezig
    keep_ids: set[str] = set(ROOT_NODE_IDS)

    # 2) Zo niet, haal actieve root-ids uit DB
    if not keep_ids and conn is not None:
        try:
            rows = conn.execute(
                "SELECT id FROM shopify_taxonomy_roots WHERE COALESCE(active,1)=1"
            ).fetchAll()  # some drivers use fetchall(); adjust if needed
        except Exception:
            # fallback als fetchAll niet bestaat in jouw sqlite wrapper
            rows = conn.execute(
                "SELECT id FROM shopify_taxonomy_roots WHERE COALESCE(active,1)=1"
            ).fetchall()
        keep_ids = { (r[0] if isinstance(r, (tuple, list)) else r["id"]) for r in (rows or []) }

    # 3) Geen filter? Niet knippen; return originele boom
    if not keep_ids:
        return tree

    # 4) Filter top-level children; accepteer zowel exacte gid als code-match
    def _code(x: Optional[str]) -> str:
        try:
            return (x or "").rsplit("/", 1)[-1]
        except Exception:
            return ""

    keep_codes = {_code(g) for g in keep_ids}
    children = []
    for ch in (tree.get("children") or []):
        gid = (ch.get("id") or "").strip()
        code = _code(gid)
        if gid in keep_ids or code in keep_codes:
            children.append(ch)

    # Geef dezelfde root terug met gefilterde children
    filtered = dict(tree)
    filtered["children"] = children
    return filtered

def store_taxonomy_in_db(conn: sqlite3.Connection, tree: Dict[str, Any]) -> int:
    if "full_path" not in (tree or {}):
        tree = enrich_taxonomy_tree(tree)
    rows: List[Dict[str, Any]] = []
    for root in (tree.get("children") or []):
        rows.extend(_traverse_nodes_for_db(root, parent_id=None, level=0))
    # schrijf idempotent
    now = _utcnow_iso_z()
    with conn:
        for r in rows:
            conn.execute("""
                         INSERT INTO shopify_taxonomy_nodes (id, code, name, parent_id, level, path, is_root, active, updated_at)
                         VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
                         ON CONFLICT(id) DO UPDATE SET code=excluded.code,
                                                       name=excluded.name,
                                                       parent_id=excluded.parent_id,
                                                       level=excluded.level,
                                                       path=excluded.path,
                                                       is_root=excluded.is_root,
                                                       active=1,
                                                       updated_at=?
                         """,
                         (r["id"], r["code"], r["name"], r["parent_id"], r["level"], r["path"], r["is_root"], now, now))
    return len(rows)

from datetime import datetime, timezone

def fetch_and_store_taxonomy_db(
    conn: sqlite3.Connection,
    *,
    max_age_days: int = 30,
    force: bool = False,
    progress: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> dict:
    """Refresh taxonomy in DB if stale or if force=True. Emits rich debug events."""
    emit = progress if callable(progress) else (lambda ev: None)

    latest = _get_latest_taxonomy_update(conn)
    total_now = conn.execute("SELECT COUNT(*) FROM shopify_taxonomy_nodes").fetchone()[0]
    missing_roots = _missing_active_root_nodes(conn)
    emit({
        "event": "tx.precheck",
        "latest": str(latest) if isinstance(latest, datetime) else None,
        "total_now": int(total_now),
        "force": bool(force),
        "max_age_days": int(max_age_days),
        "missing_active_roots": len(missing_roots),
    })

    # Short-circuit wanneer cache recent is en niet geforceerd
    if not force and isinstance(latest, datetime):
        age_s = (datetime.now(timezone.utc) - latest).total_seconds()
        emit({"event": "tx.guard", "age_s": int(age_s), "threshold_s": int(max_age_days * 86400)})
        if age_s < max_age_days * 86400 and not missing_roots:
            emit({"event": "done", "nodes": 0, "updated": False, "total_in_db": int(total_now)})
            return {"nodes": 0, "updated": False}
        if missing_roots:
            emit({
                "event": "tx.guard_override",
                "reason": "missing_active_roots",
                "roots": [name for _, name in missing_roots],
            })

    # Boom bouwen o.b.v. actieve roots
    tree = build_combined_taxonomy_tree(conn, progress=progress)
    roots_in_tree = len(tree.get("children") or [])
    emit({"event": "tx.tree_ready", "roots": roots_in_tree})

    if not roots_in_tree:
        emit({
            "event": "warn",
            "stage": "build",
            "reason": "No active roots / builder produced empty tree; enable roots or fix root fetch.",
        })
        emit({"event": "done", "nodes": 0, "updated": False, "total_in_db": int(total_now)})
        return {"nodes": 0, "updated": False}

    written = store_taxonomy_in_db(conn, tree)
    emit({"event": "tx.store", "written": int(written)})

    # Markeer alles als ververst
    now_iso = _utcnow_iso_z()
    with conn:
        conn.execute(
            "UPDATE shopify_taxonomy_nodes SET updated_at=? WHERE updated_at IS NULL OR updated_at < ?",
            (now_iso, now_iso),
        )

    # ===== Post-rebuild: per-category cache + globale definities =====
    try:
        # Als er nog geen gebruikte categorieën zijn (verse DB) → scan alle leafs
        category_col = _products_category_column(conn)
        have_used = bool(
            category_col and conn.execute(
                f"SELECT 1 FROM products WHERE {category_col} IS NOT NULL AND TRIM({category_col}) <> '' LIMIT 1"
            ).fetchone()
        )
        only_used = have_used  # False bij vers; True zodra products categorieën hebben

        emit({"event": "cvc.begin", "note": f"refresh_category_value_cache (only_used={only_used})"})
        cvc = refresh_category_value_cache(
            conn,
            only_used_categories=only_used,
            max_categories=None,
            ensure_fresh=False,        # taxonomy net ververst
            max_age_days=max_age_days,
            keys=None,                 # alle attributes
        )
        emit({"event": "cvc.done",
              "visited": int(cvc.get("visited_categories", 0)),
              "rows_upserted": int(cvc.get("rows_upserted", 0))})

        emit({"event": "defs.begin", "note": "fetch_all_category_definitions_any + store_category_definitions_in_db"})
        defs = fetch_all_category_definitions_any()
        defs_stats = store_category_definitions_in_db(conn, defs)
        emit({"event": "defs.done",
              "defs": int(defs_stats.get("defs", 0)),
              "values_upserted": int(defs_stats.get("values_upserted", 0))})
    except Exception as e:
        emit({"event": "warn", "stage": "post_rebuild_cache_defs", "reason": str(e)})

    final_total = conn.execute("SELECT COUNT(*) FROM shopify_taxonomy_nodes").fetchone()[0]
    emit({"event": "done", "nodes": int(written), "updated": True, "total_in_db": int(final_total)})
    return {"nodes": int(written), "updated": True}

def auto_update_taxonomy(conn: sqlite3.Connection, *, max_age_days: int = 30, force: bool = False) -> dict:
    """
    Stille auto-update: doet niks wanneer de taxonomy jonger is dan max_age_days.
    """
    return fetch_and_store_taxonomy_db(conn, max_age_days=max_age_days, force=force)

# ====== Boom + keyword-index uit de DB ======
def _load_tree_from_db(conn: sqlite3.Connection) -> Dict[str, Any]:
    conn.row_factory = sqlite3.Row
    rows = conn.execute("""
        SELECT id, name, parent_id, path, COALESCE(active,1) AS active
        FROM shopify_taxonomy_nodes
        WHERE COALESCE(active,1)=1
        ORDER BY level, path
    """).fetchall()
    if not rows:
        return {"name": "Shopify Product Taxonomy", "children": []}

    by_id: dict[str, dict] = {}
    children: dict[str, list] = {}
    roots: list = []

    for r in rows:
        nid = r["id"]
        node = {
            "id": nid, "name": r["name"], "full_path": r["path"] or r["name"], "children": []
        }
        by_id[nid] = node
        parent = r["parent_id"]
        if parent:
            children.setdefault(parent, []).append(node)
        else:
            roots.append(node)

    for pid, chs in children.items():
        if pid in by_id:
            by_id[pid]["children"] = chs

    return {"name": "Shopify Product Taxonomy", "children": roots}

def _count_nodes(node: Dict[str, Any]) -> int:
    total = 1
    for ch in (node.get("children") or []):
        total += _count_nodes(ch)
    return total

def fetch_category_attribute_values_map(category_id: str) -> dict[str, dict[str, str]]:
    """
    Lees per category de 'choice list' attributen en hun waarden (name->gid).
    Keys en value-namen in LOWERCASE voor cache-consistentie.
    """
    data = _run_graphql(_TAXO_ATTRS_Q, {"id": category_id})
    out: dict[str, dict[str, str]] = {}
    node = (data or {}).get("node") or {}
    attrs = (((node.get("attributes") or {}).get("nodes")) or [])
    for a in attrs:
        if not a or (a.get("__typename") or "") != "TaxonomyChoiceListAttribute":
            continue
        aname = ((a.get("name") or "").strip().lower())
        values = (((a.get("values") or {}).get("nodes")) or [])
        vmap: dict[str, str] = {}
        for v in values:
            vid = (v.get("id") or "").strip()
            vname = (v.get("name") or "").strip().lower()
            if vid and vname:
                vmap[vname] = vid
        if aname and vmap:
            out[aname] = vmap
    return out

def build_keyword_index(tree: Dict[str, Any]) -> Dict[str, Dict[str, str]]:
    idx: Dict[str, Dict[str, str]] = {}
    def collect(node: Dict[str, Any]):
        if node.get("children"):
            for ch in node["children"]:
                collect(ch)
        else:
            info = {"id": node.get("id",""), "name": node.get("name",""), "path": node.get("full_path","")}
            for kw in (node.get("keywords") or []):
                idx.setdefault(kw, info)
    for ch in (tree.get("children") or []):
        collect(ch)
    return idx

def load_taxonomy_from_db(conn: sqlite3.Connection) -> Tuple[Dict[str, Any], Dict[str, Dict[str, str]]]:
    raw = _load_tree_from_db(conn)
    enriched = enrich_taxonomy_tree(raw)
    filtered = _filter_roots(enriched, conn)   # <= let op: conn meesturen
    kw_index = build_keyword_index(filtered)
    return filtered, kw_index

_TAX_CACHE: Optional[Dict[str, Any]] = None
_KW_CACHE: Optional[Dict[str, Dict[str, str]]] = None
def init_taxonomy_from_db(conn: sqlite3.Connection) -> None:
    global _TAX_CACHE, _KW_CACHE
    _TAX_CACHE, _KW_CACHE = load_taxonomy_from_db(conn)

def get_cached_taxonomy() -> Tuple[Dict[str, Any] | None, Dict[str, Dict[str, str]] | None]:
    return _TAX_CACHE, _KW_CACHE

# ====== Category-definities dynamisch inlezen (namespace="category") ======
def _parse_allowed_values_from_validations(validations: list[dict]) -> list[str]:
    """
    Haal toegestane waarden uit Shopify 'validations'.
    """
    import json as _json
    if not validations:
        return []

    CANDIDATE_NAMES = {
        "enum", "options", "list.options", "in", "list.one_of", "one_of"
    }

    for v in validations or []:
        nm = (v.get("name") or "").strip().lower()
        if nm not in CANDIDATE_NAMES:
            continue

        raw = (v.get("value") or "").strip()
        if not raw:
            return []

        # 1) JSON
        try:
            parsed = _json.loads(raw)
            if isinstance(parsed, dict):
                vals = parsed.get("values") or parsed.get("enum") or []
                if isinstance(vals, list):
                    out = []
                    for x in vals:
                        if isinstance(x, dict):
                            out.append(str(x.get("value") or x.get("label") or "").strip())
                        else:
                            out.append(str(x).strip())
                    return [s for s in out if s]
                return [str(vals).strip()] if str(vals).strip() else []
            if isinstance(parsed, list):
                out = []
                for x in parsed:
                    if isinstance(x, dict):
                        val = str(x.get("value") or x.get("label") or "").strip()
                        if val:
                            out.append(val)
                    else:
                        val = str(x).strip()
                        if val:
                            out.append(val)
                return out
        except Exception:
            pass

        # 2) CSV fallback
        if "," in raw:
            return [s.strip() for s in raw.split(",") if s.strip()]

        # 3) Plain string fallback
        return [raw]

    return []

def seed_root_actives_from_csv(
    conn: sqlite3.Connection,
    csv_text: str,
    *,
    progress: ProgressCb = None,
) -> dict:
    """
    Neemt CSV-tekst met regels "Naam,<0|1>" (zoals je voorbeeld) en zet de 'active' vlag
    in shopify_taxonomy_roots. Ontbrekende roots worden opgezocht via de API (paginatie),
    gefilterd op isRoot en dan ge-upsert. Roots die niet in Shopify bestaan worden gelogd
    als 'missing'.
    Voorbeeld CSV:
        Animals & Pet Supplies,1
        Apparel & Accessories,1
        "Food, Beverages & Tobacco",1
        Mature,0
    Retourneert: {"updated": N, "inserted": M, "missing": [...], "total_active": X}
    """
    _emit(progress, {"event": "roots_seed_start"})

    # 1) verzamel gewenste staten uit CSV
    desired: dict[str, int] = {}
    for line in (csv_text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        # eenvoudige CSV parse: splits op eerste komma, strip quotes/spaces
        if "," not in line:
            continue
        name_part, active_part = line.split(",", 1)
        name = name_part.strip().strip('"').strip()
        try:
            active = 1 if int(active_part.strip()) != 0 else 0
        except Exception:
            # sta 'true/false' of 'yes/no' toe
            v = active_part.strip().lower()
            active = 1 if v in ("1", "true", "yes", "y") else 0
        if name:
            desired[name] = active

    if not desired:
        return {"updated": 0, "inserted": 0, "missing": [], "total_active": 0}

    # 2) bestaande roots in DB ophalen (naam -> gid)
    existing: dict[str, str] = {}
    try:
        for row in conn.execute("SELECT name, id FROM shopify_taxonomy_roots"):
            n = (row[0] or "").strip()
            gid = (row[1] or "").strip()
            if n and gid:
                existing[n] = gid
    except Exception:
        # als de tabel nog niet bestaat, wordt die bij eerste upsert aangemaakt door jouw schema
        pass

    _emit(progress, {"event": "roots_existing", "count": len(existing)})

    # 3) alle root-categorieën uit API ophalen (paginatie) en in map zetten (naam -> gid)
    api_roots: dict[str, str] = {}
    try:
        api_roots = fetch_root_categories_from_api(progress=progress)  # gebruikt paginatie + isRoot-filter
    except Exception as e:
        _emit(progress, {"event": "warn", "stage": "fetch_roots_api", "reason": str(e)})

    # 4) upsert per gewenste rij
    updated = 0
    inserted = 0
    missing: list[str] = []

    with conn:
        for name, active in desired.items():
            gid = (existing.get(name) or api_roots.get(name))
            if not gid:
                # niet gevonden in DB en niet in API-root set → log als missing
                missing.append(name)
                _emit(progress, {"event": "warn", "stage": "root_missing", "name": name})
                continue

            # upsert in shopify_taxonomy_roots
            conn.execute(
                """
                INSERT INTO shopify_taxonomy_roots (id, name, active)
                VALUES (?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET name=excluded.name, active=excluded.active
                """,
                (gid, name, int(active)),
            )
            if name in existing:
                updated += 1
            else:
                inserted += 1

    # 5) samenvatten + totaal actieve tellen
    total_active = conn.execute(
        "SELECT COUNT(*) FROM shopify_taxonomy_roots WHERE COALESCE(active,1)=1"
    ).fetchone()[0]

    res = {"updated": updated, "inserted": inserted, "missing": missing, "total_active": int(total_active)}
    _emit(progress, {"event": "roots_seed_done", **res})
    return res

def fetch_all_category_definitions(page_size: int = 100) -> list[dict]:
    """
    Haal alle product-metafielddefinities op en filter lokaal op namespace=="category".
    Retour: [{"key": "...", "type": "...", "values": [...]}, ...]
    """
    import json as _json
    out: list[dict] = []
    after = None
    page_idx = 0
    while True:
        data = _run_graphql(_CATEGORY_DEFS_Q, {"first": page_size, "after": after})
        root = (data.get("metafieldDefinitions") or {})
        nodes = root.get("nodes") or []
        if page_idx == 0 and not nodes:
            raise RuntimeError("Geen metafieldDefinitions.nodes ontvangen (controleer API-versie en token scopes).")

        for n in nodes:
            ns = (n.get("namespace") or "").strip().lower()
            if ns != "category":
                continue
            key = (n.get("key") or "").strip()
            if not key:
                continue
            mtype = ((n.get("type") or {}).get("name") or "single_line_text_field").strip()
            vals = _parse_allowed_values_from_validations(n.get("validations") or [])
            if not out:
                print("[debug] first category node:", key, mtype, _json.dumps(n.get("validations") or [], ensure_ascii=False))
            out.append({"key": key, "type": mtype, "values": vals})

        page = root.get("pageInfo") or {}
        if not page.get("hasNextPage"):
            break
        after = page.get("endCursor")
        page_idx += 1
    if page_idx == 0 and not nodes:
        return []
    return out

def fetch_all_category_definitions_any(page_size: int = 100) -> list[dict]:
    """
    Eerst proberen met server-side filter (namespace:category), anders brede fetch.
    """
    out: list[dict] = []
    try:
        after = None
        while True:
            data = _run_graphql(_CATEGORY_DEF_SEARCH_Q, {
                "first": page_size,
                "after": after,
                "query": "namespace:category"
            })
            root = (data.get("metafieldDefinitions") or {})
            nodes = root.get("nodes") or []
            for n in nodes:
                ns = (n.get("namespace") or "").strip().lower()
                if ns != "category":
                    continue
                key = (n.get("key") or "").strip()
                if not key:
                    continue
                mtype = ((n.get("type") or {}).get("name") or "single_line_text_field").strip()
                vals = _parse_allowed_values_from_validations(n.get("validations") or [])
                out.append({"key": key, "type": mtype, "values": vals})
            page = root.get("pageInfo") or {}
            if not page.get("hasNextPage"):
                break
            after = page.get("endCursor")
    except Exception:
        pass
    if out:
        return out
    return fetch_all_category_definitions(page_size=page_size)

def store_category_definitions_in_db(conn: sqlite3.Connection, defs: list[dict]) -> dict:
    created = 0
    meta = 0
    with conn:
        for d in (defs or []):
            key = (d.get("key") or "").strip()
            if not key:
                continue
            mtype = (d.get("type") or "single_line_text_field").strip()
            vals = d.get("values") or []
            conn.execute("""
                INSERT INTO category_attribute_meta(attr_key, type, updated_at)
                VALUES (?, ?, datetime('now'))
                ON CONFLICT(attr_key) DO UPDATE
                  SET type=excluded.type, updated_at=excluded.updated_at
            """, (key, mtype))
            meta += 1
            for idx, val in enumerate(vals):
                if not val:
                    continue
                conn.execute("""
                    INSERT INTO category_attribute_values(attr_key, value, sort_order, is_active, updated_at)
                    VALUES (?, ?, ?, 1, datetime('now'))
                    ON CONFLICT(attr_key, value) DO UPDATE
                      SET sort_order=excluded.sort_order, is_active=1, updated_at=excluded.updated_at
                """, (key, val, idx))
                created += 1
    return {"defs": meta, "values_upserted": created}


# --- DB-only: aggregate allowed values for selected category.* keys from the live Taxonomy into DB ---
def refresh_category_allowed_values_from_taxonomy(
    conn: sqlite3.Connection,
    *,
    keys: Optional[Sequence[str]] = None,
    only_used_categories: bool = True,
    max_categories: Optional[int] = None,
    ensure_fresh: bool = True,
    max_age_days: int = 30,
    combine: str = "union",          # "union" | "intersection" | "frequency"
    min_count: int = 1,              # gebruikt bij combine="frequency"
    use_cache: bool = False,         # True => lees uit category_value_cache i.p.v. live GraphQL
) -> dict:
    """
    Aggregeer 'category.*' *namen* DB-breed en persist in category_attribute_meta/values (type 'list.reference').
    combine:
      - "union"        → neem waarde als die in >=1 category voorkomt
      - "intersection" → neem waarde als die in *alle* bezochte categories voorkomt
      - "frequency"    → neem waarde als die in >= min_count categories voorkomt
    """
    if ensure_fresh:
        try:
            auto_update_taxonomy(conn, max_age_days=max_age_days)
        except Exception:
            pass

    # categorieën bepalen
    if only_used_categories:
        category_col = _products_category_column(conn)
        rows = (
            conn.execute(
                f"SELECT DISTINCT {category_col} FROM products WHERE {category_col} IS NOT NULL AND TRIM({category_col}) <> ''"
            ).fetchall()
            if category_col
            else []
        )
        cat_ids = [r[0] for r in rows if r and r[0]]
    else:
        try:
            rows = conn.execute("SELECT id FROM v_shopify_taxonomy_leafs").fetchall()
        except Exception:
            rows = conn.execute("""
                SELECT n.id
                FROM shopify_taxonomy_nodes n
                LEFT JOIN shopify_taxonomy_nodes c ON c.parent_id=n.id AND COALESCE(c.active,1)=1
                WHERE c.id IS NULL AND COALESCE(n.active,1)=1
                ORDER BY n.path
            """).fetchall()
        cat_ids = [r[0] for r in rows if r and r[0]]
    if max_categories is not None:
        cat_ids = cat_ids[: max(0, int(max_categories))]
    if not cat_ids:
        return {"visited_categories": 0, "defs": 0, "values_upserted": 0}

    want = {k.strip().lower() for k in (keys or [])} if keys else None
    visited = 0

    # aggregatie-structuren
    if combine == "intersection":
        inter: Dict[str, Optional[Set[str]]] = {}
    elif combine == "frequency":
        from collections import Counter, defaultdict as _dd
        counts: Dict[str, Counter] = _dd(Counter)
    else:  # union
        accum: Dict[str, Set[str]] = defaultdict(set)

    # loop categories
    for cid in cat_ids:
        if use_cache:
            # 🧩 Lees alles uit lokale cache (inclusief value_gid)
            rows = conn.execute("""
                                SELECT attribute_name, value_name, value_gid
                                FROM category_value_cache
                                WHERE category_gid = ?
                                """, (cid,)).fetchall()
            per_cat: Dict[str, Dict[str, str]] = defaultdict(dict)
            for a, v, gid in rows or []:
                if not a or not v:
                    continue
                a2 = (a or "").strip().lower()
                v2 = (v or "").strip().lower()
                if v2 not in per_cat[a2]:
                    per_cat[a2][v2] = str(gid or "").strip()
        else:
            try:
                mapping = fetch_category_attribute_values_map(cid)  # {attr_lower: {value_lower: gid}}
            except Exception:
                continue
            per_cat = mapping or {}

        # 🧩 Normaliseer naar sets van value_names (voor aggregatie)
        visited += 1
        for attr_lower, vmap in per_cat.items():
            if want is not None and attr_lower not in want:
                continue
            if not vmap:
                continue
            value_names = set(vmap.keys())
            if combine == "intersection":
                if attr_lower not in inter:
                    inter[attr_lower] = set(value_names)
                else:
                    inter[attr_lower] &= set(value_names)
            elif combine == "frequency":
                counts[attr_lower].update(value_names)
            else:  # union
                accum[attr_lower].update(value_names)

    # beslis-eindresultaat per combine
    if combine == "intersection":
        final_map = {a: sorted(inter.get(a) or []) for a in (inter.keys() if want is None else want)}
        final_map = {a: v for a, v in final_map.items() if v}
    elif combine == "frequency":
        k = max(1, int(min_count))
        final_map = {}
        for a, ctr in (counts or {}).items():
            if want is not None and a not in want:
                continue
            names = sorted([v for v, cnt in ctr.items() if cnt >= k])
            if names:
                final_map[a] = names
    else:  # union
        final_map = {a: sorted(list(vs)) for a, vs in (accum or {}).items() if (not want or a in want)}

    # persist naar category_attribute_* tabellen
    defs: List[dict] = [{"key": a, "type": "list.reference", "values": names}
                        for a, names in sorted(final_map.items())]
    stats = store_category_definitions_in_db(conn, defs) if defs else {"defs": 0, "values_upserted": 0}
    return {"visited_categories": visited, **stats}
# ====== Category metafields: attributen/waarden + zetten ======

def refresh_category_value_cache(
    conn: sqlite3.Connection,
    *,
    only_used_categories: bool = True,
    max_categories: Optional[int] = None,
    ensure_fresh: bool = True,
    max_age_days: int = 30,
    keys: Optional[Sequence[str]] = None,
) -> dict:
    """
    Vult (of ververst) category_value_cache met name->gid mapping per category & attribuut.
    - only_used_categories=True: scan DISTINCT products.shopify_category_id
      anders: scan alle leaf-nodes.
    - keys: beperk tot subset (bv. ["color","material"]); None = alle choice-lists.
    Retour: {"visited_categories": N, "rows_upserted": K}
    """
    if ensure_fresh:
        try:
            auto_update_taxonomy(conn, max_age_days=max_age_days)
        except Exception:
            pass

    # bepaal te scannen categories
    if only_used_categories:
        category_col = _products_category_column(conn)
        rows = (
            conn.execute(
                f"SELECT DISTINCT {category_col} FROM products WHERE {category_col} IS NOT NULL AND TRIM({category_col}) <> ''"
            ).fetchall()
            if category_col
            else []
        )
        cat_ids = [r[0] for r in rows if r and r[0]]
    else:
        try:
            rows = conn.execute("SELECT id FROM v_shopify_taxonomy_leafs").fetchall()
        except Exception:
            rows = conn.execute("""
                SELECT n.id
                FROM shopify_taxonomy_nodes n
                LEFT JOIN shopify_taxonomy_nodes c ON c.parent_id=n.id AND COALESCE(c.active,1)=1
                WHERE c.id IS NULL AND COALESCE(n.active,1)=1
                ORDER BY n.path
            """).fetchall()
        cat_ids = [r[0] for r in rows if r and r[0]]
    if max_categories is not None:
        cat_ids = cat_ids[: max(0, int(max_categories))]

    want = {k.strip().lower() for k in (keys or [])} if keys else None
    upserted = 0
    visited = 0
    now = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")

    with conn:
        for cid in cat_ids:
            try:
                mapping = fetch_category_attribute_values_map(cid)  # {attr_lower: {value_lower: gid}}
            except Exception:
                continue
            visited += 1
            for attr_lower, vmap in (mapping or {}).items():
                if want is not None and attr_lower not in want:
                    continue
                for vname_lower, vgid in (vmap or {}).items():
                    if not vname_lower or not vgid:
                        continue
                    conn.execute("""
                        INSERT INTO category_value_cache(category_gid, attribute_name, value_name, value_gid, updated_at)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(category_gid, attribute_name, value_name) DO UPDATE
                          SET value_gid=excluded.value_gid, updated_at=excluded.updated_at
                    """, (cid, attr_lower, vname_lower, vgid, now))
                    upserted += 1
    return {"visited_categories": visited, "rows_upserted": upserted}


def get_category_value_map(
    conn: sqlite3.Connection, *, category_gid: str, attr_key: str
) -> Dict[str, str]:
    """
    Leest name->gid mapping uit de cache voor één category+attribuut.
    Retour: {value_name_lower: taxonomy_value_gid}
    """
    rows = conn.execute("""
        SELECT value_name, value_gid
        FROM category_value_cache
        WHERE category_gid=? AND attribute_name=?
    """, (category_gid, attr_key.strip().lower())).fetchall()
    return { (r[0] or "").strip().lower(): (r[1] or "").strip() for r in rows or [] }

def resolve_taxonomy_value_ids_for_names(category_id: str, attribute_name: str, candidate_names: list[str]) -> list[str]:
    """
    Map tekstuele kandidaten naar TaxonomyValue GIDs o.b.v. de gekozen categorie.
    """
    attr_map = fetch_category_attribute_values_map(category_id)
    lookup = attr_map.get((attribute_name or "").strip().lower()) or {}
    out: list[str] = []
    seen: set[str] = set()
    for raw in (candidate_names or []):
        k = (raw or "").strip().lower()
        if not k:
            continue
        val_id = lookup.get(k) or lookup.get(k.replace("-", " ").strip())
        if val_id and val_id not in seen:
            out.append(val_id); seen.add(val_id)
    return out

def fetch_metafield_definition_by_ns_and_key(namespace: str, key: str) -> dict:
    q = f"namespace:{(namespace or '').strip()} key:{(key or '').strip()}"
    after = None
    while True:
        data = _run_graphql(_CATEGORY_DEF_SEARCH_Q, {"first": 50, "after": after, "query": q})
        root = (data.get("metafieldDefinitions") or {})
        nodes = root.get("nodes") or []
        for n in nodes:
            ns = (n.get("namespace") or "").strip().lower()
            kk = (n.get("key") or "").strip()
            if ns == (namespace or "").strip().lower() and kk == key:
                mtype = ((n.get("type") or {}).get("name") or "").strip()
                vals = _parse_allowed_values_from_validations(n.get("validations") or [])
                return {
                    "id": (n.get("id") or "").strip(),   # ← toevoegen
                    "namespace": ns,
                    "key": kk,
                    "type": mtype,
                    "values": vals,
                }
        page = root.get("pageInfo") or {}
        if not page.get("hasNextPage"):
            break
        after = page.get("endCursor")
    return {}

def fetch_metafield_definition_by_ns_and_key(namespace: str, key: str) -> dict:
    q = f"namespace:{(namespace or '').strip()} key:{(key or '').strip()}"
    after = None
    while True:
        data = _run_graphql(_CATEGORY_DEF_SEARCH_Q, {"first": 50, "after": after, "query": q})
        root = (data.get("metafieldDefinitions") or {})
        nodes = root.get("nodes") or []
        for n in nodes:
            ns = (n.get("namespace") or "").strip().lower()
            kk = (n.get("key") or "").strip()
            if ns == (namespace or "").strip().lower() and kk == key:
                mtype = ((n.get("type") or {}).get("name") or "").strip()
                vals = _parse_allowed_values_from_validations(n.get("validations") or [])
                return {"namespace": ns, "key": kk, "type": mtype, "values": vals}
        page = root.get("pageInfo") or {}
        if not page.get("hasNextPage"):
            break
        after = page.get("endCursor")
    return {}

def get_category_metafield_type(key: str, namespace: str | None = None) -> str:
    """
    Bepaal het type van een category-metafield.

    Correct gedrag voor jouw architectuur:
    - We gebruiken uitsluitend namespace="category".
    - Geen fallback naar namespace="shopify" meer.
    - Als er geen definitie bestaat → return "" (caller handelt dit af).
    """

    # 1) Als expliciet namespace gegeven is (bijv. "category"), probeer alleen díe
    if namespace:
        d = fetch_metafield_definition_by_ns_and_key(namespace, key)
        if d:
            return (d.get("type") or "").strip()

    # 2) Standaard: ALLEEN namespace="category"
    d = fetch_metafield_definition_by_ns_and_key("category", key)
    if d:
        return (d.get("type") or "").strip()

    # 3) Fallback: definitions uit taxonomy (list.* types)
    d = fetch_category_definition_by_key(key)
    return (d.get("type") or "").strip()

def set_category_metafield_reference_list(owner_id: str, namespace: str, key: str, value_gids: list[str]) -> list[dict]:
    """
    Zet een 'list.reference' metafield met JSON-array van GIDs (TaxonomyValue IDs).
    """
    import json as _json
    metafields = [{
        "ownerId": owner_id,
        "namespace": namespace,
        "key": key,
        "type": "list.reference",
        "value": _json.dumps([gid for gid in (value_gids or []) if gid])
    }]
    data = _run_graphql(_METAFIELDS_SET_M, {"metafields": metafields})
    return (((data or {}).get("metafieldsSet") or {}).get("userErrors") or [])

def set_category_metafield_text_list(owner_id: str, namespace: str, key: str, values: list[str]) -> list[dict]:
    """
    Zet een 'list.single_line_text_field' metafield met JSON-array van strings.
    """
    import json as _json
    clean = [str(v).strip() for v in (values or []) if str(v).strip()]
    metafields = [{
        "ownerId": owner_id,
        "namespace": namespace,
        "key": key,
        "type": "list.single_line_text_field",
        "value": _json.dumps(clean)
    }]
    data = _run_graphql(_METAFIELDS_SET_M, {"metafields": metafields})
    return (((data or {}).get("metafieldsSet") or {}).get("userErrors") or [])

def _allowed_value_names_for_category_from_cache(
    conn: sqlite3.Connection, category_id: str, attr_key: str
) -> set[str]:
    """
    Haal acceptabele display-namen (lowercased) uit category_value_cache
    voor exact deze category + attribuut-key (zonder canonicalisatie).
    """
    rows = conn.execute("""
        SELECT value_name
        FROM category_value_cache
        WHERE category_gid=? AND attribute_name=?
    """, (category_id, attr_key)).fetchall()
    return {(r[0] or "").strip().lower() for r in (rows or []) if r and r[0]}


def set_category_metafield_metaobject_refs(owner_id: str, namespace: str, key: str, entry_ids: list[str]) -> list[dict]:
    """
    Zet een 'list.metaobject_reference' metafield via 'references'.
    """
    metafields = [{
        "ownerId": owner_id,
        "namespace": namespace,
        "key": key,
        "type": "list.metaobject_reference",
        "references": {"values": [eid for eid in (entry_ids or []) if eid]}
    }]
    data = _run_graphql(_METAFIELDS_SET_M, {"metafields": metafields})
    return (((data or {}).get("metafieldsSet") or {}).get("userErrors") or [])

def _maybe_renormalize_values(
    conn: sqlite3.Connection,
    category_gid: str,
    key: str,
    values: list[str],
) -> list[str]:
    """
    Tweede-ronde normalisatie vóór push:
      1) trim + dedupe
      2) alias-normalisatie (per category override → globaal)
      3) filter op allowed set (category_value_cache) indien beschikbaar
    """
    raw = [str(v).strip() for v in (values or []) if str(v).strip()]
    if not raw:
        return []

    # allowed set uit cache (lowercased)
    allowed = _allowed_value_names_for_category_from_cache(conn, category_gid, key)

    # snel pad: alles al allowed
    if allowed and all(v.lower() in allowed for v in raw):
        seen=set(); out=[]
        for v in raw:
            lc=v.lower()
            if lc in seen: continue
            seen.add(lc); out.append(v)
        return out

    # alias-lookups
    def _norm_one(v: str) -> str:
        lc = v.lower()
        # per-category override
        rowc = conn.execute("""
            SELECT canon_name
            FROM category_value_alias_cat
            WHERE category_gid=? AND attr_key=? AND lower(alias_name)=?
            LIMIT 1
        """, (category_gid, key, lc)).fetchone()
        if rowc:
            return str(rowc[0]).strip()

        # globaal
        row = conn.execute("""
            SELECT canon_name
            FROM category_value_alias
            WHERE attr_key=? AND lower(alias_name)=?
            LIMIT 1
        """, (key, lc)).fetchone()
        return str(row[0]).strip() if row else v

    rn = [_norm_one(v) for v in raw]

    # filter op allowed set indien beschikbaar
    if allowed:
        rn = [v for v in rn if v.lower() in allowed]

    # dedupe met behoud volgorde
    seen=set(); out=[]
    for v in rn:
        lc=v.lower()
        if lc in seen: continue
        seen.add(lc); out.append(v)
    return out

def ensure_and_set_category_metafield(
    *,
    owner_id: str,
    category_id: str,
    key: str,
    candidate_values: list[str],
    namespace: str = "category",
    conn: sqlite3.Connection | None = None,   # ← optioneel voor filtering/alias
) -> dict:
    """
    Detecteer type en schrijf langs de juiste weg.
    - Als 'conn' is meegegeven: per category filteren tegen cache + alias-normalisatie.
    Retour: { "type": "...", "written": [...], "errors": [...] }
    """
    global ROOT_NODES, TAXONOMY_MAPPING

    # 0) normaliseer kandidaten (trim + ontdubbel)
    raw_candidates: list[str] = []
    seen_lc: set[str] = set()
    for v in (candidate_values or []):
        s = str(v).strip()
        if not s: continue
        lc = s.lower()
        if lc in seen_lc: continue
        seen_lc.add(lc); raw_candidates.append(s)

    # 1) DB-aware filtering/normalisatie (optioneel)
    if conn:
        raw_candidates = _maybe_renormalize_values(conn, category_id, key, raw_candidates)

    if not raw_candidates:
        return {"type": None, "written": [], "errors": [{"message": f"no valid values for {namespace}.{key}"}]}

    # 2) type bepalen
    mtype = get_category_metafield_type(key, namespace=namespace) or ""
    result = {"type": mtype or None, "written": [], "errors": []}
    if not mtype:
        result["errors"] = [{"message": f"metafield definition not found for '{namespace}.{key}'"}]
        return result

    # 3) schrijven
    if mtype == "list.reference":
        gids = resolve_taxonomy_value_ids_for_names(category_id, key, raw_candidates)
        errs = set_category_metafield_reference_list(owner_id, namespace, key, gids)
        result["written"] = gids; result["errors"] = errs; return result

    if mtype == "list.single_line_text_field":
        errs = set_category_metafield_text_list(owner_id, namespace, key, raw_candidates)
        result["written"] = raw_candidates; result["errors"] = errs; return result

    if mtype == "list.metaobject_reference":
        errs = set_category_metafield_metaobject_refs(owner_id, namespace, key, raw_candidates)
        result["written"] = raw_candidates; result["errors"] = errs; return result

    result["errors"] = [{"message": f"unsupported metafield type for '{namespace}.{key}': {mtype}"}]
    return result

def ensure_shop_category_text_definitions_from_db(conn: sqlite3.Connection) -> dict:
    """
    Maak/bewerk Shopify metafield-definities (namespace='category', ownerType=PRODUCT) op basis van je DB:
    - keys: dynamisch uit category_attribute_meta.attr_key
    - waarden: dynamisch uit category_value_cache (alle categorieën samengevoegd)
    Type: list.single_line_text_field + 'list.options' validatie.

    Return: {"created": n, "updated": m, "skipped": k, "note": "..."}
    """
    created = updated = skipped = 0

    # 1) dynamische lijst keys (bv. color, material, pattern, size, gender, age_group)
    rows_keys = conn.execute("SELECT DISTINCT attr_key FROM category_attribute_meta").fetchall()
    keys = [(r[0] or "").strip() for r in rows_keys if r and r[0]]
    if not keys:
        return {"created": 0, "updated": 0, "skipped": 0, "note": "no attributes in category_attribute_meta"}

    for key in keys:
        # 2) waarden dynamisch uit cache (alle categorieën)
        rows_vals = conn.execute("""
            SELECT DISTINCT value_name
            FROM category_value_cache
            WHERE attribute_name=?
        """, (key,)).fetchall()
        values = sorted({ (r[0] or "").strip() for r in rows_vals if r and (r[0] or "").strip() })
        if not values:
            # Geen waarden → definitie overslaan (je kunt ook expliciet aanmaken zonder opties, maar dit is veiliger)
            skipped += 1
            continue

        validations = _build_list_options_validation(values)

        # 3) bestaat de definitie op de shop?
        current = fetch_metafield_definition_by_ns_and_key("category", key)  # jij hebt deze helper al
        if not current:
            # CREATE
            payload = {
                "definition": {
                    "name": key.title(),
                    "namespace": "category",
                    "key": key,
                    "ownerType": "PRODUCT",
                    "type": "list.single_line_text_field",
                    "description": f"Auto-seeded category attribute '{key}'",
                    "validations": validations,
                }
            }
            resp = _run_graphql(_METADEF_CREATE, payload)
            errs = (((resp or {}).get("metafieldDefinitionCreate") or {}).get("userErrors")) or []
            if errs:
                skipped += 1  # je kunt hier ook raise doen; ik kies defensief overslaan
            else:
                created += 1
        else:
            # UPDATE (alleen als het type klopt)
            if (current.get("type") or "").strip() == "list.single_line_text_field":
                payload = {
                    "id": current.get("id"),
                    "definition": {
                        "validations": validations,
                        "description": f"Updated auto-seeded category attribute '{key}'",
                    }
                }
                resp = _run_graphql(_METADEF_UPDATE, payload)
                errs = (((resp or {}).get("metafieldDefinitionUpdate") or {}).get("userErrors")) or []
                if errs:
                    skipped += 1
                else:
                    updated += 1
            else:
                skipped += 1  # bestaand type (list.reference/metaobject_reference) – laat met rust

    return {"created": created, "updated": updated, "skipped": skipped, "note": "definitions synced from DB"}


def get_allowed_values_for_category(conn: sqlite3.Connection, category_gid: str) -> Dict[str, List[str]]:
    """
    Retourneert {attribute_name: [values,...]} uit category_value_cache voor één category.
    (attribute_name en value_name zoals in cache zijn opgeslagen — bij ons lowercase)
    """
    rows = conn.execute("""
        SELECT attribute_name, value_name
        FROM category_value_cache
        WHERE category_gid=?
        ORDER BY attribute_name, value_name
    """, (category_gid,)).fetchall()

    out: Dict[str, List[str]] = {}
    for a, v in rows or []:
        a = (a or "").strip()
        v = (v or "").strip()
        if not a or not v:
            continue
        out.setdefault(a, []).append(v)
    return out

# ====== Validatie helpers voor category.* waardes in DB (optioneel) ======
def load_allowed_values_map(conn: sqlite3.Connection) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    rows = conn.execute("""
        SELECT attr_key, value
        FROM category_attribute_values
        WHERE is_active=1
    """).fetchall()
    for attr, val in rows:
        out.setdefault(attr, set()).add(val)
    return out

def validate_category_items(conn: sqlite3.Connection, items: list[dict]) -> list[dict]:
    allowed_map = load_allowed_values_map(conn)
    if not items or not allowed_map:
        return items
    out = []
    for it in (items or []):
        ns = (it.get("namespace") or "").strip().lower()
        key = (it.get("key") or "").strip()
        typ = (it.get("type") or "").lower()
        if ns == "category" and key in allowed_map:
            allowed = allowed_map[key]
            v = it.get("value")
            if typ.startswith("list."):
                if isinstance(v, str):
                    v = [s.strip() for s in v.split(",") if s.strip()]
                if isinstance(v, list):
                    v = [x for x in v if x in allowed]
                else:
                    v = []
                if not v:
                    continue
                it = dict(it); it["value"] = v
            else:
                if not isinstance(v, str) or v not in allowed:
                    continue
        out.append(it)
    return out


def set_all_category_metafields_for_product(
    conn: sqlite3.Connection,
    *,
    product_gid: str,
    category_gid: str,
    candidates: dict[str, list[str]],
    namespace: str = "category",
    progress: ProgressCb = None,
) -> dict:
    """
    Zet alle category.* metafields die:
      - in de cache voor deze category bestaan (exacte key zoals in cache),
      - én kandidaten hebben in 'candidates'.
    """
    # geldige keys voor deze category (zoals in cache; bij ons lowercase)
    rows = conn.execute("""
        SELECT DISTINCT attribute_name
        FROM category_value_cache
        WHERE category_gid=?
    """, (category_gid,)).fetchall()
    valid_keys = {(r[0] or "").strip() for r in (rows or []) if r and r[0]}

    written = skipped = 0
    errors: list[dict] = []

    for key, vals in (candidates or {}).items():
        if key not in valid_keys or not vals:
            skipped += 1
            continue
        try:
            res = ensure_and_set_category_metafield(
                owner_id=product_gid,
                category_id=category_gid,
                key=key,
                candidate_values=vals,
                namespace=namespace,
                conn=conn,
            )
            if res.get("errors"):
                errors.extend(res["errors"] or [])
                _emit(progress, {"event": "warn", "stage": f"cat.{key}", "errors": res["errors"]})
            else:
                written += 1
                _emit(progress, {"event": "metafields_pushed", "key": f"{namespace}.{key}", "values": res.get("written")})
        except Exception as e:
            errors.append({"message": str(e), "key": key})
            _emit(progress, {"event": "error", "stage": f"cat.{key}", "reason": str(e)})

    return {"written": written, "skipped": skipped, "errors": errors}
