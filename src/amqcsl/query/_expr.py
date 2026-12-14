"""Build Dynamic LINQ filter and ordering expressions evaluated by the database.

Every expression carries the kind of record it applies to as a type parameter, so the type checker
rejects a track condition passed to an artist search or combined with an artist condition.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any, override

from attrs import frozen

type QueryValue = str | int | bool | datetime | None


def render_value(value: QueryValue) -> str:
    """Render a Python value as a Dynamic LINQ literal.

    Strings are quoted with backslashes and quotes escaped. Datetimes must be
    timezone-aware; they're converted to UTC, keeping microseconds as ticks so
    equality matches the database's timestamps exactly.

    Args:
        value: Value to compare a field against.

    Returns:
        The literal's expression text.

    Raises:
        ValueError: A datetime has no timezone.
    """
    match value:
        case None:
            return 'null'
        case bool():
            return 'true' if value else 'false'
        case int():
            return str(value)
        case str():
            escaped = value.replace('\\', '\\\\').replace('"', '\\"')
            return f'"{escaped}"'
        case datetime():
            if value.tzinfo is None:
                raise ValueError('Query datetimes must include a timezone')
            time = value.astimezone(UTC)
            milliseconds, microseconds = divmod(time.microsecond, 1000)
            rendered = (
                f'DateTime({time.year}, {time.month}, {time.day}, {time.hour}, {time.minute}, {time.second}, '
                f'{milliseconds}, DateTimeKind.Utc)'
            )
            # The constructor stops at milliseconds; a tick is 100 nanoseconds.
            return f'{rendered}.AddTicks({microseconds * 10})' if microseconds else rendered


@frozen
class Condition[R]:
    """A filter expression for records of kind ``R``, combined with ``&``, ``|``, and ``~``.

    Python's ``and``, ``or``, and ``not`` can't be overloaded, so using a
    condition as a bool raises instead of silently dropping part of the query.
    """

    text: str

    def __and__(self, other: Condition[R]) -> Condition[R]:
        return Condition(f'({self.text}) && ({other.text})')

    def __or__(self, other: Condition[R]) -> Condition[R]:
        return Condition(f'({self.text}) || ({other.text})')

    def __invert__(self) -> Condition[R]:
        return Condition(f'!({self.text})')

    def __bool__(self) -> bool:
        raise TypeError('Combine conditions with &, |, and ~ instead of and, or, and not')

    @override
    def __str__(self) -> str:
        return self.text


@frozen
class Ordering[R]:
    """A sort key for searches over records of kind ``R``."""

    text: str

    @override
    def __str__(self) -> str:
        return self.text


@frozen(eq=False)
class Field[R, T: QueryValue]:
    """A field of records of kind ``R`` holding ``T`` values, compared for equality and used for ordering."""

    path: str

    def _compare(self, op: str, other: T | Field[R, T] | None) -> Condition[R]:
        """Build a comparison against a literal or another field of the same record."""
        rendered = other.path if isinstance(other, Field) else render_value(other)
        return Condition(f'{self.path} {op} {rendered}')

    def __eq__(self, other: T | Field[R, T] | None) -> Condition[R]:  # pyright: ignore[reportIncompatibleMethodOverride]
        return self._compare('==', other)

    def __ne__(self, other: T | Field[R, T] | None) -> Condition[R]:  # pyright: ignore[reportIncompatibleMethodOverride]
        return self._compare('!=', other)

    @override
    def __hash__(self) -> int:
        return hash(self.path)

    def asc(self) -> Ordering[R]:
        """Sort by this field in ascending order."""
        return Ordering(self.path)

    def desc(self) -> Ordering[R]:
        """Sort by this field in descending order."""
        return Ordering(f'{self.path} desc')


@frozen(eq=False)
class ComparableField[R, T: QueryValue](Field[R, T]):
    """A field that also supports ``<``, ``<=``, ``>``, and ``>=``."""

    def __lt__(self, other: T | Field[R, T]) -> Condition[R]:
        return self._compare('<', other)

    def __le__(self, other: T | Field[R, T]) -> Condition[R]:
        return self._compare('<=', other)

    def __gt__(self, other: T | Field[R, T]) -> Condition[R]:
        return self._compare('>', other)

    def __ge__(self, other: T | Field[R, T]) -> Condition[R]:
        return self._compare('>=', other)


@frozen(eq=False)
class StringField[R](Field[R, str]):
    """A text field with substring matching."""

    def _call(self, method: str, value: str, ignore_case: bool) -> Condition[R]:
        """Call a string method on the field, lowercasing both sides when ignoring case."""
        if ignore_case:
            return Condition(f'{self.path}.ToLower().{method}({render_value(value.lower())})')
        return Condition(f'{self.path}.{method}({render_value(value)})')

    def contains(self, value: str, *, ignore_case: bool = False) -> Condition[R]:
        """Match fields containing ``value``."""
        return self._call('Contains', value, ignore_case)

    def startswith(self, value: str, *, ignore_case: bool = False) -> Condition[R]:
        """Match fields starting with ``value``."""
        return self._call('StartsWith', value, ignore_case)

    def endswith(self, value: str, *, ignore_case: bool = False) -> Condition[R]:
        """Match fields ending with ``value``."""
        return self._call('EndsWith', value, ignore_case)


@frozen
class CollectionField[R, E, F]:
    """A collection of related ``E`` records on records of kind ``R``, matched with :py:meth:`any`.

    Attributes:
        path: Server path of the collection.
        element: Fields of one element, with paths relative to that element.
    """

    path: str
    element: F

    def any(self, condition: Callable[[F], Condition[E]] | None = None) -> Condition[R]:
        """Match records where at least one element satisfies ``condition``.

        Args:
            condition: Builds a condition from the element's fields, or None to
                match any nonempty collection.

        Returns:
            The collection condition, applying to the parent record.
        """
        inner = '' if condition is None else condition(self.element).text
        return Condition(f'{self.path}.Any({inner})')


type Where[R] = Condition[R] | str
type OrderKey[R] = Field[R, Any] | Ordering[R] | str
type OrderBy[R] = OrderKey[R] | Sequence[OrderKey[R]]


def render_where[R](where: Where[R] | None) -> str:
    """Render a filter for a search request, using an empty string for no filter."""
    return '' if where is None else str(where)


def render_order_by[R](order_by: OrderBy[R] | None) -> str:
    """Render sort keys for a search request; bare fields sort ascending."""
    match order_by:
        case None:
            return ''
        case str() | Field() | Ordering():
            keys: Sequence[OrderKey[R]] = [order_by]
        case _:
            keys = order_by
    return ', '.join(key.asc().text if isinstance(key, Field) else str(key) for key in keys)
