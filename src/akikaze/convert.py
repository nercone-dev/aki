import collections.abc
import dataclasses
import datetime
import decimal
import enum
import inspect
import json
import math
import re
import threading
import types
import typing
import uuid
from typing import Any, ClassVar, Dict, FrozenSet, List, Mapping, Pattern, Tuple

from .exceptions import Issue, ValidationError

class Converter:
    """Converts a value to the type an annotation names, or says why not.

    Takes both text (a query parameter, a header field) and what
    :func:`json.loads` gives, so ``"5"`` and ``5`` both become the ``int``
    ``5``. Understands ``str``, ``int``, ``float``, ``bool``, ``bytes``,
    ``decimal.Decimal``, ``uuid.UUID``, the ``datetime`` types, ``Enum``
    subclasses, ``None``, ``Any``, ``Optional``, ``Union``, ``Literal``,
    ``Annotated``, lists, tuples, sets, dicts and dataclasses, nested in any
    way. A value of any other class is taken when it is an instance of it.

    Raises :class:`ValidationError` with an issue for every place the value
    does not fit, located inside the value (``("items", 2, "price")``).
    """

    TRUE: ClassVar[FrozenSet[str]] = frozenset({"true", "1", "yes", "on"})
    FALSE: ClassVar[FrozenSet[str]] = frozenset({"false", "0", "no", "off"})
    INTEGER: ClassVar[Pattern[str]] = re.compile(r"[+-]?[0-9]+")
    FLOAT: ClassVar[Pattern[str]] = re.compile(r"[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]+)?")
    SEQUENCES: ClassVar[Tuple[Any, ...]] = (list, tuple, set, frozenset, collections.abc.Sequence, collections.abc.MutableSequence, collections.abc.Set, collections.abc.MutableSet)
    MAPPINGS: ClassVar[Tuple[Any, ...]] = (dict, collections.abc.Mapping, collections.abc.MutableMapping)

    hints: ClassVar[Dict[type, Dict[str, Any]]] = {}
    """The resolved field annotations of each dataclass seen, keyed by class."""
    hints_lock: ClassVar[threading.Lock] = threading.Lock()

    @classmethod
    def convert(cls, value: Any, annotation: Any) -> Any:
        # Any: this converts any value to any type an annotation can name.
        if annotation is Any or annotation is object or annotation is inspect.Parameter.empty:
            return value
        if isinstance(annotation, typing.NewType):
            return cls.convert(value, annotation.__supertype__)
        origin = typing.get_origin(annotation)
        if origin is tuple and annotation is not typing.Tuple and not typing.get_args(annotation):
            # Tuple[()]: the empty tuple, which get_args cannot tell from a bare Tuple.
            return cls.sequence(value, tuple, ((),))
        if origin is typing.Annotated:
            return cls.convert(value, typing.get_args(annotation)[0])
        if origin is typing.Union or origin is types.UnionType:
            return cls.union(value, typing.get_args(annotation))
        if origin is typing.Literal:
            return cls.literal(value, typing.get_args(annotation))
        if origin in cls.SEQUENCES:
            return cls.sequence(value, origin, typing.get_args(annotation))
        if origin in cls.MAPPINGS:
            return cls.mapping(value, typing.get_args(annotation))
        if annotation in cls.SEQUENCES:
            return cls.sequence(value, annotation, ())
        if annotation in cls.MAPPINGS:
            return cls.mapping(value, ())
        if annotation is None or annotation is type(None):
            if value is None:
                return None
            raise ValidationError.single("Input should be None", "none_required")
        if not isinstance(annotation, type):
            raise TypeError(f"cannot convert to {annotation!r}")
        return cls.scalar(value, annotation)

    @classmethod
    def scalar(cls, value: Any, annotation: type) -> Any:
        # Any: see convert.
        if annotation is bool:
            return cls.boolean(value)
        if issubclass(annotation, enum.Enum):
            return cls.enumeration(value, annotation)
        if annotation is int:
            return cls.integer(value)
        if annotation is float:
            return cls.real(value)
        if annotation is str:
            if isinstance(value, str):
                return value
            raise ValidationError.single("Input should be a valid string", "string_type")
        if annotation is bytes:
            if isinstance(value, bytes):
                return value
            if isinstance(value, str):
                return value.encode("utf-8")
            raise ValidationError.single("Input should be a valid bytes", "bytes_type")
        if annotation is decimal.Decimal:
            return cls.decimal(value)
        if annotation is uuid.UUID:
            return cls.parsed(value, uuid.UUID, uuid.UUID, "Input should be a valid UUID", "uuid_parsing")
        if annotation is datetime.datetime:
            return cls.parsed(value, datetime.datetime, datetime.datetime.fromisoformat, "Input should be a valid datetime", "datetime_parsing")
        if annotation is datetime.date:
            return cls.parsed(value, datetime.date, datetime.date.fromisoformat, "Input should be a valid date", "date_parsing")
        if annotation is datetime.time:
            return cls.parsed(value, datetime.time, datetime.time.fromisoformat, "Input should be a valid time", "time_parsing")
        if dataclasses.is_dataclass(annotation):
            return cls.dataclass(value, annotation)
        if isinstance(value, annotation):
            return value
        raise ValidationError.single(f"Input should be an instance of {annotation.__name__}", "is_instance_of")

    @classmethod
    def boolean(cls, value: Any) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, int) and value in (0, 1):
            return bool(value)
        if isinstance(value, str):
            lowered = value.lower()
            if lowered in cls.TRUE:
                return True
            if lowered in cls.FALSE:
                return False
        raise ValidationError.single("Input should be a valid boolean", "bool_parsing")

    @classmethod
    def integer(cls, value: Any) -> int:
        if isinstance(value, bool):
            raise ValidationError.single("Input should be a valid integer", "int_type")
        if isinstance(value, int):
            return value
        if isinstance(value, float) and value.is_integer():
            return int(value)
        if isinstance(value, str) and cls.INTEGER.fullmatch(value):
            try:
                return int(value)
            except ValueError:
                # Past sys.get_int_max_str_digits().
                raise ValidationError.single("Input should be a valid integer with fewer digits", "int_parsing_size") from None
        raise ValidationError.single("Input should be a valid integer", "int_parsing")

    @classmethod
    def real(cls, value: Any) -> float:
        if isinstance(value, bool):
            raise ValidationError.single("Input should be a valid number", "float_type")
        if not (isinstance(value, (int, float)) or (isinstance(value, str) and cls.FLOAT.fullmatch(value))):
            raise ValidationError.single("Input should be a valid number", "float_parsing")
        try:
            number = float(value)
        except OverflowError:
            raise ValidationError.single("Input should be a finite number", "finite_number") from None
        if not math.isfinite(number):
            raise ValidationError.single("Input should be a finite number", "finite_number")
        return number

    @classmethod
    def decimal(cls, value: Any) -> decimal.Decimal:
        if isinstance(value, decimal.Decimal):
            result = value
        elif isinstance(value, bool):
            raise ValidationError.single("Input should be a valid decimal", "decimal_type")
        elif isinstance(value, (int, float)):
            result = decimal.Decimal(str(value))
        elif isinstance(value, str) and cls.FLOAT.fullmatch(value):
            result = decimal.Decimal(value)
        else:
            raise ValidationError.single("Input should be a valid decimal", "decimal_parsing")
        if not result.is_finite():
            raise ValidationError.single("Input should be a finite number", "finite_number")
        return result

    @classmethod
    def parsed(cls, value: Any, kind: type, parse: Any, message: str, issue: str) -> Any:
        # Any: parse is a constructor or a fromisoformat, and gives a kind.
        if isinstance(value, kind) and (kind is not datetime.date or not isinstance(value, datetime.datetime)):
            return value
        if isinstance(value, str):
            try:
                return parse(value)
            except ValueError:
                pass
        raise ValidationError.single(message, issue)

    @classmethod
    def enumeration(cls, value: Any, annotation: type) -> Any:
        # Any: the member of the enumeration given.
        for member in annotation:
            if member is value or (type(member.value) is type(value) and member.value == value):
                return member
        if isinstance(value, str):
            for member in annotation:
                if not isinstance(member.value, bool) and isinstance(member.value, (int, float, str)) and str(member.value) == value:
                    return member
        expected = ", ".join(repr(member.value) for member in annotation)
        raise ValidationError.single(f"Input should be {expected}", "enum")

    @classmethod
    def union(cls, value: Any, choices: Tuple[Any, ...]) -> Any:
        # Any: see convert.
        if value is None and type(None) in choices:
            return None
        issues: List[Issue] = []
        for choice in choices:
            if choice is type(None):
                continue
            try:
                return cls.convert(value, choice)
            except ValidationError as error:
                issues.extend(error.issues)
        raise ValidationError(issues)

    @classmethod
    def literal(cls, value: Any, choices: Tuple[Any, ...]) -> Any:
        # Any: one of the literal's own values.
        for choice in choices:
            if type(choice) is type(value) and choice == value:
                return choice
        if isinstance(value, str):
            for choice in choices:
                if not isinstance(choice, str) and choice is not None:
                    try:
                        if cls.convert(value, type(choice)) == choice:
                            return choice
                    except ValidationError:
                        pass
        expected = ", ".join(repr(choice) for choice in choices)
        raise ValidationError.single(f"Input should be {expected}", "literal_error")

    @classmethod
    def sequence(cls, value: Any, origin: Any, arguments: Tuple[Any, ...]) -> Any:
        # Any: a list, tuple, set or frozenset of converted items.
        if not isinstance(value, (list, tuple)):
            raise ValidationError.single("Input should be a valid list", "list_type")
        if origin is tuple and arguments and not (len(arguments) == 2 and arguments[1] is Ellipsis):
            if arguments == ((),):
                arguments = ()
            if len(value) != len(arguments):
                raise ValidationError.single(f"Tuple should have {len(arguments)} items", "tuple_length")
            annotations = list(arguments)
        else:
            item = arguments[0] if arguments else Any
            annotations = [item] * len(value)
        items: List[Any] = []
        issues: List[Issue] = []
        for index, (element, annotation) in enumerate(zip(value, annotations)):
            try:
                items.append(cls.convert(element, annotation))
            except ValidationError as error:
                issues.extend(issue.prefixed(index) for issue in error.issues)
        if issues:
            raise ValidationError(issues)
        if origin in (set, collections.abc.Set, collections.abc.MutableSet):
            return cls.hashed(items, set)
        if origin is frozenset:
            return cls.hashed(items, frozenset)
        if origin is tuple:
            return tuple(items)
        return items

    @classmethod
    def hashed(cls, items: List[Any], kind: type) -> Any:
        try:
            return kind(items)
        except TypeError:
            raise ValidationError.single("Set items should be hashable", "set_type") from None

    @classmethod
    def mapping(cls, value: Any, arguments: Tuple[Any, ...]) -> Dict[Any, Any]:
        # Any: keys and values of the types the annotation names.
        if not isinstance(value, Mapping):
            raise ValidationError.single("Input should be a valid dictionary", "dict_type")
        key_type, value_type = arguments if len(arguments) == 2 else (Any, Any)
        result: Dict[Any, Any] = {}
        issues: List[Issue] = []
        for key, item in value.items():
            try:
                converted = cls.convert(key, key_type)
            except ValidationError as error:
                issues.extend(issue.prefixed(str(key)) for issue in error.issues)
                continue
            try:
                result[converted] = cls.convert(item, value_type)
            except ValidationError as error:
                issues.extend(issue.prefixed(str(key)) for issue in error.issues)
        if issues:
            raise ValidationError(issues)
        return result

    @classmethod
    def dataclass(cls, value: Any, annotation: type) -> Any:
        # Any: an instance of the dataclass.
        if isinstance(value, annotation):
            return value
        if not isinstance(value, Mapping):
            raise ValidationError.single(f"Input should be an object of {annotation.__name__}", "model_type")
        hints = cls.field_hints(annotation)
        arguments: Dict[str, Any] = {}
        issues: List[Issue] = []
        for field in dataclasses.fields(annotation):
            if not field.init:
                continue
            if field.name not in value:
                if field.default is dataclasses.MISSING and field.default_factory is dataclasses.MISSING:
                    issues.append(Issue((field.name,), "Field required", "missing"))
                continue
            try:
                arguments[field.name] = cls.convert(value[field.name], hints.get(field.name, Any))
            except ValidationError as error:
                issues.extend(issue.prefixed(field.name) for issue in error.issues)
        if issues:
            raise ValidationError(issues)
        try:
            return annotation(**arguments)
        except (TypeError, ValueError) as error:
            raise ValidationError.single(str(error), "value_error") from None

    @classmethod
    def check(cls, annotation: Any) -> None:
        """Raises :class:`TypeError` when :meth:`convert` cannot convert to
        ``annotation``, so a mistake is found when an endpoint is defined
        rather than on a request. Dataclass fields are checked when converted."""
        if annotation is Any or annotation is object or annotation is inspect.Parameter.empty or annotation is None:
            return
        if isinstance(annotation, typing.NewType):
            cls.check(annotation.__supertype__)
            return
        origin = typing.get_origin(annotation)
        if origin is typing.Annotated:
            cls.check(typing.get_args(annotation)[0])
            return
        if origin is typing.Literal:
            return
        if origin is typing.Union or origin is types.UnionType or origin in cls.SEQUENCES or origin in cls.MAPPINGS:
            for argument in typing.get_args(annotation):
                if argument is not Ellipsis and argument != ():
                    cls.check(argument)
            return
        if origin is None and isinstance(annotation, type):
            return
        raise TypeError(f"cannot convert to {annotation!r}")

    @classmethod
    def field_hints(cls, annotation: type) -> Dict[str, Any]:
        """The resolved annotations of a dataclass's fields, worked out once."""
        hints = cls.hints.get(annotation)
        if hints is None:
            hints = typing.get_type_hints(annotation, include_extras=True)
            with cls.hints_lock:
                cls.hints[annotation] = hints
        return hints

class Encoder:
    """Turns a value into what :func:`json.dumps` takes.

    Dataclasses become objects of their fields; enumerations their values;
    ``UUID`` and ``Decimal`` text; the ``datetime`` types ISO 8601 text;
    ``bytes`` that are UTF-8 text; lists, tuples and sets arrays; mapping
    keys text. A float that is not finite becomes ``None``, since JSON has
    no such number. Raises :class:`TypeError` for anything else, including
    ``bytes`` that are not UTF-8 and iterators, which would be used up.
    """

    @classmethod
    def encodable(cls, value: Any) -> Any:
        # Any: JSON-compatible values nest arbitrarily.
        if value is None or isinstance(value, (str, bool, int)):
            return value
        if isinstance(value, float):
            return value if math.isfinite(value) else None
        if isinstance(value, enum.Enum):
            return cls.encodable(value.value)
        if isinstance(value, (uuid.UUID, decimal.Decimal)):
            return str(value)
        if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
            return value.isoformat()
        if isinstance(value, (bytes, bytearray, memoryview)):
            try:
                return bytes(value).decode("utf-8")
            except UnicodeDecodeError:
                raise TypeError("bytes that are not UTF-8 cannot be encoded as JSON") from None
        if dataclasses.is_dataclass(value) and not isinstance(value, type):
            return {field.name: cls.encodable(getattr(value, field.name)) for field in dataclasses.fields(value)}
        if isinstance(value, Mapping):
            return {cls.key(key): cls.encodable(item) for key, item in value.items()}
        if isinstance(value, (list, tuple, set, frozenset)):
            return [cls.encodable(item) for item in value]
        raise TypeError(f"{type(value).__name__} cannot be encoded as JSON")

    @classmethod
    def key(cls, key: Any) -> str:
        encoded = cls.encodable(key)
        if isinstance(encoded, str):
            return encoded
        if encoded is None or isinstance(encoded, (bool, int, float)):
            return json.dumps(encoded)
        raise TypeError(f"{type(key).__name__} cannot be a JSON object key")

    @classmethod
    def dumps(cls, value: Any) -> str:
        """``value`` as compact JSON text."""
        return json.dumps(cls.encodable(value), ensure_ascii=False, separators=(",", ":"), allow_nan=False)
