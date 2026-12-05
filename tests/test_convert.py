import dataclasses
import datetime
import decimal
import enum
import uuid
from typing import Any, Dict, FrozenSet, List, Literal, Optional, Set, Tuple, Union

import pytest

from akikaze import Converter, Encoder, Issue, ValidationError

class Level(enum.IntEnum):
    LOW = 1
    HIGH = 2

@dataclasses.dataclass
class Point:
    x: int
    y: int = 0

@dataclasses.dataclass
class Shape:
    name: str
    points: List[Point]

class TestConverter:
    @pytest.mark.parametrize("value, annotation, expected", [
        ("5", int, 5), (5, int, 5), (5.0, int, 5), ("-3", int, -3),
        ("1.5", float, 1.5), (2, float, 2.0), ("1e3", float, 1000.0),
        ("true", bool, True), ("Off", bool, False), (1, bool, True),
        ("text", str, "text"), ("text", bytes, b"text"),
        ("2", Level, Level.HIGH), (2, Level, Level.HIGH),
        ("1.10", decimal.Decimal, decimal.Decimal("1.10")),
        ("12345678-1234-5678-1234-567812345678", uuid.UUID, uuid.UUID("12345678-1234-5678-1234-567812345678")),
        ("2026-12-05T10:00:00", datetime.datetime, datetime.datetime(2026, 12, 5, 10)),
        ("2026-12-05", datetime.date, datetime.date(2026, 12, 5)),
        (None, Optional[int], None), ("4", Optional[int], 4),
        ("4", Union[int, str], 4), ("x", Union[int, str], "x"),
        ("b", Literal["a", "b"], "b"), ("2", Literal[1, 2], 2),
        (["1", "2"], List[int], [1, 2]), (["1", "1"], Set[int], {1}), (["1"], FrozenSet[int], frozenset({1})),
        (["1", "x"], Tuple[int, str], (1, "x")), (["1", "2"], Tuple[int, ...], (1, 2)),
        ({"1": "2"}, Dict[int, int], {1: 2}),
        ({"anything": [1]}, Any, {"anything": [1]}),
    ])
    def test_converts(self, value: Any, annotation: Any, expected: Any) -> None:
        result = Converter.convert(value, annotation)
        assert result == expected
        assert type(result) is type(expected)

    @pytest.mark.parametrize("value, annotation", [
        (True, int), ("1.5", int), ("1_000", int), (" 1", int), ("", int),
        (True, float), ("nan", float), ("inf", float), (float("inf"), float),
        ("maybe", bool), (2, bool),
        (5, str), (["a"], str),
        ("GREEN", Level), ("3", Level),
        ("NaN", decimal.Decimal),
        ("not-a-uuid", uuid.UUID),
        (datetime.datetime(2026, 1, 1), datetime.date),
        ("c", Literal["a", "b"]),
        ("1", List[int]), ([1, 2, 3], Tuple[int, int]),
        ([1], Dict[str, int]),
        (1, None),
    ])
    def test_refuses(self, value: Any, annotation: Any) -> None:
        with pytest.raises(ValidationError):
            Converter.convert(value, annotation)

    def test_dataclass_is_built_from_an_object(self) -> None:
        assert Converter.convert({"name": "a", "points": [{"x": "1"}, {"x": 2, "y": 3}]}, Shape) == Shape("a", [Point(1, 0), Point(2, 3)])

    def test_dataclass_issues_are_located(self) -> None:
        with pytest.raises(ValidationError) as caught:
            Converter.convert({"points": [{"x": "a"}, {}]}, Shape)
        assert caught.value.issues == [
            Issue(("name",), "Field required", "missing"),
            Issue(("points", 0, "x"), "Input should be a valid integer", "int_parsing"),
            Issue(("points", 1, "x"), "Field required", "missing"),
        ]

    def test_unknown_class_takes_its_instances(self) -> None:
        class Thing:
            pass

        thing = Thing()
        assert Converter.convert(thing, Thing) is thing
        with pytest.raises(ValidationError):
            Converter.convert("thing", Thing)

class TestEncoder:
    def test_encodes(self) -> None:
        value = {
            "point": Point(1, 2),
            "level": Level.HIGH,
            "id": uuid.UUID("12345678-1234-5678-1234-567812345678"),
            "when": datetime.date(2026, 12, 5),
            "amount": decimal.Decimal("1.50"),
            "set": frozenset({1}),
            "tuple": (1, "a"),
            "bytes": b"hi",
            1: "int key",
            None: "none key",
            "nan": float("nan"),
        }
        assert Encoder.encodable(value) == {
            "point": {"x": 1, "y": 2},
            "level": 2,
            "id": "12345678-1234-5678-1234-567812345678",
            "when": "2026-12-05",
            "amount": "1.50",
            "set": [1],
            "tuple": [1, "a"],
            "bytes": "hi",
            "1": "int key",
            "null": "none key",
            "nan": None,
        }

    def test_dumps_is_compact_json(self) -> None:
        # RFC 8259 §8.1: JSON text is UTF-8.
        assert Encoder.dumps({"a": ["é", 1]}) == '{"a":["é",1]}'

    def test_refuses_what_has_no_json_form(self) -> None:
        with pytest.raises(TypeError):
            Encoder.encodable(object())
        with pytest.raises(TypeError):
            Encoder.encodable({(1, 2): "tuple key"})
