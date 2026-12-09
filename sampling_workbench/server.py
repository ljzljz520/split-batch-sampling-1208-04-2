from __future__ import annotations

import json
import threading
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .engine import DEFAULT_ROUNDS as DEFAULT_REPLAY_ROUNDS
from .tape import DEFAULT_SEED, RandomTape
from .verify import demo_throughput, memory_check, run_acceptance
from .workspace import Workbench

STATIC_DIR = Path(__file__).resolve().parent / "static"
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}


class JobManager:
    def __init__(self, workbench: Workbench) -> None:
        self.workbench = workbench
        self.jobs: dict[str, dict[str, Any]] = {}
        self.lock = threading.Lock()

    def start_replay(self, payload: dict[str, Any]) -> dict[str, Any]:
        job_id = uuid.uuid4().hex[:12]
        job = {
            "id": job_id,
            "type": "replay",
            "status": "running",
            "started_at": None,
            "result": None,
            "error": None,
        }
        with self.lock:
            self.jobs[job_id] = job
        thread = threading.Thread(target=self._run_replay, args=(job_id, payload), daemon=True)
        thread.start()
        return job

    def _run_replay(self, job_id: str, payload: dict[str, Any]) -> None:
        job = self.jobs[job_id]
        try:
            result = self.workbench.replay(
                rounds=int(payload.get("rounds", 50_000)),
                seed=int(payload.get("seed", 20261209)),
                hit_rate=float(payload.get("hit_rate", 0.25)),
                batch_ids=payload.get("batch_ids") or None,
                note=str(payload.get("note", "web replay")),
            )
            job.update(status="completed", result=result)
        except Exception as exc:  # noqa: BLE001 - API must return the failure to UI
            job.update(status="failed", error=str(exc), traceback=traceback.format_exc())

    def get(self, job_id: str) -> dict[str, Any] | None:
        return self.jobs.get(job_id)


def make_handler(workbench: Workbench, jobs: JobManager) -> type[BaseHTTPRequestHandler]:
    class WorkbenchHandler(BaseHTTPRequestHandler):
        server_version = "SamplingWorkbench/1.0"

        def log_message(self, fmt: str, *args: Any) -> None:
            print(f"[http] {self.address_string()} {fmt % args}", flush=True)

        def send_json(self, payload: Any, status: int = 200) -> None:
            body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def send_static(self, relative_path: str) -> None:
            if relative_path in ("", "/"):
                relative_path = "index.html"
            relative_path = relative_path.lstrip("/")
            target = (STATIC_DIR / relative_path).resolve()
            try:
                target.relative_to(STATIC_DIR.resolve())
            except ValueError:
                self.send_json({"error": "forbidden"}, 403)
                return
            if not target.is_file():
                self.send_json({"error": "not found", "path": relative_path}, 404)
                return
            body = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", CONTENT_TYPES.get(target.suffix, "application/octet-stream"))
            self.send_header("Content-Length", str(len(body)))
            if target.name == "index.html":
                self.send_header("Cache-Control", "no-store")
            else:
                self.send_header("Cache-Control", "public, max-age=300")
            self.end_headers()
            self.wfile.write(body)

        def read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError as exc:
                raise ValueError(f"请求体不是有效 JSON: {exc}") from exc
            if not isinstance(data, dict):
                raise ValueError("请求体必须是 JSON 对象")
            return data

        def query(self) -> dict[str, list[str]]:
            return parse_qs(urlparse(self.path).query)

        def query_one(self, key: str, default: str | None = None) -> str | None:
            values = self.query().get(key)
            return values[0] if values else default

        def query_int(self, key: str, default: int | None = None) -> int | None:
            value = self.query_one(key)
            if value is None or value == "":
                return default
            try:
                return int(value)
            except ValueError as exc:
                raise ValueError(f"参数 {key} 必须是整数") from exc

        def do_GET(self) -> None:  # noqa: N802
            try:
                path = urlparse(self.path).path
                if path in ("/", "/index.html"):
                    self.send_static("index.html")
                    return
                if path.startswith("/static/"):
                    self.send_static(path[len("/static/") :])
                    return
                if path in ("/app.js", "/styles.css"):
                    self.send_static(path.lstrip("/"))
                    return
                if path == "/api/state":
                    default_tape = RandomTape(seed=DEFAULT_SEED, rounds=DEFAULT_REPLAY_ROUNDS).to_dict()
                    self.send_json(
                        {
                            "batches": workbench.batch_list(),
                            "latest": workbench.last_replay or workbench.latest_result(),
                            "default_tape": default_tape,
                            "storage_path": str(workbench.storage.path),
                        }
                    )
                    return
                if path == "/api/batches":
                    self.send_json({"batches": workbench.batch_list()})
                    return
                if path.startswith("/api/batches/"):
                    batch_id = path.rsplit("/", 1)[-1]
                    batch = workbench.get_batch(batch_id)
                    include_items = self.query_one("include_items") == "1"
                    self.send_json({"batch": batch.to_dict(include_items=include_items)})
                    return
                if path == "/api/latest":
                    self.send_json({"latest": workbench.latest_result()})
                    return
                if path == "/api/records":
                    page = workbench.query_records(
                        run_id=self.query_one("run_id") or None,
                        group_name=self.query_one("group") or None,
                        batch_id=self.query_one("batch_id") or None,
                        package_id=self.query_one("package_id") or None,
                        round_no=self.query_int("round"),
                        query=self.query_one("q") or None,
                        limit=self.query_int("limit", 50) or 50,
                        offset=self.query_int("offset", 0) or 0,
                    )
                    self.send_json(page)
                    return
                if path == "/api/comparison":
                    run_id = self.query_one("run_id") or workbench.storage.latest_completed_run_id()
                    if not run_id:
                        self.send_json({"run_id": None, "comparison": [], "boxes": []})
                        return
                    batch_id = self.query_one("batch_id")
                    self.send_json(
                        {
                            "run_id": run_id,
                            "run": workbench.storage.get_run(run_id),
                            "comparison": workbench.storage.batch_comparison(run_id),
                            "boxes": workbench.storage.box_statistics(run_id, batch_id),
                            "group_counts": workbench.storage.group_counts(run_id),
                        }
                    )
                    return
                if path == "/api/runs":
                    self.send_json({"runs": workbench.storage.list_runs(50)})
                    return
                if path == "/api/jobs":
                    self.send_json({"jobs": list(jobs.jobs.values())[-20:]})
                    return
                if path.startswith("/api/jobs/"):
                    job = jobs.get(path.rsplit("/", 1)[-1])
                    if job is None:
                        self.send_json({"error": "job not found"}, 404)
                    else:
                        self.send_json(job)
                    return
                if path == "/api/memory":
                    self.send_json(memory_check(workbench.storage.path))
                    return
                if path == "/api/benchmark":
                    rounds = self.query_int("rounds", 50_000) or 50_000
                    self.send_json(demo_throughput(rounds))
                    return
                self.send_json({"error": "not found", "path": path}, 404)
            except KeyError as exc:
                self.send_json({"error": str(exc)}, 404)
            except ValueError as exc:
                self.send_json({"error": str(exc)}, 400)
            except Exception as exc:  # noqa: BLE001
                traceback.print_exc()
                self.send_json({"error": str(exc)}, 500)

        def do_POST(self) -> None:  # noqa: N802
            try:
                path = urlparse(self.path).path
                payload = self.read_json_body()
                if path == "/api/split":
                    batch_id = str(payload["batch_id"])
                    counts = payload["counts"]
                    batch = workbench.apply_split(batch_id, counts)
                    self.send_json({"ok": True, "batch": batch})
                    return
                if path == "/api/reset-demo":
                    batches = workbench.reset_demo_splits()
                    self.send_json({"ok": True, "batches": batches})
                    return
                if path == "/api/replay":
                    if payload.get("async", True):
                        job = jobs.start_replay(payload)
                        self.send_json({"ok": True, "job": job}, 202)
                    else:
                        result = workbench.replay(
                            rounds=int(payload.get("rounds", 50_000)),
                            seed=int(payload.get("seed", 20261209)),
                            hit_rate=float(payload.get("hit_rate", 0.25)),
                            batch_ids=payload.get("batch_ids") or None,
                            note=str(payload.get("note", "web replay")),
                        )
                        self.send_json({"ok": True, "result": result})
                    return
                if path == "/api/acceptance":
                    rounds = int(payload.get("rounds", 50_000))
                    report = run_acceptance(rounds=rounds)
                    self.send_json(report)
                    return
                self.send_json({"error": "not found", "path": path}, 404)
            except KeyError as exc:
                self.send_json({"error": f"缺少字段: {exc}"}, 400)
            except ValueError as exc:
                self.send_json({"error": str(exc)}, 400)
            except Exception as exc:  # noqa: BLE001
                traceback.print_exc()
                self.send_json({"error": str(exc)}, 500)

        def do_DELETE(self) -> None:  # noqa: N802
            self.send_json({"error": "method not allowed"}, 405)

    return WorkbenchHandler


def create_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    db_path: str | Path | None = None,
) -> tuple[ThreadingHTTPServer, Workbench, JobManager]:
    workbench = Workbench(db_path)
    job_manager = JobManager(workbench)
    handler = make_handler(workbench, job_manager)
    httpd = ThreadingHTTPServer((host, port), handler)
    return httpd, workbench, job_manager
