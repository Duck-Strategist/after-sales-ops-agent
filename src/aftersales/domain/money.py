"""Integer-only money and FX arithmetic (SPEC §2.3, §2.4).

No float may appear in this module (enforced by tests/unit/test_no_float.py).
"""

FX_SCALE = 1_000_000
CNY_FX_RATE_MICRO = FX_SCALE


def to_cny_cents(orig_cents: int, fx_rate_micro: int) -> int:
    """Convert original-currency cents to CNY cents, rounding half up.

    cny_cents = (orig_cents * fx_rate_micro + 500000) // 1000000
    """
    if orig_cents < 0:
        raise ValueError("orig_cents must be >= 0")
    if fx_rate_micro <= 0:
        raise ValueError("fx_rate_micro must be > 0")
    return (orig_cents * fx_rate_micro + FX_SCALE // 2) // FX_SCALE


def allocate_discount(line_gross_cents: list[int], discount_cents: int) -> list[int]:
    """Allocate an order-level discount across lines by gross share (SPEC §2.4).

    Lines 1..n-1 get floor(D * gross_i / G); the last line takes the remainder so that
    sum(allocations) == D exactly. Lines must be given in ascending line_no order.
    """
    if not line_gross_cents:
        raise ValueError("at least one line is required")
    if any(g < 0 for g in line_gross_cents):
        raise ValueError("line gross must be >= 0")
    if discount_cents < 0:
        raise ValueError("discount must be >= 0")
    total_gross = sum(line_gross_cents)
    if discount_cents > total_gross:
        raise ValueError("discount exceeds order gross")
    if total_gross == 0:
        return [0] * len(line_gross_cents)

    allocations = [discount_cents * g // total_gross for g in line_gross_cents[:-1]]
    allocations.append(discount_cents - sum(allocations))
    if allocations[-1] > line_gross_cents[-1]:
        # Remainder would push the last line's net below zero: fail closed.
        raise ValueError("remainder allocation exceeds last line gross")
    return allocations


def allocation_remainder(line_gross_cents: list[int], discount_cents: int) -> int:
    """Cents that do not divide evenly: D - sum(floor(D * g_i / G)) over ALL lines.

    Used by data assertions (A4) to prove the remainder path is exercised.
    """
    total_gross = sum(line_gross_cents)
    if total_gross == 0:
        return 0
    return discount_cents - sum(discount_cents * g // total_gross for g in line_gross_cents)


def net_paid(line_gross_cents: list[int], discount_cents: int) -> list[int]:
    """Per-line net paid after allocation."""
    alloc = allocate_discount(line_gross_cents, discount_cents)
    return [g - d for g, d in zip(line_gross_cents, alloc, strict=True)]


def format_cny(cents: int) -> str:
    """Human-readable CNY string without float math, e.g. 12345 -> '¥123.45'."""
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return f"{sign}¥{cents // 100}.{cents % 100:02d}"
