"""Shared decimal policy for money, quantities, conversions, and average cost.

SQLite storage
--------------
SQLite has no fixed-precision DECIMAL type. A column declared DECIMAL, NUMERIC,
or REAL has numeric affinity: whole numbers may be stored as integers, and every
other number is an IEEE-754 binary floating-point value. Decimal fractions such
as 0.10 and average costs at 6 places are not guaranteed to survive that storage.

Phase 1 therefore stores new decimal values as TEXT. The text is the canonical
fixed-point form of a Python ``Decimal`` after the rounding rule below, produced
with ``format(value, "f")`` so scientific notation is never written. Reading the
text back constructs a ``Decimal`` directly. Float values are rejected at the
boundary so a binary value is not quietly turned into a decimal.

Existing INTEGER and REAL columns are unchanged. Current sales, purchases,
returns, stock updates, and profit queries still read and write those columns.
The new TEXT columns stay null until a later phase starts posting them.

Rounding
--------
Currency and average cost use ``ROUND_HALF_UP``: ties round away from zero.
This matches the existing currency helper.

- User-entered quantities and conversion factors must be exact at 4 decimal
  places. A longer fractional part is rejected. Trailing zeros are accepted
  when the value is unchanged at that scale. Their product is kept at full
  precision, which is at most 8 decimal places.
- Currency amounts: 2 decimal places.
- Average cost: 6 decimal places. Intermediate products may keep extra precision;
  6 places is the persisted and posted precision.
"""

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP


QUANTITY_PLACES = 4
CURRENCY_PLACES = 2
AVERAGE_COST_PLACES = 6

QUANTITY_QUANTUM = Decimal("0.0001")
CURRENCY_QUANTUM = Decimal("0.01")
AVERAGE_COST_QUANTUM = Decimal("0.000001")
FRACTIONAL_POSTING_ENABLED = False
WEIGHTED_AVERAGE_COST_ENABLED = False
ROUNDING = ROUND_HALF_UP


class DecimalInputError(ValueError):
    """A financial value was missing, binary, or not a base-10 number."""


def parse_decimal(value):
    """Return a Decimal from an int, Decimal, or base-10 string.

    Float and bool are rejected. A float cannot be accepted through ``str(float)``
    because that string can already be a rounded binary value.
    """
    if isinstance(value, bool) or isinstance(value, float):
        raise DecimalInputError("binary float values are not accepted in financial calculations")
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, str):
        text = value.strip()
        if text == "":
            raise DecimalInputError("a decimal value is required")
        try:
            return Decimal(text)
        except InvalidOperation as exc:
            raise DecimalInputError("value is not a base-10 decimal") from exc
    raise DecimalInputError("value is not a base-10 decimal")


def quantize_quantity(value):
    """Phase 1 storage rounding. User input must use ``accept_quantity`` instead."""
    return parse_decimal(value).quantize(QUANTITY_QUANTUM, rounding=ROUNDING)


def accept_quantity(value):
    """Accept a quantity or conversion that is exact at 4 decimal places.

    The returned value uses the 4-place scale. It is numerically identical to
    the input, including values such as ``1.00000``. Inputs that would change
    when rounded to 4 places are rejected.
    """
    parsed = parse_decimal(value)
    exact = parsed.quantize(QUANTITY_QUANTUM, rounding=ROUNDING)
    if parsed != exact:
        raise DecimalInputError("quantity and conversion factor support at most 4 decimal places")
    return exact


def quantize_currency(value):
    return parse_decimal(value).quantize(CURRENCY_QUANTUM, rounding=ROUNDING)


def _accept_scale(value, quantum, message):
    parsed = parse_decimal(value)
    exact = parsed.quantize(quantum, rounding=ROUNDING)
    if parsed != exact:
        raise DecimalInputError(message)
    return exact


def accept_currency(value):
    """Accept a money amount that is exact at 2 decimal places."""
    return _accept_scale(value, CURRENCY_QUANTUM, "currency supports at most 2 decimal places")


def accept_average_cost(value):
    """Accept an average cost that is exact at 6 decimal places."""
    return _accept_scale(value, AVERAGE_COST_QUANTUM, "average cost supports at most 6 decimal places")


def quantize_average_cost(value):
    return parse_decimal(value).quantize(AVERAGE_COST_QUANTUM, rounding=ROUNDING)


def decimal_to_text(value):
    """Canonical TEXT storage form. Trailing zeros keep the declared precision."""
    if not isinstance(value, Decimal):
        raise DecimalInputError("only a Decimal can be stored")
    return format(value, "f")


def quantity_to_storage(value):
    return decimal_to_text(quantize_quantity(value))


def currency_to_storage(value):
    return decimal_to_text(quantize_currency(value))


def average_cost_to_storage(value):
    return decimal_to_text(quantize_average_cost(value))


def decimal_from_storage(value):
    """Read TEXT storage. NULL stays None. Float is never accepted."""
    if value is None:
        return None
    if isinstance(value, float):
        raise DecimalInputError("binary float values are not accepted from storage")
    return parse_decimal(value)


def convert_to_base_quantity(quantity, conversion_factor):
    """Convert a selling or purchase quantity into base units.

    Each operand is validated on its own. The product is not quantized.
    Sales, purchases, and returns do not call this helper while fractional
    posting is disabled.
    """
    quantity_value = accept_quantity(quantity)
    factor = accept_quantity(conversion_factor)
    if quantity_value <= 0 or factor <= 0:
        raise DecimalInputError("quantity and conversion factor must be positive")
    return quantity_value * factor


def calculated_unit_cost(verified_average_cost, conversion_factor):
    """Return average cost times conversion when a verified average cost exists.

    A missing average cost means costing is not verified. This does not read or
    replace the legacy unit cost.
    """
    if verified_average_cost is None or conversion_factor is None:
        return None
    average_cost = decimal_from_storage(verified_average_cost)
    factor = decimal_from_storage(conversion_factor)
    if average_cost is None or factor is None:
        return None
    if not WEIGHTED_AVERAGE_COST_ENABLED:
        return None
    return average_cost * factor
