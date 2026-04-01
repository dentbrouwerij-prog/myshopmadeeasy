# src/prodlink/importers/taxonomy_pipeline.py
from __future__ import annotations
import sqlite3, requests, csv, io, re, json, time
from typing import Callable, Optional, Dict, Any, List, Tuple

# type voor AI-provider: ask_fn(prompt)->str (moet strict JSON teruggeven)
AskFn = Callable[[str], str]

_WORD = re.compile(r"[A-Za-z0-9]+")

def _norm(s: Optional[str]) -> str:
    return (s or "").strip()


# =============================================================================
# 1) GOOGLE TAXONOMY – download & opslaan
# =============================================================================
def download_gpc(locale: str = "en-US", timeout: int = 30) -> List[Tuple[str, str, str]]:
    """
    Download officiële Google Product Taxonomy per locale.
    Retourneert lijst (id, name, path).
    """
    # Google public URL patronen
    base = "https://www.google.com/basepages/producttype/taxonomy-with-ids.{locale}.txt"
    url  = base.format(locale=locale)
    r = requests.get(url, timeout=timeout)
    r.raise_for_status()
    text = r.text

    out: List[Tuple[str, str, str]] = []
    # Formaat: "<id> - <path>"
    for line in io.StringIO(text):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            # id - path
            if " - " not in line:
                continue
            part_id, part_path = line.split(" - ", 1)
            gpc_id = part_id.strip()
            path   = part_path.strip()
            # leaf = laatste segment
            leaf = path.split(">")[-1].strip()
            out.append((gpc_id, leaf, path))
        except Exception:
            continue
    return out

def upsert_shopify_taxonomy(conn: sqlite3.Connection, nodes: list[tuple[str, str, str, str | None, int]]) -> int:
    """
    Schrijf Shopify taxonomy nodes naar de tabel taxonomy_nodes.
    nodes = [(id, name, full_path, parent_id, level), ...]

    Returns aantal gewijzigde/ingevoegde nodes.
    """
    if not nodes:
        return 0

    count = 0
    with conn:
        for nid, name, path, parent_id, level in nodes:
            conn.execute(
                """
                INSERT INTO shopify_taxonomy_nodes (id, name, path, parent_id, level, is_root, active)
                VALUES (?, ?, ?, ?, ?, ?, 1)
                ON CONFLICT(id) DO UPDATE SET
                  name     = excluded.name,
                  path     = excluded.path,
                  parent_id= excluded.parent_id,
                  level    = excluded.level,
                  is_root  = excluded.is_root,
                  active   = 1
                """,
                (nid, name, path, parent_id, level, 1 if parent_id is None else 0),
            )
            count += 1
    return count

def upsert_gpc(conn: sqlite3.Connection, rows: List[Tuple[str, str, str]], locale: str = "en-US", version: Optional[str] = None) -> int:
    """
    Schrijf GPC rows (id, name, path) in gpc_nodes.
    """
    count = 0
    with conn:
        for gpc_id, name, path in rows:
            conn.execute(
                """
                INSERT INTO gpc_nodes (id, name, path, locale, version, active)
                VALUES (?, ?, ?, ?, ?, 1)
                ON CONFLICT(id) DO UPDATE SET
                  name    = excluded.name,
                  path    = excluded.path,
                  locale  = excluded.locale,
                  version = excluded.version,
                  active  = 1
                """,
                (gpc_id, name, path, locale, version)
            )
            count += 1
    return count


# =============================================================================
# 2) SHOPIFY TAXONOMY – fetchen via GraphQL (Admin API)
# =============================================================================
# in src/prod/importers/taxonomy_pipeline.py
def upsert_shopify_taxonomy_from_local_json(conn: sqlite3.Connection) -> int:
    """
    Lees Shopify taxonomy uit taxonomy.py / taxonomy_tree.json en schrijf naar taxonomy_nodes.
    Verwacht dat taxonomy.load_from_json() de boom met GIDs en full_path oplevert.
    """
    try:
        from prodlink.importers.taxonomy import load_from_json  # jouw module
    except Exception as e:
        print("taxonomy.py niet beschikbaar:", e)
        return 0

    # load_from_json(...) geeft bij jou (enriched_tree, mapping_dict) terug.
    try:
        enriched_tree, _ = load_from_json()  # gebruikt standaard TAXONOMY_JSON_PATH
    except Exception as e:
        print("Kon taxonomy_tree.json niet laden:", e)
        return 0

    # Flatten: verzamel (id, name, full_path, parent_id, level)
    nodes = []
    def walk(node: dict, parent_id: str | None, level: int):
        nid  = node.get("id")
        name = node.get("name", "")
        full = node.get("full_path") or node.get("fullPath") or name  # jouw enrich voegt 'full_path' toe
        if nid and name:
            nodes.append((nid, name, full, parent_id, level))
        for ch in node.get("children", []) or []:
            walk(ch, nid, level + 1)

    # boom heeft waarschijnlijk {"children":[...]}, kies alle roots
    for root in enriched_tree.get("children", []) or []:
        walk(root, None, 0)

    if not nodes:
        return 0

    # Upsert met je bestaande upsert-functie
    return upsert_shopify_taxonomy(conn, nodes)


# =============================================================================
# 3) MAPPING – exact, leaf, AI, handmatig
# =============================================================================
def _leaf(path: str) -> str:
    return (path or "").split(">")[-1].strip().lower()

def mapping_exact_paths(conn: sqlite3.Connection) -> int:
    """
    Exacte padmatch (case-insensitive) → confidence=1.0
    """
    sql = """
    INSERT INTO map_shopify_to_gpc (gpc_id, shopify_id, confidence)
    SELECT g.id, s.id, 1.0
    FROM gpc_nodes g
    JOIN shopify_taxonomy_nodes s
      ON LOWER(TRIM(g.path)) = LOWER(TRIM(s.path))
    ON CONFLICT(gpc_id) DO UPDATE SET
      shopify_id = excluded.shopify_id,
      confidence = excluded.confidence
    """
    cur = conn.execute(sql)
    return cur.rowcount or 0

def mapping_leaf_only(conn: sqlite3.Connection) -> int:
    """
    Alleen leaf (laatste segment exact gelijk, case-insensitive) → confidence=0.90
    Slaat alleen op waar nog geen mapping stond.
    """
    # Maak tijdelijke views in memory via Python
    g_rows = conn.execute("SELECT id, path FROM gpc_nodes").fetchall()
    s_rows = conn.execute("SELECT id, path FROM shopify_taxonomy_nodes").fetchall()

    # Leaf index voor Shopify
    by_leaf: Dict[str, List[Tuple[str, str]]] = {}
    for sid, spath in s_rows:
        lf = _leaf(spath or "")
        if not lf: continue
        by_leaf.setdefault(lf, []).append((sid, spath))

    inserted = 0
    with conn:
        for gid, gpath in g_rows:
            # sla over als al gemapped
            row = conn.execute("SELECT 1 FROM map_shopify_to_gpc WHERE gpc_id=? LIMIT 1", (gid,)).fetchone()
            if row: continue
            lf = _leaf(gpath or "")
            if not lf: continue
            cands = by_leaf.get(lf) or []
            if len(cands) == 1:
                sid, _ = cands[0]
                cur = conn.execute(
                    """
                    INSERT INTO map_shopify_to_gpc (gpc_id, shopify_id, confidence)
                    VALUES (?, ?, 0.90)
                    ON CONFLICT(gpc_id) DO NOTHING
                    """,
                    (gid, sid)
                )
                inserted += (cur.rowcount or 0)
            # bij meerdere kandidaten: laat AI/handmatig beslissen
    return inserted

def shopify_coverage_exact(conn: sqlite3.Connection) -> int:
    sql = """
    INSERT INTO map_shopify_to_gpc (shopify_id, gpc_id, confidence)
    SELECT s.id, g.id, 1.0
      FROM shopify_taxonomy_nodes s
      JOIN gpc_nodes g
        ON LOWER(TRIM(s.path)) = LOWER(TRIM(g.path))
    ON CONFLICT(shopify_id) DO UPDATE SET
      gpc_id     = excluded.gpc_id,
      confidence = excluded.confidence
    """
    cur = conn.execute(sql)
    return cur.rowcount or 0

def shopify_coverage_leaf(conn: sqlite3.Connection) -> int:
    def _leaf(path: str) -> str:
        return (path or "").split(">")[-1].strip().lower()

    s_rows = conn.execute("SELECT id, path FROM shopify_taxonomy_nodes").fetchall()
    g_rows = conn.execute("SELECT id, path FROM gpc_nodes").fetchall()

    by_leaf_gpc = {}
    for gid, gpath in g_rows:
        lf = _leaf(gpath)
        if lf:
            by_leaf_gpc.setdefault(lf, []).append(gid)

    inserted = 0
    with conn:
        for sid, spath in s_rows:
            # overslaan als al gemapt
            if conn.execute("SELECT 1 FROM map_shopify_to_gpc WHERE shopify_id=? LIMIT 1", (sid,)).fetchone():
                continue
            lf = _leaf(spath)
            if not lf:
                continue
            cands = by_leaf_gpc.get(lf) or []
            if len(cands) == 1:
                gid = cands[0]
                cur = conn.execute(
                    """
                    INSERT INTO map_shopify_to_gpc (shopify_id, gpc_id, confidence)
                    VALUES (?, ?, 0.90)
                    ON CONFLICT(shopify_id) DO UPDATE SET
                      gpc_id     = excluded.gpc_id,
                      confidence = excluded.confidence
                    """,
                    (sid, gid)
                )
                inserted += (cur.rowcount or 0)
    return inserted

# ------------------ AI stap ------------------

def _tok(s: str) -> List[str]:
    return [t.lower() for t in _WORD.findall(s or "")]

def _preselect_shopify_candidates(conn: sqlite3.Connection, gpc_path: str, top_k: int = 25) -> List[Tuple[str, str, float]]:
    if not gpc_path:
        return []
    src = set(_tok(gpc_path))
    leaf = gpc_path.split(">")[-1].strip()
    q = f"%{leaf}%"
    rows = conn.execute("SELECT id, path FROM shopify_taxonomy_nodes WHERE path LIKE ? LIMIT 600", (q,)).fetchall()
    scored: List[Tuple[str, str, float]] = []
    for sid, spath in rows:
        tgt = set(_tok(spath or ""))
        if not tgt: continue
        inter = src & tgt
        score = len(inter) / max(1, len(src))
        scored.append((str(sid), spath, score))
    scored.sort(key=lambda x: (-x[2], len(x[1])))
    return scored[:top_k]

_PROMPT = """You are mapping a Google Product Taxonomy (GPC) node to a Shopify Product Taxonomy node.

INPUT:
- GPC:
  id: {gpc_id}
  path: {gpc_path}
- Shopify candidates (id | path):
{cands}

TASK:
Pick exactly one best Shopify node for the given GPC node. Output strict JSON:
{{
  "shopify_id": "<ShopifyTaxonomyNodeID>",
  "shopify_path": "<full path as provided>",
  "confidence": <0.0-1.0>
}}
If you cannot choose, return {{}}.
"""

def mapping_ai(
    conn: sqlite3.Connection,
    *,
    ask_fn: AskFn,
    model_name: str = "ai-model",
    min_conf_store: float = 0.78,
    top_k: int = 25,
    limit: int = 200,
    dry_run: bool = False,
    progress: Optional[Callable[[dict], None]] = None,
) -> Dict[str, Any]:
    """
    AI-mapping voor resterende unmapped GPC's.
    """
    # pak unmapped
    rows = conn.execute("""
        SELECT n.id, n.path
        FROM gpc_nodes n
        LEFT JOIN map_shopify_to_gpc m ON m.gpc_id = n.id
        WHERE m.gpc_id IS NULL
        LIMIT ?
    """, (limit,)).fetchall()

    stored = 0
    total  = len(rows)
    for i, (gid, gpath) in enumerate(rows, start=1):
        cands = _preselect_shopify_candidates(conn, gpath or "", top_k=top_k)
        prompt = _PROMPT.format(
            gpc_id=gid, gpc_path=gpath or "",
            cands="\n".join(f"- {sid} | {spath}" for sid, spath, _ in cands) or "- (no candidates)"
        )
        raw = ""
        parsed = None
        sid = spath = None
        conf = 0.0
        status = "invalid"
        err = None
        try:
            raw = ask_fn(prompt)
            s = raw.strip()
            if s.startswith("```"):
                s = s.split("```", 2)[1]
            parsed = json.loads(s)
            sid   = _norm(parsed.get("shopify_id"))
            spath = _norm(parsed.get("shopify_path"))
            conf  = float(parsed.get("confidence") or 0.0)
            # valideren dat id in kandidaten zit
            cand_ids = {c[0] for c in cands}
            if sid and sid in cand_ids:
                if conf >= min_conf_store and not dry_run:
                    conn.execute(
                        """
                        INSERT INTO map_shopify_to_gpc (gpc_id, shopify_id, confidence)
                        VALUES (?, ?, ?)
                        ON CONFLICT(gpc_id) DO UPDATE SET
                          shopify_id = excluded.shopify_id,
                          confidence = excluded.confidence
                        """,
                        (gid, sid, conf)
                    )
                    stored += 1
                    status = "stored"
                else:
                    status = "skipped" if conf < min_conf_store else "skipped_dry_run"
            else:
                status = "invalid"
        except Exception as e:
            err = str(e)
            status = "error"
        finally:
            conn.execute(
                """
                INSERT INTO gpc_mapping_ai_audit
                  (gpc_id, gpc_path, prompt_json, model_name, raw_output, parsed_json,
                   chosen_id, chosen_path, confidence, status, error)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    gid, gpath or "",
                    json.dumps({"candidates":[{"id":c[0],"path":c[1],"score":c[2]} for c in cands]}, ensure_ascii=False),
                    model_name, raw,
                    json.dumps(parsed, ensure_ascii=False) if parsed is not None else None,
                    sid, spath, conf, status, err
                )
            )
        if progress:
            progress({"event":"ai_map", "i":i, "total":total, "gpc_id":gid, "status":status, "conf":conf})
        time.sleep(0.03)
    return {"total": total, "stored": stored}

def mapping_ai_shopify(
    conn: sqlite3.Connection,
    *,
    ask_fn: Callable[[str], str],
    model_name: str = "ai-model",
    min_conf_store: float = 0.78,
    top_k: int = 25,
    limit: int = 300,
    dry_run: bool = False,
    progress: Optional[Callable[[dict], None]] = None,
) -> Dict[str, Any]:
    """
    AI mapping op resterende Shopify nodes (v_shopify_unmapped) → map_shopify_to_gpc.
    - shortlist van GPC-kandidaten via leaf + token overlap
    - verwacht STRICT JSON: {"gpc_id":"...", "gpc_path":"...", "confidence":0.x}
    - schrijft alleen als confidence ≥ min_conf_store (tenzij dry_run=True)
    """

    import json, re

    def _tok(s: str) -> list[str]:
        return [t.lower() for t in re.findall(r"[A-Za-z0-9]+", s or "")]

    def _unwrap_json_text(s: str) -> str:
        """Strip ```json fences en eventuele 'json\\n' header."""
        if not s:
            return "{}"
        s = s.strip()
        if s.startswith("```"):
            parts = s.split("```")
            if len(parts) >= 2:
                core = parts[1].strip()
                # verwijder mogelijke 'json' taal-tag op eerste regel
                if core.lower().startswith("json"):
                    core = core.split("\n", 1)[1] if "\n" in core else ""
                return core.strip() or "{}"
        return s

    def preselect_gpc_candidates(shopify_path: str) -> list[tuple[str, str, float]]:
        leaf = (shopify_path or "").split(">")[-1].strip()
        q = f"%{leaf}%" if leaf else "%"
        cands = conn.execute(
            "SELECT id, path FROM gpc_nodes WHERE path LIKE ? LIMIT 600",
            (q,)
        ).fetchall()
        src = set(_tok(shopify_path))
        scored: list[tuple[str, str, float]] = []
        for gid, gpath in cands:
            tgt = set(_tok(gpath or ""))
            if not tgt:
                continue
            inter = src & tgt
            score = len(inter) / max(1, len(src))
            scored.append((str(gid), gpath, score))
        scored.sort(key=lambda x: (-x[2], len(x[1])))
        return scored[:top_k]

    prompt_tpl = """You map a Shopify taxonomy node to a Google Product Taxonomy node.

INPUT:
- Shopify:
  id: {shopify_id}
  path: {shopify_path}
- GPC candidates (id | path):
{cands}

TASK:
Pick exactly one best GPC id for the Shopify node. Output STRICT JSON only:
{{
  "gpc_id": "<GPC-ID-as-string>",
  "gpc_path": "<full path>",
  "confidence": <0.0-1.0>
}}
If you cannot choose, return {{}}.
"""

    rows = conn.execute(
        "SELECT shopify_id, shopify_path FROM v_shopify_unmapped LIMIT ?",
        (limit,)
    ).fetchall()

    stored = 0
    skipped = 0
    invalid = 0
    errors = 0
    total = len(rows)

    for i, r in enumerate(rows, start=1):
        sid = r["shopify_id"]
        spath = r["shopify_path"] or ""

        cands = preselect_gpc_candidates(spath)
        # Als we geen kandidaten hebben, geen zinloze prompt sturen
        if not cands:
            invalid += 1
            if progress:
                progress({"event": "ai_map", "i": i, "total": total, "shopify_id": sid,
                          "status": "invalid_no_candidates", "model": model_name, "conf": 0.0})
            continue

        prompt = prompt_tpl.format(
            shopify_id=sid,
            shopify_path=spath,
            cands="\n".join(f"- {gid} | {gpath}" for gid, gpath, _ in cands)
        )

        status = "invalid"
        conf = 0.0

        try:
            raw = ask_fn(prompt).strip()
            body = _unwrap_json_text(raw)
            ans = json.loads(body or "{}")

            gid  = str(ans.get("gpc_id") or "").strip()
            _gpth= str(ans.get("gpc_path") or "").strip()
            conf = float(ans.get("confidence") or 0.0)

            cand_ids = {c[0] for c in cands}
            if gid and gid in cand_ids:
                if conf >= min_conf_store and not dry_run:
                    cur = conn.execute(
                        """
                        INSERT OR REPLACE INTO map_shopify_to_gpc (shopify_id, gpc_id, confidence)
                        VALUES (?, ?, ?)
                        """,
                        (sid, gid, conf)
                    )
                    stored += (cur.rowcount or 0)
                    status = "stored"
                else:
                    skipped += 1
                    status = "skipped" if conf < min_conf_store else "skipped_dry_run"
            else:
                invalid += 1
                status = "invalid"

        except Exception as e:
            errors += 1
            status = f"error: {e}"

        if progress:
            progress({"event": "ai_map", "i": i, "total": total, "shopify_id": sid,
                      "status": status, "model": model_name, "conf": conf})

    return {"total": total, "stored": stored, "skipped": skipped, "invalid": invalid, "errors": errors}

# =============================================================================
# 4) Hoofd-API: end-to-end
# =============================================================================
def sync_google_and_shopify_taxonomies(
    conn: sqlite3.Connection,
    *,
    locale: str,
    gql_post: Optional[Callable[[str, Dict[str, Any]], Dict[str, Any]]] = None,
    google_timeout: int = 30,
    shopify_timeout: int = 30,
) -> Dict[str, Any]:
    """
    Download & schrijf Google taxonomy; Shopify taxonomy uit:
      1) lokaal taxonomy_tree.json (taxonomy.py)
      2) Admin GraphQL (TaxonomyRoot/TaxonomyChildren)
      3) GitHub fallback (flat.json)
    """
    # Google (officieel)
    g_rows = download_gpc(locale=locale, timeout=google_timeout)
    n_gpc  = upsert_gpc(conn, g_rows, locale=locale, version=None)

    # Shopify – bron kiezen
    n_shop = 0
    used   = "none"

    # 1) lokaal JSON
    n_shop = upsert_shopify_taxonomy_from_local_json(conn)
    if n_shop > 0:
        used = "local_json"




    return {"gpc_rows": n_gpc, "shopify_rows": n_shop, "shopify_source": used}

def generate_shopify_coverage(
    conn: sqlite3.Connection,
    *,
    ask_fn: Optional[Callable[[str], str]] = None,
    ai_model_name: str = "ai-model",
    ai_min_conf_store: float = 0.78,
    ai_top_k: int = 25,
    ai_limit: int = 500,
    dry_run_ai: bool = False,
    progress: Optional[Callable[[dict], None]] = None,
) -> Dict[str, Any]:
    """
    Genereer Shopify→GPC dekking:
      1) exact pad (1.0)
      2) leaf-only unambigue (0.90)
      3) AI (optioneel) voor resterende unmapped Shopify nodes
    """
    # 1: exact
    n_exact = shopify_coverage_exact(conn)
    if progress: progress({"event": "s_exact", "count": n_exact})

    # 2: leaf-only
    n_leaf = shopify_coverage_leaf(conn)
    if progress: progress({"event": "s_leaf", "count": n_leaf})

    # 3: AI op v_shopify_unmapped (als ask_fn aanwezig)
    ai_stats = {}
    if ask_fn is not None:
        # hergebruik je bestaande AI-mapper maar laat ‘m in map_shopify_to_gpc schrijven
        ai_stats = mapping_ai_shopify(
            conn,
            ask_fn=ask_fn,
            model_name=ai_model_name,
            min_conf_store=ai_min_conf_store,
            top_k=ai_top_k,
            limit=ai_limit,
            dry_run=dry_run_ai,
            progress=progress,
        )

    # leftover unmapped Shopify
    left = conn.execute("SELECT * FROM v_shopify_unmapped ORDER BY shopify_path").fetchall()
    leftover = [{"shopify_id": r["shopify_id"], "shopify_path": r["shopify_path"]} for r in left]

    return {"exact": n_exact, "leaf": n_leaf, "ai": ai_stats, "leftover": leftover}

def generate_mappings(
    conn: sqlite3.Connection,
    *,
    ask_fn: Optional[AskFn] = None,
    ai_model_name: str = "ai-model",
    ai_min_conf_store: float = 0.78,
    ai_top_k: int = 25,
    ai_limit: int = 500,
    dry_run_ai: bool = False,
    progress: Optional[Callable[[dict], None]] = None,
) -> Dict[str, Any]:
    """
    Genereer mapping Google → Shopify in vier stappen:
      1) Exacte pad-match (conf 1.0)
      2) Leaf-only match (conf 0.90)
      3) AI-call (optioneel) – met audit
      4) Return leftover voor handmatige invulling
    """
    # 1: exact
    n_exact = mapping_exact_paths(conn)
    if progress: progress({"event": "map_exact", "count": n_exact})

    # 2: leaf-only
    n_leaf = mapping_leaf_only(conn)
    if progress: progress({"event": "map_leaf", "count": n_leaf})

    # 3: AI (optioneel)
    ai_stats = {}
    if ask_fn is not None:
        ai_stats = mapping_ai(
            conn,
            ask_fn=ask_fn,
            model_name=ai_model_name,
            min_conf_store=ai_min_conf_store,
            top_k=ai_top_k,
            limit=ai_limit,
            dry_run=dry_run_ai,
            progress=progress,
        )

    # 4: leftover unmapped
    left = conn.execute("""
        SELECT n.id, n.path
        FROM gpc_nodes n
        LEFT JOIN map_shopify_to_gpc m ON m.gpc_id = n.id
        WHERE m.gpc_id IS NULL
        ORDER BY n.id
    """).fetchall()
    leftover = [{"gpc_id": r[0], "gpc_path": r[1]} for r in left]

    return {
        "exact": n_exact,
        "leaf": n_leaf,
        "ai": ai_stats,
        "leftover": leftover,
    }

# ------------------------------
# SHOPIFY → GPC: mapping workflow
# ------------------------------


AskFn = Callable[[str], str]   # AI: ask_fn(prompt)->str (strict JSON in antwoord)

# ========== Heuristiek 1: EXACT PAD ==========

def shopify_map_exact(conn: sqlite3.Connection) -> int:
    """
    Zet mapping op basis van exact gelijke path (case-insensitive, trim).
    Schrijft ALLE Shopify nodes (ook bestaande) bij: confidence=1.0
    """
    sql = """
    INSERT INTO map_shopify_to_gpc (shopify_id, gpc_id, confidence)
    SELECT s.id, g.id, 1.0
      FROM shopify_taxonomy_nodes s
      JOIN gpc_nodes g
        ON LOWER(TRIM(s.path)) = LOWER(TRIM(g.path))
    ON CONFLICT(shopify_id) DO UPDATE SET
      gpc_id     = excluded.gpc_id,
      confidence = excluded.confidence
    """
    cur = conn.execute(sql)
    return cur.rowcount or 0

# ========== Heuristiek 2: LEAF-UNIEK ==========

def shopify_map_leaf_unique(conn: sqlite3.Connection) -> int:
    """
    Leaf-naam exact gelijk, maar alleen waar de leaf NAAM naar exact 1 GPC-kandidaat wijst.
    Schrijft alleen waar nog GEEN mapping stond: confidence=0.90.
    """
    s_rows = conn.execute("SELECT id, path FROM shopify_taxonomy_nodes").fetchall()
    g_rows = conn.execute("SELECT id, path FROM gpc_nodes").fetchall()

    by_leaf_g: Dict[str, List[str]] = {}
    for gid, gpath in g_rows:
        lf = _leaf(gpath or "")
        if lf:
            by_leaf_g.setdefault(lf, []).append(gid)

    inserted = 0
    with conn:
        for sid, spath in s_rows:
            exists = conn.execute("SELECT 1 FROM map_shopify_to_gpc WHERE shopify_id=? LIMIT 1", (sid,)).fetchone()
            if exists:
                continue
            lf = _leaf(spath or "")
            if not lf:
                continue
            cands = by_leaf_g.get(lf) or []
            if len(cands) == 1:
                gid = cands[0]
                cur = conn.execute(
                    """
                    INSERT INTO map_shopify_to_gpc (shopify_id, gpc_id, confidence)
                    VALUES (?, ?, 0.90)
                    ON CONFLICT(shopify_id) DO UPDATE SET
                      gpc_id     = excluded.gpc_id,
                      confidence = excluded.confidence
                    """,
                    (sid, gid)
                )
                inserted += (cur.rowcount or 0)
    return inserted

# ========== Heuristiek 3: TOKENS-OVERLAP (lichtgewicht) ==========


def shopify_map_token_overlap(
    conn: sqlite3.Connection,
    *,
    min_score: float = 0.60,
    max_candidates_scan: int = 400,
    limit_updates: int = 2000
) -> int:
    """
    Voor resterende unmapped Shopify nodes: kies GPC met hoogste token-overlap
    op path; accepteer als score >= min_score. Schrijft confidence=0.85.
    Beperkt tot limit_updates matches per run.
    """
    # pak unmapped Shopify
    s_rows = conn.execute("""
        SELECT s.id, s.path
        FROM shopify_taxonomy_nodes s
        LEFT JOIN map_shopify_to_gpc m ON m.shopify_id = s.id
        WHERE m.shopify_id IS NULL
        LIMIT ?
    """, (limit_updates,)).fetchall()
    if not s_rows:
        return 0

    # simpele kandidaat-selectie: LIKE op leaf
    inserted = 0
    for sid, spath in s_rows:
        leaf = _leaf(spath or "")
        like = f"%{leaf}%" if leaf else "%"
        g_rows = conn.execute(
            "SELECT id, path FROM gpc_nodes WHERE path LIKE ? LIMIT ?",
            (like, max_candidates_scan)
        ).fetchall()
        if not g_rows:
            continue

        src = set(_tok(spath or ""))
        best_gid, best_score = None, 0.0
        for gid, gpath in g_rows:
            tgt = set(_tok(gpath or ""))
            if not tgt:
                continue
            inter = src & tgt
            score = len(inter) / max(1, len(src))
            if score > best_score:
                best_gid, best_score = gid, score

        if best_gid and best_score >= float(min_score):
            cur = conn.execute(
                """
                INSERT INTO map_shopify_to_gpc (shopify_id, gpc_id, confidence)
                VALUES (?, ?, 0.85)
                ON CONFLICT(shopify_id) DO UPDATE SET
                  gpc_id     = excluded.gpc_id,
                  confidence = MAX(confidence, 0.85)
                """, (sid, best_gid)
            )
            inserted += (cur.rowcount or 0)
    return inserted

# ========== AI-fase: alleen voor resterende gaten ==========



# ========== Handmatige controle ==========

def list_unmapped_shopify(conn: sqlite3.Connection, limit: int = 1000) -> List[Dict[str, Any]]:
    """
    Geef resterende unmapped Shopify nodes terug (id, path, name).
    """
    rows = conn.execute(
        "SELECT shopify_id, shopify_path, shopify_name FROM v_shopify_unmapped LIMIT ?",
        (limit,)
    ).fetchall()
    return [{"shopify_id": r["shopify_id"], "shopify_path": r["shopify_path"], "shopify_name": r["shopify_name"]}
            for r in rows]

def apply_manual_mappings(conn: sqlite3.Connection, pairs: List[Tuple[str, str, float | None]]) -> int:
    """
    Schrijf handmatige keuzes: [(shopify_id, gpc_id, confidence|None), ...]
    Retourneert aantal gewijzigde rijen.
    """
    changed = 0
    with conn:
        for sid, gid, conf in pairs:
            if not sid or not gid:
                continue
            c = float(conf) if conf is not None else 0.99
            cur = conn.execute(
                """
                INSERT INTO map_shopify_to_gpc (shopify_id, gpc_id, confidence)
                VALUES (?, ?, ?)
                ON CONFLICT(shopify_id) DO UPDATE SET
                  gpc_id     = excluded.gpc_id,
                  confidence = excluded.confidence
                """,
                (sid, gid, c)
            )
            changed += (cur.rowcount or 0)
    return changed

# ========== Orchestrator: alles-in-1 ==========
def build_shopify_to_gpc_mappings(
    conn: sqlite3.Connection,
    *,
    use_token_overlap: bool = True,
    ask_fn: Optional[AskFn] = None,
    ai_min_conf_store: float = 0.80,
    progress: Optional[Callable[[dict], None]] = None,
) -> Dict[str, Any]:
    """
    Run mapping in 3 fasen: heuristiek (exact, leaf, tokens) → AI (optioneel) → leftover.
    Retourneert stats + leftover lijst voor handmatige controle.
    """
    stats = {}

    n_exact = shopify_map_exact(conn)
    if progress: progress({"event": "s_exact", "count": n_exact})
    stats["exact"] = n_exact

    n_leaf = shopify_map_leaf_unique(conn)
    if progress: progress({"event": "s_leaf", "count": n_leaf})
    stats["leaf"] = n_leaf

    n_tok = 0
    if use_token_overlap:
        n_tok = shopify_map_token_overlap(conn, min_score=0.65)
        if progress: progress({"event": "s_tokens", "count": n_tok})
    stats["tokens"] = n_tok

    ai_stats = {}
    if ask_fn is not None:
        ai_stats = mapping_ai_shopify(
            conn,
            ask_fn=ask_fn,
            min_conf_store=ai_min_conf_store,  # ← nu juiste keyword
            top_k=25,
            limit=300,
            progress=progress,
        )
        stats["ai"] = ai_stats

    leftover = list_unmapped_shopify(conn, limit=5000)
    stats["leftover"] = leftover
    stats["unmapped_count"] = len(leftover)
    return stats