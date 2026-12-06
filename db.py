import json
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

DB_PATH = Path(__file__).resolve().parent / "cuanto_sale.db"


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with get_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS search_cache (
                cache_key TEXT PRIMARY KEY,
                payload_json TEXT NOT NULL,
                created_at REAL NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS saved_list (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                query TEXT NOT NULL,
                title TEXT NOT NULL,
                store TEXT NOT NULL,
                store_type TEXT NOT NULL,
                price REAL NOT NULL,
                shipping_cost REAL,
                shipping_status TEXT NOT NULL,
                total_price REAL NOT NULL,
                unit_price REAL,
                unit_label TEXT,
                url TEXT NOT NULL,
                image TEXT,
                created_at REAL NOT NULL
            )
            """
        )
        conn.commit()


def get_cached_search(cache_key: str, ttl_seconds: int = 1800) -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT payload_json, created_at FROM search_cache WHERE cache_key = ?",
            (cache_key,),
        ).fetchone()
        if not row:
            return None
        if time.time() - row["created_at"] > ttl_seconds:
            conn.execute("DELETE FROM search_cache WHERE cache_key = ?", (cache_key,))
            conn.commit()
            return None
        return json.loads(row["payload_json"])


def set_cached_search(cache_key: str, payload: Dict[str, Any]) -> None:
    with get_conn() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO search_cache (cache_key, payload_json, created_at)
            VALUES (?, ?, ?)
            """,
            (cache_key, json.dumps(payload, ensure_ascii=False), time.time()),
        )
        conn.commit()


def list_saved_items() -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM saved_list ORDER BY created_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]


def add_saved_item(item: Dict[str, Any]) -> int:
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO saved_list (
                query, title, store, store_type, price, shipping_cost,
                shipping_status, total_price, unit_price, unit_label,
                url, image, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                item.get("query", ""),
                item["title"],
                item["store"],
                item.get("store_type", "Conocida"),
                float(item["price"]),
                float(item["shipping_cost"]) if item.get("shipping_cost") is not None else None,
                item.get("shipping_status", "confirm"),
                float(item["total_price"]),
                float(item["unit_price"]) if item.get("unit_price") is not None else None,
                item.get("unit_label"),
                item["url"],
                item.get("image"),
                time.time(),
            ),
        )
        conn.commit()
        return int(cur.lastrowid)


def delete_saved_item(item_id: int) -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM saved_list WHERE id = ?", (item_id,))
        conn.commit()


def clear_saved_items() -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM saved_list")
        conn.commit()
