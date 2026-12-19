"""Bounded, chunk-independent guards for degenerate visible model text.

Fenced code is excluded: repeated source lines can be intentional. Token and
request deadlines still bound code, tool arguments, and hidden reasoning.
"""

from collections import deque
from dataclasses import dataclass


@dataclass
class RepetitionRecovery:
    # Share this across model calls in ONE Engine turn, never across users.
    recoveries: int = 0


class RepetitionDetected(Exception):
    def __init__(self, pattern: str, period: int):
        self.pattern = pattern
        self.period = period
        super().__init__("Model text repetition detected")


class TextRepetitionGuard:
    WINDOW = 8192
    MAX_PERIOD = 2048
    MIN_UNIT = 40
    MIN_PROSE_PERIOD = 8
    MIN_REPEATED = 240

    def __init__(self):
        self.buffer = ""
        self.unit = ""
        self.units = deque(maxlen=12)
        self.characters = 0
        self.fenced = False
        self.fence_char = ""
        self.fence_run = 0
        self.active_fence = ""

    def feed(self, text: str):
        # Scan characters rather than chunks; the detection point is invariant
        # to the network splitting a phrase, whitespace, or fence marker.
        for char in text:
            if char in "`~":
                self.fence_run = self.fence_run + 1 if char == self.fence_char else 1
                self.fence_char = char
                if self.fence_run == 3:
                    if not self.fenced or char == self.active_fence:
                        self.fenced = not self.fenced
                        self.active_fence = char if self.fenced else ""
                        self.buffer = self.unit = ""
                        self.units.clear()
                continue
            self.fence_run = 0
            if self.fenced:
                continue
            normalized = " " if char.isspace() else char
            if normalized != " " or not self.buffer.endswith(" "):
                self.buffer = (self.buffer + normalized)[-self.WINDOW:]
                self.unit = (self.unit + normalized)[-self.MAX_PERIOD:]
                self.characters += 1
            if char in "\n。！？.!?":
                unit = self.unit.strip()
                if len(unit) >= self.MIN_UNIT:
                    self.units.append(unit)
                    self.unit = ""
                    self._check_units()
            if self.characters % 32 == 0:
                self._check_periodic()

    def _check_units(self):
        units = list(self.units)
        if len(units) >= 4 and len(set(units[-4:])) == 1:
            if sum(map(len, units[-4:])) >= self.MIN_REPEATED:
                raise RepetitionDetected("single_unit", len(units[-1]))
        if (len(units) >= 6 and units[-2] != units[-1]
                and units[-6:] == units[-2:] * 3
                and sum(map(len, units[-6:])) >= self.MIN_REPEATED):
            raise RepetitionDetected("alternating_units", sum(map(len, units[-2:])))

    def _check_periodic(self):
        # Also catch endless prose with no punctuation. Locate candidate periods
        # with a short anchor, then verify exact repeats (no fuzzy similarity).
        text = self.buffer.rstrip()
        n = len(text)
        if n < self.MIN_REPEATED:
            return
        anchor = text[-24:]
        start = max(0, n - self.MAX_PERIOD - 24)
        end = n - self.MIN_PROSE_PERIOD
        for _ in range(128):
            pos = text.rfind(anchor, start, end)
            if pos < 0:
                return
            period = n - 24 - pos
            repeats = max(4 if period >= self.MIN_UNIT else 12,
                          (self.MIN_REPEATED + period - 1) // period)
            if (self.MIN_PROSE_PERIOD <= period <= self.MAX_PERIOD
                    and period * repeats <= n
                    and text[-period * repeats:] == text[-period:] * repeats):
                block = text[-period:]
                # A multiple of a tiny label/separator is not a long prose
                # period (e.g. "OK " repeated 20 times is still a 3-char unit).
                if not any(period % short == 0 and block == block[:short] * (period // short)
                           for short in range(1, self.MIN_PROSE_PERIOD)):
                    raise RepetitionDetected("periodic_text", period)
            end = pos + 23
