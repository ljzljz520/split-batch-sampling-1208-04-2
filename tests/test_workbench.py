import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.request import Request, urlopen

from sampling_workbench.domain import build_demo_batches, validate_split_counts
from sampling_workbench.engine import ReplayConfig, ReplayEngine
from sampling_workbench.server import create_server
from sampling_workbench.workspace import Workbench


class DomainTests(unittest.TestCase):
    def test_demo_batches_have_three_eight_boxes_and_physical_ids(self):
        batches = build_demo_batches()
        self.assertEqual(set(batches), {"PB-A", "PB-B", "PB-C"})
        for batch in batches.values():
            self.assertEqual(len(batch.split_packages), 8)
            check = batch.to_dict()["partition"]
            self.assertTrue(check["exact_partition"])
            self.assertEqual(check["duplicate_item_ids"], [])
            self.assertEqual(check["missing_item_ids"], [])
            self.assertEqual(len({item.physical_no for item in batch.items}), batch.item_count)

    def test_demo_contains_empty_small_box(self):
        batch = build_demo_batches()["PB-C"]
        self.assertEqual(batch.split_counts[-1], 0)
        self.assertEqual([box.package_id for box in batch.empty_split_boxes], ["PB-C-S08"])

    def test_split_validation(self):
        with self.assertRaises(ValueError):
            validate_split_counts([1] * 8, 9)
        with self.assertRaises(ValueError):
            validate_split_counts([1] * 7, 7)
        with self.assertRaises(ValueError):
            validate_split_counts([-1] + [1] * 7, 6)
        self.assertEqual(validate_split_counts([10, 0, 0, 0, 0, 0, 0, 0], 10), (10, 0, 0, 0, 0, 0, 0, 0))

    def test_custom_split_keeps_every_physical_number(self):
        batch = build_demo_batches()["PB-A"]
        updated = batch.replace_split([1, 2, 3, 4, 5, 6, 7, 132])
        self.assertEqual(sum(updated.split_counts), batch.item_count)
        original_numbers = [item.physical_no for item in batch.items]
        split_numbers = [item.physical_no for box in updated.split_packages for item in box.items]
        self.assertEqual(split_numbers, original_numbers)
        self.assertEqual(len(updated.empty_split_boxes), 0)


class EngineTests(unittest.TestCase):
    def test_paired_replay_rates_match_and_empty_box_never_wins(self):
        batches = list(build_demo_batches().values())
        engine = ReplayEngine(ReplayConfig(run_id="test", rounds=2000, hit_rate=0.25))
        stats = engine.replay_all(batches, _NullSink())
        self.assertEqual([stat.batch_id for stat in stats], ["PB-A", "PB-B", "PB-C"])
        for stat in stats:
            self.assertEqual(stat.original_records, stat.hit_rounds)
            self.assertEqual(stat.split_records, stat.hit_rounds)
            self.assertEqual(stat.original_rate, stat.split_rate)
            self.assertEqual(stat.max_empty_box_wins, 0)


class StorageAndApiTests(unittest.TestCase):
    def test_workbench_replay_persists_two_queryable_groups(self):
        with tempfile.TemporaryDirectory() as tmp:
            workbench = Workbench(Path(tmp) / "test.sqlite3")
            result = workbench.replay(rounds=1000, hit_rate=1.0, note="unit test")
            self.assertEqual(result["group_counts"], {"original": 3000, "split": 3000})
            self.assertTrue(result["all_within_tolerance"])
            self.assertTrue(result["empty_box_zero_wins"]["ok"])

            page = workbench.query_records(group_name="split", batch_id="PB-C", limit=20)
            self.assertEqual(page["total"], 1000)
            self.assertEqual(len(page["items"]), 20)
            self.assertIsInstance(page["items"][0]["gate_word"], str)

            comparison = workbench.storage.batch_comparison(result["run_id"])
            self.assertEqual(len(comparison), 3)
            self.assertLessEqual(max(item["rate_diff_pp"] for item in comparison), 0.4)
            empty = [box for box in workbench.storage.box_statistics(result["run_id"]) if box["is_empty"]]
            self.assertTrue(empty)
            self.assertTrue(all(box["win_count"] == 0 for box in empty))

    def test_http_api_state_split_and_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            httpd, workbench, _ = create_server(
                host="127.0.0.1", port=0, db_path=Path(tmp) / "api.sqlite3"
            )
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                port = httpd.server_address[1]
                with urlopen(f"http://127.0.0.1:{port}/api/state", timeout=10) as response:
                    state = json.loads(response.read())
                self.assertEqual(len(state["batches"]), 3)

                payload = json.dumps(
                    {"batch_id": "PB-C", "counts": [12, 12, 12, 12, 12, 12, 12, 0]}
                ).encode()
                request = Request(
                    f"http://127.0.0.1:{port}/api/split",
                    data=payload,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(request, timeout=10) as response:
                    split_data = json.loads(response.read())
                self.assertTrue(split_data["ok"])
                self.assertEqual(split_data["batch"]["split_counts"][-1], 0)

                workbench.replay(rounds=500, hit_rate=1.0)
                with urlopen(
                    f"http://127.0.0.1:{port}/api/records?group=split&batch_id=PB-C&limit=10",
                    timeout=10,
                ) as response:
                    records = json.loads(response.read())
                self.assertEqual(records["total"], 500)
                self.assertEqual(len(records["items"]), 10)
            finally:
                httpd.shutdown()
                httpd.server_close()
                thread.join(timeout=5)


class _NullSink:
    def write_chunk(self, records):
        return None


if __name__ == "__main__":
    unittest.main()
