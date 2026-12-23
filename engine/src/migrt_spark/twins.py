"""Twins: T-SQL's rules for single values, for procedural code (spec section 6, "Procedural code and twins").

A variable of generated procedural code is a Python value, and `None` is NULL. A comparison with NULL is unknown in
T-SQL and an ordinary `False` or an error in Python; `AND` and `OR` are three-valued; arithmetic on integers errors on
overflow where Python grows. Each twin takes and returns Python values and does what SQL Server does to the same single
values, errors included (`ss.fail`, so the error number is set for `@@ERROR`). Generated code reaches them as `ss.twin`.

A truth value is `True`, `False` or `None` (unknown). `holds` is what `IF` and `WHILE` do with one: only true goes in.
SQL Server's tests of these twins are in `tests/test_support_twins.py`; they compare each with SQL Server, never with a
table written here."""
from __future__ import annotations

import operator
import re
from typing import TYPE_CHECKING, Any

from . import code_pages, columns, exactness
from .errors import UnsupportedCollation

if TYPE_CHECKING:
    from .session import SessionState

COMPARISONS = {"=": operator.eq, "<>": operator.ne, ">": operator.gt, "<": operator.lt, ">=": operator.ge, "<=": operator.le}
ARITHMETIC = {"add": operator.add, "subtract": operator.sub, "multiply": operator.mul}


def _equality_value(value: str, collation: str, unit: str) -> str:
    """`columns.key` for one value."""
    table = exactness.fold_table(collation, unit)
    if table is not None:
        folds = columns._data()["equality_folds"][table]
        value = "".join(folds.get(c, c if "_CS_" in table else c.lower()) for c in value)
    return value.rstrip(" ")


def _ordering_value(value: str, collation: str, unit: str) -> list[list[int]]:
    """`columns._ordering_key` for one value."""
    ranks, space = columns._ranks(unit)
    first: list[int] = []
    second: list[int] = []
    for char in value.rstrip(" "):
        if char not in ranks:
            raise UnsupportedCollation(f"Collation {collation}, unit {unit}: the ordering table has no weight for the "
                                       f"character {char}")
        first += ranks[char][0]
        second += ranks[char][1]
    return [_padded(first, space[1]), _padded(second, 2 * space[0])]


def _padded(weights: list[int], space: int) -> list[int]:
    """`columns._padded` for one value."""
    out, low = [2 * space], False
    for weight in reversed(weights):
        if weight == space:
            out.append(2 * space - low)
        else:
            out.append(2 * weight)
            low = weight < space
    return out[::-1]


def _guid_value(value: str) -> str:
    """`columns._guid_key` for one value."""
    if not re.fullmatch(columns._GUID, value):
        raise ValueError(f"Not a uniqueidentifier: {value}")
    h = value.lower().replace("-", "")
    return h[20:] + h[16:20] + "".join(h[i:i + 2] for i in range(14, -1, -2))


class Twins:
    def __init__(self, ss: "SessionState"):
        self._ss = ss

    # ------------------------------------------------------------------ three-valued logic

    @staticmethod
    def compare(op: str, a: Any, b: Any, *, collation: str | None = None, unit: str | None = None) -> bool | None:
        """`a op b`; unknown if either is NULL. With a collation, the strings compare as SQL Server compares them."""
        key = None
        if collation is not None:
            if unit is None:
                raise ValueError("a comparison under a collation needs the unit of the strings")
            if op in ("=", "<>"):
                key = _equality_value
            else:
                exactness.check_ordering(collation)
                key = _ordering_value
            exactness.fold_table(collation, unit)     # refuses a case that is not exact, NULL or not
            message = exactness.missing_equality(collation, unit) if key is _equality_value else None
            if message is not None:
                for value in (a, b):
                    outside = None if value is None else next((c for c in value if c not in columns._covered()), None)
                    if outside is not None:
                        raise UnsupportedCollation(message + outside)
        if a is None or b is None:
            return None
        if key is not None and collation is not None and unit is not None:
            a, b = key(a, collation, unit), key(b, collation, unit)
        return COMPARISONS[op](a, b)

    @staticmethod
    def guid_compare(op: str, a: str | None, b: str | None) -> bool | None:
        """`a op b` over uniqueidentifier values given as `8-4-4-4-12` hex text; unknown if either is NULL."""
        if a is None or b is None:
            return None
        return COMPARISONS[op](_guid_value(a), _guid_value(b))

    @staticmethod
    def and_(a: bool | None, b: bool | None) -> bool | None:
        if a is False or b is False:
            return False
        return None if a is None or b is None else True

    @staticmethod
    def or_(a: bool | None, b: bool | None) -> bool | None:
        if a is True or b is True:
            return True
        return None if a is None or b is None else False

    @staticmethod
    def not_(a: bool | None) -> bool | None:
        return None if a is None else not a

    @staticmethod
    def is_null(value: Any) -> bool:
        return value is None

    @staticmethod
    def holds(truth: bool | None) -> bool:
        """What `IF` and `WHILE` run on: a condition that is false or unknown does not."""
        return truth is True

    @staticmethod
    def first_non_null(*items: Any) -> Any:
        """`COALESCE`: the first argument that is not NULL, NULL if there is none. An argument given as a function is evaluated
        only if the ones before it were NULL, as SQL Server evaluates it (COALESCE is a CASE): `COALESCE(1, 1 / 0)` is 1."""
        for item in items:
            value = item() if callable(item) else item
            if value is not None:
                return value
        return None

    @classmethod
    def between(cls, value: Any, low: Any, high: Any, *, collation: str | None = None, unit: str | None = None) -> bool | None:
        """`value BETWEEN low AND high`: `value >= low AND value <= high`, three-valued."""
        return cls.and_(cls.compare(">=", value, low, collation=collation, unit=unit),
                        cls.compare("<=", value, high, collation=collation, unit=unit))

    @classmethod
    def in_list(cls, value: Any, *items: Any, collation: str | None = None, unit: str | None = None) -> bool | None:
        """`value IN (items)`: `value = item1 OR value = item2 ...`, so a NULL value, or a NULL item when nothing matches,
        makes it unknown."""
        result: bool | None = False
        for item in items:
            result = cls.or_(result, cls.compare("=", value, item, collation=collation, unit=unit))
        return result

    # ------------------------------------------------------------------ strings

    @staticmethod
    def to_string(value: str | None, *, length: int | None, unit: str, fixed: bool = False,
                  code_page: int | None = None) -> str | None:
        """A value held by a string of `length` (None: unlimited) bytes of `code_page` ("bytes") or UTF-16 units: bytes are
        first converted to the code page as SQL Server converts them, a longer value is cut without an error, a `fixed` one
        is padded with spaces, NULL stays NULL."""
        if unit == "bytes":
            if code_page is None:
                raise ValueError("a string held in bytes needs the code page")
            if code_page == code_pages.UTF8 and length is not None:
                raise UnsupportedCollation("The support library cannot cut a value to a number of bytes of UTF-8 yet.")
        if value is None:
            return None
        if unit == "bytes" and code_page is not None:
            value = code_pages.convert(value, code_page)
        if length is None:
            return value
        # a character of a single-byte page is one UTF-16 unit, so units count both
        cut = value.encode("utf-16-le", "surrogatepass")[:2 * length]
        value = cut.decode("utf-16-le", "surrogatepass")
        return value + " " * (length - len(cut) // 2) if fixed else value

    # ------------------------------------------------------------------ integers

    def to_integer(self, value: int | None, *, bits: int, signed: bool) -> int | None:
        """A value stored in an integer of `bits` bits: NULL stays NULL, a value outside the type's range is an overflow."""
        if value is None:
            return None
        low, high = (-(1 << (bits - 1)), (1 << (bits - 1)) - 1) if signed else (0, (1 << bits) - 1)
        if not low <= value <= high:
            raise self._ss.fail("arithmetic_overflow", to_type=f"integer({bits}, {'signed' if signed else 'unsigned'})")
        return value

    def negate(self, a: int | None, *, bits: int, signed: bool) -> int | None:
        """The number with its sign changed; the one value whose negation does not fit (the smallest) is an overflow."""
        return None if a is None else self.to_integer(-a, bits=bits, signed=signed)

    def add(self, a: int | None, b: int | None, *, bits: int, signed: bool) -> int | None:
        return self._arithmetic("add", a, b, bits, signed)

    def subtract(self, a: int | None, b: int | None, *, bits: int, signed: bool) -> int | None:
        return self._arithmetic("subtract", a, b, bits, signed)

    def multiply(self, a: int | None, b: int | None, *, bits: int, signed: bool) -> int | None:
        return self._arithmetic("multiply", a, b, bits, signed)

    def integer_divide(self, a: int | None, b: int | None, *, bits: int, signed: bool) -> int | None:
        """Integer division truncates toward zero. A zero divisor is an error, and so is the one quotient that does not fit
        (the smallest value divided by -1)."""
        if a is None or b is None:
            return None
        if b == 0:
            raise self._ss.fail("divide_by_zero")
        quotient = abs(a) // abs(b)
        return self.to_integer(-quotient if (a < 0) != (b < 0) else quotient, bits=bits, signed=signed)

    def modulo(self, a: int | None, b: int | None, *, bits: int, signed: bool) -> int | None:
        """The remainder has the sign of the dividend. A zero divisor is an error, and so is the smallest value of the type
        divided by -1, which SQL Server computes as the quotient and so overflows (decided against SQL Server)."""
        if a is None or b is None:
            return None
        if b == 0:
            raise self._ss.fail("divide_by_zero")
        if signed and b == -1 and a == -(1 << (bits - 1)):
            raise self._ss.fail("arithmetic_overflow", to_type=f"integer({bits}, signed)")
        remainder = abs(a) % abs(b)
        return self.to_integer(-remainder if a < 0 else remainder, bits=bits, signed=signed)

    def _arithmetic(self, name: str, a: int | None, b: int | None, bits: int, signed: bool) -> int | None:
        if a is None or b is None:
            return None
        return self.to_integer(ARITHMETIC[name](a, b), bits=bits, signed=signed)
