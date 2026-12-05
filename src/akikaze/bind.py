import ipaddress
import os
import socket
from typing import Dict, Optional, Tuple, Union

from soyokaze import Port, PortKind, TransportKind
from soyokaze.api.server import RawSocket

class Bind:
    """Where a server listens: a transport and an address on it.

    A :class:`soyokaze.Port` names a transport and a port number; the
    address TCP and QUIC ports bind to is a :class:`soyokaze.ServerConfig`
    setting shared by every port of one server. A bind carries its own
    ``host``, so one application can listen on several addresses. ``host``
    is ``None`` for a bind that takes the configuration's address (as a
    plain :class:`soyokaze.Port` does), and always ``None`` for a Unix
    domain socket, which has a ``path`` instead.

    Written as text (:meth:`parse`, :meth:`__str__`)::

        tcp://127.0.0.1:8000    TCP (HTTP/1.1 and HTTP/2)
        127.0.0.1:8000          the same
        quic://[::]:8443        UDP carrying QUIC (HTTP/3)
        unix:/run/app.sock      a Unix domain socket (HTTP/1.1 and HTTP/2)
    """

    SCHEMES: Dict[str, PortKind] = {"tcp": PortKind.TCP, "quic": PortKind.QUIC}

    def __init__(self, kind: PortKind, *, port: int = 0, host: Optional[str] = None, path: Optional[str] = None) -> None:
        if kind == PortKind.UDS:
            if not path:
                raise ValueError("a Unix domain socket needs a path")
            if host is not None or port != 0:
                raise ValueError("a Unix domain socket has a path, not a host and port")
        else:
            if path is not None:
                raise ValueError(f"a {kind.name} bind has a host and port, not a path")
            if not isinstance(port, int) or isinstance(port, bool):
                raise TypeError(f"the port is an int, not {type(port).__name__}")
            if not 0 <= port <= 65535:
                raise ValueError(f"port {port} is not between 0 and 65535")
            if host is not None:
                host = Bind.address(host)
        self.kind: PortKind = kind
        self.port: int = port
        self.host: Optional[str] = host
        self.path: Optional[str] = path

    @classmethod
    def address(cls, host: str) -> str:
        """``host`` as an IP address in its usual text form (``::1`` for
        ``0:0:0:0:0:0:0:1``), so one address is always written one way.

        Raises :class:`ValueError` for anything else: Soyokaze binds IP
        addresses, not names, and refuses an IPv6 zone (``fe80::1%en0``).
        """
        if "%" in host:
            raise ValueError(f"{host!r}: an IPv6 zone is not supported")
        try:
            return str(ipaddress.ip_address(host))
        except ValueError:
            raise ValueError(f"{host!r} is not an IP address (names such as localhost are not resolved)") from None

    @classmethod
    def TCP(cls, port: int, host: Optional[str] = None) -> "Bind":
        """A TCP port, on ``host`` or the configuration's address."""
        return cls(PortKind.TCP, port=port, host=host)

    @classmethod
    def QUIC(cls, port: int, host: Optional[str] = None) -> "Bind":
        """A UDP port carrying QUIC, on ``host`` or the configuration's address."""
        return cls(PortKind.QUIC, port=port, host=host)

    @classmethod
    def UDS(cls, path: Union[str, "os.PathLike[str]"]) -> "Bind":
        """A Unix domain socket at ``path``."""
        return cls(PortKind.UDS, path=os.fspath(path))

    @classmethod
    def of(cls, value: Union["Bind", Port, str]) -> "Bind":
        """``value`` as a bind: a bind as it is, a :class:`soyokaze.Port`
        without a host, or text read by :meth:`parse`."""
        if isinstance(value, Bind):
            return value
        if isinstance(value, Port):
            if value.kind == PortKind.UDS:
                return cls.UDS(value.path or "")
            return cls(value.kind, port=value.number)
        if isinstance(value, str):
            return cls.parse(value)
        raise TypeError(f"{value!r} is not a Bind, a Port or text")

    @classmethod
    def parse(cls, text: str) -> "Bind":
        """The bind ``text`` names; see the class for the forms.

        Raises :class:`ValueError` for anything else. The host and the port
        are both required: a bind written down says where it listens.
        """
        if text.startswith("unix:"):
            path = text[len("unix:"):]
            if path.startswith("//"):
                # unix:///run/app.sock, the URL form of /run/app.sock.
                path = path[2:]
            return cls.UDS(path)
        scheme, separator, rest = text.partition("://")
        if not separator:
            scheme, rest = "tcp", text
        kind = cls.SCHEMES.get(scheme)
        if kind is None:
            raise ValueError(f"{text!r}: the scheme is tcp, quic or unix, not {scheme!r}")
        host, port = cls.split_address(text, rest)
        return cls(kind, port=port, host=host)

    @classmethod
    def split_address(cls, text: str, address: str) -> Tuple[str, int]:
        """The host and port of ``host:port`` or ``[IPv6]:port``."""
        if address.startswith("["):
            end = address.find("]")
            if end < 0 or address[end + 1:end + 2] != ":":
                raise ValueError(f"{text!r}: an IPv6 host is written [address]:port")
            host, number = address[1:end], address[end + 2:]
            if ":" not in host:
                raise ValueError(f"{text!r}: only an IPv6 host is written in brackets")
        else:
            host, separator, number = address.rpartition(":")
            if not separator:
                raise ValueError(f"{text!r}: no port; write host:port")
            if ":" in host:
                raise ValueError(f"{text!r}: an IPv6 host is written [address]:port")
        if not host:
            raise ValueError(f"{text!r}: no host; write host:port")
        # isdigit alone also takes other scripts' digits, which int() reads.
        if not (number.isascii() and number.isdigit()):
            raise ValueError(f"{text!r}: the port {number!r} is not a number")
        return host, int(number)

    def to_port(self) -> Port:
        """The :class:`soyokaze.Port` to serve this on (without the host)."""
        if self.kind == PortKind.UDS:
            return Port.UDS(self.path or "")
        return Port(self.kind, number=self.port)

    DEFAULT_HOST: str = "127.0.0.1"
    """The address Soyokaze binds TCP and QUIC ports to when the
    configuration names none."""

    def resolved(self, default_host: Optional[str]) -> "Bind":
        """This bind with its host filled in: ``default_host`` (the
        configuration's address) or else :attr:`DEFAULT_HOST`, for a TCP or
        QUIC bind that has none. Others are returned as they are."""
        if self.kind == PortKind.UDS or self.host is not None:
            return self
        return Bind(self.kind, port=self.port, host=default_host if default_host is not None else Bind.DEFAULT_HOST)

    def same_place(self, other: "Bind", default_host: Optional[str]) -> bool:
        """Whether binding both would bind one place twice: the same socket
        path, or the same transport, host and port. A port of zero is a
        fresh port each time, so never the same place."""
        if self.kind != other.kind:
            return False
        if self.kind == PortKind.UDS:
            return os.path.abspath(self.path or "") == os.path.abspath(other.path or "")
        here, there = self.resolved(default_host), other.resolved(default_host)
        return self.port != 0 and self.port == other.port and here.host == there.host

    def __str__(self) -> str:
        if self.kind == PortKind.UDS:
            # A path starting with // would read back as unix://path, which
            # parse takes for the URL form: write that form instead.
            prefix = "unix://" if (self.path or "").startswith("//") else "unix:"
            return f"{prefix}{self.path}"
        # A bind without a host is written with an empty one, which parse
        # refuses: resolved() says which address it stands for.
        host = self.host if self.host is not None else ""
        if ":" in host:
            host = f"[{host}]"
        return f"{self.kind.name.lower()}://{host}:{self.port}"

    def __repr__(self) -> str:
        return f"Bind({str(self)!r})"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Bind):
            return NotImplemented
        return (self.kind, self.port, self.host, self.path) == (other.kind, other.port, other.host, other.path)

    def __hash__(self) -> int:
        return hash((self.kind, self.port, self.host, self.path))

class Inherited:
    """A socket this process was handed open, by its descriptor: one a parent
    process bound and left to it (``akikaze --workers`` does this for each
    worker), or one a service manager opened.

    ``kind`` says what the socket is to carry, and it is checked rather than
    trusted when the socket is taken up (:meth:`bind`, :meth:`raw`). Written
    as text (:meth:`parse`, :meth:`__str__`)::

        tcp:3     a listening TCP socket on descriptor 3
        unix:4    a listening Unix domain socket on descriptor 4
        quic:5    a UDP socket, for QUIC, on descriptor 5
    """

    NAMES: Dict[str, PortKind] = {"tcp": PortKind.TCP, "unix": PortKind.UDS, "quic": PortKind.QUIC}

    def __init__(self, kind: PortKind, descriptor: int) -> None:
        if not isinstance(descriptor, int) or isinstance(descriptor, bool):
            raise TypeError(f"a descriptor is an int, not {type(descriptor).__name__}")
        if descriptor < 0:
            raise ValueError(f"{descriptor} is not a descriptor")
        self.kind: PortKind = PortKind(kind)
        self.descriptor: int = descriptor

    @classmethod
    def parse(cls, text: str) -> "Inherited":
        """The socket ``text`` names; see the class for the forms."""
        name, separator, number = text.partition(":")
        kind = cls.NAMES.get(name)
        if not separator or kind is None:
            raise ValueError(f"{text!r}: write tcp:FD, unix:FD or quic:FD")
        if not (number.isascii() and number.isdigit()):
            raise ValueError(f"{text!r}: the descriptor {number!r} is not a number")
        return cls(kind, int(number))

    def bind(self) -> Bind:
        """Where the socket is bound, read from the socket itself.

        Raises :class:`ValueError` when the descriptor is not a socket of
        the kind it was named as: a Unix one named ``tcp``, say.
        """
        try:
            probe = socket.socket(fileno=os.dup(self.descriptor))
        except OSError as error:
            raise ValueError(f"{self}: the descriptor is not an open socket ({error})") from None
        try:
            family, kind, address = probe.family, probe.type, probe.getsockname()
        finally:
            # Detached rather than closed: the duplicate is closed by hand,
            # which leaves the inherited descriptor as it was.
            os.close(probe.detach())
        stream = kind == socket.SOCK_STREAM
        if self.kind == PortKind.UDS and stream and family == socket.AF_UNIX:
            # The name the system reports: for a socket Soyokaze gave a mode,
            # the temporary one it was bound under before being linked into place.
            return Bind.UDS(address if isinstance(address, str) and address else f"<descriptor {self.descriptor}>")
        if self.kind == PortKind.TCP and stream and family in (socket.AF_INET, socket.AF_INET6):
            return Bind.TCP(address[1], address[0])
        if self.kind == PortKind.QUIC and kind == socket.SOCK_DGRAM and family in (socket.AF_INET, socket.AF_INET6):
            return Bind.QUIC(address[1], address[0])
        raise ValueError(f"{self}: the descriptor is not a {self.kind.name} socket")

    def raw(self) -> RawSocket:
        """The socket, taken up for a server to adopt; see
        :meth:`soyokaze.RawSocket.from_descriptor`, which checks it. The
        descriptor is duplicated, so this one stays open."""
        transport = TransportKind.QUIC if self.kind == PortKind.QUIC else TransportKind.STREAM
        return RawSocket.from_descriptor(transport, self.descriptor)

    def __str__(self) -> str:
        name = next(name for name, kind in Inherited.NAMES.items() if kind == self.kind)
        return f"{name}:{self.descriptor}"

    def __repr__(self) -> str:
        return f"Inherited({str(self)!r})"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Inherited):
            return NotImplemented
        return (self.kind, self.descriptor) == (other.kind, other.descriptor)

    def __hash__(self) -> int:
        return hash((self.kind, self.descriptor))
