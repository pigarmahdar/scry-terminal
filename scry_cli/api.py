"""Scryfall HTTP API + offline name resolution (typos, partials, ambiguity).

`_resolve_card` is the shared brain behind `fuzzy` and `image`; it prefers the
API but falls back to local cache matching (exact -> partial -> typo), so it
stays useful offline. Network failures degrade to local results, never errors.
"""
import difflib
import json
import re

from .project import emit_single, slim_card
from .search import _resolve_card_local, _similarity, search_name
from .state import c, fmt, machine_mode

# display imports are local (inside handle_fuzzy) to avoid a module-level cycle:

# ── Scryfall API calls for fuzzy matching ─────────────────────────────
SCRYFALL_API = "https://api.scryfall.com"
USER_AGENT = "scry-terminal/1.0"

def _api_get(endpoint, params=None):
    """Make a GET request to the Scryfall API. Returns parsed JSON or None."""
    import urllib.error
    import urllib.parse
    import urllib.request
    url = f"{SCRYFALL_API}{endpoint}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        # Return the error body so callers can inspect it
        body = None
        try:
            body = json.loads(e.read().decode("utf-8"))
        except Exception:
            pass
        return {"error": True, "status": e.code, "body": body}
    except Exception as e:
        return {"error": True, "status": 0, "body": {"details": str(e)}}

def scryfall_fuzzy(name):
    """Fuzzy card lookup via /cards/named?fuzzy=. Returns card dict or error dict."""
    return _api_get("/cards/named", {"fuzzy": name})

def scryfall_autocomplete(query):
    """Autocomplete card names via /cards/autocomplete. Returns list of names or empty list."""
    result = _api_get("/cards/autocomplete", {"q": query})
    if result and not result.get("error") and "data" in result:
        return result["data"]
    return []

def _normalize_name(name):
    """Lowercase, drop punctuation — used for closest-match comparison."""
    return re.sub(r"[\u2019'\".,!?|()/\\:-]", "", name.lower()).strip()

def _api_closest_match(card, query):
    """If the API returned an ambiguous result, pick the closest 'name' from its list."""
    candidates = card.get("name")
    if not isinstance(candidates, list) or not candidates:
        return None
    q_norm = _normalize_name(query)
    best = max(candidates, key=lambda c: _similarity(q_norm, _normalize_name(c)))
    return best if _similarity(q_norm, _normalize_name(best)) >= 0.6 else None

def _resolve_card(query, offline=False):
    """Resolve a card name to (card, similarity). Shared by image + machine paths.

    Checks exact local/alias matches first so known cards resolve in <1 ms with
    zero network round-trips; only hits Scryfall when local exact misses and
    `offline` is False.
    """
    from . import aliases
    alias_canon = aliases.resolve_alias(query)
    lookup_query = alias_canon if alias_canon else query

    # Step 1: Local exact match wins outright (avoids unnecessary HTTP round-trip)
    local_exact = search_name(lookup_query, exact=True)
    if not local_exact and lookup_query != query:
        local_exact = search_name(query, exact=True)
    if local_exact:
        return local_exact[0], 1.0

    if offline:
        return _resolve_card_local(query)

    # Step 2: Scryfall fuzzy lookup (handles typos + gives us image URLs)
    api_card = scryfall_fuzzy(lookup_query)
    if (not api_card or api_card.get("error")) and lookup_query != query:
        api_card = scryfall_fuzzy(query)
    if api_card and api_card.get("error"):
        api_card = None
    if api_card and isinstance(api_card.get("name"), list):
        # Ambiguous match — API returned several candidate names; pick the best one
        chosen = _api_closest_match(api_card, lookup_query)
        api_card = scryfall_fuzzy(chosen) if chosen else None
        if api_card and api_card.get("error"):
            api_card = None
    # Guard against unrelated printed-name coincidences, but respect flavor_name
    # and promotional reskins (e.g. "Tidus's Brotherhood Sword" -> "Sword of Truth and Justice")
    if api_card and not isinstance(api_card.get("name"), list):
        target_names = [api_card.get("name", "")]
        if api_card.get("flavor_name"):
            target_names.append(api_card.get("flavor_name"))
        if api_card.get("printed_name"):
            target_names.append(api_card.get("printed_name"))
        if alias_canon:
            target_names.append(alias_canon)
        max_sim = max((_similarity(query, tn) for tn in target_names if tn), default=0.0)
        if lookup_query != query:
            max_sim = max(max_sim, _similarity(lookup_query, api_card.get("name", "")))
        if max_sim >= 0.55:
            return api_card, _similarity(query, api_card.get("name", ""))

    # Step 3: Local offline fallback (typo -> partial)
    return _resolve_card_local(query)


# ── Fuzzy card resolution helper ─────────────────────────────────────────
def resolve_fuzzy(query):
    """Resolve a fuzzy card name query with similarity gating, autocomplete, and local fallback.

    Returns dict with keys:
      - 'query': original query string
      - 'match': slim_card dict or None
      - 'candidates': list of candidate suggestion strings (up to 10)
      - 'raw_card': full card dict or None
      - 'raw_result': Scryfall API result dict or None
      - 'matched_name': name of matched card or None
      - 'sanity_rejected': bool indicating if upstream fuzzy failed similarity check
    """
    if not query:
        return {
            "query": "",
            "match": None,
            "candidates": [],
            "raw_card": None,
            "raw_result": None,
            "matched_name": None,
            "sanity_rejected": False,
        }

    # Step 0: Instant local exact/alias hit (zero network round-trips)
    from . import aliases
    alias_canon = aliases.resolve_alias(query)
    local_exact = search_name(alias_canon or query, exact=True)
    if not local_exact and alias_canon:
        local_exact = search_name(query, exact=True)
    if local_exact:
        card = local_exact[0]
        return {
            "query": query,
            "match": slim_card(card),
            "candidates": [],
            "raw_card": card,
            "raw_result": None,
            "matched_name": card.get("name"),
            "sanity_rejected": False,
        }

    # Step 1: Try Scryfall fuzzy match
    result = scryfall_fuzzy(query)
    network_down = bool(result and result.get("error") and result.get("status") == 0)

    matched_name = None
    sanity_rejected = False
    if result and not result.get("error"):
        name = result.get("name", "Unknown")
        if isinstance(name, str):
            # Sanity check: is the returned name actually similar to the query?
            ratio = difflib.SequenceMatcher(None, query.lower(), name.lower()).ratio()
            query_words = set(w.lower() for w in query.split() if len(w) >= 3)
            name_lower = name.lower()
            has_word_overlap = any(w in name_lower or name_lower.startswith(w[:4]) for w in query_words)

            if ratio >= 0.55 or has_word_overlap:
                matched_name = name
            else:
                sanity_rejected = True
        elif isinstance(name, list):
            # Ambiguous response — resolve to the closest candidate name
            chosen = _api_closest_match(result, query)
            if chosen:
                resolved = scryfall_fuzzy(chosen)
                if resolved and not resolved.get("error") and isinstance(resolved.get("name"), str):
                    result = resolved
                    matched_name = resolved["name"]

    # Step 2: Gather autocomplete suggestions (skip when network is unreachable)
    suggestions = []
    if matched_name is None and not network_down and query.strip():
        # Scryfall's q= param treats leading "-" as negation; quote the query
        suggestions = scryfall_autocomplete('"' + query.strip('"') + '"')
    if matched_name is None and not network_down and not suggestions:
        suggestions = scryfall_autocomplete(query)
        if not suggestions:
            words = [w for w in query.split() if len(w) >= 3]
            for word in words:
                suggestions = scryfall_autocomplete(word)
                if suggestions:
                    break

    # Step 2b: Local fallback — strictly offline word-level typo matching
    local_fallback_card = None
    if matched_name is None:
        candidate, sim = _resolve_card_local(query)
        if candidate is not None and sim >= 0.85:
            local_fallback_card = candidate

    card = None
    if local_fallback_card is not None:
        card = local_fallback_card
    elif matched_name:
        local = search_name(matched_name, exact=True)
        card = local[0] if local else (result if result and not result.get("error") else None)

    return {
        "query": query,
        "match": slim_card(card) if card else None,
        "candidates": suggestions[:10],
        "raw_card": card,
        "raw_result": result,
        "matched_name": matched_name or (card.get("name") if card else None),
        "sanity_rejected": sanity_rejected,
    }


# ── Fuzzy command handler (API-first; lives here because it drives the API) ──
def handle_fuzzy(query, options=None):
    """Fuzzy search: try fuzzy → if ambiguous/no match, autocomplete → pick → lookup.

    In machine mode (json/jsonl/csv/tsv) it is fully non-interactive: emits a
    single JSON object {query, match, candidates} instead of prompting with
    input(), which would hang an LLM harness forever.
    """
    from .display import display_card  # local: display imports api
    if not query:
        print("\n  Usage: scryfall fuzzy <card name>")
        return

    # Step 1: Resolve fuzzy match (shared with MCP)
    if not machine_mode():
        print('\n  ' + c('Searching for:', '1') + ' \"' + query + '\"')

    resolved = resolve_fuzzy(query)
    card = resolved["raw_card"]
    matched_name = resolved["matched_name"]
    suggestions = resolved["candidates"]
    result = resolved["raw_result"]

    # ── Machine mode: emit structured result, never prompt ──
    if machine_mode():
        payload = {"query": query,
                   "match": resolved["match"],
                   "candidates": suggestions[:10]}
        emit_single(payload)
        return

    if resolved.get("sanity_rejected") and result and isinstance(result.get("name"), str):
        print("  " + c(fmt("~ Scryfall suggested '{}' but it doesn't match your query.", result["name"]), '1;33') + "\n")

    if matched_name:
        print('  ' + c('✓ Found:', '1;32') + ' ' + matched_name + '\n')
        local = search_name(matched_name, exact=True)
        if local:
            display_card(local[0])
        elif card:
            display_card(card)
        else:
            display_card(result)
        return

    error_body = (result or {}).get("body", {}) or {}
    details = error_body.get("details", "")
    print('  ' + c('✗ No exact fuzzy match.', '1;31') + ' ' + details + '\n')

    if not suggestions:
        print("  No close matches found. Try a different spelling or use 'scryfall name' for partial search.")
        return

    # Step 3: Show suggestions and let user pick
    print("  " + c('Did you mean…', '1;36'))
    for i, name in enumerate(suggestions, 1):
        print(f"    [{i}] {name}")
    print("    [0] Cancel\n")

    try:
        choice = input("  Pick a number: ").strip()
        choice = int(choice)
    except (ValueError, EOFError):
        print("  Cancelled.")
        return

    if choice < 1 or choice > len(suggestions):
        print("  Cancelled.")
        return

    picked = suggestions[choice - 1]
    print('\n  ' + c('→ Looking up:', '1;32') + ' ' + picked + '\n')

    # Step 4: Lookup the picked card from local cache (exact)
    local = search_name(picked, exact=True)
    if local:
        display_card(local[0])
    else:
        # Fall back to API
        api_card = scryfall_fuzzy(picked)
        if api_card and not api_card.get("error"):
            display_card(api_card)
        else:
            print(f"  Could not find '{picked}' in cache or on Scryfall.")
