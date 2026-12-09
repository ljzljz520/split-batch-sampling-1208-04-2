from __future__ import annotations

import argparse
import json
from typing import Sequence

from .engine import DEFAULT_HIT_RATE, DEFAULT_ROUNDS
from .server import create_server
from .verify import demo_throughput, memory_check, run_acceptance
from .workspace import Workbench


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sampling-workbench",
        description="按实物批次统计抽检份额的八箱拆分与同带回放工作台",
    )
    subparsers = parser.add_subparsers(dest="command")

    serve = subparsers.add_parser("serve", help="启动本地 Web 工作台")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--db-path", default=None)

    verify = subparsers.add_parser("verify", help="运行题目要求的完整验收自检")
    verify.add_argument("--rounds", type=int, default=DEFAULT_ROUNDS)
    verify.add_argument("--db-path", default=None, help="默认使用临时数据库")
    verify.add_argument("--json", action="store_true", help="只输出 JSON")

    memory = subparsers.add_parser("memory-check", help="检查保留两组记录时的常驻内存")
    memory.add_argument("--db-path", required=True)

    benchmark = subparsers.add_parser("benchmark", help="在两个 CPU 亲和核上测试回放吞吐")
    benchmark.add_argument("--rounds", type=int, default=DEFAULT_ROUNDS)

    replay = subparsers.add_parser("replay", help="在默认工作库中运行一次回放")
    replay.add_argument("--rounds", type=int, default=DEFAULT_ROUNDS)
    replay.add_argument("--seed", type=int, default=20261209)
    replay.add_argument("--hit-rate", type=float, default=DEFAULT_HIT_RATE)
    replay.add_argument("--db-path", default=None)

    return parser


def _print_json(payload: object) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command in (None, "serve"):
        host = getattr(args, "host", "127.0.0.1")
        port = getattr(args, "port", 8000)
        db_path = getattr(args, "db_path", None)
        try:
            httpd, workbench, _ = create_server(host=host, port=port, db_path=db_path)
        except OSError as exc:
            print(f"无法启动服务 {host}:{port}: {exc}", flush=True)
            return 1
        if workbench.storage.latest_completed_run_id() is None:
            print("首次启动：正在用固定随机带生成三类原批各 50,000 轮记录…", flush=True)
            try:
                initial = workbench.replay(note="startup demo")
                print(
                    f"示例回放完成：{initial['run_id']}，"
                    f"端到端 {initial['rounds_per_second']:.0f} 轮/秒，"
                    f"最大率差 {max(item['rate_diff_pp'] for item in initial['comparison']):.4f} pp",
                    flush=True,
                )
            except Exception as exc:  # noqa: BLE001
                print(f"示例回放生成失败，可在界面手动运行：{exc}", flush=True)
        print(f"抽检份额工作台已启动: http://{host}:{port}", flush=True)
        print("验收自检: python app.py verify", flush=True)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\n已停止工作台", flush=True)
        finally:
            httpd.server_close()
        return 0

    if args.command == "verify":
        report = run_acceptance(rounds=args.rounds, db_path=args.db_path)
        _print_json(report)
        return 0 if report["ok"] else 1

    if args.command == "memory-check":
        report = memory_check(args.db_path)
        _print_json(report)
        return 0 if report["ok"] else 1

    if args.command == "benchmark":
        report = demo_throughput(args.rounds)
        _print_json(report)
        return 0 if report["ok"] else 1

    if args.command == "replay":
        workbench = Workbench(args.db_path)
        result = workbench.replay(
            rounds=args.rounds,
            seed=args.seed,
            hit_rate=args.hit_rate,
            note="cli replay",
        )
        _print_json(
            {
                "run_id": result["run_id"],
                "rounds_per_batch": result["rounds_per_batch"],
                "replayed_batch_rounds": result["replayed_batch_rounds"],
                "elapsed_seconds": result["elapsed_seconds"],
                "rounds_per_second": result["rounds_per_second"],
                "comparison": result["comparison"],
                "empty_box_check": result["empty_box_zero_wins"],
                "group_counts": result["group_counts"],
                "throughput_required": 15000,
            }
        )
        return 0

    parser.error(f"未知命令: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
