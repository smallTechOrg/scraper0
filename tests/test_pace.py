"""core/pace.py (spec/local-runner.md P3.4, A63): bounds, the quarter `short`, pace_scale clamping, scroll_steps
sums, and an injected rng giving repeatable values. Offline."""
import random

import pytest

from scraper0.core.pace import Pacer, clamp_scale


def test_delay_is_within_the_bounds():
    p = Pacer(3000, 9000, random.Random(1))
    values = [p.delay_ms() for _ in range(500)]
    assert all(3000 <= v <= 9000 for v in values)
    assert max(values) - min(values) > 3000          # spread over the range, not a fixed wait


def test_short_is_a_quarter_of_the_bounds():
    p = Pacer(3000, 9000, random.Random(2))
    values = [p.short_ms() for _ in range(500)]
    assert all(750 <= v <= 2250 for v in values)
    assert min(values) < 1000 and max(values) > 2000


def test_jitter_is_60_to_160_percent_of_the_base():
    p = Pacer(500, 500, random.Random(3))
    values = [p.jitter_ms(1000) for _ in range(500)]
    assert all(600 <= v <= 1600 for v in values)


@pytest.mark.parametrize("given,expected", [(0.0, 0.01), (-5, 0.01), (0.005, 0.01), (0.5, 0.5), (1.0, 1.0),
                                            (3.0, 1.0), ("x", 1.0), (None, 1.0), (float("nan"), 1.0)])
def test_pace_scale_is_clamped(given, expected):
    assert clamp_scale(given) == expected
    assert Pacer(500, 1000, scale=given).scale == expected


def test_scale_multiplies_every_wait():
    p = Pacer(3000, 9000, random.Random(4), scale=0.01)
    assert all(30 <= p.delay_ms() <= 90 for _ in range(200))
    assert all(7 <= p.short_ms() <= 23 for _ in range(200))
    assert all(6 <= p.jitter_ms(1000) <= 16 for _ in range(200))


def test_scroll_steps_sum_to_the_distance_with_3_to_6_eased_steps():
    p = Pacer(500, 500, random.Random(5))
    for total in (1, 2, 5, 700, 1000, 1400, 9999):
        for _ in range(50):
            steps = p.scroll_steps(total)
            assert sum(d for d, _ in steps) == total
            assert all(d >= 1 for d, _ in steps)
            assert 1 <= len(steps) <= 6
            if total >= 6:
                assert len(steps) >= 3
            assert all(25 <= w <= 150 for _, w in steps)


def test_scroll_steps_ease_with_a_bigger_middle():
    p = Pacer(500, 500, random.Random(6))
    steps = p.scroll_steps(1200)
    deltas = [d for d, _ in steps]
    assert max(deltas) in deltas[1:-1]


def test_scaled_scroll_waits_shrink():
    p = Pacer(500, 500, random.Random(7), scale=0.01)
    assert all(1 <= w <= 2 for _, w in p.scroll_steps(1000))


def test_an_injected_rng_gives_repeatable_values():
    a, b = Pacer(500, 9000, random.Random(42)), Pacer(500, 9000, random.Random(42))
    seq_a = [a.delay_ms(), a.short_ms(), a.jitter_ms(2500), a.randint(700, 1400), a.scroll_steps(1000)]
    seq_b = [b.delay_ms(), b.short_ms(), b.jitter_ms(2500), b.randint(700, 1400), b.scroll_steps(1000)]
    assert seq_a == seq_b
    c = Pacer(500, 9000, random.Random(43))
    assert [c.delay_ms(), c.short_ms()] != seq_a[:2]


@pytest.mark.parametrize("lo,hi", [(-1, 10), (10, 5)])
def test_bad_bounds_are_refused(lo, hi):
    with pytest.raises(ValueError):
        Pacer(lo, hi)
