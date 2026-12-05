import urllib.parse
from typing import ClassVar, Dict, List, Optional, Tuple

Segments = Tuple[str, ...]

class PathPattern:
    """A path template such as ``/items/{item_id}`` or ``/files/{rest:path}``.

    A template is split at ``/`` into segments. A segment is either text
    matched exactly or one parameter, ``{name}``, matching any one segment.
    The last segment may instead be ``{name:path}``, which matches the rest
    of the path, ``/`` included, and may be empty. Text and parameters cannot
    share a segment, so what a template matches is clear from reading it.

    Paths are matched segment by segment after each segment is
    percent-decoded, so ``%2F`` inside a segment is part of a parameter's
    value rather than a separator.
    """

    PATH: ClassVar[str] = "path"
    """The converter that makes the last parameter take the rest of the path."""

    def __init__(self, template: str) -> None:
        if not template.startswith("/"):
            raise ValueError(f"a path template starts with '/': {template!r}")
        parts = template[1:].split("/")
        segments: List[Optional[str]] = []
        names: List[str] = []
        tail: Optional[str] = None
        for index, part in enumerate(parts):
            if not (part.startswith("{") and part.endswith("}")):
                if "{" in part or "}" in part:
                    raise ValueError(f"a parameter takes a whole segment: {template!r}")
                segments.append(urllib.parse.unquote(part, errors="strict"))
                continue
            name, separator, converter = part[1:-1].partition(":")
            if not name.isidentifier():
                raise ValueError(f"a parameter name is an identifier: {part!r} in {template!r}")
            if name in names:
                raise ValueError(f"the parameter {name!r} appears twice in {template!r}")
            if separator:
                if converter != PathPattern.PATH:
                    raise ValueError(f"the only converter is ':path', not {converter!r} in {template!r}")
                if index != len(parts) - 1:
                    raise ValueError(f"a ':path' parameter is the last segment: {template!r}")
                tail = name
            else:
                segments.append(None)
            names.append(name)
        self.template: str = template
        self.segments: Tuple[Optional[str], ...] = tuple(segments)
        """Each segment before the tail: its text, or ``None`` for a parameter."""
        self.names: Tuple[str, ...] = tuple(names)
        self.tail: Optional[str] = tail

    def is_static(self) -> bool:
        """Whether the template has no parameters."""
        return not self.names

    def key(self) -> Segments:
        """The segments a static template matches."""
        if not self.is_static():
            raise ValueError(f"{self.template!r} has parameters")
        return tuple(segment for segment in self.segments if segment is not None)

    DOTS: ClassVar[Tuple[str, ...]] = (".", "..")

    @classmethod
    def split(cls, path: str) -> Optional[Segments]:
        """``path`` as percent-decoded segments, or ``None`` when it does not
        start with ``/``, a segment does not decode to UTF-8, or a segment is
        or holds a dot segment (``.`` or ``..``, also behind an encoded
        ``/``).

        Dot segments are refused rather than resolved: RFC 3986 §5.2.4
        removes them from references, so a client never needs to send one,
        and a ``{name:path}`` value holding ``..`` would reach outside the
        directory an application may join it to.
        """
        if not path.startswith("/"):
            return None
        segments: List[str] = []
        for part in path[1:].split("/"):
            if "%" in part:
                try:
                    part = urllib.parse.unquote_to_bytes(part).decode("utf-8")
                except UnicodeDecodeError:
                    return None
                if any(piece in cls.DOTS for piece in part.split("/")):
                    return None
            elif part in cls.DOTS:
                return None
            segments.append(part)
        return tuple(segments)

    def match(self, segments: Segments) -> Optional[Dict[str, str]]:
        """The parameters' values when ``segments`` fits the template."""
        count = len(self.segments)
        if self.tail is None:
            if len(segments) != count:
                return None
        elif len(segments) <= count:
            return None
        values: Dict[str, str] = {}
        names = iter(self.names)
        for expected, actual in zip(self.segments, segments):
            if expected is None:
                if not actual:
                    return None
                values[next(names)] = actual
            elif expected != actual:
                return None
        if self.tail is not None:
            values[self.tail] = "/".join(segments[count:])
        return values

    def __repr__(self) -> str:
        return f"PathPattern({self.template!r})"
