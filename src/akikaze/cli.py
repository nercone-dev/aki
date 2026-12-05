import argparse
import asyncio
import importlib
import os
import sys
import signal
from typing import List, Optional, Tuple

import soyokaze
from modern import Logger
from soyokaze import EventKind, PortKind, ServerConfig, ServerEvent
from soyokaze.forwarded import TrustedProxies

from .app import Akikaze
from .bind import Bind, Inherited
from .reload import Reloader, Watcher
from .serving import BindError, Serving
from .workers import Workers

class CLI:
    """The ``akikaze`` command: serves an application named ``module:attribute``."""

    HOST: str = "127.0.0.1"
    PORT: int = 8000

    @classmethod
    def parser(cls) -> argparse.ArgumentParser:
        parser = argparse.ArgumentParser(prog="akikaze", description="Serve an Akikaze application with Soyokaze.")
        parser.add_argument("app", help="the application as module:attribute (attribute defaults to 'app')")
        listen = parser.add_argument_group("where to listen", "With none of these, serves TCP on 127.0.0.1:8000. --host and --port add one TCP bind (and QUIC with --http3) to those --bind, --uds and --fd name.")
        listen.add_argument("--host", help=f"the address of the TCP bind (default: {cls.HOST}; '::' for every interface)")
        listen.add_argument("--port", type=int, help=f"the port of the TCP bind (default: {cls.PORT})")
        listen.add_argument("--http3", action="store_true", help="also serve HTTP/3 on the UDP port of --host and --port (needs --certificate)")
        listen.add_argument("--uds", action="append", default=[], metavar="PATH", help="listen on a Unix domain socket (repeatable)")
        listen.add_argument("--bind", "-b", action="append", default=[], metavar="BIND", help="listen on tcp://HOST:PORT, quic://HOST:PORT or unix:PATH; HOST:PORT is TCP, [ADDRESS]:PORT for IPv6 (repeatable)")
        listen.add_argument("--fd", action="append", default=[], type=Inherited.parse, metavar="KIND:FD", help="serve a socket inherited open on descriptor FD, of KIND tcp, unix or quic (repeatable)")
        listen.add_argument("--uds-mode", type=cls.mode, metavar="MODE", help="the file mode, in octal, Unix domain sockets are bound at (default: 660, the owner and its group)")
        tls = parser.add_argument_group("TLS")
        tls.add_argument("--certificate", help="a PEM certificate chain file, to serve over TLS")
        tls.add_argument("--key", help="the PEM private key file of --certificate")
        server = parser.add_argument_group("serving")
        server.add_argument("--shutdown-timeout", type=float, metavar="SECONDS", help="how long stopping lets requests finish before aborting them (default: 30; 0 waits as long as they take)")
        server.add_argument("--no-access-log", dest="access_log", action="store_false", help="do not log each request")
        server.add_argument("--no-server-header", dest="server_header", action="store_false", help="send no 'Server: Soyokaze' field where the application set no Server")
        server.add_argument("--workers", type=int, default=1, metavar="N", help="serve with N processes, which share the sockets (default: 1)")
        server.add_argument("--forwarded-allow-ips", metavar="LIST", help="the proxies whose X-Forwarded-For, -Proto and -Host are believed: addresses or networks separated by commas, 'unix' for a peer on a Unix domain socket, '*' for every peer (default: none)")
        server.add_argument("--ready-fd", type=int, metavar="FD", help="write one byte to this file descriptor, then close it, once listening")
        server.add_argument("--stop-fd", type=int, metavar="FD", help="stop (as on SIGTERM) when this file descriptor reaches end of file")
        reload = parser.add_argument_group("reloading", "With --reload, the application runs in a child process that is replaced whenever a watched file changes.")
        reload.add_argument("--reload", action="store_true", help="restart when files change (for development)")
        reload.add_argument("--no-reload", dest="reload", action="store_false", help="do not restart when files change (the default)")
        reload.add_argument("--reload-dir", action="append", default=[], metavar="DIR", help="a directory to watch (repeatable; default: the current directory)")
        reload.add_argument("--reload-include", action="append", default=[], metavar="PATTERN", help=f"a file name pattern to watch (repeatable; default: {' '.join(Watcher.INCLUDE)})")
        reload.add_argument("--reload-exclude", action="append", default=[], metavar="PATTERN", help=f"a file or directory name pattern to skip (repeatable; default: {' '.join(Watcher.EXCLUDE)})")
        reload.add_argument("--reload-interval", type=float, default=0.5, metavar="SECONDS", help="how often to look for changes (default: 0.5)")
        return parser

    @classmethod
    def mode(cls, text: str) -> int:
        """A file mode written in octal, as ``chmod`` takes it."""
        if not (text.isascii() and text) or any(digit not in "01234567" for digit in text):
            raise argparse.ArgumentTypeError(f"{text!r} is not an octal mode")
        mode = int(text, 8)
        if mode > 0o777:
            raise argparse.ArgumentTypeError(f"{text!r} is more than a file's permission bits (777)")
        return mode

    @classmethod
    def trusted_proxies(cls, text: str) -> TrustedProxies:
        """The proxies ``--forwarded-allow-ips`` names. Raises
        :class:`ValueError` for an entry that is not an address or network."""
        networks: List[str] = []
        unix = False
        for entry in (part.strip() for part in text.split(",")):
            if not entry:
                continue
            if entry == "*":
                networks.extend(["0.0.0.0/0", "::/0"])
                unix = True
            elif entry == "unix":
                unix = True
            else:
                networks.append(entry)
        try:
            return TrustedProxies(networks, unix=unix)
        except soyokaze.Error as error:
            raise ValueError(f"--forwarded-allow-ips {text!r}: {error}") from None

    @classmethod
    def binds(cls, arguments: argparse.Namespace) -> List[Bind]:
        """Where the arguments say to listen, beside the sockets ``--fd``
        hands over. Raises :class:`ValueError` for a bind that does not
        parse, or ``--http3`` without a TCP bind."""
        binds = [Bind.parse(text) for text in arguments.bind]
        binds.extend(Bind.UDS(path) for path in arguments.uds)
        shorthand = arguments.host is not None or arguments.port is not None or not (binds or arguments.fd)
        if shorthand:
            host = arguments.host if arguments.host is not None else cls.HOST
            port = arguments.port if arguments.port is not None else cls.PORT
            binds.append(Bind.TCP(port, host))
            if arguments.http3:
                binds.append(Bind.QUIC(port, host))
        elif arguments.http3:
            raise ValueError("--http3 serves the UDP port of --host and --port, which are not given; name quic://HOST:PORT with --bind instead")
        return binds

    @classmethod
    def check(cls, arguments: argparse.Namespace, binds: List[Bind]) -> None:
        """Raises :class:`ValueError` for arguments that do not go together."""
        if (arguments.certificate is None) != (arguments.key is None):
            raise ValueError("--certificate and --key go together")
        if arguments.certificate is None and any(bind.kind == PortKind.QUIC for bind in binds):
            raise ValueError("HTTP/3 (QUIC) needs --certificate and --key")
        if arguments.reload_interval <= 0:
            raise ValueError("--reload-interval is a positive number of seconds")
        if arguments.shutdown_timeout is not None and arguments.shutdown_timeout < 0:
            raise ValueError("--shutdown-timeout is zero or more seconds")
        for directory in arguments.reload_dir:
            if not os.path.isdir(directory):
                raise ValueError(f"--reload-dir {directory!r} is not a directory")
        if arguments.workers < 1:
            raise ValueError("--workers is one or more")
        if arguments.workers > 1:
            if arguments.reload:
                raise ValueError("--reload runs one server process, which it restarts; use --workers without it")
            if arguments.fd:
                raise ValueError("--fd hands sockets to one server process; --workers opens its own for every worker")
            if any(bind.kind == PortKind.QUIC for bind in binds):
                # Every packet of a QUIC connection has to reach the process
                # holding its state, which sharing one UDP socket between
                # processes does not do.
                raise ValueError("HTTP/3 (QUIC) is served by one process; drop --workers or the QUIC bind")
        if arguments.reload and arguments.fd:
            raise ValueError("--fd hands sockets to this process, which --reload does not serve from; use one or the other")
        if arguments.certificate is None and any(inherited.kind == PortKind.QUIC for inherited in arguments.fd):
            raise ValueError("HTTP/3 (QUIC) needs --certificate and --key")
        for option, descriptor in (("--ready-fd", arguments.ready_fd), ("--stop-fd", arguments.stop_fd)):
            if descriptor is None:
                continue
            if arguments.reload:
                raise ValueError(f"{option} belongs to the server process, which --reload restarts; use one or the other")
            if arguments.workers > 1:
                raise ValueError(f"{option} belongs to a server process, which --workers starts several of; use one or the other")
            try:
                os.fstat(descriptor)
            except OSError:
                raise ValueError(f"{option} {descriptor} is not an open file descriptor") from None
        for inherited in arguments.fd:
            inherited.bind()
        if arguments.forwarded_allow_ips is not None:
            cls.trusted_proxies(arguments.forwarded_allow_ips)
        if binds:
            Serving.plan(binds, None)

    @classmethod
    def load(cls, name: str) -> Akikaze:
        """The application ``module:attribute`` names, importable from the
        current directory."""
        module_name, _, attribute = name.partition(":")
        if not module_name:
            raise ValueError(f"no module in {name!r}")
        if os.getcwd() not in sys.path:
            sys.path.insert(0, os.getcwd())
        module = importlib.import_module(module_name)
        application = getattr(module, attribute or "app", None)
        if not isinstance(application, Akikaze):
            raise ValueError(f"{name!r} is not an Akikaze application")
        return application

    @classmethod
    def identity(cls, arguments: argparse.Namespace) -> Tuple[Optional[bytes], Optional[bytes]]:
        """The certificate chain and key files' contents, or ``None`` for
        no TLS. Raises :class:`OSError` for a file that cannot be read."""
        if arguments.certificate is None:
            return None, None
        with open(arguments.certificate, "rb") as file:
            certificate = file.read()
        with open(arguments.key, "rb") as file:
            key = file.read()
        return certificate, key

    @classmethod
    def config(cls, arguments: argparse.Namespace, identity: Tuple[Optional[bytes], Optional[bytes]], logger: Logger) -> ServerConfig:
        loop = asyncio.get_running_loop()

        def observe(event: ServerEvent) -> None:
            # Runs on Soyokaze's threads while the connection waits: hand the
            # line to the event loop rather than writing it here.
            if event.kind == EventKind.REQUEST_FINISHED:
                status = event.status_code if event.status_code is not None else "-"
                line = f'{event.client or "-"} "{event.method} {event.target}" {status} {event.duration * 1000:.1f}ms'
                loop.call_soon_threadsafe(logger.info, line)

        certificate, key = identity
        config = ServerConfig(certificate=certificate, key=key, shutdown_timeout=arguments.shutdown_timeout, observer=observe if arguments.access_log else None)
        if arguments.uds_mode is not None:
            config.uds_mode = arguments.uds_mode
        config.server_header = arguments.server_header
        return config

    @classmethod
    async def serve(cls, application: Akikaze, arguments: argparse.Namespace, binds: List[Bind], identity: Tuple[Optional[bytes], Optional[bytes]], logger: Logger) -> None:
        config = cls.config(arguments, identity, logger)
        tls = arguments.certificate is not None
        if arguments.stop_fd is not None:
            cls.stop_on_end_of_file(arguments.stop_fd)

        def ready(serving: Serving) -> None:
            if arguments.fd:
                # A worker of --workers, or a process a service manager
                # started: whoever opened the sockets says where they are.
                logger.info(f"Serving {', '.join(str(inherited) for inherited in arguments.fd)} in process {os.getpid()}")
            # The inherited sockets come after the binds (Serving.start).
            bound = serving.bound()
            for bind in bound[:len(bound) - len(arguments.fd)]:
                scheme = "https" if tls else "http"
                if bind.kind == PortKind.QUIC:
                    scheme = "https, HTTP/3"
                logger.info(f"Serving on {bind} ({scheme})")
            if arguments.ready_fd is not None:
                os.write(arguments.ready_fd, b"\n")
                os.close(arguments.ready_fd)

        await application.serve_until_signalled(binds, config, ready=ready, inherited=arguments.fd)

    @classmethod
    def stop_on_end_of_file(cls, descriptor: int) -> None:
        """Sends this process ``SIGTERM`` once ``descriptor`` reaches end of
        file: the reloader that holds its other end is gone."""
        loop = asyncio.get_running_loop()

        def readable() -> None:
            if not os.read(descriptor, 1):
                loop.remove_reader(descriptor)
                os.kill(os.getpid(), signal.SIGTERM)

        loop.add_reader(descriptor, readable)

    @classmethod
    def reloader(cls, arguments: argparse.Namespace, argv: List[str], binds: List[Bind], logger: Logger) -> Reloader:
        """The reloader that runs this command without ``--reload``."""
        watcher = Watcher(arguments.reload_dir or [os.getcwd()], include=arguments.reload_include or Watcher.INCLUDE, exclude=arguments.reload_exclude or Watcher.EXCLUDE)

        # The options come after the user's, so that --no-reload overrides
        # their --reload, but before a "--", after which nothing is an option.
        end = argv.index("--") if "--" in argv else len(argv)

        def command(ready: int, lifeline: int) -> List[str]:
            return [sys.executable, "-m", "akikaze", *argv[:end], "--no-reload", "--ready-fd", str(ready), "--stop-fd", str(lifeline), *argv[end:]]

        # A Unix domain socket is bound by one process at a time, so the old
        # process must let go of it before the new one can bind.
        overlap = not any(bind.kind == PortKind.UDS for bind in binds)
        return Reloader(command, watcher, interval=arguments.reload_interval, overlap=overlap, report=logger.info)

    @classmethod
    def worker_command(cls, arguments: argparse.Namespace, inherited: List[Inherited], ready: int, lifeline: int) -> List[str]:
        """The command one worker of ``--workers`` runs: this command for
        the sockets the workers share, with the options that shape serving
        and none that say where to listen."""
        command = [sys.executable, "-m", "akikaze", arguments.app]
        for socket in inherited:
            command.extend(["--fd", str(socket)])
        if arguments.certificate is not None:
            command.extend(["--certificate", arguments.certificate, "--key", arguments.key])
        if arguments.shutdown_timeout is not None:
            command.extend(["--shutdown-timeout", repr(arguments.shutdown_timeout)])
        if not arguments.access_log:
            command.append("--no-access-log")
        if not arguments.server_header:
            command.append("--no-server-header")
        if arguments.forwarded_allow_ips is not None:
            command.extend(["--forwarded-allow-ips", arguments.forwarded_allow_ips])
        command.extend(["--no-reload", "--ready-fd", str(ready), "--stop-fd", str(lifeline)])
        return command

    @classmethod
    def supervise(cls, arguments: argparse.Namespace, binds: List[Bind], logger: Logger) -> int:
        """Binds ``binds`` and serves them with ``--workers`` processes;
        the exit status is as :meth:`main` documents."""
        config = ServerConfig()
        if arguments.uds_mode is not None:
            config.uds_mode = arguments.uds_mode
        try:
            opened = Serving.open(binds, config)
        except BindError as error:
            logger.error(str(error))
            return Reloader.UNSERVABLE
        try:
            tls = arguments.certificate is not None
            for bind in opened.binds:
                logger.info(f"Serving on {bind} ({'https' if tls else 'http'}) with {arguments.workers} workers")
            inherited = opened.inherited()

            def command(ready: int, lifeline: int) -> List[str]:
                return cls.worker_command(arguments, inherited, ready, lifeline)

            return asyncio.run(Workers(command, arguments.workers, opened.descriptors(), report=logger.info).run())
        finally:
            opened.close()

    @classmethod
    def main(cls, argv: Optional[List[str]] = None) -> int:
        """Runs the command; the exit status is 0 when stopped by a signal,
        1 when the application cannot be imported, 2 for wrong arguments and
        :attr:`Reloader.UNSERVABLE` (3) when a bind fails."""
        given = list(sys.argv[1:] if argv is None else argv)
        arguments = cls.parser().parse_args(given)
        logger = Logger("Akikaze")
        try:
            binds = cls.binds(arguments)
            cls.check(arguments, binds)
            identity = cls.identity(arguments)
        except (ValueError, OSError) as error:
            logger.error(str(error))
            return 2
        for descriptor in (arguments.ready_fd, arguments.stop_fd):
            if descriptor is not None:
                # Kept from processes the application starts: one still
                # holding the ready pipe would keep a failed start unseen.
                os.set_inheritable(descriptor, False)
        if arguments.reload:
            directories = ", ".join(arguments.reload_dir or ["."])
            logger.info(f"Watching {directories} for changes")
            asyncio.run(cls.reloader(arguments, given, binds, logger).run())
            logger.info("Stopped")
            return 0
        if arguments.workers > 1:
            status = cls.supervise(arguments, binds, logger)
            logger.info("Stopped")
            return status
        try:
            application = cls.load(arguments.app)
        except (ImportError, ValueError) as error:
            # Anything else the module raises (a syntax error, say) keeps its
            # traceback, which is what finding it needs.
            logger.error(f"Cannot load {arguments.app!r}: {error}")
            return 1
        if arguments.forwarded_allow_ips is not None:
            application.trusted_proxies = cls.trusted_proxies(arguments.forwarded_allow_ips)
        try:
            asyncio.run(cls.serve(application, arguments, binds, identity, logger))
        except BindError as error:
            logger.error(str(error))
            return Reloader.UNSERVABLE
        logger.info("Stopped")
        return 0

def main(argv: Optional[List[str]] = None) -> int:
    return CLI.main(argv)

if __name__ == "__main__":
    sys.exit(main())
