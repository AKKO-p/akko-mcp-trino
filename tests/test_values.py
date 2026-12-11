"""The values of a result, decoded from Trino's JSON protocol.

The differential tests hold the decoder to the text served before it: the Trino client's own
conversion to Python objects, then ``tools.dumps``. The others cover what that path rounded,
refused or wrote outside JSON.
"""

import base64
import datetime as dt
import json
import random
import uuid

import pytest
from trino.mapper import RowMapperFactory

from akko_mcp_trino.tools import dumps
from akko_mcp_trino.values import row_decoder

# --- the types, as the protocol describes them ---------------------------------------------


def scalar(raw, *arguments):
    """The signature of a type whose arguments are numbers, as a precision."""
    return {"rawType": raw, "arguments": [{"kind": "LONG", "value": a} for a in arguments]}


def array(item):
    return {"rawType": "array", "arguments": [{"kind": "TYPE", "value": item}]}


def map_of(key, item):
    return {"rawType": "map", "arguments": [{"kind": "TYPE", "value": v} for v in (key, item)]}


def row(*fields):
    """The signature of a row; a field is ``(name, signature)``, the name None for none."""
    arguments = []
    for name, signature in fields:
        value = {"typeSignature": signature}
        if name is not None:
            value["fieldName"] = {"name": name}
        arguments.append({"kind": "NAMED_TYPE", "value": value})
    return {"rawType": "row", "arguments": arguments}


BOOLEAN, BIGINT, DOUBLE, REAL = map(scalar, ("boolean", "bigint", "double", "real"))
VARCHAR = scalar("varchar", 2147483647)
CHAR = scalar("char", 5)
JSON, DATE, UUID, VARBINARY = map(scalar, ("json", "date", "uuid", "varbinary"))
DECIMAL = scalar("decimal", 38, 10)
NUMBER = scalar("number")
YEAR_TO_MONTH = scalar("interval year to month")
DAY_TO_SECOND = scalar("interval day to second")


def time(precision):
    return scalar("time", precision)


def time_tz(precision):
    return scalar("time with time zone", precision)


def timestamp(precision):
    return scalar("timestamp", precision)


def timestamp_tz(precision):
    return scalar("timestamp with time zone", precision)


# --- the two paths --------------------------------------------------------------------------


def received(values):
    """``values`` as the client reads them: they went through JSON."""
    return json.loads(json.dumps(values))


def before(signatures, values):
    """The text served by the Trino client's conversion, then ``tools.dumps``."""
    columns = [{"name": "c", "typeSignature": s} for s in signatures]
    mapper = RowMapperFactory().create(columns, legacy_primitive_types=False)
    return dumps(mapper.map([received(values)])[0])


def after(signatures, values):
    """The text served by ``row_decoder``, which must be strict JSON."""
    decode = row_decoder([{"name": "c", "typeSignature": s} for s in signatures])
    return json.dumps(decode(received(values)), allow_nan=False)


def decoded(signature, value):
    """One value decoded."""
    return json.loads(after([signature], [value]))[0]


# --- same text as before --------------------------------------------------------------------

SAME = [
    (BOOLEAN, [True, False]),
    (scalar("tinyint"), [-128, 127]),
    (scalar("smallint"), [-32768, 32767]),
    (scalar("integer"), [-2147483648, 0]),
    (BIGINT, [-9223372036854775808, 9223372036854775807]),
    (DOUBLE, [0.0, -0.0, 0.1, 1e10, 1e22, 5e-324, 1.7976931348623157e308, 3]),
    (REAL, [0.1, 3.4028235e38, 1.4e-45]),
    (DECIMAL, ["0.0000000001", "0.0000000", "0E-10", "-12345678901234567890.1234567890", "1.50"]),
    (NUMBER, ["1E+50", "0.1", "-3"]),
    (VARCHAR, ["", "é ☃ 😀", 'a"b\\c\n', "‮", "NaN", "2024-01-01 00:00:00"]),
    (CHAR, ["ab   "]),
    (JSON, ['{"a":[1,null]}', "null", '"x"']),
    (VARBINARY, ["", "AA==", "SGVsbG8=", "+/+/", base64.b64encode(bytes(range(256))).decode()]),
    (UUID, ["12151fd2-7586-11e9-8f9e-2a86e4085a59"]),
    (DATE, ["2024-02-29", "0001-01-01", "9999-12-31", "1582-10-10"]),
    (time(0), ["00:00:00", "23:59:59"]),
    (time(3), ["10:20:30.000", "10:20:30.120", "00:00:00.001"]),
    (time(6), ["10:20:30.123456", "10:20:30.000001", "23:59:59.999999"]),
    (time(9), ["10:20:30.123456000", "10:20:30.000000000"]),
    (time(12), ["10:20:30.100000000000"]),
    (time_tz(0), ["10:20:30+00:00", "10:20:30-14:00"]),
    (time_tz(3), ["10:20:30.000+05:30", "10:20:30.120-03:30", "10:20:30.120-00:30"]),
    (time_tz(12), ["10:20:30.123456000000+01:00"]),
    (timestamp(0), ["2024-01-01 00:00:00", "0001-01-01 00:00:00", "9999-12-31 23:59:59"]),
    (scalar("timestamp"), ["2024-01-01 10:20:30.120", "2024-01-01 10:20:30.000"]),
    (timestamp(6), ["2024-01-01 10:20:30.000001", "9999-12-31 23:59:59.999999"]),
    (timestamp(9), ["2024-01-01 10:20:30.120000000"]),
    (timestamp_tz(0), ["2024-01-01 00:00:00 UTC", "2024-01-01 00:00:00 +01:00"]),
    (
        timestamp_tz(3),
        [
            "2024-07-01 00:00:00.000 Europe/Paris",
            "2024-01-01 00:00:00.120 Europe/Paris",
            "2024-03-31 01:59:59.999 Europe/Paris",  # the last moment of winter time
            "2024-03-31 03:00:00.000 Europe/Paris",  # the first of summer time
            "2024-10-27 02:30:00.000 Europe/Paris",  # an hour that comes twice
            "2024-10-27 03:00:00.000 Europe/Paris",
            "1890-01-01 00:00:00.500 Europe/Paris",  # an offset with seconds
            "2024-01-01 00:00:00.000 Asia/Kathmandu",
            "2024-01-01 00:00:00.000 America/Los_Angeles",
            "2024-01-01 00:00:00.000 Etc/GMT+1",
            "0001-01-01 00:00:00.000 Asia/Tokyo",
            "9999-12-31 23:59:59.999 America/New_York",
            "2024-01-01 00:00:00.000 -09:30",
        ],
    ),
    (timestamp_tz(12), ["2024-07-01 00:00:00.123456000000 Europe/Paris"]),
    (YEAR_TO_MONTH, ["0-0", "1-2", "-1-2", "-0-1", "178956970-7", "-178956970-8"]),
    (
        DAY_TO_SECOND,
        ["0 00:00:00.000", "1 02:03:04.005", "-0 00:00:00.001", "-999999999 00:00:00.000"],
    ),
    (scalar("unknown"), []),
    (scalar("ipaddress"), ["10.0.0.1", "2001:db8::1"]),
    (scalar("HyperLogLog"), ["AgwBAIADRAA="]),
    (array(BIGINT), [[], [1, None, 3]]),
    (array(array(DECIMAL)), [[["1.0", None], None, []]]),
    (row(("a", BIGINT), ("b", VARCHAR)), [[1, "x"], [None, None]]),
    (row((None, DATE), (None, timestamp(3))), [["2024-01-01", "2024-01-01 00:00:00.000"]]),
    (row(("a", DOUBLE), ("a", VARBINARY), ("count", UUID)), [[1.5, "AA==", None]]),
    (map_of(VARCHAR, BIGINT), [{}, {"b": 1, "a": None}]),
    (map_of(VARCHAR, timestamp(3)), [{"b": "2024-01-01 00:00:00.000", "a": None}]),
    (map_of(BIGINT, VARCHAR), [{"1": "a", "-2": None}]),
    (map_of(BOOLEAN, REAL), [{"true": 1.5, "false": None}]),
    (map_of(DOUBLE, DECIMAL), [{"1.0": "1.0", "1.0E10": "2", "1.0E-5": None, "NaN": "3"}]),
    (map_of(REAL, map_of(VARCHAR, row(("x", DATE)))), [{"0.1": {"k": ["2024-01-01"]}}]),
]


@pytest.mark.parametrize("signature, values", SAME, ids=[s["rawType"] for s, _ in SAME])
def test_the_text_is_the_one_served_before(signature, values):
    for value in [*values, None]:
        assert after([signature], [value]) == before([signature], [value])


ZONES = [
    "UTC", "+01:00", "-03:30", "+14:00", "Europe/Paris", "America/New_York", "Asia/Kathmandu",
    "Australia/Lord_Howe", "Africa/Casablanca", "America/St_Johns", "Pacific/Apia",
]  # fmt: skip
WORDS = ["", "a", "é☃", "NaN", "true", "1", "null", '"', "2024-01-01"]


class Draw:
    """Types and values drawn at random, written as Trino writes them."""

    def __init__(self, seed):
        self.random = random.Random(seed)

    def fraction(self, precision):
        """A fraction the old path kept whole: zeros past the sixth digit, often shorter."""
        if not precision:
            return ""
        digits = self.random.choice([0, 1, 3, 6])
        text = "".join(self.random.choice("0123456789") for _ in range(min(digits, precision)))
        return "." + text.ljust(precision, "0")

    def moment(self):
        seconds = self.random.randrange(315537897600)
        return dt.datetime(1, 1, 1) + dt.timedelta(seconds=seconds)

    def recent(self):
        return dt.datetime(1970, 1, 1) + dt.timedelta(seconds=self.random.randrange(2**31))

    def offset(self):
        minutes = self.random.randrange(0, 841)
        sign = self.random.choice("+-") if minutes else "+"
        return f"{sign}{minutes // 60:02d}:{minutes % 60:02d}"

    def signature(self, depth):
        kind = self.random.randrange(16 if depth else 13)
        precision = self.random.choice([0, 1, 3, 6, 7, 9, 12])
        if kind == 13:
            return array(self.signature(depth - 1))
        if kind == 14:
            key = self.random.choice([VARCHAR, BIGINT, BOOLEAN, DOUBLE])
            return map_of(key, self.signature(depth - 1))
        if kind == 15:
            names = self.random.choices([None, "a", "b", "index"], k=self.random.randrange(1, 4))
            return row(*[(name, self.signature(depth - 1)) for name in names])
        return [
            BOOLEAN, BIGINT, DOUBLE, DECIMAL, VARCHAR, VARBINARY, DATE, UUID, time(precision),
            time_tz(precision), timestamp(precision), timestamp_tz(precision),
            self.random.choice([YEAR_TO_MONTH, DAY_TO_SECOND]),
        ][kind]  # fmt: skip

    def value(self, signature):
        if self.random.random() < 0.1:
            return None
        arguments = [argument["value"] for argument in signature["arguments"]]
        return getattr(self, signature["rawType"].replace(" ", "_"))(*arguments)

    def boolean(self):
        return self.random.random() < 0.5

    def bigint(self):
        return self.random.randrange(-(2**63), 2**63)

    def double(self):
        return self.random.choice([self.random.uniform(-1, 1), self.random.gauss(0, 1e200), 0.0])

    def decimal(self, _precision, _scale):
        digits = self.random.randrange(10 ** self.random.randrange(1, 38))
        scale = self.random.randrange(0, 12)
        sign = "-" if digits and self.random.random() < 0.5 else ""
        text = str(digits).rjust(scale + 1, "0")
        return f"{sign}{text[:-scale]}.{text[-scale:]}" if scale else f"{sign}{text}"

    def varchar(self, _length):
        return self.random.choice(WORDS)

    def varbinary(self):
        return base64.b64encode(self.random.randbytes(self.random.randrange(9))).decode()

    def date(self):
        return self.moment().date().isoformat()

    def uuid(self):
        return str(uuid.UUID(int=self.random.getrandbits(128)))

    def time(self, precision):
        return self.moment().strftime("%H:%M:%S") + self.fraction(precision)

    def time_with_time_zone(self, precision):
        return self.time(precision) + self.offset()

    def timestamp(self, precision):
        return self.moment().isoformat(" ") + self.fraction(precision)

    def timestamp_with_time_zone(self, precision):
        moment = self.recent() if self.random.random() < 0.7 else self.moment()
        return f"{moment.isoformat(' ')}{self.fraction(precision)} {self.random.choice(ZONES)}"

    def interval_year_to_month(self):
        months = self.random.randrange(-(2**31), 2**31)
        return f"{'-' if months < 0 else ''}{abs(months) // 12}-{abs(months) % 12}"

    def interval_day_to_second(self):
        millis = self.random.randrange(-(10**13), 10**13)
        seconds, rest = divmod(abs(millis), 1000)
        return (
            f"{'-' if millis < 0 else ''}{seconds // 86400} {seconds // 3600 % 24:02d}:"
            f"{seconds // 60 % 60:02d}:{seconds % 60:02d}.{rest:03d}"
        )

    def array(self, item):
        return [self.value(item) for _ in range(self.random.randrange(4))]

    def map(self, key, item):
        drawn = [getattr(self, key["rawType"])(*[0 for _ in key["arguments"]]) for _ in range(3)]
        keys = [k if isinstance(k, str) else json.dumps(k) for k in drawn]
        return {k: self.value(item) for k in keys}

    def row(self, *fields):
        return [self.value(field["typeSignature"]) for field in fields]


@pytest.mark.parametrize("seed", range(400))
def test_drawn_types_and_values_give_the_text_served_before(seed):
    draw = Draw(seed)
    signatures = [draw.signature(depth=3) for _ in range(6)]
    for _ in range(8):
        values = [draw.value(signature) for signature in signatures]
        assert after(signatures, values) == before(signatures, values)


# --- what changes ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "signature, sent, served",
    [
        (time(9), "23:59:59.999999999", "23:59:59.999999999"),
        (time(7), "10:20:30.1234567", "10:20:30.1234567"),
        (time(12), "10:20:30.123456700000", "10:20:30.1234567"),
        (time(12), "10:20:30.000000000001", "10:20:30.000000000001"),
        (time_tz(9), "10:20:30.123456789+01:00", "10:20:30.123456789+01:00"),
        (timestamp(9), "2024-12-31 23:59:59.999999999", "2024-12-31T23:59:59.999999999"),
        (
            timestamp_tz(12),
            "2024-07-01 10:20:30.123456789012 Europe/Paris",
            "2024-07-01T10:20:30.123456789012+02:00",
        ),
    ],
)
def test_every_digit_of_a_fraction_is_kept(signature, sent, served):
    assert decoded(signature, sent) == served
    assert before([signature], [sent]) != after([signature], [sent])


@pytest.mark.parametrize(
    "signature, sent, served",
    [
        (DATE, "+10000-01-01", "+10000-01-01"),
        (DATE, "-0044-03-15", "-0044-03-15"),
        (DATE, "0000-01-01", "0000-01-01"),
        (timestamp(3), "+10000-01-01 00:00:00.000", "+10000-01-01T00:00:00"),
        (timestamp(0), "-0044-03-15 12:00:00", "-0044-03-15T12:00:00"),
        (timestamp_tz(3), "+10000-01-01 00:00:00.500 UTC", "+10000-01-01T00:00:00.500000+00:00"),
        (timestamp_tz(0), "-0001-01-01 00:00:00 +01:00", "-0001-01-01T00:00:00+01:00"),
        (
            timestamp_tz(0),
            "+10000-01-01 00:00:00 Europe/Paris",
            "+10000-01-01 00:00:00 Europe/Paris",
        ),
        (timestamp(9), "9999-12-31 23:59:59.999999999", "9999-12-31T23:59:59.999999999"),
        (DAY_TO_SECOND, "1000000000 00:00:00.000", "1000000000 00:00:00.000"),
        (DAY_TO_SECOND, "-106751991167 07:12:55.808", "-106751991167 07:12:55.808"),
    ],
)
def test_a_value_python_cannot_hold_is_served(signature, sent, served):
    with pytest.raises(Exception):
        before([signature], [sent])
    assert decoded(signature, sent) == served


@pytest.mark.parametrize("name", ["NaN", "Infinity", "-Infinity"])
def test_a_number_that_is_not_finite_is_its_name(name):
    for signature in (DOUBLE, REAL, NUMBER, scalar("other")):
        assert decoded(signature, name) == name
        assert decoded(signature, float(name)) == name  # a bare NaN, which json.loads accepts
    assert decoded(array(DOUBLE), [1.5, name]) == [1.5, name]
    assert decoded(map_of(DOUBLE, DOUBLE), {name: name}) == {name: name}


@pytest.mark.parametrize(
    "key, sent, served",
    [
        (DATE, "2024-01-01", "2024-01-01"),
        (DECIMAL, "1.50", "1.50"),
        (DECIMAL, "0.0000001", "1E-7"),
        (UUID, "12151fd2-7586-11e9-8f9e-2a86e4085a59", "12151fd2-7586-11e9-8f9e-2a86e4085a59"),
        (timestamp(3), "2024-01-01 00:00:00.000", "2024-01-01T00:00:00"),
        (timestamp_tz(3), "2024-01-01 00:00:00.000 UTC", "2024-01-01T00:00:00+00:00"),
        (time(3), "10:20:30.500", "10:20:30.500000"),
        (VARBINARY, "AP8=", "00ff"),
        (VARBINARY, "00 ff", "00 ff"),  # not base64: as sent
        (DAY_TO_SECOND, "1 00:00:00.000", "1 00:00:00.000"),
        (array(DOUBLE), "[1.0, 2.0]", "[1.0, 2.0]"),
        (map_of(DATE, DOUBLE), "{2024-01-01=1.0}", "{2024-01-01=1.0}"),
        (row(("a", DOUBLE)), "[1.0]", "[1.0]"),
    ],
)
def test_a_map_key_is_written_as_a_value(key, sent, served):
    assert decoded(map_of(key, BIGINT), {sent: 1}) == {served: 1}


def test_two_keys_with_the_same_text_keep_every_entry_under_the_keys_sent():
    sent = {
        "2024-01-01 00:00:00.000 +01:00": 1.5,
        "2024-01-01 00:00:00.000 Europe/Paris": "NaN",
        "2024-01-02 00:00:00.000 UTC": None,
    }
    assert decoded(map_of(timestamp_tz(3), DOUBLE), sent) == sent
    assert decoded(map_of(timestamp_tz(3), BIGINT), dict.fromkeys(sent, 1)) == dict.fromkeys(
        sent, 1
    )


# --- what the decoder does not understand ---------------------------------------------------


@pytest.mark.parametrize(
    "signature",
    [
        DOUBLE, DECIMAL, VARBINARY, time(3), time_tz(3), timestamp(3), timestamp_tz(3),
        array(DOUBLE), map_of(DATE, DOUBLE), row(("a", DOUBLE), ("b", DATE)),
        scalar("later type"),
    ],
    ids=lambda signature: signature["rawType"],
)  # fmt: skip
def test_a_value_of_another_form_is_returned_as_sent(signature):
    for value in ["no such form", "é", {"k": [True, "v"]}, [["x"], {}, None], None]:
        assert decoded(signature, value) == value
    assert decoded(signature, {"k": [float("inf")]}) == {"k": ["Infinity"]}


def test_a_number_where_text_is_due_is_returned_as_sent():
    for signature in (DECIMAL, VARBINARY, time(3), timestamp(3), array(DOUBLE)):
        assert decoded(signature, 12) == 12
    assert decoded(DOUBLE, 10**400) == 10**400
    assert decoded(DOUBLE, "1.5") == 1.5


def test_a_zone_unknown_here_leaves_the_value_as_sent():
    for zone in ("Nowhere/Land", "../etc/passwd", "Europe"):
        sent = f"2024-01-01 00:00:00.000 {zone}"
        assert decoded(timestamp_tz(3), sent) == sent


@pytest.mark.parametrize(
    "column",
    [
        {"name": "c", "type": "varchar"},
        {"name": "c", "typeSignature": None},
        {"name": "c", "typeSignature": {"arguments": []}},
        {"name": "c", "typeSignature": {"rawType": "array", "arguments": []}},
        {"name": "c", "typeSignature": {"rawType": "map", "arguments": [{"value": DATE}]}},
        {"name": "c", "typeSignature": {"rawType": ["x"]}},
        None,
    ],
)
def test_a_column_without_a_readable_type_is_served_raw(column):
    decode = row_decoder([column, {"name": "d", "typeSignature": timestamp(0)}])
    row = [[float("nan"), "x"], "2024-01-01 00:00:00"]
    assert decode(row) == [["NaN", "x"], "2024-01-01T00:00:00"]


def test_a_row_of_another_length_is_served_raw():
    decode = row_decoder([{"name": "c", "typeSignature": timestamp(0)}])
    assert decode(("2024-01-01 00:00:00", float("inf"))) == ["2024-01-01 00:00:00", "Infinity"]
    assert decode([]) == []
    assert row_decoder([])([]) == []
    assert decoded(row(("a", DOUBLE)), [1.5, "NaN", 2]) == [1.5, "NaN", 2]


def test_a_value_nested_past_the_limit_of_python_does_not_raise():
    value: list = []
    for _ in range(5000):
        value = [value]
    assert isinstance(row_decoder([{}])([value])[0], list)


def test_the_row_received_is_not_changed_and_an_unchanged_value_is_not_copied():
    columns = [{"typeSignature": s} for s in (timestamp(0), array(VARCHAR), DATE)]
    sent = ["2024-01-01 00:00:00", ["a"], "2024-01-01"]
    served = row_decoder(columns)(sent)
    assert served == ["2024-01-01T00:00:00", ["a"], "2024-01-01"]
    assert sent[0] == "2024-01-01 00:00:00"
    assert served[1] is sent[1]
