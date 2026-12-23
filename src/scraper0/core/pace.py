"""Human-like random pacing for local plan runs (spec/local-runner.md P3.4, A63).

sales0's `scraper/pacing.py` Pacer, in milliseconds: the plan's `pace` bounds, an injected `random.Random` so tests
are repeatable, and a `scale` (0.01 to 1.0) that tests and `--pace-scale` use to run fast. The Pacer only computes
waits; the runner takes them (in slices that check the safety latch, the cancel flag and the deadline).

Standard library only (P3.14).
"""
from __future__ import annotations

import math
import random

SCALE_MIN = 0.01
SCALE_MAX = 1.0
MIN_MS = 500                 # plan pace bounds (validated in core/action_plans.py)
MAX_MS = 60_000


def clamp_scale(scale) -> float:
    """A pace scale clamped to [0.01, 1.0]; anything that is not a number is 1.0."""
    try:
        s = float(scale)
    except (TypeError, ValueError):
        return SCALE_MAX
    if s != s:               # NaN
        return SCALE_MAX
    return min(SCALE_MAX, max(SCALE_MIN, s))


class Pacer:
    """Random waits in milliseconds. `delay_ms` is uniform in [min_ms, max_ms], `short_ms` a quarter of that
    ([min_ms/4, max_ms/4]), `jitter_ms(base)` base × U(0.6, 1.6); all multiplied by `scale`."""

    def __init__(self, min_ms: int, max_ms: int, rng: random.Random | None = None, scale: float = 1.0):
        if min_ms < 0 or max_ms < 0:
            raise ValueError("pace bounds must be >= 0")
        if min_ms > max_ms:
            raise ValueError("pace min_ms must be <= max_ms")
        self.min_ms, self.max_ms = int(min_ms), int(max_ms)
        self.rng = rng if rng is not None else random.Random()
        self.scale = clamp_scale(scale)

    def _scaled(self, ms: float) -> int:
        return max(1, int(round(ms * self.scale)))

    def delay_ms(self) -> int:
        """The wait before a page action."""
        return self._scaled(self.rng.uniform(self.min_ms, self.max_ms))

    def short_ms(self) -> int:
        """A shorter wait ("see more", the menu item, Escape): uniform in [min_ms/4, max_ms/4]."""
        return self._scaled(self.rng.uniform(self.min_ms / 4, self.max_ms / 4))

    def jitter_ms(self, base: int) -> int:
        """`base` randomised to 60%..160%, scaled (never the same wait twice)."""
        return self._scaled(max(1.0, float(base) * self.rng.uniform(0.6, 1.6)))

    def randint(self, lo: int, hi: int) -> int:
        """A random integer from the same generator (scroll distances)."""
        return self.rng.randint(int(lo), int(hi))

    def scroll_steps(self, total_px: int) -> list[tuple[int, int]]:
        """One eased scroll gesture: `total_px` split into 3 to 6 wheel steps as (delta_px, wait_ms_after).

        Step sizes follow a half-sine (slow start, faster middle, slow end) with per-step noise; the waits between
        steps are 25 to 150 ms (longer near the ends), scaled. The deltas sum to `total_px` exactly."""
        total = max(1, int(total_px))
        n = min(self.rng.randint(3, 6), total)
        weights = [math.sin(math.pi * (i + 0.5) / n) * self.rng.uniform(0.8, 1.2) for i in range(n)]
        k = total / sum(weights)
        deltas = [max(1, round(w * k)) for w in weights]
        deltas[n // 2] += total - sum(deltas)          # absorb the rounding in the (largest) middle step
        if deltas[n // 2] < 1:                         # tiny totals: give the excess back from the others
            short = 1 - deltas[n // 2]
            deltas[n // 2] = 1
            for i in range(n):
                while short and i != n // 2 and deltas[i] > 1:
                    deltas[i] -= 1
                    short -= 1
        steps: list[tuple[int, int]] = []
        for i, delta in enumerate(deltas):
            edge = 1.0 + 0.6 * abs(2 * (i + 0.5) / n - 1)
            wait = max(25, min(150, int(self.rng.uniform(25, 80) * edge) + self.rng.randint(0, 20)))
            steps.append((delta, max(1, int(round(wait * self.scale)))))
        return steps
