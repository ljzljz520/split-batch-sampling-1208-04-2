from __future__ import annotations

import threading
import time
import uuid
from dataclasses import asdict
from typing import Any, Sequence

from .domain import BOX_COUNT, OriginalBatch, build_demo_batches
from .engine import (
    DEFAULT_HIT_RATE,
    DEFAULT_ROUNDS,
    ReplayConfig,
    ReplayEngine,
    StorageRecordSink,
)
from .storage import WorkbenchStorage
from .tape import DEFAULT_SEED, RandomTape


class Workbench:
    def __init__(self, db_path: str | None = None, seed_demo_if_empty: bool = True) -> None:
        self.storage = WorkbenchStorage(db_path)
        self.batches: dict[str, OriginalBatch] = build_demo_batches()
        stored_counts = self.storage.load_split_counts()
        for batch_id, counts in stored_counts.items():
            if batch_id in self.batches:
                self.batches[batch_id] = self.batches[batch_id].replace_split(counts)
        if seed_demo_if_empty and not stored_counts:
            self.storage.replace_domain(list(self.batches.values()))
        self.lock = threading.RLock()
        self.last_replay: dict[str, Any] | None = None

    def batch_list(self) -> list[dict[str, Any]]:
        return [batch.to_dict() for batch in self.batches.values()]

    def get_batch(self, batch_id: str) -> OriginalBatch:
        try:
            return self.batches[batch_id]
        except KeyError as exc:
            raise KeyError(f"未知原批: {batch_id}") from exc

    def apply_split(self, batch_id: str, counts: Sequence[int]) -> dict[str, Any]:
        with self.lock:
            batch = self.get_batch(batch_id)
            updated = batch.replace_split(counts)
            self.batches[batch_id] = updated
            self.storage.save_split_plan(updated)
            return updated.to_dict()

    def reset_demo_splits(self) -> list[dict[str, Any]]:
        with self.lock:
            fresh = build_demo_batches()
            self.batches = fresh
            self.storage.replace_domain(list(fresh.values()))
            self.last_replay = None
            return self.batch_list()

    def replay(
        self,
        rounds: int = DEFAULT_ROUNDS,
        seed: int = DEFAULT_SEED,
        hit_rate: float = DEFAULT_HIT_RATE,
        batch_ids: Sequence[str] | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        with self.lock:
            selected = self._select_batches(batch_ids)
            run_id = f"run-{time.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:8]}"
            config = ReplayConfig(
                run_id=run_id,
                rounds=int(rounds),
                seed=int(seed),
                hit_rate=float(hit_rate),
            )
            tape = RandomTape(seed=config.seed, rounds=config.rounds)
            self.storage.create_run(
                run_id=run_id,
                rounds=config.rounds,
                seed=config.seed,
                hit_rate=config.hit_rate,
                tape=tape,
                note=note,
            )

            started = time.perf_counter()
            try:
                engine = ReplayEngine(config, tape=tape)
                stats = engine.replay_all(selected, StorageRecordSink(self.storage))
                elapsed = time.perf_counter() - started
                self.storage.finish_run(run_id, status="completed", note=note)
            except Exception as exc:
                self.storage.finish_run(run_id, status="failed", note=str(exc))
                raise

            run = self.storage.get_run(run_id)
            comparison = self.storage.batch_comparison(run_id)
            boxes = self.storage.box_statistics(run_id)
            group_counts = self.storage.group_counts(run_id)
            replayed_rounds = len(selected) * config.rounds
            result = {
                "run_id": run_id,
                "run": run,
                "tape": tape.to_dict(),
                "rounds_per_batch": config.rounds,
                "batch_count": len(selected),
                "replayed_batch_rounds": replayed_rounds,
                "elapsed_seconds": elapsed,
                "rounds_per_second": replayed_rounds / max(elapsed, 1e-9),
                "stats": [asdict(stat) for stat in stats],
                "comparison": comparison,
                "boxes": boxes,
                "group_counts": group_counts,
                "tolerance_pp": 0.4,
                "all_within_tolerance": all(
                    item["within_tolerance"] for item in comparison
                ),
                "empty_box_zero_wins": self._empty_box_check(boxes),
            }
            self.last_replay = result
            return result

    def latest_result(self) -> dict[str, Any] | None:
        run_id = self.storage.latest_completed_run_id()
        if run_id is None:
            return None
        run = self.storage.get_run(run_id)
        comparison = self.storage.batch_comparison(run_id)
        boxes = self.storage.box_statistics(run_id)
        return {
            "run_id": run_id,
            "run": run,
            "comparison": comparison,
            "boxes": boxes,
            "group_counts": self.storage.group_counts(run_id),
            "all_within_tolerance": all(item["within_tolerance"] for item in comparison),
            "empty_box_zero_wins": self._empty_box_check(boxes),
        }

    def query_records(self, **kwargs: Any) -> dict[str, Any]:
        run_id = kwargs.pop("run_id", None) or self.storage.latest_completed_run_id()
        if run_id is None:
            return {"run_id": None, "total": 0, "items": [], "limit": 50, "offset": 0}
        page = self.storage.query_records(run_id=run_id, **kwargs)
        page["run_id"] = run_id
        return page

    def _select_batches(self, batch_ids: Sequence[str] | None) -> list[OriginalBatch]:
        if not batch_ids:
            return list(self.batches.values())
        selected: list[OriginalBatch] = []
        for batch_id in batch_ids:
            if batch_id not in self.batches:
                raise KeyError(f"未知原批: {batch_id}")
            selected.append(self.batches[batch_id])
        return selected
    @staticmethod
    def _empty_box_check(boxes: Sequence[dict[str, Any]]) -> dict[str, Any]:
        empty = [box for box in boxes if box["is_empty"]]
        violating = [
            {"package_id": box["package_id"], "win_count": box["win_count"]}
            for box in empty
            if box["win_count"] != 0
        ]
        return {
            "empty_box_count": len(empty),
            "empty_box_ids": [box["package_id"] for box in empty],
            "violations": violating,
            "ok": not violating,
        }
