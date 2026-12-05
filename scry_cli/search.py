"""Search functions: every query path, DB-served or legacy full scan.

Each returns a list of card dicts in cache order (DB_MODE) or cache order via
CARDS (legacy). ORDER BY rid mirrors JSONL line order so --limit tie-breaking
inside sort_results (a stable sort) picks the same survivors as before.
"""
import difflib
import json
import random as rng
import re

from . import state
from .state import fmt, warn
from .store import (
    SearchResult,
    _any_substr_cards,
    _commander_clause,
    _fts_phrase,
    _hydrate,
    _legal_clause,
    _like_pattern,
    _query_cards,
    _substr_cards,
    get_rulings,
)

# ── Canonical card-text lookup (`oracle`) ────────────────────────────────
# Grouping key for "same canonical card". The roadmap assumed an `oracle_id`
# column would do this; measured against the real cache it cannot: oracle_id is
# 1:1 with rid (38,708 distinct values over 38,708 rows, max group size 1), so
# GROUP BY oracle_id is a no-op. This cache is oracle-scoped, not prints-scoped.
# What actually identifies a canonical card here is its rules text, so group on
# (name, oracle_text, type_line, mana_cost) — derived at query time from the
# stored JSON rather than promoted to a column, because ALTER+populate would
# cost a full 102 MB rebuild to store something computable in ~0.2 ms.
_ORACLE_SIG = ("lower(coalesce(json_extract(data, '$.name'), '')) || char(31)"
               "|| lower(coalesce(json_extract(data, '$.oracle_text'), '')) || char(31)"
               "|| lower(coalesce(json_extract(data, '$.type_line'), '')) || char(31)"
               "|| coalesce(json_extract(data, '$.mana_cost'), '')")

def _oracle_signature(card):
    """Python twin of _ORACLE_SIG, so --no-db groups identically to SQL."""
    return (str(card.get("name") or "").lower(),
            str(card.get("oracle_text") or "").lower(),
            str(card.get("type_line") or "").lower(),
            card.get("mana_cost") or "")

def search_oracle(query, limit=None):
    """Canonical cards for a name, deduplicated across identical printings.

    Exact-name match is the primary path and is grouped by rules-text
    signature; if nothing matches exactly it falls back to a substring scan
    (ungrouped — measured collapse gain there is 0, e.g. 'ring' 678 rows ->
    678 groups, so grouping would only add cost). Returns
    (records, total, mode) where records are (card, printing_count) pairs in
    cache order, `total` is the untruncated group/row count, and mode is
    "exact" | "substr".

    Grouping is lossless: audited across every name in the cache, no distinct
    oracle_text is ever hidden by it. Same-name cards that differ in text stay
    separate records (e.g. 'Elemental' -> 13 records over 31 printings).
    """
    q = query.lower().strip('"')
    if state.DB_MODE:
        rows = state.DB.execute(
            "SELECT min(rid) AS rid, count(*) AS n FROM cards"
            " WHERE name_lc = ? GROUP BY %s ORDER BY min(rid)" % _ORACLE_SIG,
            (q,)).fetchall()
        if not rows:
            from . import aliases
            canon = aliases.resolve_alias(q)
            if canon:
                rows = state.DB.execute(
                    "SELECT min(rid) AS rid, count(*) AS n FROM cards"
                    " WHERE name_lc = ? GROUP BY %s ORDER BY min(rid)" % _ORACLE_SIG,
                    (canon.lower(),)).fetchall()
        if rows:
            ids = [r[0] for r in (rows[:limit] if limit else rows)]
            hydrated = {h[0]: json.loads(h[1]) for h in state.DB.execute(
                "SELECT rid, data FROM cards WHERE rid IN (%s)"
                % ",".join("?" * len(ids)), ids)}
            return ([(hydrated[r[0]], r[1]) for r in rows[:limit] if r[0] in hydrated],
                    len(rows), "exact")
        # Substr fallback: ungrouped, and --limit pushed into SQL so a query like
        # `oracle a` (29,707 matches) does not hydrate thousands of discarded rows.
        # total still counts every match so the "N of M shown" notice stays honest.
        total = state.DB.execute(
            "SELECT count(*) FROM cards WHERE name_lc LIKE ? ESCAPE '\\'",
            (_like_pattern(q),)).fetchone()[0]
        sql = "SELECT data FROM cards WHERE name_lc LIKE ? ESCAPE '\\' ORDER BY rid"
        params = (_like_pattern(q),)
        if limit:
            sql += " LIMIT ?"
            params = params + (limit,)
        cards = [json.loads(r[0]) for r in state.DB.execute(sql, params).fetchall()]
        return ([(c, 1) for c in cards], total, "substr")

    # Legacy path: one pass over CARDS. Exact hits bucket by the same signature
    # the SQL uses; substring hits are kept flat (ungrouped), matching DB_MODE.
    exact = {}
    subs = []
    for i, card in enumerate(state.CARDS):
        name = str(card.get("name") or "").lower()
        if name == q:
            key = _oracle_signature(card)
            if key not in exact:
                exact[key] = [i, card, 0]
            exact[key][2] += 1
        elif q in name:
            subs.append((i, card))
    if not exact:
        from . import aliases
        canon = aliases.resolve_alias(q)
        if canon:
            canon_lc = canon.lower()
            for i, card in enumerate(state.CARDS):
                if str(card.get("name") or "").lower() == canon_lc:
                    key = _oracle_signature(card)
                    if key not in exact:
                        exact[key] = [i, card, 0]
                    exact[key][2] += 1
    if exact:
        ordered = sorted(exact.values(), key=lambda v: v[0])
        taken = ordered[:limit] if limit else ordered
        return ([(v[1], v[2]) for v in taken], len(ordered), "exact")
    ordered_subs = sorted(subs, key=lambda t: t[0])
    taken = ordered_subs[:limit] if limit else ordered_subs
    return ([(c, 1) for _, c in taken], len(ordered_subs), "substr")


def search_rulings(query):
    """Offline rulings lookup: resolve card name -> oracle_id -> rulings.db.

    Returns (card_name, oracle_id, rulings). card_name is None if no card
    matched; rulings is None if rulings.db has not been built yet.
    """
    q = query.lower().strip('"')
    card_name, oracle_id = None, None

    if state.DB_MODE:
        row = state.DB.execute(
            "SELECT name, oracle_id FROM cards WHERE name_lc = ? ORDER BY rid LIMIT 1",
            (q,),
        ).fetchone()
        if not row:
            from . import aliases
            canon = aliases.resolve_alias(q)
            if canon:
                row = state.DB.execute(
                    "SELECT name, oracle_id FROM cards WHERE name_lc = ? ORDER BY rid LIMIT 1",
                    (canon.lower(),),
                ).fetchone()
        if not row:
            row = state.DB.execute(
                "SELECT name, oracle_id FROM cards WHERE name_lc LIKE ? ESCAPE '\\'"
                " ORDER BY rid LIMIT 1",
                (_like_pattern(q),),
            ).fetchone()
        if row:
            card_name, oracle_id = row[0], row[1] or ""
    else:
        sub_match = None
        for card in state.CARDS:
            name_lc = str(card.get("name") or "").lower()
            if name_lc == q:
                card_name, oracle_id = card.get("name"), card.get("oracle_id") or ""
                break
            if sub_match is None and q in name_lc:
                sub_match = card
        if card_name is None:
            from . import aliases
            canon = aliases.resolve_alias(q)
            if canon:
                canon_lc = canon.lower()
                for card in state.CARDS:
                    if str(card.get("name") or "").lower() == canon_lc:
                        card_name, oracle_id = card.get("name"), card.get("oracle_id") or ""
                        break
        if card_name is None and sub_match is not None:
            card_name, oracle_id = sub_match.get("name"), sub_match.get("oracle_id") or ""

    if card_name is None:
        return (None, None, [])
    return (card_name, oracle_id, get_rulings(oracle_id))

# ── Search functions ────────────────────────────────────────────────────
# Each returns a list of card dicts in cache order, whether served from the
# sidecar (DB_MODE) or the legacy full-scan path. ORDER BY rid mirrors the
# JSONL line order so --limit tie-breaking inside sort_results (a stable sort)
# picks the same survivors as before.

def _legacy_finish(results, limit=None, commander=None, legal=None, sort=None):
    if (commander is not None and commander != "") or legal:
        results = apply_filters(results, commander=commander, legal=legal)
    if sort:
        results = sort_results(results, sort)
    total = len(results)
    shown = results[:limit] if limit is not None else results
    return SearchResult(shown, total=total)

def _resolve_optional_commander(commander):
    if commander is None or commander == "":
        return None
    return _resolve_commander_identity(commander)

def search_name(query, exact=False, limit=None, commander=None, legal=None, sort=None):
    query_lower = query.lower().strip('"')
    if state.DB_MODE:
        allowed = _resolve_optional_commander(commander)
        if exact:
            res = _query_cards("cards c", ["c.name_lc = ?"], (query_lower,),
                               limit=limit, allowed_colors=allowed, legal=legal, sort=sort)
            if not res:
                from . import aliases
                canon = aliases.resolve_alias(query_lower)
                if canon:
                    res = _query_cards("cards c", ["c.name_lc = ?"], (canon.lower(),),
                                       limit=limit, allowed_colors=allowed, legal=legal, sort=sort)
            return res
        return _substr_cards("name", query_lower,
                             limit=limit, allowed_colors=allowed, legal=legal, sort=sort)
    results = []
    for card in state.CARDS:
        name = card.get("name", "").lower()
        if exact:
            if name == query_lower:
                results.append(card)
        else:
            if query_lower in name:
                results.append(card)
    if exact and not results:
        from . import aliases
        canon = aliases.resolve_alias(query_lower)
        if canon:
            for card in state.CARDS:
                if card.get("name", "").lower() == canon.lower():
                    results.append(card)
    return _legacy_finish(results, limit=limit, commander=commander, legal=legal, sort=sort)

def search_text(query, limit=None, commander=None, legal=None, sort=None):
    query_lower = query.lower()
    if state.DB_MODE:
        allowed = _resolve_optional_commander(commander)
        return _substr_cards("oracle_text", query_lower,
                             limit=limit, allowed_colors=allowed, legal=legal, sort=sort)
    results = []
    for card in state.CARDS:
        oracle = card.get("oracle_text", "").lower()
        if query_lower in oracle:
            results.append(card)
    return _legacy_finish(results, limit=limit, commander=commander, legal=legal, sort=sort)

def search_type(query, limit=None, commander=None, legal=None, sort=None):
    query_lower = query.lower()
    if state.DB_MODE:
        allowed = _resolve_optional_commander(commander)
        return _substr_cards("type_line", query_lower,
                             limit=limit, allowed_colors=allowed, legal=legal, sort=sort)
    results = []
    for card in state.CARDS:
        type_line = card.get("type_line", "").lower()
        if query_lower in type_line:
            results.append(card)
    return _legacy_finish(results, limit=limit, commander=commander, legal=legal, sort=sort)

def search_color(colors, limit=None, commander=None, legal=None, sort=None):
    """Search by colour identity. Accepts any combination of WUBRG letters.

    Raises ValueError on characters outside WUBRG so the caller can report
    a proper input-validation error instead of silently returning nothing.
    """
    colors_upper = set(colors.upper())
    invalid = colors_upper - set("WUBRG")
    if invalid:
        raise ValueError(
            f"invalid colour letter(s): {', '.join(sorted(invalid))}. "
            "Use only W, U, B, R, G (e.g. WG, BGR)."
        )
    if state.DB_MODE:
        allowed = _resolve_optional_commander(commander)
        if not colors_upper:
            # Empty set is a subset of every colour identity (legacy semantics).
            return _query_cards("cards c", [], (),
                                limit=limit, allowed_colors=allowed, legal=legal, sort=sort)
        subs = ["c.rid IN (SELECT rid FROM colors WHERE color = ?)"] * len(colors_upper)
        return _query_cards("cards c", subs, tuple(sorted(colors_upper)),
                            limit=limit, allowed_colors=allowed, legal=legal, sort=sort)
    results = []
    for card in state.CARDS:
        card_colors = set(card.get("color_identity", []))
        if colors_upper.issubset(card_colors):
            results.append(card)
    return _legacy_finish(results, limit=limit, commander=commander, legal=legal, sort=sort)

def search_cmc(expr, limit=None, commander=None, legal=None, sort=None):
    """Search by CMC. Supports: =3, <=3, >=3, or just a number.

    Raises ValueError on an unparseable expression so the caller can report
    a proper input-validation error instead of silently returning nothing.
    """
    expr = expr.strip()

    if expr.startswith("<="):
        op, val_str = "<=", expr[2:]
    elif expr.startswith(">="):
        op, val_str = ">=", expr[2:]
    elif expr.startswith("="):
        op, val_str = "=", expr[1:]
    else:
        op, val_str = "=", expr

    try:
        val = float(val_str)
    except ValueError:
        raise ValueError(
            f"not a number: '{val_str.strip() or expr}'. "
            "Use an exact value (3), a comparison (<=3, >=3), or '=3'."
        )

    if val < 0:
        raise ValueError(f"mana value cannot be negative: {val}")

    if state.DB_MODE:
        allowed = _resolve_optional_commander(commander)
        col_op = {"<=": "<=", ">=": ">=", "=": "="}[op]
        return _query_cards("cards c", [f"c.cmc {col_op} ?"], (val,),
                            limit=limit, allowed_colors=allowed, legal=legal, sort=sort)

    if op == "<=":
        results = [c for c in state.CARDS if c.get("cmc", 99) <= val]
    elif op == ">=":
        results = [c for c in state.CARDS if c.get("cmc", 0) >= val]
    else:
        results = [c for c in state.CARDS if c.get("cmc", -1) == val]
    return _legacy_finish(results, limit=limit, commander=commander, legal=legal, sort=sort)

def search_keyword(query, limit=None, commander=None, legal=None, sort=None):
    query_lower = query.lower()
    if state.DB_MODE:
        allowed = _resolve_optional_commander(commander)
        clause = ("EXISTS (SELECT 1 FROM json_each(c.data, '$.keywords') j"
                  " WHERE lower(j.value) LIKE ? ESCAPE '\\')")
        return _query_cards("cards c", [clause], (_like_pattern(query_lower),),
                            limit=limit, allowed_colors=allowed, legal=legal, sort=sort)
    results = []
    for card in state.CARDS:
        keywords = [k.lower() for k in card.get("keywords", [])]
        if any(query_lower in k for k in keywords):
            results.append(card)
    return _legacy_finish(results, limit=limit, commander=commander, legal=legal, sort=sort)

def search_general(query, limit=None, commander=None, legal=None, sort=None):
    """Search across name, oracle text, and type line."""
    query_lower = query.lower()
    if state.DB_MODE:
        allowed = _resolve_optional_commander(commander)
        res = _any_substr_cards(query_lower, limit=limit, allowed_colors=allowed, legal=legal, sort=sort)
        if not res:
            from . import aliases
            canon = aliases.resolve_alias(query)
            if canon:
                return _any_substr_cards(canon.lower(), limit=limit, allowed_colors=allowed, legal=legal, sort=sort)
        return res
    results = []
    seen = set()
    for card in state.CARDS:
        card_id = card.get("id", "")
        if card_id in seen:
            continue
        name = card.get("name", "").lower()
        oracle = card.get("oracle_text", "").lower()
        type_line = card.get("type_line", "").lower()
        if query_lower in name or query_lower in oracle or query_lower in type_line:
            results.append(card)
            seen.add(card_id)
    if not results:
        from . import aliases
        canon = aliases.resolve_alias(query)
        if canon:
            canon_lower = canon.lower()
            for card in state.CARDS:
                card_id = card.get("id", "")
                if card_id in seen:
                    continue
                name = card.get("name", "").lower()
                oracle = card.get("oracle_text", "").lower()
                type_line = card.get("type_line", "").lower()
                if canon_lower in name or canon_lower in oracle or canon_lower in type_line:
                    results.append(card)
                    seen.add(card_id)
    return _legacy_finish(results, limit=limit, commander=commander, legal=legal, sort=sort)

def search_random(commander=None, legal=None):
    if state.DB_MODE:
        allowed = _resolve_optional_commander(commander)
        where_parts = []
        params = []
        l_clause, l_params = _legal_clause(legal)
        if l_clause:
            where_parts.append(l_clause)
            params.extend(l_params)
        c_clause, c_params = _commander_clause(allowed)
        if c_clause:
            where_parts.append(c_clause)
            params.extend(c_params)
        where_sql = (" WHERE " + " AND ".join(where_parts)) if where_parts else ""
        sql = f"SELECT c.data FROM cards c{where_sql} ORDER BY RANDOM() LIMIT 1"
        row = state.DB.execute(sql, params).fetchone()
        return SearchResult(_hydrate([row]) if row else [], total=1 if row else 0)
    cards = state.CARDS
    if commander or legal:
        cards = apply_filters(cards, commander=commander, legal=legal)
    return SearchResult([rng.choice(cards)] if cards else [], total=1 if cards else 0)

# ── Offline similarity & local card resolution ──────────────────────────
def _similarity(query, name):
    """Similarity score of query vs card name (0..1), with word-start bonus."""
    q, n = query.lower(), name.lower()
    ratio = difflib.SequenceMatcher(None, q, n).ratio()
    # Bonus if every query word lines up with a word in the name
    q_words = [w for w in re.split(r'\s+', q) if w]
    n_words = re.split(r'\s+', n)
    if q_words and all(any(nw.startswith(qw) or qw.startswith(nw) for nw in n_words) for qw in q_words):
        return max(ratio, 0.95)
    # Typo-tolerant: most query words found inside the name (e.g. "sol rng" → Sol Ring)
    contained = sum(1 for qw in q_words if len(qw) >= 2 and qw in n)
    if q_words and contained / len(q_words) >= 0.75:
        return max(ratio, 0.85)
    return ratio


def _all_db_cards():
    """Every cached card as dicts, cache order. Used only by rare fallbacks."""
    return _hydrate(state.DB.execute("SELECT data FROM cards ORDER BY rid").fetchall())


def _typo_candidates(words):
    """Cards whose name shares a >=3-char substring with any of `words`."""
    seen, out = set(), []
    for w in words:
        for row in state.DB.execute(
                "SELECT c.rid, c.data FROM cards c JOIN cards_ft f ON f.rowid = c.rid"
                " WHERE f.name MATCH ? ORDER BY c.rid", (_fts_phrase(w),)):
            if row[0] not in seen:
                seen.add(row[0])
                out.append(json.loads(row[1]))
    return out


def _resolve_card_local(query):
    """Strictly offline card resolution: alias -> exact -> partial -> word-level typo."""
    from . import aliases
    alias_canon = aliases.resolve_alias(query)
    lookup_query = alias_canon if alias_canon else query

    local_exact = search_name(lookup_query, exact=True)
    if not local_exact and lookup_query != query:
        local_exact = search_name(query, exact=True)
    if local_exact:
        return local_exact[0], 1.0

    local_partial = search_name(lookup_query)
    if not local_partial and lookup_query != query:
        local_partial = search_name(query)

    if not local_partial and len(query.split()) >= 2:
        q_words = [w.lower() for w in re.split(r'\s+', query) if len(w) >= 2]
        if state.DB_MODE and q_words and all(len(w) >= 3 for w in q_words):
            pool = _typo_candidates(q_words)
        else:
            pool = state.CARDS if not state.DB_MODE else _all_db_cards()
        local_typo = []
        for card in pool:
            n_words = re.split(r'\s+', card.get("name", "").lower())
            hits = sum(1 for qw in q_words
                       if any(difflib.SequenceMatcher(None, qw, nw).ratio() >= 0.6 for nw in n_words))
            if hits == len(q_words):
                local_typo.append(card)
        if local_typo:
            best = max(local_typo, key=lambda c: _similarity(query, c.get("name", "")))
            return best, _similarity(query, best.get("name", ""))

    if local_partial:
        best = max(local_partial, key=lambda c: _similarity(query, c.get("name", "")))
        return best, _similarity(query, best.get("name", ""))

    return None, 0.0


# ── Apply filters ───────────────────────────────────────────────────────
def _resolve_commander_identity(commander):
    """Resolve a commander constraint to a set of allowed color identity letters (WUBRG).

    Accepts:
      - WUBRG color identity code (e.g., 'WG', 'UBR', 'WUBRG', 'C' for colorless)
      - Commander card name (e.g., 'Kwain, Itinerant Meddler', 'Atraxa, Praetors\' Voice')

    Raises ValueError if input cannot be resolved to a valid color identity or card.
    """
    if isinstance(commander, (set, frozenset)):
        return set(commander)

    if not commander or not str(commander).strip():
        return set()

    c_str = str(commander).strip()
    c_upper = c_str.upper()

    # Check for direct WUBRGC color identity string (e.g. 'WG', 'UBR', 'C')
    if len(c_upper) <= 5 and set(c_upper).issubset({"W", "U", "B", "R", "G", "C"}):
        return set(c_upper) - {"C"}

    # Strictly offline local resolution (exact -> partial -> local typo)
    card, sim = _resolve_card_local(c_str)
    if card and sim >= 0.7:
        return set(card.get("color_identity", []))

    raise ValueError(
        f"Invalid commander '{commander}': must be WUBRG color letters (e.g. 'WG', 'UBR') or a known card name."
    )


def apply_filters(results, commander=None, legal=None):
    if commander is not None and commander != "":
        allowed = _resolve_commander_identity(commander)
        results = [c for c in results if set(c.get("color_identity", [])).issubset(allowed)]
    if legal:
        legal = legal.lower()
        results = [c for c in results if c.get("legalities", {}).get(legal) == "legal"]
    return results

def sort_results(results, sort_key):
    """Sort results by the given key."""
    if sort_key == "name":
        return sorted(results, key=lambda c: c.get("name", "").lower())
    elif sort_key == "cmc":
        return sorted(results, key=lambda c: c.get("cmc", 0))
    elif sort_key == "price":
        def usd_val(c):
            p = c.get("prices", {}).get("usd")
            return float(p) if p else 0
        return sorted(results, key=usd_val, reverse=True)
    else:
        warn(fmt("⚠ Unknown sort field '{}'. Use 'name', 'cmc', or 'price'.", sort_key))
        return results
