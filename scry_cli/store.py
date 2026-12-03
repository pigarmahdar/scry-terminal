"""SQLite sidecar: build, status, open, legacy JSONL loader, DB query helpers.

The JSONL stays canonical; this DB is a derived, rebuildable index. Reads the
shared state from `state` (DB, DB_MODE, FORCE_NO_DB, CARDS, paths) — it is the
only module allowed to *write* DB/DB_MODE/CARDS after startup.
"""
import json
import os
import time

from . import state
from .project import slim_card
from .state import DB_PATH, ORACLE_PATH, SCHEMA_VERSION, warn

# ── SQLite sidecar (Option C, design doc §3) ────────────────────────────
# The JSONL stays canonical; this DB is a derived, rebuildable index.
# Stored `data` is exactly the slim_card() projection, so every output layer
# (display, json/jsonl/csv/tsv) sees what the JSONL path gives it. One field
# the filters need — color_identity — is NOT in slim_card() output, so it is
# promoted into its own indexed table rather than smuggled into `data`
# (which would change machine-mode output and break parity).


def _sqlite_module():
    try:
        import sqlite3
        return sqlite3
    except ImportError:
        return None

def _sqlite_supports_fts5(sq):
    """True only if fts5 AND the trigram tokenizer both work in this build."""
    if sq is None:
        return False
    try:
        probe = sq.connect(":memory:")
        try:
            probe.execute("CREATE VIRTUAL TABLE _p USING fts5(x, tokenize='trigram')")
            return True
        finally:
            probe.close()
    except Exception:
        return False

def _fts_phrase(term):
    """Escape a user substring for use as a single trigram MATCH phrase."""
    return '"' + term.replace('"', '""') + '"'

def db_status():
    """Return (stale, reason) for the sidecar. Missing counts as stale."""
    if not os.path.exists(DB_PATH):
        return True, "missing"
    sq = _sqlite_module()
    if sq is None:
        return True, "sqlite3 unavailable"
    try:
        conn = sq.connect(DB_PATH)
        try:
            meta = dict(conn.execute("SELECT k, v FROM meta").fetchall())
        finally:
            conn.close()
    except Exception as e:
        return True, "unreadable (%s)" % e
    if meta.get("schema_version") != SCHEMA_VERSION:
        return True, "schema version %r (expected %r)" % (meta.get("schema_version"), SCHEMA_VERSION)
    try:
        st = os.stat(ORACLE_PATH)
    except OSError:
        return True, "source jsonl missing"
    if float(meta.get("source_mtime", -1)) != st.st_mtime:
        return True, "source mtime changed"
    if int(meta.get("source_size", -1)) != st.st_size:
        return True, "source size changed"
    return False, "fresh"

def build_db(verbose=True):
    """Build the sidecar from ORACLE_PATH: temp file + atomic swap.

    Concurrency (design doc §3, "swap-if-still-absent"): a best-effort O_EXCL
    lock stops parallel callers all burning a build. A caller that loses the
    race waits briefly, then uses whatever appeared or proceeds regardless —
    readers never see a partial state.DB because os.replace() swaps in a finished file.
    """
    import time
    sq = _sqlite_module()
    if sq is None:
        warn("sqlite3 is not available; cannot build index")
        return False
    cache_dir = os.path.dirname(DB_PATH)
    os.makedirs(cache_dir, exist_ok=True)
    lock_path = DB_PATH + ".lock"
    tmp_path = "%s.build.%d.tmp" % (DB_PATH, os.getpid())

    got_lock = False
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        got_lock = True
    except FileExistsError:
        for _ in range(80):                      # up to ~20 s
            time.sleep(0.25)
            stale, _why = db_status()
            if not stale:
                if verbose:
                    warn("index build already running elsewhere; using completed DB")
                return True
            if not os.path.exists(lock_path):
                break                            # previous builder died; take over
        else:
            warn("timed out waiting for another build; proceeding anyway")
    except OSError as e:
        warn("could not create lock (%s); building without it" % e)

    try:
        st = os.stat(ORACLE_PATH)
        conn = sq.connect(tmp_path)
        try:
            conn.execute("CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT)")
            conn.execute("CREATE TABLE cards(rid INTEGER PRIMARY KEY, name TEXT,"
                         " name_lc TEXT NOT NULL, cmc REAL, lang TEXT,"
                         " oracle_id TEXT, data TEXT NOT NULL)")
            conn.execute("CREATE VIRTUAL TABLE cards_ft USING fts5("
                         "name, oracle_text, type_line, tokenize='trigram')")
            conn.execute("CREATE TABLE colors(rid INTEGER NOT NULL, color TEXT NOT NULL)")

            rows, ft_rows, color_rows = [], [], []
            n = 0
            with open(ORACLE_PATH, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        raw = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    n += 1                       # rid == JSONL line order (§3)
                    s = slim_card(raw)
                    rows.append((n, s.get("name"), (s.get("name") or "").lower(),
                                 s.get("cmc"), s.get("lang", "en"),
                                 raw.get("oracle_id") or "",
                                 json.dumps(s, ensure_ascii=False)))
                    ft_rows.append((n, s.get("name") or "", s.get("oracle_text") or "",
                                    s.get("type_line") or ""))
                    # color_identity read from RAW: slim_card drops it, but
                    # search_color and --commander filter on it.
                    for col in (raw.get("color_identity") or []):
                        color_rows.append((n, col))

            conn.executemany("INSERT INTO cards VALUES(?,?,?,?,?,?,?)", rows)
            conn.executemany("INSERT INTO cards_ft(rowid,name,oracle_text,type_line)"
                             " VALUES(?,?,?,?)", ft_rows)
            conn.executemany("INSERT INTO colors VALUES(?,?)", color_rows)
            conn.execute("INSERT INTO meta VALUES('schema_version',?)", (SCHEMA_VERSION,))
            conn.execute("INSERT INTO meta VALUES('source_mtime',?)", (str(st.st_mtime),))
            conn.execute("INSERT INTO meta VALUES('source_size',?)", (str(st.st_size),))
            conn.execute("INSERT INTO meta VALUES('row_count',?)", (str(n),))
            conn.commit()
            for idx in ("CREATE INDEX cards_name_lc ON cards(name_lc)",
                        "CREATE INDEX cards_cmc ON cards(cmc)",
                        "CREATE INDEX colors_color ON colors(color)"):
                conn.execute(idx)
            conn.commit()
        finally:
            conn.close()
        os.replace(tmp_path, DB_PATH)
        if verbose:
            warn("✓ index built: %s cards, %.1f MB" %
                 (format(n, ","), os.path.getsize(DB_PATH) / (1024 * 1024)))
        return True
    except Exception as e:
        warn("index build failed: %s (using JSONL scan instead)" % e)
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        return False
    finally:
        if got_lock:
            try:
                os.remove(lock_path)
            except OSError:
                pass

def open_db():
    """Open the sidecar for reading. Returns a connection or None."""
    sq = _sqlite_module()
    if sq is None or not _sqlite_supports_fts5(sq):
        return None
    try:
        conn = sq.connect(DB_PATH)
        conn.execute("PRAGMA query_only = ON")
        return conn
    except Exception as e:
        warn("could not open index (%s); using JSONL scan instead" % e)
        return None


def check_cache_age():
    """Warn on stderr if the JSONL cache is older than 30 days."""
    if getattr(state, "_CACHE_AGE_WARNED", False):
        return
    state._CACHE_AGE_WARNED = True
    if os.environ.get("SCRYFALL_NO_CACHE_WARN"):
        return
    if not os.path.exists(ORACLE_PATH):
        return
    try:
        mtime = os.stat(ORACLE_PATH).st_mtime
        age_days = int((time.time() - mtime) / 86400)
        if age_days > 30:
            warn(f"card cache is {age_days} days old — run 'scry update' to refresh")
    except OSError:
        pass


def load_cards():
    """Ensure card data is available.

    Preferred path (Option C): a fresh SQLite sidecar, opened read-only — no
    full parse, so startup costs an indexed query instead of ~1.3 s of JSON.
    Fallback: the original whole-file JSONL scan, used verbatim whenever the
    index is missing/stale/corrupt/unbuildable or --no-db was passed. The
    fallback never regresses behaviour; it is just slower.
    """
    check_cache_age()
    if state.DB_MODE and state.DB is not None:
        return
    if state.CARDS:
        return
    if not os.path.exists(ORACLE_PATH):
        from .onboarding import handle_missing_cache
        handle_missing_cache()

    if not state.FORCE_NO_DB:
        sq = _sqlite_module()
        if sq is not None and _sqlite_supports_fts5(sq):
            stale, reason = db_status()
            if stale and reason == "missing":
                build_db(verbose=True)            # transparent one-time build
                stale, reason = db_status()
            if not stale:
                conn = open_db()
                if conn is not None:
                    state.DB = conn
                    state.DB_MODE = True
                    return
        # sqlite absent / fts5 absent / stale-and-present / open failed → legacy
    _load_cards_jsonl()

def _load_cards_jsonl():
    """Legacy path: parse every line of the cache into CARDS."""
    state.CARDS = []
    with open(ORACLE_PATH, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    state.CARDS.append(json.loads(line))
                except json.JSONDecodeError:
                    continue

# ── DB query helpers ────────────────────────────────────────────────────
class SearchResult(list):
    """List of card dicts carrying an untruncated match count for Honest Limit display."""
    def __init__(self, cards=(), total=None):
        super().__init__(cards)
        self.total = len(cards) if total is None else total

def _hydrate(rows):
    """Turn rows of ('data' column) into card dicts, preserving row order."""
    return [json.loads(r[0]) for r in rows]

def _like_pattern(q):
    """LIKE pattern for a true substring match, with % and _ escaped."""
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"

# Columns promoted to real table columns, for the sub-3-char LIKE fallback path.
# cards_ft column -> cards column (None = no cheap column, scan data instead).
_FT_TO_COL = {"name": "name_lc"}

def _commander_clause(allowed_colors):
    """Return (sql_cond, params) for commander color identity subset check."""
    if allowed_colors is not None and not allowed_colors:
        # Colorless commander: card must have NO colors in colors table
        return "c.rid NOT IN (SELECT rid FROM colors)", ()
    if allowed_colors:
        forbidden = sorted(set("WUBRG") - set(allowed_colors))
        if forbidden:
            placeholders = ",".join("?" * len(forbidden))
            return f"c.rid NOT IN (SELECT rid FROM colors WHERE color IN ({placeholders}))", tuple(forbidden)
    return "", ()

def _legal_clause(legal_format):
    """Return (sql_cond, params) for format legality."""
    if legal_format:
        return "json_extract(c.data, ?) = 'legal'", (f"$.legalities.{legal_format.lower()}",)
    return "", ()

def _sort_clause(sort_key):
    """Return SQL ORDER BY clause matching Python sort_results semantics."""
    if sort_key == "name":
        return "c.name_lc, c.rid"
    elif sort_key == "cmc":
        return "c.cmc, c.rid"
    elif sort_key == "price":
        return "coalesce(cast(json_extract(c.data, '$.prices.usd') as real), 0.0) DESC, c.rid"
    return "c.rid"

def _query_cards(from_clause, where_clauses, params=(), limit=None, allowed_colors=None, legal=None, sort=None):
    """Execute query with pushed-down predicates, order, and limit probe."""
    where_parts = [w for w in where_clauses if w]
    query_params = list(params)

    # Push down legal
    l_clause, l_params = _legal_clause(legal)
    if l_clause:
        where_parts.append(l_clause)
        query_params.extend(l_params)

    # Push down commander
    c_clause, c_params = _commander_clause(allowed_colors)
    if c_clause:
        where_parts.append(c_clause)
        query_params.extend(c_params)

    where_sql = (" WHERE " + " AND ".join(where_parts)) if where_parts else ""
    order_sql = " ORDER BY " + _sort_clause(sort)

    if limit is None:
        sql = f"SELECT c.data FROM {from_clause}{where_sql}{order_sql}"
        rows = state.DB.execute(sql, query_params).fetchall()
        return SearchResult(_hydrate(rows), total=len(rows))

    if limit == 0:
        count_sql = f"SELECT count(*) FROM {from_clause}{where_sql}"
        total = state.DB.execute(count_sql, query_params).fetchone()[0]
        return SearchResult([], total=total)

    # Probe with limit + 1: if matches <= limit, avoids a second count query entirely
    probe_sql = f"SELECT c.data FROM {from_clause}{where_sql}{order_sql} LIMIT {limit + 1}"
    rows = state.DB.execute(probe_sql, query_params).fetchall()
    if len(rows) <= limit:
        return SearchResult(_hydrate(rows), total=len(rows))

    # Matches exceed limit: fetch exact count for Honest Limit display
    count_sql = f"SELECT count(*) FROM {from_clause}{where_sql}"
    total = state.DB.execute(count_sql, query_params).fetchone()[0]
    return SearchResult(_hydrate(rows[:limit]), total=total)

def _substr_cards(ft_column, query, limit=None, allowed_colors=None, legal=None, sort=None):
    """Cards matching `query` as a true substring of one FTS-indexed field."""
    q = query.lower()
    if len(q) >= 3:
        from_clause = "cards c JOIN cards_ft f ON f.rowid = c.rid"
        where_clauses = ["f.%s MATCH ?" % ft_column]
        return _query_cards(from_clause, where_clauses, (_fts_phrase(q),),
                            limit=limit, allowed_colors=allowed_colors, legal=legal, sort=sort)
    col = _FT_TO_COL.get(ft_column)
    if col:
        from_clause = "cards c"
        where_clauses = ["c.%s LIKE ? ESCAPE '\\'" % col]
        return _query_cards(from_clause, where_clauses, (_like_pattern(q),),
                            limit=limit, allowed_colors=allowed_colors, legal=legal, sort=sort)
    key = {"oracle_text": "$.oracle_text", "type_line": "$.type_line"}[ft_column]
    from_clause = "cards c"
    where_clauses = ["lower(json_extract(c.data, '%s')) LIKE ? ESCAPE '\\'" % key]
    return _query_cards(from_clause, where_clauses, (_like_pattern(q),),
                        limit=limit, allowed_colors=allowed_colors, legal=legal, sort=sort)

def _any_substr_cards(query, limit=None, allowed_colors=None, legal=None, sort=None):
    """Cards whose name OR oracle text OR type line contains `query`."""
    q = query.lower()
    if len(q) >= 3:
        from_clause = "cards c JOIN cards_ft f ON f.rowid = c.rid"
        where_clauses = ["cards_ft MATCH ?"]
        return _query_cards(from_clause, where_clauses, (_fts_phrase(q),),
                            limit=limit, allowed_colors=allowed_colors, legal=legal, sort=sort)
    from_clause = "cards c"
    pat = _like_pattern(q)
    where_clauses = [
        "(c.name_lc LIKE ? ESCAPE '\\'"
        " OR lower(json_extract(c.data, '$.oracle_text')) LIKE ? ESCAPE '\\'"
        " OR lower(json_extract(c.data, '$.type_line')) LIKE ? ESCAPE '\\')"
    ]
    return _query_cards(from_clause, where_clauses, (pat, pat, pat),
                        limit=limit, allowed_colors=allowed_colors, legal=legal, sort=sort)

def _substr_rows(ft_column, query):
    """Legacy helper: rows matching `query` as raw tuples (kept for compatibility)."""
    res = _substr_cards(ft_column, query)
    return [[json.dumps(c, ensure_ascii=False)] for c in res]

def _any_substr_rows(query):
    """Legacy helper: rows matching `query` as raw tuples (kept for compatibility)."""
    res = _any_substr_cards(query)
    return [[json.dumps(c, ensure_ascii=False)] for c in res]


# ── Price history time-series storage ────────────────────────────────────

def get_price_history(name_lc: str, currency: str = "usd", limit: int = 30):
    """Retrieve chronological price history for a card. Returns list of (date_str, price)."""
    sq = _sqlite_module()
    if sq is None or not os.path.exists(state.PRICE_DB_PATH):
        return []
    col = "usd"
    curr = currency.lower().strip()
    if curr in ("eur", "euro", "€"):
        col = "eur"
    elif curr in ("tix", "tickets"):
        col = "tix"

    try:
        conn = sq.connect(state.PRICE_DB_PATH)
        try:
            cur = conn.cursor()
            rows = cur.execute(
                f"SELECT date, {col} FROM price_history WHERE name_lc = ? AND {col} IS NOT NULL ORDER BY date ASC LIMIT ?",
                (name_lc.lower().strip(), limit)
            ).fetchall()
            out = []
            for d, p in rows:
                s_d = str(d)
                if len(s_d) == 8:
                    fmt_d = f"{s_d[:4]}-{s_d[4:6]}-{s_d[6:]}"
                else:
                    fmt_d = s_d
                out.append((fmt_d, float(p)))
            return out
        finally:
            conn.close()
    except Exception:
        return []


def record_daily_prices(source=None, date_int=None):
    """Record card prices into the price history database."""
    sq = _sqlite_module()
    if sq is None:
        return 0
    import datetime
    if date_int is None:
        date_int = int(datetime.datetime.now().strftime("%Y%m%d"))

    cache_dir = os.path.dirname(state.PRICE_DB_PATH)
    os.makedirs(cache_dir, exist_ok=True)

    try:
        conn = sq.connect(state.PRICE_DB_PATH)
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS price_history ("
                "name_lc TEXT NOT NULL, date INTEGER NOT NULL, "
                "usd REAL, eur REAL, tix REAL, PRIMARY KEY (name_lc, date))"
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_price_name_date ON price_history(name_lc, date)")

            records = []
            if source is None:
                source = ORACLE_PATH

            if isinstance(source, str) and os.path.exists(source):
                with open(source, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            c = json.loads(line)
                            name = c.get("name")
                            if not name:
                                continue
                            p = c.get("prices") or {}
                            usd = float(p["usd"]) if p.get("usd") is not None else None
                            eur = float(p["eur"]) if p.get("eur") is not None else None
                            tix = float(p["tix"]) if p.get("tix") is not None else None
                            if usd is not None or eur is not None or tix is not None:
                                records.append((name.lower().strip(), date_int, usd, eur, tix))
                        except Exception:
                            continue
            elif hasattr(source, "__iter__"):
                for c in source:
                    name = c.get("name")
                    if not name:
                        continue
                    p = c.get("prices") or {}
                    usd = float(p["usd"]) if p.get("usd") is not None else None
                    eur = float(p["eur"]) if p.get("eur") is not None else None
                    tix = float(p["tix"]) if p.get("tix") is not None else None
                    if usd is not None or eur is not None or tix is not None:
                        records.append((name.lower().strip(), date_int, usd, eur, tix))

            if records:
                conn.executemany(
                    "INSERT OR REPLACE INTO price_history(name_lc, date, usd, eur, tix) VALUES(?,?,?,?,?)",
                    records
                )
                conn.commit()
            return len(records)
        finally:
            conn.close()
    except Exception as e:
        warn(f"Failed to record daily prices: {e}")
        return 0


# ── Official rulings storage (sidecar DB keyed by oracle_id) ────────────

def build_rulings_db(rulings_iter, verbose=True):
    """Build rulings.db from an iterable of Scryfall ruling dicts via atomic swap."""
    sq = _sqlite_module()
    if sq is None:
        warn("sqlite3 is not available; cannot build rulings index")
        return 0
    db_path = state.RULINGS_DB_PATH
    cache_dir = os.path.dirname(db_path)
    if cache_dir:
        os.makedirs(cache_dir, exist_ok=True)
    tmp_path = "%s.build.%d.tmp" % (db_path, os.getpid())
    try:
        conn = sq.connect(tmp_path)
        try:
            conn.execute(
                "CREATE TABLE rulings("
                "oracle_id TEXT NOT NULL, published_at TEXT NOT NULL,"
                " source TEXT NOT NULL, comment TEXT NOT NULL)"
            )
            rows = []
            for r in rulings_iter:
                oid = r.get("oracle_id")
                comment = r.get("comment")
                if not oid or not comment:
                    continue
                rows.append((oid, r.get("published_at") or "", r.get("source") or "", comment))
            conn.executemany("INSERT INTO rulings VALUES(?,?,?,?)", rows)
            conn.execute("CREATE INDEX rulings_oracle_id ON rulings(oracle_id)")
            conn.commit()
        finally:
            conn.close()
        os.replace(tmp_path, db_path)
        if verbose:
            warn("✓ rulings index built: %s rulings, %.1f MB" %
                 (format(len(rows), ","), os.path.getsize(db_path) / (1024 * 1024)))
        return len(rows)
    except Exception as e:
        warn(f"Failed to build rulings index: {e}")
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        return 0


def get_rulings(oracle_id):
    """Return chronological rulings for `oracle_id`, or None if rulings.db is missing."""
    sq = _sqlite_module()
    db_path = state.RULINGS_DB_PATH
    if sq is None or not os.path.exists(db_path):
        return None
    if not oracle_id:
        return []
    try:
        conn = sq.connect(db_path)
        try:
            conn.execute("PRAGMA query_only = ON")
            rows = conn.execute(
                "SELECT published_at, source, comment FROM rulings"
                " WHERE oracle_id = ? ORDER BY published_at ASC, rowid ASC",
                (oracle_id,),
            ).fetchall()
            return [{"published_at": d, "source": s, "comment": t} for d, s, t in rows]
        finally:
            conn.close()
    except Exception as e:
        warn(f"Failed to read rulings index: {e}")
        return None
