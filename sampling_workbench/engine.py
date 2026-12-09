from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Protocol

from .domain import OriginalBatch, Package
from .tape import DEFAULT_SEED, RandomTape

DEFAULT_ROUNDS = 50_000
DEFAULT_HIT_RATE = 0.25
CHUNK_SIZE = 4_000


@dataclass(frozen=True)
class DrawRecord:
    run_id: str
    group_name: str
    batch_id: str
    round_no: int
    tape_index: int
    gate_word: int
    pick_word: int
    gate_u: float
    pick_u: float
    package_id: str
    package_code: str
    item_id: str
    physical_no: str


@dataclass(frozen=True)
class BatchReplayStat:
    batch_id: str
    rounds: int
    hit_rounds: int
    original_records: int
    split_records: int
    original_rate: float
    split_rate: float
    max_empty_box_wins: int


class RecordSink(Protocol):
    def write_chunk(self, records: list[DrawRecord]) -> None: ...


class NullRecordSink:
    def write_chunk(self, records: list[DrawRecord]) -> None:
        return None


def select_item_index(pick_word: int, item_count: int) -> int:
    return (pick_word * item_count) >> 64


def build_split_item_index(batch: OriginalBatch) -> tuple[int, ...]:
    mapping: list[int] = []
    for box_index, box in enumerate(batch.split_packages):
        mapping.extend([box_index] * box.item_count)
    if len(mapping) != batch.item_count:
        raise RuntimeError("split packages do not partition the original batch")
    return tuple(mapping)


@dataclass
class ReplayConfig:
    run_id: str
    rounds: int = DEFAULT_ROUNDS
    seed: int = DEFAULT_SEED
    hit_rate: float = DEFAULT_HIT_RATE

    def __post_init__(self) -> None:
        if self.rounds <= 0:
            raise ValueError("rounds must be positive")
        if not 0.0 <= self.hit_rate <= 1.0:
            raise ValueError("hit_rate must be between 0 and 1")


class ReplayEngine:
    def __init__(self, config: ReplayConfig, tape: RandomTape | None = None) -> None:
        self.config = config
        self.tape = tape or RandomTape(seed=config.seed, rounds=config.rounds)
        if self.tape.rounds != config.rounds or self.tape.seed != config.seed:
            raise ValueError("tape does not match replay config")
        self.gate_threshold = int(config.hit_rate * (1 << 64))

    def replay_batch(
        self,
        batch: OriginalBatch,
        sink: RecordSink,
        chunk_size: int = CHUNK_SIZE,
    ) -> BatchReplayStat:
        split_item_index = build_split_item_index(batch)
        original_package: Package = batch.original_package
        split_packages = batch.split_packages
        rounds = self.config.rounds

        original_chunk: list[DrawRecord] = []
        split_chunk: list[DrawRecord] = []
        hit_rounds = 0
        empty_box_wins = {box.package_id: 0 for box in batch.empty_split_boxes}

        for round_index in range(rounds):
            pair = self.tape.pair(round_index)
            if pair.gate_word >= self.gate_threshold:
                continue

            hit_rounds += 1
            item_index = select_item_index(pair.pick_word, batch.item_count)
            item = batch.items[item_index]
            split_box = split_packages[split_item_index[item_index]]

            if split_box.is_empty:
                empty_box_wins[split_box.package_id] += 1

            tape_index = round_index * self.tape.words_per_round
            common_fields = {
                "run_id": self.config.run_id,
                "batch_id": batch.batch_id,
                "round_no": round_index + 1,
                "tape_index": tape_index,
                "gate_word": pair.gate_word,
                "pick_word": pair.pick_word,
                "gate_u": pair.gate_u,
                "pick_u": pair.pick_u,
                "item_id": item.item_id,
                "physical_no": item.physical_no,
            }
            original_chunk.append(
                DrawRecord(
                    **common_fields,
                    group_name="original",
                    package_id=original_package.package_id,
                    package_code=original_package.package_code,
                )
            )
            split_chunk.append(
                DrawRecord(
                    **common_fields,
                    group_name="split",
                    package_id=split_box.package_id,
                    package_code=split_box.package_code,
                )
            )

            if len(original_chunk) >= chunk_size:
                sink.write_chunk(original_chunk)
                sink.write_chunk(split_chunk)
                original_chunk.clear()
                split_chunk.clear()

        if original_chunk:
            sink.write_chunk(original_chunk)
            sink.write_chunk(split_chunk)

        return BatchReplayStat(
            batch_id=batch.batch_id,
            rounds=rounds,
            hit_rounds=hit_rounds,
            original_records=hit_rounds,
            split_records=hit_rounds,
            original_rate=hit_rounds / rounds,
            split_rate=hit_rounds / rounds,
            max_empty_box_wins=max(empty_box_wins.values(), default=0),
        )

    def replay_all(
        self,
        batches: list[OriginalBatch] | tuple[OriginalBatch, ...],
        sink: RecordSink,
    ) -> list[BatchReplayStat]:
        return [self.replay_batch(batch, sink) for batch in batches]

    def benchmark_rounds(self, batches: list[OriginalBatch] | tuple[OriginalBatch, ...]) -> int:
        total = 0
        for batch in batches:
            mapping = build_split_item_index(batch)
            for round_index in range(self.config.rounds):
                pair = self.tape.pair(round_index)
                if pair.gate_word < self.gate_threshold:
                    item_index = select_item_index(pair.pick_word, batch.item_count)
                    _ = batch.items[item_index]
                    _ = batch.split_packages[mapping[item_index]]
                total += 1
        return total


class StorageRecordSink:
    def __init__(self, storage: Any) -> None:
        self.storage = storage

    def write_chunk(self, records: list[DrawRecord]) -> None:
        self.storage.insert_draw_records(records)


def run_replay(
    config: ReplayConfig,
    batches: list[OriginalBatch] | tuple[OriginalBatch, ...],
    storage: Any | None = None,
) -> tuple[ReplayEngine, list[BatchReplayStat]]:
    engine = ReplayEngine(config)
    sink: RecordSink = StorageRecordSink(storage) if storage is not None else NullRecordSink()
    stats = engine.replay_all(batches, sink)
    return engine, stats


def measure_throughput(
    batches: list[OriginalBatch] | tuple[OriginalBatch, ...],
    rounds: int = DEFAULT_ROUNDS,
    seed: int = DEFAULT_SEED,
    repeats: int = 1,
    clock: Callable[[], float] | None = None,
) -> dict[str, float | int]:
    import time

    timer = clock or time.perf_counter
    engine = ReplayEngine(ReplayConfig(run_id="benchmark", rounds=rounds, seed=seed))
    total_rounds = 0
    started = timer()
    for _ in range(repeats):
        total_rounds += engine.benchmark_rounds(batches)
    elapsed = max(timer() - started, 1e-9)
    return {
        "rounds": total_rounds,
        "elapsed_seconds": elapsed,
        "rounds_per_second": total_rounds / elapsed,
        "repeats": repeats,
    }
