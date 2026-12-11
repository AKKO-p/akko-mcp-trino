"""The values of a Trino result, decoded from the JSON protocol to plain JSON values.

Trino sends most types as text: a date, a timestamp, a decimal, an interval, a UUID. Python's
own types hold less than Trino's: a ``datetime`` stops at the microsecond and at the year
9999, a ``timedelta`` at 999,999,999 days. This module keeps the text Trino sent and only
changes its form, so that no digit is lost and no value makes a result fail.

``row_decoder`` reads the columns once and composes one function per column. A column that
needs no change (text, whole numbers, booleans, dates, intervals, UUIDs) has none: its values
are not read at all.

What a decoded value looks like:

- ``timestamp``: ``2024-01-31T10:20:30``, with ``.123456`` when the fraction is not zero. The
  fraction has six digits, or more when Trino sent more that count: zeros past the sixth digit
  are dropped.
- ``timestamp with time zone``: the same, then the offset of the zone, as ``+01:00``. A zone
  that cannot be turned into an offset leaves the whole value as Trino wrote it.
- ``time``, ``time with time zone``: the same rule for the fraction.
- A year outside 0 to 9999: as Trino writes it, as ``+10000-01-01`` or ``-0001-01-01``.
- ``decimal``: its exact digits, as text. ``varbinary``: hexadecimal.
- ``double``, ``real``: a number, or the text ``NaN``, ``Infinity`` or ``-Infinity``.
- ``array`` and ``row``: a list. ``map``: an object, its keys written as the values are.

A value that does not have the form its type announces is returned as Trino sent it.
"""

import base64
import datetime as dt
import decimal
import math
import re
import zoneinfo
from typing import Any, Callable, Optional, Sequence

Decoder = Callable[[Any], Any]
"""What turns one value of the protocol into the value served."""

_TIME = re.compile(r"(\d\d:\d\d:\d\d)(?:\.(\d+))?([+-]\d\d:\d\d)?", re.ASCII)
_TIMESTAMP = re.compile(
    r"([+-]?\d{4,}-\d\d-\d\d) (\d\d:\d\d:\d\d)(?:\.(\d+))?(?: (\S+))?", re.ASCII
)
_OFFSET = re.compile(r"[+-]\d\d:\d\d", re.ASCII)


def _raw(value: Any) -> Any:
    """``value`` as Trino sent it; a number JSON cannot carry, at any depth, becomes text."""
    if isinstance(value, float):
        if math.isfinite(value):
            return value
        return "NaN" if math.isnan(value) else ("Infinity" if value > 0 else "-Infinity")
    try:
        if isinstance(value, list):
            return [_raw(v) for v in value]
        if isinstance(value, dict):
            return {k: _raw(v) for k, v in value.items()}
    except RecursionError:  # nested past Python's limit: what is below is left unread
        pass
    return value


def _double(value: Any) -> Any:
    """A double or a real: a finite number, or the name of one that is not."""
    if type(value) is float and math.isfinite(value):
        return value
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return _raw(value)
    return _raw(number)


def _decimal(value: Any) -> Any:
    """A decimal as Python writes it: the exact digits, ``1E-7`` for a very small one."""
    if not isinstance(value, str):
        return _raw(value)
    try:
        return str(decimal.Decimal(value))
    except decimal.InvalidOperation:
        return value


def _binary(value: Any) -> Any:
    """A binary value, sent in base64, as hexadecimal."""
    if not isinstance(value, str):
        return _raw(value)
    try:
        return base64.b64decode(value, validate=True).hex()
    except ValueError:
        return value


def _fraction(digits: Optional[str]) -> str:
    """The fraction of a second with its dot: nothing for zero, else six digits or more."""
    kept = digits.rstrip("0") if digits else ""
    return f".{kept:0<6}" if kept else ""


def _time(value: Any) -> Any:
    """A time, with its offset if it has one."""
    found = _TIME.fullmatch(value) if isinstance(value, str) else None
    if not found:
        return _raw(value)
    clock, digits, offset = found.groups()
    return f"{clock}{_fraction(digits)}{offset or ''}"


def _timestamp(value: Any) -> Any:
    """A timestamp, with the offset of its zone if it has one."""
    found = _TIMESTAMP.fullmatch(value) if isinstance(value, str) else None
    if not found:
        return _raw(value)
    day, clock, digits, zone = found.groups()
    if zone is None:
        offset = ""
    elif zone == "UTC":
        offset = "+00:00"
    elif _OFFSET.fullmatch(zone):
        offset = zone
    else:
        try:
            local = dt.datetime.fromisoformat(f"{day}T{clock}")
            # What follows the 19 characters of the date and time, which have no fraction here.
            offset = local.replace(tzinfo=zoneinfo.ZoneInfo(zone)).isoformat()[19:]
        except Exception:  # noqa: BLE001 - no such zone here, or a year Python cannot hold
            return value
    return f"{day}T{clock}{_fraction(digits)}{offset}"


def _double_key(key: str) -> str:
    """The key of a map on doubles, written as JSON writes the number."""
    return str(_double(key))


def _array(item: Decoder) -> Decoder:
    """The decoder of an array whose items need ``item``."""

    def decode(value: Any) -> Any:
        return [item(v) for v in value] if isinstance(value, list) else _raw(value)

    return decode


def _map(key: Optional[Decoder], item: Optional[Decoder]) -> Decoder:
    """The decoder of a map whose keys need ``key`` and whose values need ``item``.

    When two keys would get the same text, every key of that map stays as Trino sent it: those
    texts are distinct, so no entry is lost.
    """

    def decode(value: Any) -> Any:
        if not isinstance(value, dict):
            return _raw(value)
        items = [item(v) for v in value.values()] if item else value.values()
        if key:
            decoded = dict(zip([key(k) for k in value], items))
            if len(decoded) == len(value):
                return decoded
        return dict(zip(value, items))

    return decode


def _fields(decoders: Sequence[Optional[Decoder]]) -> Decoder:
    """The decoder of a row whose fields need ``decoders``, None for a field left as it is."""
    size = len(decoders)
    changed = [(i, decoder) for i, decoder in enumerate(decoders) if decoder]

    def decode(value: Any) -> Any:
        if not isinstance(value, (list, tuple)):
            return _raw(value)
        fields = list(value)
        if len(fields) != size:
            return _raw(fields)
        for i, decoder in changed:
            fields[i] = decoder(fields[i])
        return fields

    return decode


# The types whose text or number is served as it came.
_UNCHANGED = frozenset(
    {
        "boolean",
        "tinyint",
        "smallint",
        "integer",
        "bigint",
        "varchar",
        "char",
        "json",
        "date",
        "uuid",
        "interval year to month",
        "interval day to second",
    }
)
_SCALARS: dict[str, Decoder] = {
    "double": _double,
    "real": _double,
    "decimal": _decimal,
    "number": _decimal,
    "varbinary": _binary,
    "time": _time,
    "time with time zone": _time,
    "timestamp": _timestamp,
    "timestamp with time zone": _timestamp,
}


def _decoder(signature: dict[str, Any]) -> Optional[Decoder]:
    """The decoder of the type ``signature`` names, None when its values stay as they are."""
    kind = signature["rawType"]
    if kind in _UNCHANGED:
        return None
    if kind == "array":
        item = _decoder(signature["arguments"][0]["value"])
        return _array(item) if item else None
    if kind == "map":
        key, item = (_decoder(argument["value"]) for argument in signature["arguments"])
        if key is _double:
            key = _double_key
        return _map(key, item) if key or item else None
    if kind == "row":
        fields = [_decoder(a["value"]["typeSignature"]) for a in signature["arguments"]]
        return _fields(fields) if any(fields) else None
    return _SCALARS.get(kind, _raw)


def _column_decoder(column: Any) -> Optional[Decoder]:
    """The decoder of a column; ``_raw`` when its type cannot be read."""
    try:
        return _decoder(column["typeSignature"])
    except Exception:  # noqa: BLE001 - whatever the column lacks, its values are still served
        return _raw


def row_decoder(columns: Sequence[Any]) -> Callable[[Sequence[Any]], list[Any]]:
    """The function that turns a row of the protocol into a list of plain JSON values.

    ``columns`` are the columns Trino describes, each with its ``typeSignature``; the rows are
    those of the same result, as ``json.loads`` gives them. The module's documentation says
    how each type is written. The function never raises for a value: one it cannot read is
    returned as Trino sent it, and so is every value of a column without a known type.
    """
    return _fields([_column_decoder(column) for column in columns])
