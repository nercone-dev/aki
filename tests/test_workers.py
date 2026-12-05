"""Several processes serving one set of sockets (``--workers``), the sockets
a process is handed open (``--fd``, :class:`Inherited`), and the options that
came with them: ``--uds-mode`` and ``--forwarded-allow-ips``
(:meth:`Request.remote`)."""

import asyncio
import json
import os
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Iterator, List, Set

import pytest
import soyokaze
from soyokaze import PortKind

from akikaze import Akikaze, Bind, Inherited, Request, Serving
from akikaze.cli import CLI

@pytest.fixture
def short_dir() -> Iterator[str]:
    # A Unix socket path is limited to about 104 bytes, which pytest's
    # tmp_path can exceed.
    with tempfile.TemporaryDirectory(prefix="ak", dir="/tmp") as directory:
        yield directory

def get_over_unix(path: str, target: str = "/", headers: str = "") -> bytes:
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(5)
        client.connect(path)
        client.sendall(f"GET {target} HTTP/1.1\r\nHost: x\r\n{headers}Connection: close\r\n\r\n".encode())
        chunks: List[bytes] = []
        while chunk := client.recv(65536):
            chunks.append(chunk)
    return b"".join(chunks)

def body_of(response: bytes) -> object:
    head, _, body = response.partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 200"), head
    return json.loads(body)

PID_APP = '''
import os
from akikaze import Akikaze, Request
app = Akikaze()
@app.get("/")
async def root(request: Request) -> dict:
    remote = request.remote()
    return {"pid": os.getpid(), "address": remote.address, "proto": remote.proto}
'''

def wait_for(path: str, seconds: float = 20) -> None:
    deadline = time.monotonic() + seconds
    while not os.path.exists(path):
        if time.monotonic() > deadline:
            raise TimeoutError(f"{path} never appeared")
        time.sleep(0.05)

def answering(path: str, seconds: float = 20) -> None:
    deadline = time.monotonic() + seconds
    while True:
        try:
            get_over_unix(path)
            return
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.05)

class TestInherited:
    @pytest.mark.parametrize(("text", "kind", "descriptor"), [
        ("tcp:3", PortKind.TCP, 3),
        ("unix:4", PortKind.UDS, 4),
        ("quic:5", PortKind.QUIC, 5),
        ("tcp:0", PortKind.TCP, 0),
    ])
    def test_parse(self, text: str, kind: PortKind, descriptor: int) -> None:
        inherited = Inherited.parse(text)
        assert (inherited.kind, inherited.descriptor) == (kind, descriptor)
        assert str(inherited) == text and Inherited.parse(str(inherited)) == inherited

    @pytest.mark.parametrize("text", ["3", "tcp:", "tcp:-1", "tcp:x", "udp:3", "uds:3", "tcp: 3", "tcp:３", "tcp://3", ""])
    def test_refuses(self, text: str) -> None:
        with pytest.raises(ValueError):
            Inherited.parse(text)

    def test_the_socket_must_be_of_its_kind(self, short_dir: str) -> None:
        with socket.socket() as tcp:
            tcp.bind(("127.0.0.1", 0))
            tcp.listen()
            assert Inherited(PortKind.TCP, tcp.fileno()).bind() == Bind.TCP(tcp.getsockname()[1], "127.0.0.1")
            for wrong in (PortKind.UDS, PortKind.QUIC):
                with pytest.raises(ValueError):
                    Inherited(wrong, tcp.fileno()).bind()
        with socket.socket(socket.AF_UNIX) as unix:
            unix.bind(os.path.join(short_dir, "s"))
            unix.listen()
            assert Inherited(PortKind.UDS, unix.fileno()).bind() == Bind.UDS(os.path.join(short_dir, "s"))
            with pytest.raises(ValueError):
                Inherited(PortKind.TCP, unix.fileno()).bind()
        with open(__file__) as file:
            with pytest.raises(ValueError):
                Inherited(PortKind.TCP, file.fileno()).bind()
        closed = os.dup(0)
        os.close(closed)
        with pytest.raises(ValueError):
            Inherited(PortKind.TCP, closed).bind()

class TestOpenAndAdopt:
    def test_sockets_opened_here_are_served_by_another_server(self, short_dir: str) -> None:
        path = os.path.join(short_dir, "app.sock")
        app = Akikaze()

        @app.get("/")
        async def root() -> dict:
            return {"adopted": True}

        opened = Serving.open(["tcp://127.0.0.1:0", Bind.UDS(path)])
        try:
            tcp = opened.binds[0]
            assert tcp.kind == PortKind.TCP and tcp.port != 0, "the port the kernel chose is reported"
            assert [inherited.kind for inherited in opened.inherited()] == [PortKind.TCP, PortKind.UDS]

            async def scenario() -> List[object]:
                results: List[object] = []
                async with await Serving.adopt(app, opened.inherited()) as serving:
                    response = await soyokaze.Client().get(f"http://127.0.0.1:{tcp.port}/")
                    results.append(await response.json())
                    results.append(body_of(await asyncio.to_thread(get_over_unix, path)))
                    assert serving.binds[0] == tcp
                # The opener's file: the adopting server leaves it.
                assert os.path.exists(path)
                return results

            assert asyncio.run(scenario()) == [{"adopted": True}, {"adopted": True}]
        finally:
            opened.close()
        assert not os.path.exists(path), "closing what opened the socket removes its file"

    def test_adopting_nothing_is_refused(self) -> None:
        async def scenario() -> None:
            await Serving.adopt(Akikaze(), [])

        with pytest.raises(ValueError):
            asyncio.run(scenario())

class TestArguments:
    @pytest.mark.parametrize("argv", [
        ["main:app", "--workers", "0"],
        ["main:app", "--workers", "2", "--reload"],
        ["main:app", "--workers", "2", "--bind", "quic://127.0.0.1:8443", "--certificate", __file__, "--key", __file__],
        ["main:app", "--workers", "2", "--fd", "tcp:0"],
        ["main:app", "--workers", "2", "--ready-fd", "1"],
        ["main:app", "--workers", "2", "--stop-fd", "1"],
        ["main:app", "--reload", "--fd", "tcp:0"],
        ["main:app", "--fd", "tcp:987"],
        ["main:app", "--forwarded-allow-ips", "not-a-network"],
    ])
    def test_refused(self, argv: List[str]) -> None:
        assert CLI.main(argv) == 2

    @pytest.mark.parametrize("text", ["8", "1777", "rw", "-1", "", "６６６"])
    def test_a_mode_that_is_not_one_is_refused(self, text: str) -> None:
        with pytest.raises(SystemExit):
            CLI.parser().parse_args(["main:app", "--uds-mode", text])

    def test_modes(self) -> None:
        assert CLI.parser().parse_args(["main:app", "--uds-mode", "666"]).uds_mode == 0o666
        assert CLI.parser().parse_args(["main:app", "--uds-mode", "0600"]).uds_mode == 0o600

    def test_fd_alone_needs_no_default_bind(self) -> None:
        arguments = CLI.parser().parse_args(["main:app", "--fd", "tcp:3"])
        assert CLI.binds(arguments) == []

    def test_server_header(self) -> None:
        assert CLI.parser().parse_args(["main:app"]).server_header
        quiet = CLI.parser().parse_args(["main:app", "--no-server-header", "--workers", "2"])
        assert not quiet.server_header
        assert "--no-server-header" in CLI.worker_command(quiet, [Inherited(PortKind.TCP, 3)], 4, 5), "every worker leaves it out"

    def test_no_server_header_is_served(self) -> None:
        app = Akikaze()

        @app.get("/")
        async def root() -> dict:
            return {}

        async def scenario() -> List[object]:
            names: List[object] = []
            for server_header in (True, False):
                config = soyokaze.ServerConfig(server_header=server_header)
                async with await Serving.start(app, ["tcp://127.0.0.1:0"], config) as serving:
                    response = await soyokaze.Client().get(f"http://127.0.0.1:{serving.port}/")
                    names.append(response.headers.get("server"))
            return names

        assert asyncio.run(scenario()) == ["Soyokaze", None]

    def test_trusted_proxies(self) -> None:
        everyone = CLI.trusted_proxies("*")
        assert everyone.trusts("192.0.2.1") and everyone.trusts("2001:db8::1") and everyone.trusts(None)
        listed = CLI.trusted_proxies("127.0.0.1, 10.0.0.0/8")
        assert listed.trusts("127.0.0.1") and listed.trusts("10.1.2.3")
        assert not listed.trusts("192.0.2.1") and not listed.trusts(None)
        unix = CLI.trusted_proxies("unix")
        assert unix.trusts(None) and not unix.trusts("127.0.0.1")

class TestRemote:
    def test_forwarding_fields_count_only_from_a_trusted_peer(self) -> None:
        app = Akikaze()

        @app.get("/")
        async def root(request: Request) -> dict:
            remote = request.remote()
            return {"address": remote.address, "proto": remote.proto}

        forwarded = {"x-forwarded-for": "203.0.113.7", "x-forwarded-proto": "https"}

        async def scenario() -> List[object]:
            results: List[object] = []
            async with await Serving.start(app, ["tcp://127.0.0.1:0"]) as serving:
                client = soyokaze.Client()
                origin = f"http://127.0.0.1:{serving.port}/"
                results.append(await (await client.get(origin, headers=forwarded)).json())
                app.trusted_proxies = soyokaze.TrustedProxies(["127.0.0.1"])
                results.append(await (await client.get(origin, headers=forwarded)).json())
            return results

        untrusted, trusted = asyncio.run(scenario())
        assert untrusted == {"address": "127.0.0.1", "proto": None}, "a client cannot claim an address by writing one"
        assert trusted == {"address": "203.0.113.7", "proto": "https"}

    def test_a_request_built_here_names_no_peer(self) -> None:
        with pytest.raises(soyokaze.InvalidError):
            Request("GET", "/").remote()

class TestWorkers:
    def start(self, directory: Path, *argv: str) -> "subprocess.Popen[str]":
        (directory / "main.py").write_text(PID_APP)
        return subprocess.Popen([sys.executable, "-m", "akikaze", "main:app", *argv], cwd=directory, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def stop(self, process: "subprocess.Popen[str]") -> str:
        if process.poll() is None:
            process.send_signal(signal.SIGTERM)
        try:
            output, _ = process.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()
            output, _ = process.communicate()
        return output

    def test_workers_share_a_unix_socket_and_one_that_dies_is_replaced(self, short_dir: str) -> None:
        directory = Path(short_dir)
        path = os.path.join(short_dir, "app.sock")
        process = self.start(directory, "--uds", path, "--uds-mode", "666", "--workers", "3", "--forwarded-allow-ips", "unix")
        try:
            wait_for(path)
            answering(path)
            assert stat.S_IMODE(os.stat(path).st_mode) == 0o666
            seen: Set[int] = set()
            deadline = time.monotonic() + 20
            while len(seen) < 2 and time.monotonic() < deadline:
                answer = body_of(get_over_unix(path, headers="X-Forwarded-For: 198.51.100.4\r\n"))
                assert isinstance(answer, dict) and answer["address"] == "198.51.100.4", answer
                seen.add(answer["pid"])
            assert len(seen) >= 2, "connections must reach more than one worker"
            assert process.pid not in seen, "the supervisor serves nothing itself"

            victim = next(iter(seen))
            os.kill(victim, signal.SIGKILL)
            deadline = time.monotonic() + 20
            replaced = False
            while not replaced and time.monotonic() < deadline:
                answer = body_of(get_over_unix(path))
                assert isinstance(answer, dict)
                replaced = answer["pid"] not in seen
                seen.add(answer["pid"])
            assert replaced, "a worker that died must be replaced"
        finally:
            output = self.stop(process)
        assert process.returncode == 0, output
        assert "exited with -9; starting another" in output, output
        assert not os.path.exists(path), "the supervisor removes the socket file it bound"

    def test_code_that_cannot_start_stops_every_worker(self, short_dir: str) -> None:
        directory = Path(short_dir)
        (directory / "broken.py").write_text("raise ImportError('not today')\n")
        done = subprocess.run([sys.executable, "-m", "akikaze", "broken:app", "--uds", os.path.join(short_dir, "app.sock"), "--workers", "2"], cwd=directory, capture_output=True, text=True, timeout=60)
        assert done.returncode == 1, done.stderr
        assert not os.path.exists(os.path.join(short_dir, "app.sock"))

    def test_a_bind_that_fails_is_status_3(self, short_dir: str) -> None:
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))
            taken.listen()
            port = taken.getsockname()[1]
            done = subprocess.run([sys.executable, "-m", "akikaze", "main:app", "--port", str(port), "--workers", "2"], cwd=short_dir, capture_output=True, text=True, timeout=60)
        assert done.returncode == 3, done.stderr
