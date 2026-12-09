from __future__ import annotations

import hashlib
from array import array
from dataclasses import dataclass

UINT64_MASK = (1 << 64) - 1
DEFAULT_SEED = 20261209
WORDS_PER_ROUND = 2


def splitmix64(value: int) -> int:
    value = (value + 0x9E3779B97F4A7C15) & UINT64_MASK
    value = ((value ^ (value >> 30)) * 0xBF58476D1CE4E5B9) & UINT64_MASK
    value = ((value ^ (value >> 27)) * 0x94D049BB133111EB) & UINT64_MASK
    return value ^ (value >> 31)


@dataclass(frozen=True)
class TapePair:
    gate_word: int
    pick_word: int

    @property
    def gate_u(self) -> float:
        return self.gate_word / (1 << 64)

    @property
    def pick_u(self) -> float:
        return self.pick_word / (1 << 64)


class RandomTape:
    def __init__(
        self,
        seed: int = DEFAULT_SEED,
        rounds: int = 50_000,
        words_per_round: int = WORDS_PER_ROUND,
    ) -> None:
        if rounds <= 0:
            raise ValueError("rounds must be positive")
        if words_per_round < 1:
            raise ValueError("words_per_round must be positive")
        self.seed = int(seed)
        self.rounds = int(rounds)
        self.words_per_round = int(words_per_round)
        word_count = self.rounds * self.words_per_round
        self.words = array("Q", (splitmix64(self.seed + index) for index in range(word_count)))
        self.fingerprint = self._calculate_fingerprint()

    def _calculate_fingerprint(self) -> str:
        digest = hashlib.sha256()
        digest.update(self.seed.to_bytes(8, "little", signed=False))
        digest.update(self.rounds.to_bytes(8, "little", signed=False))
        digest.update(self.words_per_round.to_bytes(4, "little", signed=False))
        digest.update(self.words.tobytes())
        return digest.hexdigest()

    def pair(self, round_index: int) -> TapePair:
        base = round_index * self.words_per_round
        return TapePair(self.words[base], self.words[base + 1])

    def first_words(self, count: int = 10) -> list[int]:
        return [int(word) for word in self.words[:count]]

    def to_dict(self) -> dict[str, object]:
        return {
            "seed": self.seed,
            "rounds": self.rounds,
            "words_per_round": self.words_per_round,
            "word_count": len(self.words),
            "fingerprint": self.fingerprint,
            "generator": "splitmix64",
            "first_words": [str(word) for word in self.first_words(10)],
        }
