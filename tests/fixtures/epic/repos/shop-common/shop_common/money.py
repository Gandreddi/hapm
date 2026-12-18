"""Money helpers shared by every shop service."""

from decimal import ROUND_HALF_UP, Decimal


def to_cents(amount: str) -> int:
    """Convert a decimal string such as '12.34' to cents."""
    return int((Decimal(amount) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
