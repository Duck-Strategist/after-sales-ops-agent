import pytest
from hypothesis import given
from hypothesis import strategies as st

from aftersales.domain.money import (
    allocate_discount,
    allocation_remainder,
    format_cny,
    net_paid,
    to_cny_cents,
)


@pytest.mark.parametrize(
    ("orig", "rate", "expected"),
    [
        (1200, 7_200_000, 8640),  # $12.00 @7.20
        (1499, 7_250_000, 10868),  # 10867.75 -> half up
        (2799, 7_100_000, 19873),  # 19872.9 -> 19873
        (1, 7_150_000, 7),  # 7.15 -> 7
        (2, 7_250_000, 15),  # 14.5 -> 15 (half up)
        (5900, 1_000_000, 5900),  # CNY identity
        (0, 7_200_000, 0),
    ],
)
def test_to_cny_cents_examples(orig: int, rate: int, expected: int) -> None:
    assert to_cny_cents(orig, rate) == expected


def test_to_cny_cents_rejects_bad_input() -> None:
    with pytest.raises(ValueError):
        to_cny_cents(-1, 7_200_000)
    with pytest.raises(ValueError):
        to_cny_cents(100, 0)


def test_allocation_spec_example_s13() -> None:
    gross = [13333, 7500, 4167]
    alloc = allocate_discount(gross, 1667)
    assert alloc == [889, 500, 278]
    assert sum(alloc) == 1667
    assert net_paid(gross, 1667) == [12444, 7000, 3889]
    assert allocation_remainder(gross, 1667) == 1


@given(
    gross=st.lists(st.integers(min_value=1, max_value=10_000_000), min_size=1, max_size=8),
    data=st.data(),
)
def test_allocation_invariants(gross: list[int], data: st.DataObject) -> None:
    total = sum(gross)
    discount = data.draw(st.integers(min_value=0, max_value=total))
    try:
        alloc = allocate_discount(gross, discount)
    except ValueError:
        # Only allowed when the last line cannot absorb the rounding remainder.
        floors = [discount * g // total for g in gross[:-1]]
        assert discount - sum(floors) > gross[-1]
        return
    assert sum(alloc) == discount
    assert all(0 <= a <= g for a, g in zip(alloc, gross, strict=True))
    nets = [g - a for g, a in zip(gross, alloc, strict=True)]
    assert sum(nets) == total - discount
    for a, g in zip(alloc[:-1], gross[:-1], strict=True):
        assert a == discount * g // total


@given(st.integers(min_value=0, max_value=10**9), st.integers(min_value=1, max_value=10**8))
def test_to_cny_cents_is_round_half_up(orig: int, rate: int) -> None:
    got = to_cny_cents(orig, rate)
    exact_num = orig * rate  # value * 1e6
    assert got * 1_000_000 - 500_000 <= exact_num < got * 1_000_000 + 500_000


def test_allocate_zero_gross_and_errors() -> None:
    assert allocate_discount([0, 0], 0) == [0, 0]
    with pytest.raises(ValueError):
        allocate_discount([], 0)
    with pytest.raises(ValueError):
        allocate_discount([100], 101)
    with pytest.raises(ValueError):
        allocate_discount([100], -1)


def test_format_cny() -> None:
    assert format_cny(12345) == "¥123.45"
    assert format_cny(5) == "¥0.05"
    assert format_cny(-250) == "-¥2.50"
