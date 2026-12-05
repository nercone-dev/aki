import asyncio
import copy
import os
from types import TracebackType
from typing import Dict, List, Optional, Sequence, Tuple, Type, Union

import soyokaze
from soyokaze import Port, PortKind, ServerConfig, ServerHandle

from .bind import Bind

class BindError(Exception):
    """A bind could not be listened on: the address is in use, not this
    machine's, or not permitted. The cause is the error Soyokaze or the
    operating system raised."""

class Serving:
    """A handler served on any number of binds, as one thing to close.

    Soyokaze binds every TCP and QUIC port of one server to the one address
    its configuration names, so binds on several hosts take one
    :class:`soyokaze.Server` each, made from copies of the configuration
    that differ only in the address. Unix domain sockets have no address and
    are served by the first of them.

    Has the reading side of :class:`soyokaze.ServerHandle` (:attr:`port`,
    :meth:`ports`, :meth:`addresses`) across every server, and the binds as
    they were resolved (:attr:`binds`, :meth:`bound`). Usable as an async context manager,
    which closes it on the way out.

    A Unix domain socket file that :meth:`start` created is removed by
    :meth:`close`, unless another socket has been bound at the path since:
    Soyokaze leaves the file behind, and a stale file in a directory like
    ``/run`` is clutter that misleads whoever looks.
    """

    def __init__(self, groups: List[List[Bind]], servers: List[soyokaze.Server], handles: List[ServerHandle], sockets: Dict[str, Tuple[int, int]]) -> None:
        self.groups: List[List[Bind]] = groups
        """The binds of each server, in the order of :attr:`servers`."""
        self.servers: List[soyokaze.Server] = servers
        self.handles: List[ServerHandle] = handles
        self.sockets: Dict[str, Tuple[int, int]] = sockets
        """The socket files created, by absolute path, with the device and
        inode they were created as."""

    @classmethod
    def plan(cls, binds: Sequence[Union[Bind, Port, str]], config: Optional[ServerConfig]) -> List[Tuple[ServerConfig, List[Bind]]]:
        """The servers ``binds`` take: a configuration and the binds it serves.

        Raises :class:`ValueError` for no binds, and for one place named twice:
        with ``SO_REUSEPORT`` on, binding it twice would succeed and split
        the connections between two listeners without a word.
        """
        base = config if config is not None else ServerConfig()
        resolved = [Bind.of(bind).resolved(base.address) for bind in binds]
        if not resolved:
            raise ValueError("there is nowhere to listen")
        for index, bind in enumerate(resolved):
            for earlier in resolved[:index]:
                if bind.same_place(earlier, base.address):
                    raise ValueError(f"{bind} is named twice")
        groups: Dict[Optional[str], List[Bind]] = {}
        sockets: List[Bind] = []
        for bind in resolved:
            if bind.kind == PortKind.UDS:
                sockets.append(bind)
            else:
                groups.setdefault(bind.host, []).append(bind)
        if not groups:
            groups[base.address] = []
        first = next(iter(groups))
        groups[first].extend(sockets)
        plan: List[Tuple[ServerConfig, List[Bind]]] = []
        for host, members in groups.items():
            made = copy.copy(base)
            made.address = host
            plan.append((made, members))
        return plan

    @classmethod
    async def start(cls, handler: soyokaze.Handler, binds: Sequence[Union[Bind, Port, str]], config: Optional[ServerConfig] = None) -> "Serving":
        """Starts serving ``handler`` on every bind; see :meth:`plan`.

        ``config`` applies to every server; its ``address`` is what a bind
        without a host (and a plain :class:`soyokaze.Port`) listens on.
        When any bind fails, the servers already started are closed before
        :class:`BindError` is raised, so nothing is left listening.
        """
        plan = cls.plan(binds, config)
        serving = cls([], [], [], {})
        try:
            for made, members in plan:
                try:
                    server = soyokaze.Server(made)
                    handle = await server.serve(handler, [bind.to_port() for bind in members])
                except (soyokaze.Error, OSError) as error:
                    listed = ", ".join(str(bind) for bind in members)
                    raise BindError(f"cannot listen on {listed}: {error}") from error
                serving.servers.append(server)
                serving.handles.append(handle)
                serving.groups.append(members)
                for bind in members:
                    if bind.kind == PortKind.UDS:
                        path = os.path.abspath(bind.path or "")
                        status = os.stat(path)
                        serving.sockets[path] = (status.st_dev, status.st_ino)
        except BaseException as error:
            try:
                await serving.close(None)
            except Exception as closing:
                # The failure to start is the one to report.
                error.__context__ = closing
            raise
        return serving

    @property
    def binds(self) -> List[Bind]:
        """Every bind served, with its host resolved."""
        return [bind for members in self.groups for bind in members]

    async def __aenter__(self) -> "Serving":
        return self

    async def __aexit__(self, kind: Optional[Type[BaseException]], value: Optional[BaseException], traceback: Optional[TracebackType]) -> bool:
        await self.close(None)
        return False

    @property
    def port(self) -> int:
        """The port the first TCP or QUIC bind actually bound, as
        :attr:`soyokaze.ServerHandle.port`: how to learn a port the kernel
        chose for zero. Zero when there is none."""
        ports = self.ports()
        return ports[0] if ports else 0

    def ports(self) -> List[int]:
        """The port of every bound address, server by server."""
        return [port for handle in self.handles for port in handle.ports()]

    def addresses(self) -> List[str]:
        """Every address bound, as text (Unix domain sockets are not
        addresses; see :attr:`binds`)."""
        return [address for handle in self.handles for address in handle.addresses()]

    def bound(self) -> List[Bind]:
        """:attr:`binds` with the ports actually bound: a port of zero is
        replaced with the one the kernel chose."""
        bound: List[Bind] = []
        for handle, members in zip(self.handles, self.groups):
            ports = iter(handle.ports())
            for bind in members:
                if bind.kind == PortKind.UDS:
                    bound.append(bind)
                else:
                    # Soyokaze reports the addresses in the order the ports were given.
                    bound.append(Bind(bind.kind, port=next(ports, bind.port), host=bind.host))
        return bound

    def reload(self, identity: Optional[soyokaze.Identity] = None, server_names: Sequence[Tuple[str, soyokaze.Identity]] = ()) -> None:
        """Replaces the TLS identities on every server, as
        :meth:`soyokaze.Server.reload` does for one."""
        for server in self.servers:
            server.reload(identity, server_names)

    async def close(self, timeout: Optional[float]) -> None:
        """Closes every server at once, as :meth:`soyokaze.ServerHandle.close`
        does one, then removes the socket files :meth:`start` created.

        The first failure is raised once every server has been closed.
        """
        handles, self.handles = self.handles, []
        results = await asyncio.gather(*(handle.close(timeout) for handle in handles), return_exceptions=True)
        failures: List[BaseException] = [result for result in results if isinstance(result, BaseException)]
        sockets, self.sockets = self.sockets, {}
        for path, identity in sockets.items():
            try:
                status = os.stat(path)
                # Bound again since (by a new process taking over): theirs now.
                if (status.st_dev, status.st_ino) == identity:
                    os.unlink(path)
            except FileNotFoundError:
                continue
            except OSError as error:
                # One file that cannot be removed does not keep the others.
                failures.append(error)
        if failures:
            raise failures[0]
