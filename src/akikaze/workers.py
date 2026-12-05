import asyncio
import os
import signal
from typing import Callable, List, Optional, Sequence, Set, Tuple

from .reload import Command, Reloader

class Workers:
    """Runs several copies of a server command at once, each a process of its
    own, and replaces any that dies.

    Python runs one thread of Python at a time per process, so a process
    answers as many requests as one core lets its handlers; more processes
    answer more. The sockets are bound once, before any worker starts, and
    every worker inherits them (``pass_fds``) and accepts from them, so the
    kernel hands each connection to whichever worker is free. That is the
    only way several processes can serve one Unix domain socket, which
    cannot be bound twice, and it needs no ``SO_REUSEPORT``.

    ``command`` is called as :class:`Reloader` calls it, with a *ready*
    descriptor the process writes a byte to once it listens and a *lifeline*
    descriptor that reaches end of file when this process is gone, however
    it went, so the workers stop rather than go on serving with nobody to
    stop them. ``descriptors`` are the sockets every worker inherits.

    :meth:`run` starts every worker and waits for each to listen. A worker
    that exits before it listens stops the rest, and :meth:`run` returns its
    exit status: code that cannot start would fail the same way in every
    worker. A worker that exits after it listened is replaced; a
    replacement that exits before it listens is not tried again, so a
    failure that keeps recurring does not become a loop of restarts, and
    :meth:`run` returns ``1`` once no worker is left.

    The first ``SIGINT`` or ``SIGTERM`` sends every worker ``SIGTERM``,
    which lets each finish its requests and lifespan, and :meth:`run`
    returns ``0`` once they have exited; a second one kills them with
    ``SIGKILL``.
    """

    FAILED: int = 1
    """What :meth:`run` returns once every worker has died."""

    def __init__(self, command: Command, count: int, descriptors: Sequence[int], *, report: Callable[[str], None] = print) -> None:
        if count < 1:
            raise ValueError("there is at least one worker")
        self.command: Command = command
        self.count: int = count
        self.descriptors: Tuple[int, ...] = tuple(descriptors)
        self.report: Callable[[str], None] = report
        self.running: Set[asyncio.subprocess.Process] = set()
        """The workers started and not yet known to have exited."""
        self.stop_requested: asyncio.Event = asyncio.Event()
        self.killed: bool = False
        self.lifeline: Optional[Tuple[int, int]] = None
        """The lifeline pipe's read and write ends, while :meth:`run` runs."""

    async def run(self) -> int:
        """Serves with :attr:`count` workers until ``SIGINT`` or ``SIGTERM``;
        see the class for what is returned."""
        loop = asyncio.get_running_loop()
        numbers = (signal.SIGINT, signal.SIGTERM)
        for number in numbers:
            loop.add_signal_handler(number, self.signalled)
        self.lifeline = os.pipe()
        try:
            for _ in range(self.count):
                process, status = await self.start()
                if process is None:
                    return status if status is not None else 0
            self.report(f"{self.count} workers serving")
            return await self.supervise()
        finally:
            await asyncio.gather(*(self.stop(process) for process in list(self.running)))
            lifeline, self.lifeline = self.lifeline, None
            for descriptor in lifeline:
                os.close(descriptor)
            for number in numbers:
                loop.remove_signal_handler(number)

    async def supervise(self) -> int:
        """Replaces workers as they die, until a stop is requested (``0``)
        or none is left (:attr:`FAILED`)."""
        while not self.stop_requested.is_set():
            if not self.running:
                self.report("No worker is left")
                return Workers.FAILED
            waits = {asyncio.ensure_future(process.wait()): process for process in self.running}
            stop = asyncio.ensure_future(self.stop_requested.wait())
            try:
                done, _ = await asyncio.wait([stop, *waits], return_when=asyncio.FIRST_COMPLETED)
            finally:
                stop.cancel()
                for wait in waits:
                    wait.cancel()
            if self.stop_requested.is_set():
                break
            for wait in done:
                process = waits.get(wait)
                if process is None:
                    continue
                self.running.discard(process)
                self.report(f"Worker {process.pid} exited with {process.returncode}; starting another")
                replacement, _ = await self.start()
                if replacement is None and not self.stop_requested.is_set():
                    self.report("The new worker did not start; running with one fewer")
        return 0

    def signalled(self) -> None:
        if self.stop_requested.is_set():
            # Asked again while stopping: stop waiting for them.
            self.killed = True
            for process in self.running:
                Reloader.send(process, signal.SIGKILL)
            return
        self.stop_requested.set()

    async def start(self) -> Tuple[Optional[asyncio.subprocess.Process], Optional[int]]:
        """Starts one worker and waits until it listens: the process, or
        ``None`` and its exit status when it exits first (with no status
        when a stop was requested first, which stops it)."""
        if self.lifeline is None:
            raise RuntimeError("Workers start processes while they run")
        lifeline = self.lifeline[0]
        reading, writing = os.pipe()
        try:
            process = await asyncio.create_subprocess_exec(*self.command(writing, lifeline), pass_fds=(writing, lifeline, *self.descriptors))
        except BaseException:
            os.close(reading)
            raise
        finally:
            # The worker has its own copy; with ours closed, the pipe ends
            # (an empty read) as soon as the worker exits without writing.
            os.close(writing)
        self.running.add(process)
        try:
            ready = await self.ready(reading)
        finally:
            os.close(reading)
        if ready:
            return process, None
        if self.stop_requested.is_set():
            return None, None
        status = await process.wait()
        self.running.discard(process)
        self.report(f"A worker exited with {status} before it listened")
        return None, status

    async def ready(self, descriptor: int) -> bool:
        """Whether a byte arrives on ``descriptor`` before it ends or a stop
        is requested."""
        loop = asyncio.get_running_loop()
        arrived: "asyncio.Future[bool]" = loop.create_future()

        def readable() -> None:
            if not arrived.done():
                arrived.set_result(len(os.read(descriptor, 1)) == 1)

        loop.add_reader(descriptor, readable)
        stop = asyncio.ensure_future(self.stop_requested.wait())
        try:
            await asyncio.wait([arrived, stop], return_when=asyncio.FIRST_COMPLETED)
        finally:
            loop.remove_reader(descriptor)
            stop.cancel()
        return arrived.done() and arrived.result()

    async def stop(self, process: asyncio.subprocess.Process) -> None:
        """Asks ``process`` to stop (``SIGTERM``, or ``SIGKILL`` once a
        second signal asked for it) and waits for it to exit."""
        Reloader.send(process, signal.SIGKILL if self.killed else signal.SIGTERM)
        await process.wait()
        self.running.discard(process)

    def pids(self) -> List[int]:
        """The process IDs of the workers running."""
        return sorted(process.pid for process in self.running)
