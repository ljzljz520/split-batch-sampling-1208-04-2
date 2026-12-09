from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

from .domain import OriginalBatch, Package
from .engine import DrawRecord
from .tape import RandomTape

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB_PATH = PROJECT_ROOT / ".workbench" / "workbench.sqlite3"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS batches (
    batch_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    category TEXT NOT NULL,
    specification TEXT NOT NULL,
    item_count INTEGER NOT NULL,
    split_counts_json TEXT NOT NULL,
    empty_box_ids_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS items (
    item_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    physical_no TEXT NOT NULL UNIQUE,
    specification TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS packages (
    package_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    package_code TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('original', 'split')),
    box_index INTEGER,
    item_count INTEGER NOT NULL,
    is_empty INTEGER NOT NULL,
    item_ids_json TEXT NOT NULL,
    physical_numbers_json TEXT NOT NULL,
    sort_order INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    seed INTEGER NOT NULL,
    rounds INTEGER NOT NULL,
    hit_rate REAL NOT NULL,
    tape_fingerprint TEXT NOT NULL,
    tape_word_count INTEGER NOT NULL,
    tape_first_words_json TEXT NOT NULL,
    status TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS draw_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    group_name TEXT NOT NULL CHECK (group_name IN ('original', 'split')),
    batch_id TEXT NOT NULL,
    round_no INTEGER NOT NULL,
    tape_index INTEGER NOT NULL,
    gate_word TEXT NOT NULL,
    pick_word TEXT NOT NULL,
    gate_u REAL NOT NULL,
    pick_u REAL NOT NULL,
    package_id TEXT NOT NULL,
    package_code TEXT NOT NULL,
    item_id TEXT NOT NULL,
    physical_no TEXT NOT NULL,
    UNIQUE (run_id, group_name, batch_id, round_no)
);

CREATE INDEX IF NOT EXISTS idx_draw_run_group_batch
    ON draw_records(run_id, group_name, batch_id, round_no);
CREATE INDEX IF NOT EXISTS idx_draw_run_package
    ON draw_records(run_id, package_id);
CREATE INDEX IF NOT EXISTS idx_draw_run_item
    ON draw_records(run_id, item_id);
CREATE INDEX IF NOT EXISTS idx_draw_physical_no
    ON draw_records(physical_no);
CREATE INDEX IF NOT EXISTS idx_packages_batch
    ON packages(batch_id, kind, sort_order);
CREATE INDEX IF NOT EXISTS idx_items_batch_ordinal
    ON items(batch_id, ordinal);
"""

INSERT_RECORD_SQL = """
INSERT INTO draw_records (
    run_id, group_name, batch_id, round_no, tape_index,
    gate_word, pick_word, gate_u, pick_u,
    package_id, package_code, item_id, physical_no
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class WorkbenchStorage:
    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path or os.environ.get("SAMPLING_WORKBENCH_DB") or DEFAULT_DB_PATH)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.initialize()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def initialize(self) -> None:
        conn = self.connect()
        try:
            conn.executescript(SCHEMA_SQL)
            conn.commit()
        finally:
            conn.close()

    def replace_domain(self, batches: Sequence[OriginalBatch]) -> None:
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            for table in ("draw_records", "runs", "packages", "items", "batches"):
                conn.execute(f"DELETE FROM {table}")
            for batch in batches:
                self._upsert_batch_row(conn, batch)
                for item in batch.items:
                    conn.execute(
                        """
                        INSERT INTO items(item_id, batch_id, ordinal, physical_no, specification)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (item.item_id, item.batch_id, item.ordinal, item.physical_no, item.specification),
                    )
                self._insert_package(conn, batch.original_package, sort_order=0)
                for order, package in enumerate(batch.split_packages, start=1):
                    self._insert_package(conn, package, sort_order=order)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def save_split_plan(self, batch: OriginalBatch) -> None:
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._upsert_batch_row(conn, batch)
            conn.execute(
                "DELETE FROM packages WHERE batch_id=? AND kind='split'",
                (batch.batch_id,),
            )
            for order, package in enumerate(batch.split_packages, start=1):
                self._insert_package(conn, package, sort_order=order)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def load_split_counts(self) -> dict[str, list[int]]:
        conn = self.connect()
        try:
            rows = conn.execute(
                "SELECT batch_id, split_counts_json FROM batches"
            ).fetchall()
        finally:
            conn.close()
        return {row["batch_id"]: json.loads(row["split_counts_json"]) for row in rows}

    def list_batches(self) -> list[dict[str, Any]]:
        conn = self.connect()
        try:
            rows = conn.execute(
                """
                SELECT batch_id, name, category, specification, item_count,
                       split_counts_json, empty_box_ids_json, updated_at
                FROM batches ORDER BY rowid
                """
            ).fetchall()
        finally:
            conn.close()
        result: list[dict[str, Any]] = []
        for row in rows:
            data = dict(row)
            data["split_counts"] = json.loads(data.pop("split_counts_json"))
            data["empty_box_ids"] = json.loads(data.pop("empty_box_ids_json"))
            result.append(data)
        return result

    def create_run(
        self,
        run_id: str,
        rounds: int,
        seed: int,
        hit_rate: float,
        tape: RandomTape,
        note: str = "",
    ) -> None:
        conn = self.connect()
        try:
            conn.execute(
                """
                INSERT INTO runs(
                    run_id, created_at, seed, rounds, hit_rate,
                    tape_fingerprint, tape_word_count, tape_first_words_json,
                    status, note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'running', ?)
                """,
                (
                    run_id,
                    now_iso(),
                    seed,
                    rounds,
                    hit_rate,
                    tape.fingerprint,
                    len(tape.words),
                    json.dumps(tape.first_words(10)),
                    note,
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def finish_run(self, run_id: str, status: str = "completed", note: str = "") -> None:
        conn = self.connect()
        try:
            conn.execute(
                "UPDATE runs SET status=?, note=? WHERE run_id=?",
                (status, note, run_id),
            )
            conn.commit()
        finally:
            conn.close()

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        conn = self.connect()
        try:
            row = conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        finally:
            conn.close()
        return self._run_row_to_dict(row) if row else None

    def latest_completed_run_id(self) -> str | None:
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT run_id FROM runs WHERE status='completed' ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
        finally:
            conn.close()
        return str(row["run_id"]) if row else None

    def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        conn = self.connect()
        try:
            rows = conn.execute(
                "SELECT * FROM runs ORDER BY rowid DESC LIMIT ?", (limit,)
            ).fetchall()
        finally:
            conn.close()
        return [self._run_row_to_dict(row) for row in rows]

    def insert_draw_records(self, records: Sequence[DrawRecord]) -> None:
        if not records:
            return
        conn = self.connect()
        try:
            conn.executemany(
                INSERT_RECORD_SQL,
                [
                    (
                        record.run_id,
                        record.group_name,
                        record.batch_id,
                        record.round_no,
                        record.tape_index,
                        str(record.gate_word),
                        str(record.pick_word),
                        record.gate_u,
                        record.pick_u,
                        record.package_id,
                        record.package_code,
                        record.item_id,
                        record.physical_no,
                    )
                    for record in records
                ],
            )
            conn.commit()
        finally:
            conn.close()

    def query_records(
        self,
        run_id: str,
        group_name: str | None = None,
        batch_id: str | None = None,
        package_id: str | None = None,
        round_no: int | None = None,
        query: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        limit = max(1, min(int(limit), 200))
        offset = max(0, int(offset))
        where = ["d.run_id = ?"]
        params: list[Any] = [run_id]

        if group_name:
            where.append("d.group_name = ?")
            params.append(group_name)
        if batch_id:
            where.append("d.batch_id = ?")
            params.append(batch_id)
        if package_id:
            where.append("d.package_id = ?")
            params.append(package_id)
        if round_no is not None:
            where.append("d.round_no = ?")
            params.append(int(round_no))
        if query:
            like = f"%{escape_like(query.strip())}%"
            where.append(
                "(d.item_id LIKE ? ESCAPE '\\' OR d.physical_no LIKE ? ESCAPE '\\' "
                "OR d.package_code LIKE ? ESCAPE '\\')"
            )
            params.extend([like, like, like])

        where_sql = " AND ".join(where)
        conn = self.connect()
        try:
            total = conn.execute(
                f"SELECT COUNT(*) AS count FROM draw_records d WHERE {where_sql}",
                params,
            ).fetchone()["count"]
            rows = conn.execute(
                f"""
                SELECT d.*
                FROM draw_records d
                WHERE {where_sql}
                ORDER BY d.batch_id ASC, d.round_no ASC, d.id ASC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()
        finally:
            conn.close()
        return {
            "total": int(total),
            "limit": limit,
            "offset": offset,
            "items": [
                {
                    **dict(row),
                    "gate_word": str(row["gate_word"]),
                    "pick_word": str(row["pick_word"]),
                }
                for row in rows
            ],
        }

    def group_counts(self, run_id: str) -> dict[str, int]:
        conn = self.connect()
        try:
            rows = conn.execute(
                """
                SELECT group_name, COUNT(*) AS count
                FROM draw_records WHERE run_id=?
                GROUP BY group_name
                """,
                (run_id,),
            ).fetchall()
        finally:
            conn.close()
        return {row["group_name"]: int(row["count"]) for row in rows}

    def batch_comparison(self, run_id: str) -> list[dict[str, Any]]:
        run = self.get_run(run_id)
        if run is None:
            return []
        rounds = int(run["rounds"])
        conn = self.connect()
        try:
            batch_rows = conn.execute(
                "SELECT batch_id, name, item_count, split_counts_json, empty_box_ids_json FROM batches ORDER BY rowid"
            ).fetchall()
            metric_rows = conn.execute(
                """
                SELECT d.batch_id, d.group_name,
                       COUNT(*) AS record_count,
                       COUNT(DISTINCT d.round_no) AS hit_rounds
                FROM draw_records d
                WHERE d.run_id=?
                GROUP BY d.batch_id, d.group_name
                """,
                (run_id,),
            ).fetchall()
        finally:
            conn.close()

        metrics: dict[tuple[str, str], sqlite3.Row] = {
            (row["batch_id"], row["group_name"]): row for row in metric_rows
        }
        result: list[dict[str, Any]] = []
        for batch in batch_rows:
            batch_id = batch["batch_id"]
            item_count = int(batch["item_count"])

            def group_metric(group: str) -> dict[str, float | int]:
                row = metrics.get((batch_id, group))
                record_count = int(row["record_count"]) if row else 0
                hit_rounds = int(row["hit_rounds"]) if row else 0
                return {
                    "record_count": record_count,
                    "hit_rounds": hit_rounds,
                    "selection_rate": hit_rounds / rounds if rounds else 0.0,
                    "item_inclusion_rate": record_count / (rounds * item_count) if rounds and item_count else 0.0,
                }

            original = group_metric("original")
            split = group_metric("split")
            rate_diff = abs(float(original["selection_rate"]) - float(split["selection_rate"]))
            result.append(
                {
                    "batch_id": batch_id,
                    "batch_name": batch["name"],
                    "item_count": item_count,
                    "split_counts": json.loads(batch["split_counts_json"]),
                    "empty_box_ids": json.loads(batch["empty_box_ids_json"]),
                    "rounds": rounds,
                    "original": original,
                    "split": split,
                    "rate_diff": rate_diff,
                    "rate_diff_pp": rate_diff * 100.0,
                    "within_tolerance": rate_diff * 100.0 <= 0.4,
                }
            )
        return result

    def box_statistics(self, run_id: str, batch_id: str | None = None) -> list[dict[str, Any]]:
        run = self.get_run(run_id)
        rounds = int(run["rounds"]) if run else 0
        sql = """
            SELECT p.package_id, p.package_code, p.batch_id, p.kind,
                   p.box_index, p.item_count, p.is_empty,
                   COALESCE(COUNT(d.id), 0) AS win_count
            FROM packages p
            LEFT JOIN draw_records d
              ON d.package_id = p.package_id AND d.run_id = ?
            {where}
            GROUP BY p.package_id
            ORDER BY p.batch_id ASC,
                     CASE p.kind WHEN 'original' THEN 0 ELSE 1 END,
                     p.box_index ASC
        """
        params: list[Any] = [run_id]
        where = ""
        if batch_id:
            where = "WHERE p.batch_id = ?"
            params.append(batch_id)
        conn = self.connect()
        try:
            rows = conn.execute(sql.format(where=where), params).fetchall()
        finally:
            conn.close()
        result = []
        for row in rows:
            win_count = int(row["win_count"])
            result.append(
                {
                    "package_id": row["package_id"],
                    "package_code": row["package_code"],
                    "batch_id": row["batch_id"],
                    "kind": row["kind"],
                    "box_index": row["box_index"],
                    "item_count": int(row["item_count"]),
                    "is_empty": bool(row["is_empty"]),
                    "win_count": win_count,
                    "win_rate": win_count / rounds if rounds else 0.0,
                }
            )
        return result

    def _upsert_batch_row(self, conn: sqlite3.Connection, batch: OriginalBatch) -> None:
        conn.execute(
            """
            INSERT INTO batches(
                batch_id, name, category, specification, item_count,
                split_counts_json, empty_box_ids_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(batch_id) DO UPDATE SET
                name=excluded.name,
                category=excluded.category,
                specification=excluded.specification,
                item_count=excluded.item_count,
                split_counts_json=excluded.split_counts_json,
                empty_box_ids_json=excluded.empty_box_ids_json,
                updated_at=excluded.updated_at
            """,
            (
                batch.batch_id,
                batch.name,
                batch.category,
                batch.specification,
                batch.item_count,
                json.dumps(list(batch.split_counts)),
                json.dumps([box.package_id for box in batch.empty_split_boxes]),
                now_iso(),
            ),
        )

    def _insert_package(self, conn: sqlite3.Connection, package: Package, sort_order: int) -> None:
        conn.execute(
            """
            INSERT INTO packages(
                package_id, batch_id, package_code, kind, box_index,
                item_count, is_empty, item_ids_json, physical_numbers_json, sort_order
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(package_id) DO UPDATE SET
                package_code=excluded.package_code,
                batch_id=excluded.batch_id,
                kind=excluded.kind,
                box_index=excluded.box_index,
                item_count=excluded.item_count,
                is_empty=excluded.is_empty,
                item_ids_json=excluded.item_ids_json,
                physical_numbers_json=excluded.physical_numbers_json,
                sort_order=excluded.sort_order
            """,
            (
                package.package_id,
                package.batch_id,
                package.package_code,
                package.kind,
                package.index,
                package.item_count,
                int(package.is_empty),
                json.dumps([item.item_id for item in package.items]),
                json.dumps([item.physical_no for item in package.items]),
                sort_order,
            ),
        )

    @staticmethod
    def _run_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        first_words = json.loads(data.pop("tape_first_words_json"))
        data["tape_first_words"] = [str(word) for word in first_words]
        return data
