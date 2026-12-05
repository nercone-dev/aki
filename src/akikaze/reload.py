import asyncio
import fnmatch
import importlib.machinery
import importlib.util
import os
import signal
import sys
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple

Stamp = Tuple[int, int, int]
"""What a file is compared by: modification time in nanoseconds, size and
inode. The inode catches an editor that saves by writing a new file and
renaming it over the old one within the same tick of the clock."""

class Watcher:
    """Finds the files that changed under some directories, by polling.

    Each :meth:`changes` walks the directories and compares every file whose
    name matches ``include`` with what the walk before it saw: one created,
    removed, or with a different :data:`Stamp` has changed. Directories and
    files whose names match ``exclude`` are skipped, and so is a directory
    holding ``pyvenv.cfg`` (a virtual environment, whose packages change only
    when installed into).

    Polling needs nothing beyond :mod:`os` and works on every platform and
    filesystem, network mounts included, which the kernel notification APIs
    (inotify, kqueue, FSEvents) do not all do; its cost is one ``stat`` per
    matching file per poll.
    """

    INCLUDE: Tuple[str, ...] = ("*.py",)
    EXCLUDE: Tuple[str, ...] = (".*", "__pycache__", "node_modules", "*.pyc", "*~")

    def __init__(self, directories: Sequence[str], *, include: Sequence[str] = INCLUDE, exclude: Sequence[str] = EXCLUDE) -> None:
        if not directories:
            raise ValueError("there is nothing to watch")
        self.directories: List[str] = [os.path.abspath(directory) for directory in directories]
        self.include: List[str] = list(include)
        self.exclude: List[str] = list(exclude)
        self.seen: Dict[str, Stamp] = self.scan()

    def excluded(self, name: str) -> bool:
        return any(fnmatch.fnmatch(name, pattern) for pattern in self.exclude)

    def included(self, name: str) -> bool:
        return any(fnmatch.fnmatch(name, pattern) for pattern in self.include) and not self.excluded(name)

    def scan(self) -> Dict[str, Stamp]:
        """Every watched file and its stamp, as it is now."""
        found: Dict[str, Stamp] = {}
        for directory in self.directories:
            for root, directories, files in os.walk(directory):
                directories[:] = [name for name in directories if not self.excluded(name) and not os.path.exists(os.path.join(root, name, "pyvenv.cfg"))]
                for name in files:
                    if not self.included(name):
                        continue
                    path = os.path.join(root, name)
                    try:
                        status = os.stat(path)
                    except OSError:
                        # Removed between listing and stat, or a dangling link.
                        continue
                    found[path] = (status.st_mtime_ns, status.st_size, status.st_ino)
        return found

    def changes(self) -> List[str]:
        """The files created, removed or changed since the last call (or
        since the watcher was made), sorted."""
        now = self.scan()
        changed = {path for path, stamp in now.items() if self.seen.get(path) != stamp}
        changed.update(path for path in self.seen if path not in now)
        self.seen = now
        return sorted(changed)

Command = Callable[[int, int], Sequence[str]]
"""What :class:`Reloader` runs: given the ready descriptor and the lifeline
descriptor, the program and its arguments."""

class Reloader:
    """Runs a server command, and runs it afresh whenever watched files change.

    ``command`` is called with two file descriptors the process inherits
    and returns the program and arguments to run (``akikaze`` takes them as
    ``--ready-fd`` and ``--stop-fd``):

    - the *ready* descriptor, the write end of a pipe: the process writes a
      byte to it once it listens. That is how a start is known to have
      worked, rather than guessed from time passing.
    - the *lifeline* descriptor, the read end of a pipe whose write end only
      the reloader holds: it reaches end of file when the reloader is gone,
      however it went (``SIGKILL`` included), and the process should then
      stop, rather than go on holding the ports with nobody to stop it.

    With ``overlap``, the new process is started while the old one still
    serves, and the old one is stopped only once the new one listens, so no
    connection is refused while restarting; and when the new code fails to
    start (a syntax error, say), the old process goes on serving. That needs
    both processes to bind the same ports at once, which ``SO_REUSEPORT``
    allows where Soyokaze sets it; a process that exits with
    :attr:`UNSERVABLE` before it listens could not bind, and from then on
    the old process is stopped first. Without ``overlap`` it always is: a
    Unix domain socket can be bound by one process at a time.

    Before a restart, the cached bytecode of every changed Python source is
    removed (:meth:`forget_bytecode`): Python trusts a ``.pyc`` whose
    recorded source modification time, in whole seconds, and size match, so
    an edit that keeps the size within the same second would otherwise
    start the old code.

    A process is stopped with ``SIGTERM`` and allowed to finish its
    requests and lifespan. The first ``SIGINT`` or ``SIGTERM`` to the
    reloader stops every process that way, one still starting included, and
    returns; a second one kills them with ``SIGKILL``.
    """

    UNSERVABLE: int = 3
    """The exit status of a command that could not listen (``akikaze``
    exits with it when a bind fails)."""

    def __init__(self, command: Command, watcher: Watcher, *, interval: float = 0.5, overlap: bool = True, report: Callable[[str], None] = print) -> None:
        if interval <= 0:
            raise ValueError("the interval is a positive number of seconds")
        self.command: Command = command
        self.watcher: Watcher = watcher
        self.interval: float = interval
        self.overlap: bool = overlap
        self.report: Callable[[str], None] = report
        self.current: Optional[asyncio.subprocess.Process] = None
        """The process serving."""
        self.starting: Optional[asyncio.subprocess.Process] = None
        """The process started but not yet listening."""
        self.stopping: Set[asyncio.subprocess.Process] = set()
        """Processes replaced, finishing their requests."""
        self.stop_requested: asyncio.Event = asyncio.Event()
        self.killed: bool = False
        self.tasks: Set["asyncio.Task[None]"] = set()
        """The background stops of :meth:`retire`, held so they are not
        collected while they run."""
        self.lifeline: Optional[Tuple[int, int]] = None
        """The lifeline pipe's read and write ends, while :meth:`run` runs."""

    def processes(self) -> List[asyncio.subprocess.Process]:
        """Every process started and not known to have been stopped."""
        return [process for process in [self.current, self.starting, *self.stopping] if process is not None]

    async def run(self) -> None:
        """Serves, restarting on changes, until ``SIGINT`` or ``SIGTERM``."""
        loop = asyncio.get_running_loop()
        numbers = (signal.SIGINT, signal.SIGTERM)
        for number in numbers:
            loop.add_signal_handler(number, self.signalled)
        self.lifeline = os.pipe()
        try:
            self.current, _ = await self.start()
            exited_reported = False
            while not self.stop_requested.is_set():
                await self.wait(self.interval)
                if self.stop_requested.is_set():
                    break
                if self.current is not None and self.current.returncode is not None and not exited_reported:
                    self.report(f"The server exited with {self.current.returncode}; waiting for changes")
                    exited_reported = True
                changed = await self.settled(self.watcher.changes())
                if not changed or self.stop_requested.is_set():
                    continue
                self.report(f"Changed: {Reloader.describe(changed)}; restarting")
                for path in Reloader.forget_bytecode(changed):
                    self.report(f"Cannot remove the cached bytecode of {os.path.relpath(path)}; it may start unchanged")
                await self.restart()
                exited_reported = False
        finally:
            await asyncio.gather(*(self.stop(process) for process in self.processes()))
            lifeline, self.lifeline = self.lifeline, None
            for descriptor in lifeline:
                os.close(descriptor)
            for number in numbers:
                loop.remove_signal_handler(number)

    def signalled(self) -> None:
        if self.stop_requested.is_set():
            # Asked again while stopping: stop waiting for them.
            self.killed = True
            for process in self.processes():
                Reloader.send(process, signal.SIGKILL)
            return
        self.stop_requested.set()

    async def wait(self, seconds: float) -> None:
        """Sleeps ``seconds``, or less when a stop is requested."""
        try:
            await asyncio.wait_for(self.stop_requested.wait(), seconds)
        except asyncio.TimeoutError:
            pass

    async def settled(self, changed: List[str]) -> List[str]:
        """``changed`` and whatever else changes while files are still being
        written: an editor or ``git checkout`` writes several files, and
        restarting on the first would start code half updated."""
        gathered = set(changed)
        while changed and not self.stop_requested.is_set():
            await self.wait(min(self.interval, 0.1))
            changed = self.watcher.changes()
            gathered.update(changed)
        return sorted(gathered)

    @classmethod
    def describe(cls, paths: List[str]) -> str:
        shown = [os.path.relpath(path) for path in paths[:3]]
        more = f" and {len(paths) - 3} more" if len(paths) > 3 else ""
        return ", ".join(shown) + more

    @classmethod
    def forget_bytecode(cls, paths: Sequence[str]) -> List[str]:
        """Removes the bytecode this interpreter caches for each Python
        source in ``paths`` (at every optimization level), so that the next
        import compiles the source; other paths are skipped. Returns the
        sources whose cache could not be removed."""
        failed: List[str] = []
        if sys.implementation.cache_tag is None:
            # This interpreter caches no bytecode.
            return failed
        for path in paths:
            if not path.endswith(tuple(importlib.machinery.SOURCE_SUFFIXES)):
                continue
            for optimization in ("", 1, 2):
                try:
                    os.remove(importlib.util.cache_from_source(path, optimization=optimization))
                except FileNotFoundError:
                    pass
                except OSError:
                    failed.append(path)
                    break
        return failed

    async def restart(self) -> None:
        old = self.current if self.current is not None and self.current.returncode is None else None
        if old is not None and self.overlap:
            new, status = await self.start()
            if new is not None:
                self.current = new
                self.retire(old)
                return
            if self.stop_requested.is_set():
                return
            if status != Reloader.UNSERVABLE:
                self.report("The new code did not start; the previous server goes on serving")
                return
            self.report("The new server cannot bind while the previous one listens; from now on the previous one is stopped first")
            self.overlap = False
        if old is not None:
            await self.stop(old)
        if self.stop_requested.is_set():
            return
        self.current, _ = await self.start()

    def retire(self, process: asyncio.subprocess.Process) -> None:
        """Stops ``process`` in the background: it may take as long as its
        slowest request, and the new process already serves."""
        self.stopping.add(process)

        async def stop() -> None:
            try:
                await self.stop(process)
            finally:
                self.stopping.discard(process)

        task = asyncio.ensure_future(stop())
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def start(self) -> Tuple[Optional[asyncio.subprocess.Process], Optional[int]]:
        """Starts the command and waits until it listens: the process, or
        ``None`` and its exit status when it exits first (with no status
        when a stop was requested first, which stops it)."""
        if self.lifeline is None:
            raise RuntimeError("a Reloader starts processes while it runs")
        lifeline = self.lifeline[0]
        reading, writing = os.pipe()
        try:
            process = await asyncio.create_subprocess_exec(*self.command(writing, lifeline), pass_fds=(writing, lifeline))
        except BaseException:
            os.close(reading)
            raise
        finally:
            # The child has its own copy; with ours closed, the pipe ends
            # (an empty read) as soon as the child exits without writing.
            os.close(writing)
        self.starting = process
        try:
            try:
                ready = await self.ready(reading)
            finally:
                os.close(reading)
            if ready:
                return process, None
            if self.stop_requested.is_set():
                await self.stop(process)
                return None, None
            # The pipe ended without the byte: it is on its way out.
            status = await process.wait()
            self.report(f"The server exited with {status} before it listened")
            return None, status
        finally:
            self.starting = None

    async def ready(self, descriptor: int) -> bool:
        """Whether a byte arrives on ``descriptor`` before it ends or a stop
        is requested."""
        loop = asyncio.get_running_loop()
        arrived: asyncio.Future[bool] = loop.create_future()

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

    @classmethod
    def send(cls, process: asyncio.subprocess.Process, number: int) -> None:
        """Sends signal ``number`` to ``process``, unless it has exited."""
        if process.returncode is not None:
            return
        try:
            process.send_signal(number)
        except ProcessLookupError:
            # Exited, and not yet reaped.
            pass
