#!/usr/bin/env python3
"""Tests for offline rulings storage, lookup, CLI, and MCP tool."""

import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)

os.environ["SCRY_ORACLE_PATH"] = os.path.join(HERE, "fixtures", "oracle_min.jsonl")
os.environ.setdefault("SCRY_DB_PATH", os.path.join(HERE, "fixtures", "oracle_min.db"))

from scry_cli import cli, mcp, search, state, store  # noqa: E402

SOL_RING_OID = "df1b01b9e6541a1fc95c11950b494eea"
SAMPLE_RULINGS = [
    {
        "oracle_id": SOL_RING_OID,
        "published_at": "2020-11-10",
        "source": "wotc",
        "comment": "Sol Ring taps for two colorless mana.",
    },
    {
        "oracle_id": SOL_RING_OID,
        "published_at": "2016-06-08",
        "source": "wotc",
        "comment": "Colorless mana cannot pay colored costs.",
    },
    {"oracle_id": "", "comment": "ignored malformed"},
]


class TestRulings(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_rulings = state.RULINGS_DB_PATH
        self._orig_mode = state.MODE
        self._orig_color = state.USE_COLOR
        self._orig_db = state.DB
        self._orig_db_mode = state.DB_MODE
        self._orig_cards = state.CARDS
        state.RULINGS_DB_PATH = os.path.join(self._tmp.name, "rulings.db")
        state.USE_COLOR = False

    def tearDown(self):
        state.RULINGS_DB_PATH = self._orig_rulings
        state.MODE = self._orig_mode
        state.USE_COLOR = self._orig_color
        if state.DB is not None and state.DB is not self._orig_db:
            state.DB.close()
        state.DB = self._orig_db
        state.DB_MODE = self._orig_db_mode
        state.CARDS = self._orig_cards
        self._tmp.cleanup()

    def test_build_and_get_rulings_ordered(self):
        self.assertIsNone(store.get_rulings(SOL_RING_OID))
        count = store.build_rulings_db(SAMPLE_RULINGS, verbose=False)
        self.assertEqual(count, 2)
        rows = store.get_rulings(SOL_RING_OID)
        self.assertEqual([r["published_at"] for r in rows], ["2016-06-08", "2020-11-10"])
        self.assertEqual(store.get_rulings("nonexistent-oid"), [])

    def test_search_rulings_jsonl_and_db_modes(self):
        store.build_rulings_db(SAMPLE_RULINGS, verbose=False)

        # Legacy JSONL path
        state.DB = None
        state.DB_MODE = False
        store.load_cards()
        name, oid, rulings = search.search_rulings("Sol Ring")
        self.assertEqual(name, "Sol Ring")
        self.assertEqual(oid, SOL_RING_OID)
        self.assertEqual(len(rulings), 2)

        # Card with zero rulings
        name2, _, rulings2 = search.search_rulings("Counterspell")
        self.assertEqual(name2, "Counterspell")
        self.assertEqual(rulings2, [])

        # Missing card
        self.assertEqual(search.search_rulings("Not A Real Card"), (None, None, []))

        # SQLite DB path with oracle_id column
        db_file = os.path.join(self._tmp.name, "test-cards.db")
        conn = sqlite3.connect(db_file)
        conn.execute(
            "CREATE TABLE cards(rid INTEGER PRIMARY KEY, name TEXT, name_lc TEXT NOT NULL,"
            " cmc REAL, lang TEXT, oracle_id TEXT, data TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO cards VALUES(1, 'Sol Ring', 'sol ring', 1.0, 'en', ?, '{}')",
            (SOL_RING_OID,),
        )
        conn.commit()
        state.DB = conn
        state.DB_MODE = True

        name_db, oid_db, rulings_db = search.search_rulings("sol ring")
        self.assertEqual(name_db, "Sol Ring")
        self.assertEqual(oid_db, SOL_RING_OID)
        self.assertEqual(len(rulings_db), 2)

    def test_cli_rulings_formats_and_errors(self):
        state.DB = None
        state.DB_MODE = False
        store.load_cards()

        # Missing rulings.db -> structured error in machine mode
        state.MODE = "json"
        buf = io.StringIO()
        with self.assertRaises(SystemExit) as cm, redirect_stdout(buf):
            cli._handle_rulings("Sol Ring", {})
        self.assertEqual(cm.exception.code, 1)
        self.assertEqual(json.loads(buf.getvalue())["error"], "rulings_not_cached")

        # CSV unsupported
        state.MODE = "csv"
        buf = io.StringIO()
        with self.assertRaises(SystemExit) as cm, redirect_stdout(buf):
            cli._handle_rulings("Sol Ring", {})
        self.assertEqual(cm.exception.code, 1)
        self.assertEqual(json.loads(buf.getvalue())["error"], "unsupported_format")

        # Valid JSON and pretty output once rulings.db exists
        store.build_rulings_db(SAMPLE_RULINGS, verbose=False)
        state.MODE = "json"
        buf = io.StringIO()
        with redirect_stdout(buf):
            cli._handle_rulings("Sol Ring", {})
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["name"], "Sol Ring")
        self.assertEqual(len(payload["rulings"]), 2)

        state.MODE = "pretty"
        buf = io.StringIO()
        with redirect_stdout(buf):
            cli._handle_rulings("Sol Ring", {})
        out = buf.getvalue()
        self.assertIn("Rulings — Sol Ring", out)
        self.assertIn("2020-11-10", out)

    def test_mcp_scryfall_rulings_tool(self):
        store.build_rulings_db(SAMPLE_RULINGS, verbose=False)
        req = {
            "jsonrpc": "2.0",
            "id": 99,
            "method": "tools/call",
            "params": {"name": "scryfall_rulings", "arguments": {"name": "Sol Ring"}},
        }
        resp = mcp.handle_request(req)
        text = resp["result"]["content"][0]["text"]
        data = json.loads(text)
        self.assertEqual(data["name"], "Sol Ring")
        self.assertEqual(data["oracle_id"], SOL_RING_OID)
        self.assertEqual(len(data["rulings"]), 2)


if __name__ == "__main__":
    unittest.main()
