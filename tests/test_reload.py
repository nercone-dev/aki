import asyncio
import importlib.util
import os
import py_compile
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, List, Optional

import pytest
import soyokaze

from akikaze import Reloader, Watcher
from akikaze.cli import CLI

def touch(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    # Some filesystems keep modification times to the second; a different
    # size is seen whatever the clock does.

def rewrite_within_the_second(path: Path, text: str) -> None:
    """Writes ``text`` over ``path`` with a modification time in the same
    whole second as before, as an editor saving twice in a second does:
    Python's cached bytecode records only the second and the size."""
    before = os.stat(path).st_mtime_ns
    path.write_text(text)
    second, fraction = divmod(before, 1_000_000_000)
    after = second * 1_000_000_000 + (fraction + 1) % 1_000_000_000
    os.utime(path, ns=(after, after))

class TestWatcher:
    def test_created_changed_removed(self, tmp_path: Path) -> None:
        touch(tmp_path / "a.py", "a")
        watcher = Watcher([str(tmp_path)])
        assert watcher.changes() == []
        touch(tmp_path / "a.py", "aa")
        assert watcher.changes() == [str(tmp_path / "a.py")]
        assert watcher.changes() == []
        touch(tmp_path / "pkg" / "b.py", "b")
        assert watcher.changes() == [str(tmp_path / "pkg" / "b.py")]
        (tmp_path / "a.py").unlink()
        assert watcher.changes() == [str(tmp_path / "a.py")]

    def test_replaced_by_rename(self, tmp_path: Path) -> None:
        touch(tmp_path / "a.py", "same")
        watcher = Watcher([str(tmp_path)])
        touch(tmp_path / "new", "same")
        stamp = os.stat(tmp_path / "a.py")
        os.utime(tmp_path / "new", ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        os.replace(tmp_path / "new", tmp_path / "a.py")
        assert watcher.changes() == [str(tmp_path / "a.py")]

    def test_only_included_and_not_excluded(self, tmp_path: Path) -> None:
        watcher = Watcher([str(tmp_path)])
        touch(tmp_path / "notes.txt", "x")
        touch(tmp_path / "a.pyc", "x")
        touch(tmp_path / ".git" / "hooks.py", "x")
        touch(tmp_path / "__pycache__" / "a.py", "x")
        touch(tmp_path / "node_modules" / "a.py", "x")
        (tmp_path / "venv").mkdir()
        touch(tmp_path / "venv" / "pyvenv.cfg", "")
        touch(tmp_path / "venv" / "lib" / "a.py", "x")
        assert watcher.changes() == []

    def test_patterns(self, tmp_path: Path) -> None:
        watcher = Watcher([str(tmp_path)], include=["*.py", "*.html"], exclude=["generated"])
        touch(tmp_path / "page.html", "x")
        touch(tmp_path / "generated" / "a.py", "x")
        assert watcher.changes() == [str(tmp_path / "page.html")]

    def test_needs_a_directory(self) -> None:
        with pytest.raises(ValueError):
            Watcher([])

class TestCLIBinds:
    def binds(self, *argv: str) -> List[str]:
        arguments = CLI.parser().parse_args(["main:app", *argv])
        binds = CLI.binds(arguments)
        CLI.check(arguments, binds)
        return [str(bind) for bind in binds]

    def test_default(self) -> None:
        assert self.binds() == ["tcp://127.0.0.1:8000"]

    def test_host_and_port(self) -> None:
        assert self.binds("--host", "::", "--port", "80") == ["tcp://[::]:80"]
        assert self.binds("--port", "80") == ["tcp://127.0.0.1:80"]

    def test_unix_socket_alone(self) -> None:
        assert self.binds("--uds", "/run/a.sock") == ["unix:/run/a.sock"]

    def test_unix_socket_and_tcp(self) -> None:
        assert self.binds("--uds", "/run/a.sock", "--port", "80") == ["unix:/run/a.sock", "tcp://127.0.0.1:80"]

    def test_binds(self) -> None:
        assert self.binds("-b", "tcp://[::]:80", "--bind", "unix:/run/a.sock", "-b", "10.0.0.1:81") == ["tcp://[::]:80", "unix:/run/a.sock", "tcp://10.0.0.1:81"]

    def test_http3(self) -> None:
        assert self.binds("--port", "443", "--http3", "--certificate", "c", "--key", "k") == ["tcp://127.0.0.1:443", "quic://127.0.0.1:443"]

    @pytest.mark.parametrize("argv", [
        ["--http3"],
        ["-b", "quic://[::]:443"],
        ["-b", "tcp://[::]:443", "--http3", "--certificate", "c", "--key", "k"],
        ["--certificate", "c"],
        ["-b", "nowhere"],
        ["-b", "127.0.0.1:80", "-b", "tcp://127.0.0.1:80"],
        ["--reload-interval", "0"],
        ["--shutdown-timeout", "-1"],
    ])
    def test_refused(self, argv: List[str]) -> None:
        with pytest.raises(ValueError):
            self.binds(*argv)

    def test_refused_by_main(self, tmp_path: Path) -> None:
        assert CLI.main(["main:app", "--http3"]) == 2
        assert CLI.main(["main:app", "--reload", "--ready-fd", "1"]) == 2
        assert CLI.main(["main:app", "--stop-fd", "1", "--reload"]) == 2
        assert CLI.main(["main:app", "--ready-fd", "987"]) == 2
        assert CLI.main(["main:app", "--reload", "--reload-dir", str(tmp_path / "missing")]) == 2
        assert CLI.main(["main:app", "--certificate", str(tmp_path / "missing.pem"), "--key", str(tmp_path / "missing.pem")]) == 2

    def test_cannot_listen_is_status_3(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / "main.py").write_text(APP.format(version=1))
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))
            taken.listen()
            port = taken.getsockname()[1]
            assert CLI.main(["main:app", "--port", str(port), "--no-access-log"]) == Reloader.UNSERVABLE

    def test_a_failing_lifespan_is_not_status_3(self, tmp_path: Path) -> None:
        (tmp_path / "main.py").write_text(FAILING_LIFESPAN)
        done = subprocess.run([sys.executable, "-m", "akikaze", "main:app", "--port", str(free_port())], cwd=tmp_path, capture_output=True, text=True, timeout=30)
        assert done.returncode == 1 and "ConnectionRefusedError" in done.stderr

def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]

APP = '''
from akikaze import Akikaze
app = Akikaze()
@app.get("/")
async def root() -> dict:
    return {{"version": {version}}}
'''

FAILING_LIFESPAN = '''
import contextlib
from akikaze import Akikaze
@contextlib.asynccontextmanager
async def lifespan(app):
    raise ConnectionRefusedError("no database")
    yield
app = Akikaze(lifespan=lifespan)
'''

SLOW_START = '''
import contextlib, time
from akikaze import Akikaze
@contextlib.asynccontextmanager
async def lifespan(app):
    time.sleep(60)
    yield
app = Akikaze(lifespan=lifespan)
'''

def child_command(*argv: str) -> "Callable[[int, int], List[str]]":
    def command(ready: int, lifeline: int) -> List[str]:
        return [sys.executable, "-m", "akikaze", "--no-reload", "--ready-fd", str(ready), "--stop-fd", str(lifeline), *argv]
    return command

class TestStopFD:
    def test_stops_when_the_other_end_closes(self, tmp_path: Path) -> None:
        (tmp_path / "main.py").write_text(APP.format(version=1))
        reading, writing = os.pipe()
        try:
            process = subprocess.Popen([sys.executable, "-m", "akikaze", "main:app", "--port", str(free_port()), "--stop-fd", str(reading)], cwd=tmp_path, pass_fds=(reading,), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        finally:
            os.close(reading)
        try:
            time.sleep(1)
            assert process.poll() is None
            os.close(writing)
            output, _ = process.communicate(timeout=20)
            assert process.returncode == 0, output
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()

class TestForgetBytecode:
    def test_removes_every_optimization_level(self, tmp_path: Path) -> None:
        source = tmp_path / "a.py"
        source.write_text("x = 1\n")
        caches = [importlib.util.cache_from_source(str(source), optimization=level) for level in ("", 1, 2)]
        for level, cache in zip((0, 1, 2), caches):
            py_compile.compile(str(source), cfile=cache, optimize=level, doraise=True)
        assert Reloader.forget_bytecode([str(source)]) == []
        assert not any(os.path.exists(cache) for cache in caches)

    def test_skips_other_files_and_missing_caches(self, tmp_path: Path) -> None:
        page = tmp_path / "page.html"
        page.write_text("x")
        assert Reloader.forget_bytecode([str(page), str(tmp_path / "gone.py")]) == []
        assert page.exists()

    def test_the_next_import_sees_an_edit_within_the_second(self, tmp_path: Path) -> None:
        source = tmp_path / "edited.py"
        source.write_text("VALUE = 1\n")
        program = [sys.executable, "-c", "import edited; print(edited.VALUE)"]
        environment = {key: value for key, value in os.environ.items() if key != "PYTHONDONTWRITEBYTECODE"}
        assert subprocess.run(program, cwd=tmp_path, env=environment, capture_output=True, text=True, check=True).stdout == "1\n"
        rewrite_within_the_second(source, "VALUE = 2\n")
        Reloader.forget_bytecode([str(source)])
        assert subprocess.run(program, cwd=tmp_path, env=environment, capture_output=True, text=True, check=True).stdout == "2\n"

class TestReloader:
    def test_serves_the_new_code(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        # The children write bytecode, as by default, so that an edit within
        # the second is served only if the reloader discards it.
        monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
        port = free_port()
        source = tmp_path / "main.py"
        source.write_text(APP.format(version=1))
        command = child_command("main:app", "--port", str(port), "--no-access-log")
        lines: List[str] = []

        async def version(client: soyokaze.Client) -> Optional[int]:
            try:
                response = await client.get(f"http://127.0.0.1:{port}/")
                return (await response.json())["version"]
            except soyokaze.Error:
                return None

        async def until(client: soyokaze.Client, wanted: int) -> None:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if await version(client) == wanted:
                    return
                await asyncio.sleep(0.05)
            raise AssertionError(f"version {wanted} never answered; {lines}")

        async def scenario() -> Reloader:
            reloader = Reloader(command, Watcher([str(tmp_path)]), interval=0.1, report=lines.append)
            task = asyncio.create_task(reloader.run())
            client = soyokaze.Client()
            await until(client, 1)
            rewrite_within_the_second(source, APP.format(version=2))
            await until(client, 2)
            source.write_text("def broken(:\n")
            deadline = time.monotonic() + 20
            while not any("did not start" in line or "before it listened" in line for line in lines):
                assert time.monotonic() < deadline, lines
                await asyncio.sleep(0.05)
            source.write_text(APP.format(version=3))
            await until(client, 3)
            os.kill(os.getpid(), signal.SIGINT)
            await asyncio.wait_for(task, 20)
            return reloader

        reloader = asyncio.run(scenario())
        processes = [reloader.current, *reloader.stopping]
        assert all(process is None or process.returncode is not None for process in processes)
        with socket.socket() as probe:
            # Nothing listens any more.
            assert probe.connect_ex(("127.0.0.1", port)) != 0

    def test_a_second_signal_kills_a_process_still_starting(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / "main.py").write_text(SLOW_START)
        lines: List[str] = []

        async def scenario() -> Reloader:
            reloader = Reloader(child_command("main:app", "--port", str(free_port())), Watcher([str(tmp_path)]), interval=0.1, report=lines.append)
            task = asyncio.create_task(reloader.run())
            deadline = time.monotonic() + 10
            while reloader.starting is None:
                assert time.monotonic() < deadline
                await asyncio.sleep(0.05)
            await asyncio.sleep(0.5)
            os.kill(os.getpid(), signal.SIGINT)
            await asyncio.sleep(0.2)
            os.kill(os.getpid(), signal.SIGINT)
            await asyncio.wait_for(task, 10)
            return reloader

        started = time.monotonic()
        reloader = asyncio.run(scenario())
        assert time.monotonic() - started < 30
        assert reloader.processes() == []

    def test_dash_dash_in_the_arguments(self, tmp_path: Path) -> None:
        (tmp_path / "main.py").write_text(APP.format(version=1))
        port = free_port()
        process = subprocess.Popen([sys.executable, "-m", "akikaze", "--reload", "--port", str(port), "--no-access-log", "--", "main:app"], cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            deadline = time.monotonic() + 20
            while True:
                with socket.socket() as probe:
                    if probe.connect_ex(("127.0.0.1", port)) == 0:
                        break
                assert time.monotonic() < deadline and process.poll() is None
                time.sleep(0.1)
            process.send_signal(signal.SIGINT)
            output, _ = process.communicate(timeout=20)
            assert process.returncode == 0, output
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
