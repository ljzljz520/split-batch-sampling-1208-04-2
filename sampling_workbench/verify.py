from __future__ import annotations

import gc
import json
import os
import resource
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .domain import build_demo_batches
from .engine import DEFAULT_ROUNDS, measure_throughput
from .storage import PROJECT_ROOT, WorkbenchStorage
from .workspace import Workbench

TOLERANCE_PP = 0.4
REQUIRED_ROUNDS_PER_SECOND = 15_000
MEMORY_LIMIT_MIB = 120


@contextmanager
def two_core_affinity() -> Any:
    try:
        available = list(os.sched_getaffinity(0))
        if len(available) >= 2:
            target = set(available[:2])
            previous = os.sched_getaffinity(0)
            os.sched_setaffinity(0, target)
            try:
                yield len(target)
            finally:
                os.sched_setaffinity(0, previous)
        else:
            yield len(available)
    except (AttributeError, OSError):
        yield min(2, os.cpu_count() or 1)


def read_rss_mib() -> float:
    status_path = Path("/proc/self/status")
    if not status_path.exists():
        return 0.0
    for line in status_path.read_text(encoding="utf-8").splitlines():
        if line.startswith("VmRSS:"):
            value_kib = int(line.split()[1])
            return value_kib / 1024.0
    return 0.0


def memory_check(db_path: str | Path) -> dict[str, Any]:
    storage = WorkbenchStorage(db_path)
    run_id = storage.latest_completed_run_id()
    retained_pages: list[dict[str, Any]] = []
    if run_id:
        for group_name in ("original", "split"):
            page = storage.query_records(
                run_id=run_id,
                group_name=group_name,
                limit=200,
                offset=0,
            )
            retained_pages.append(page)
        storage.batch_comparison(run_id)
        storage.box_statistics(run_id)
        storage.group_counts(run_id)
    gc.collect()
    rss_mib = read_rss_mib()
    peak_rss_mib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0
    return {
        "db_path": str(db_path),
        "run_id": run_id,
        "retained_page_records": sum(len(page["items"]) for page in retained_pages),
        "rss_mib": round(rss_mib, 2),
        "peak_rss_mib": round(peak_rss_mib, 2),
        "limit_mib": MEMORY_LIMIT_MIB,
        "ok": rss_mib <= MEMORY_LIMIT_MIB,
    }


def _same_tape_check(storage: WorkbenchStorage, run_id: str) -> dict[str, Any]:
    conn = storage.connect()
    try:
        rows = conn.execute(
            """
            SELECT round_no,
                   COUNT(*) AS record_count,
                   COUNT(DISTINCT gate_word || ':' || pick_word) AS tape_variants
            FROM draw_records
            WHERE run_id=?
            GROUP BY round_no
            HAVING tape_variants != 1
            LIMIT 10
            """,
            (run_id,),
        ).fetchall()
        total_round_groups = conn.execute(
            "SELECT COUNT(DISTINCT round_no) AS count FROM draw_records WHERE run_id=?",
            (run_id,),
        ).fetchone()["count"]
    finally:
        conn.close()
    violations = [dict(row) for row in rows]
    return {
        "recorded_rounds": int(total_round_groups),
        "violations": violations,
        "ok": not violations,
    }


def run_acceptance(
    rounds: int = DEFAULT_ROUNDS,
    db_path: str | Path | None = None,
    run_memory_subprocess: bool = True,
) -> dict[str, Any]:
    temporary_dir: tempfile.TemporaryDirectory[str] | None = None
    if db_path is None:
        temporary_dir = tempfile.TemporaryDirectory(prefix="sampling-workbench-verify-")
        db_path = Path(temporary_dir.name) / "acceptance.sqlite3"
    db_path = Path(db_path)

    workbench = Workbench(db_path)
    domain_checks: list[dict[str, Any]] = []
    for batch in workbench.batches.values():
        check = batch.to_dict()["partition"]
        domain_checks.append(
            {
                "batch_id": batch.batch_id,
                "item_count": batch.item_count,
                "split_counts": list(batch.split_counts),
                "partition_exact": check["exact_partition"],
                "empty_box_ids": check["empty_box_ids"],
                "duplicate_item_ids": check["duplicate_item_ids"],
                "missing_item_ids": check["missing_item_ids"],
            }
        )

    with two_core_affinity() as core_count:
        replay_result = workbench.replay(rounds=rounds, note="acceptance")
        engine_benchmark = measure_throughput(
            list(workbench.batches.values()),
            rounds=rounds,
        )

    tape_check = _same_tape_check(workbench.storage, replay_result["run_id"])

    batch_results = []
    max_diff_pp = 0.0
    for item in replay_result["comparison"]:
        max_diff_pp = max(max_diff_pp, float(item["rate_diff_pp"]))
        batch_results.append(
            {
                "batch_id": item["batch_id"],
                "batch_name": item["batch_name"],
                "item_count": item["item_count"],
                "split_counts": item["split_counts"],
                "original_selection_rate": item["original"]["selection_rate"],
                "split_selection_rate": item["split"]["selection_rate"],
                "rate_diff_pp": item["rate_diff_pp"],
                "within_tolerance": item["within_tolerance"],
            }
        )

    empty_check = replay_result["empty_box_zero_wins"]
    empty_box_rows = [
        box
        for box in replay_result["boxes"]
        if box["is_empty"] and box["kind"] == "split"
    ]
    empty_box_details = [
        {
            "package_id": box["package_id"],
            "batch_id": box["batch_id"],
            "win_count": box["win_count"],
        }
        for box in empty_box_rows
    ]

    engine_rps = float(engine_benchmark["rounds_per_second"])
    end_to_end_rps = float(replay_result["rounds_per_second"])
    throughput_check = {
        "affinity_cores": core_count,
        "required_rounds_per_second": REQUIRED_ROUNDS_PER_SECOND,
        "engine_rounds": engine_benchmark["rounds"],
        "engine_elapsed_seconds": round(engine_benchmark["elapsed_seconds"], 6),
        "engine_rounds_per_second": round(engine_rps, 2),
        "end_to_end_batch_rounds": replay_result["replayed_batch_rounds"],
        "end_to_end_elapsed_seconds": round(replay_result["elapsed_seconds"], 6),
        "end_to_end_rounds_per_second": round(end_to_end_rps, 2),
        "engine_ok": engine_rps >= REQUIRED_ROUNDS_PER_SECOND,
        "end_to_end_ok": end_to_end_rps >= REQUIRED_ROUNDS_PER_SECOND,
    }

    memory: dict[str, Any] | None = None
    memory_ok = True
    if run_memory_subprocess:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "sampling_workbench.cli",
                "memory-check",
                "--db-path",
                str(db_path),
            ],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if proc.returncode != 0:
            memory_ok = False
            memory = {
                "ok": False,
                "returncode": proc.returncode,
                "stderr": proc.stderr.strip()[-2000:],
                "stdout": proc.stdout.strip()[-2000:],
            }
        else:
            try:
                memory = json.loads(proc.stdout)
                memory_ok = bool(memory.get("ok"))
            except json.JSONDecodeError:
                memory_ok = False
                memory = {"ok": False, "stdout": proc.stdout[-2000:]}

    checks = {
        "three_demo_batches": len(workbench.batches) == 3,
        "eight_boxes_per_batch": all(
            len(batch.split_packages) == 8 for batch in workbench.batches.values()
        ),
        "physical_partition_exact": all(item["partition_exact"] for item in domain_checks),
        "each_batch_50k_rounds": all(
            item["rounds"] == rounds for item in replay_result["comparison"]
        ),
        "rate_difference_within_0_4pp": max_diff_pp <= TOLERANCE_PP,
        "empty_box_wins_zero": empty_check["ok"],
        "same_tape_values": tape_check["ok"],
        "throughput_dual_core": throughput_check["engine_ok"] and throughput_check["end_to_end_ok"],
        "memory_within_120mib": memory_ok,
    }

    report = {
        "ok": all(checks.values()),
        "generated_at": replay_result["run"]["created_at"],
        "run_id": replay_result["run_id"],
        "rounds_per_batch": rounds,
        "tolerance_pp": TOLERANCE_PP,
        "max_rate_diff_pp": round(max_diff_pp, 6),
        "batches": batch_results,
        "domain_checks": domain_checks,
        "empty_boxes": empty_box_details,
        "empty_box_check": empty_check,
        "same_tape_check": tape_check,
        "throughput": throughput_check,
        "memory": memory,
        "group_record_counts": replay_result["group_counts"],
        "tape": {
            "seed": replay_result["tape"]["seed"],
            "fingerprint": replay_result["tape"]["fingerprint"],
            "word_count": replay_result["tape"]["word_count"],
            "first_words": replay_result["tape"]["first_words"],
        },
        "checks": checks,
    }

    if temporary_dir is not None:
        temporary_dir.cleanup()
    return report


def demo_throughput(rounds: int = DEFAULT_ROUNDS) -> dict[str, Any]:
    batches = list(build_demo_batches().values())
    with two_core_affinity() as cores:
        result = measure_throughput(batches, rounds=rounds)
    result["affinity_cores"] = cores
    result["required_rounds_per_second"] = REQUIRED_ROUNDS_PER_SECOND
    result["ok"] = float(result["rounds_per_second"]) >= REQUIRED_ROUNDS_PER_SECOND
    return result
