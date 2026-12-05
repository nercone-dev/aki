import asyncio
import contextlib
import json
import os
import signal
import socket
import tempfile
from typing import AsyncIterator, Iterator, List

import pytest
import soyokaze
from soyokaze import Port, PortKind, ServerConfig

from akikaze import Akikaze, Bind, BindError, Serving

@pytest.fixture
def short_dir() -> Iterator[str]:
    # A Unix socket path is limited to about 104 bytes, which pytest's
    # tmp_path can exceed.
    with tempfile.TemporaryDirectory(prefix="ak", dir="/tmp") as directory:
        yield directory

def app_answering(text: str) -> Akikaze:
    app = Akikaze()

    @app.get("/")
    async def root() -> dict:
        return {"text": text}

    return app

def get_over_unix(path: str) -> bytes:
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(5)
        client.connect(path)
        client.sendall(b"GET / HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        chunks: List[bytes] = []
        while chunk := client.recv(65536):
            chunks.append(chunk)
    return b"".join(chunks)

def has_ipv6_loopback() -> bool:
    try:
        with socket.socket(socket.AF_INET6) as probe:
            probe.bind(("::1", 0))
        return True
    except OSError:
        return False

class TestBindParse:
    @pytest.mark.parametrize(("text", "kind", "host", "port"), [
        ("tcp://127.0.0.1:8000", PortKind.TCP, "127.0.0.1", 8000),
        ("127.0.0.1:8000", PortKind.TCP, "127.0.0.1", 8000),
        ("10.1.2.3:0", PortKind.TCP, "10.1.2.3", 0),
        ("quic://0.0.0.0:443", PortKind.QUIC, "0.0.0.0", 443),
        ("tcp://[::]:8000", PortKind.TCP, "::", 8000),
        ("[::1]:65535", PortKind.TCP, "::1", 65535),
        ("quic://[fe80::1]:8443", PortKind.QUIC, "fe80::1", 8443),
        # One address is written one way.
        ("[0:0:0:0:0:0:0:1]:80", PortKind.TCP, "::1", 80),
        ("[::FFFF:7f00:1]:80", PortKind.TCP, "::ffff:127.0.0.1", 80),
    ])
    def test_addresses(self, text: str, kind: PortKind, host: str, port: int) -> None:
        bind = Bind.parse(text)
        assert (bind.kind, bind.host, bind.port, bind.path) == (kind, host, port, None)

    @pytest.mark.parametrize(("text", "path"), [
        ("unix:/run/app.sock", "/run/app.sock"),
        ("unix:///run/app.sock", "/run/app.sock"),
        ("unix:app.sock", "app.sock"),
    ])
    def test_unix_sockets(self, text: str, path: str) -> None:
        bind = Bind.parse(text)
        assert (bind.kind, bind.host, bind.port, bind.path) == (PortKind.UDS, None, 0, path)

    @pytest.mark.parametrize("text", [
        "8000", ":8000", "tcp://:8000", "tcp://127.0.0.1", "127.0.0.1:", "127.0.0.1:http",
        "127.0.0.1:65536", "127.0.0.1:-1", "127.0.0.1:+80", "127.0.0.1: 80", "127.0.0.1:８０",
        "::1:8000", "[::1]8000", "[::1", "udp://127.0.0.1:53", "http://127.0.0.1:80", "unix:", "unix://",
        # Soyokaze binds IP addresses: names, zones and other text are refused here
        # rather than by the server later.
        "localhost:80", " 127.0.0.1:80", "a b:80", "user@127.0.0.1:80", "[1.2.3.4]:80", "[not an ip]:80",
        "quic://[fe80::1%en0]:8443", "256.0.0.1:80", "127.1:80",
    ])
    def test_refuses(self, text: str) -> None:
        with pytest.raises(ValueError):
            Bind.parse(text)

    @pytest.mark.parametrize("text", ["tcp://127.0.0.1:8000", "quic://[::]:443", "unix:/run/app.sock", "unix:relative.sock", "unix:////double/slash.sock"])
    def test_text_round_trips(self, text: str) -> None:
        assert str(Bind.parse(text)) == text
        assert Bind.parse(str(Bind.parse(text))) == Bind.parse(text)

    def test_of(self) -> None:
        assert Bind.of(Port.TCP(80)) == Bind.TCP(80)
        assert Bind.of(Port.QUIC(443)) == Bind.QUIC(443)
        assert Bind.of(Port.UDS("/run/a.sock")) == Bind.UDS("/run/a.sock")
        assert Bind.of("127.0.0.1:1") == Bind.TCP(1, "127.0.0.1")
        with pytest.raises(TypeError):
            Bind.of(80)  # type: ignore[arg-type]

    def test_constructor_checks(self) -> None:
        with pytest.raises(ValueError):
            Bind.TCP(70000)
        with pytest.raises(ValueError):
            Bind.TCP(80, "")
        with pytest.raises(ValueError):
            Bind.TCP(80, "localhost")
        with pytest.raises(TypeError):
            Bind.TCP(True)
        with pytest.raises(TypeError):
            Bind.TCP("80")  # type: ignore[arg-type]
        assert Bind.UDS("//abs").path == "//abs" and Bind.parse(str(Bind.UDS("//abs"))) == Bind.UDS("//abs")
        with pytest.raises(ValueError):
            Bind.UDS("")
        with pytest.raises(ValueError):
            Bind(PortKind.UDS, path="/a", port=1)
        with pytest.raises(ValueError):
            Bind(PortKind.TCP, path="/a")

    def test_resolved(self) -> None:
        assert Bind.TCP(80).resolved(None).host == Bind.DEFAULT_HOST
        assert Bind.TCP(80).resolved("::").host == "::"
        assert Bind.TCP(80, "10.0.0.1").resolved("::").host == "10.0.0.1"
        assert Bind.UDS("/a").resolved("::") == Bind.UDS("/a")

class TestServingPlan:
    def test_one_server_per_host(self) -> None:
        plan = Serving.plan(["tcp://127.0.0.1:1", "quic://127.0.0.1:1", "tcp://[::1]:2", "unix:/tmp/a.sock"], None)
        assert [(config.address, [str(bind) for bind in binds]) for config, binds in plan] == [
            ("127.0.0.1", ["tcp://127.0.0.1:1", "quic://127.0.0.1:1", "unix:/tmp/a.sock"]),
            ("::1", ["tcp://[::1]:2"]),
        ]

    def test_ports_listen_on_the_configured_address(self) -> None:
        config = ServerConfig(address="::", shutdown_timeout=5)
        plan = Serving.plan([Port.TCP(1), "tcp://[::]:2", "tcp://127.0.0.1:3"], config)
        assert [(made.address, [bind.port for bind in binds]) for made, binds in plan] == [("::", [1, 2]), ("127.0.0.1", [3])]
        # Every other setting is the caller's, and the caller's object is untouched.
        assert all(made.shutdown_timeout == 5 for made, _ in plan)
        assert config.address == "::"

    def test_unix_sockets_alone(self) -> None:
        plan = Serving.plan(["unix:/tmp/a.sock", "unix:/tmp/b.sock"], None)
        assert len(plan) == 1 and [bind.path for bind in plan[0][1]] == ["/tmp/a.sock", "/tmp/b.sock"]

    @pytest.mark.parametrize("binds", [
        ["tcp://127.0.0.1:8000", "127.0.0.1:8000"],
        [Port.TCP(8000), "tcp://127.0.0.1:8000"],
        ["unix:/tmp/a.sock", "unix:///tmp/a.sock"],
        ["tcp://[::1]:80", "tcp://[0:0:0:0:0:0:0:1]:80"],
    ])
    def test_refuses_one_place_twice(self, binds: List[object]) -> None:
        with pytest.raises(ValueError):
            Serving.plan(binds, None)  # type: ignore[arg-type]

    def test_allows_what_is_not_the_same_place(self) -> None:
        Serving.plan(["tcp://127.0.0.1:0", "tcp://127.0.0.1:0", "tcp://127.0.0.1:1", "quic://127.0.0.1:1", "tcp://[::1]:1"], None)

    def test_refuses_nothing(self) -> None:
        with pytest.raises(ValueError):
            Serving.plan([], None)

class TestServingLive:
    def test_every_bind_answers_and_the_socket_file_goes(self, short_dir: str) -> None:
        path = os.path.join(short_dir, "app.sock")
        binds: List[object] = ["tcp://127.0.0.1:0", Bind.UDS(path)]
        if has_ipv6_loopback():
            binds.append("tcp://[::1]:0")

        async def scenario() -> List[object]:
            results: List[object] = []
            async with await Serving.start(app_answering("hi"), binds) as serving:  # type: ignore[arg-type]
                bound = serving.bound()
                assert [bind.kind for bind in bound].count(PortKind.UDS) == 1
                client = soyokaze.Client()
                for bind in bound:
                    if bind.kind == PortKind.TCP:
                        assert bind.port != 0
                        host = f"[{bind.host}]" if ":" in (bind.host or "") else bind.host
                        response = await client.get(f"http://{host}:{bind.port}/")
                        results.append(await response.json())
                results.append(await asyncio.to_thread(get_over_unix, path))
                assert os.path.exists(path)
            assert not os.path.exists(path)
            return results

        results = asyncio.run(scenario())
        assert all(result == {"text": "hi"} for result in results[:-1])
        assert len(results) == len(binds)
        head, _, body = results[-1].partition(b"\r\n\r\n")  # type: ignore[union-attr]
        assert head.startswith(b"HTTP/1.1 200") and json.loads(body) == {"text": "hi"}

    def test_a_socket_bound_again_since_is_left_alone(self, short_dir: str) -> None:
        path = os.path.join(short_dir, "app.sock")

        async def scenario() -> None:
            serving = await Serving.start(app_answering("hi"), [Bind.UDS(path)])
            os.unlink(path)
            with socket.socket(socket.AF_UNIX) as other:
                other.bind(path)
                await serving.close(None)
                assert os.path.exists(path)

        asyncio.run(scenario())

    def test_close_removes_every_file_it_can(self, short_dir: str) -> None:
        locked = os.path.join(short_dir, "locked")
        os.mkdir(locked)
        paths = [os.path.join(locked, "a.sock"), os.path.join(short_dir, "b.sock")]

        async def scenario() -> None:
            serving = await Serving.start(app_answering("hi"), [Bind.UDS(path) for path in paths])
            os.chmod(locked, 0o500)
            try:
                with pytest.raises(PermissionError):
                    await serving.close(None)
            finally:
                os.chmod(locked, 0o700)

        if os.geteuid() == 0:
            pytest.skip("root removes files from read-only directories")
        asyncio.run(scenario())
        assert os.path.exists(paths[0]) and not os.path.exists(paths[1])

    def test_a_failed_bind_closes_what_started(self, short_dir: str) -> None:
        path = os.path.join(short_dir, "app.sock")

        if not has_ipv6_loopback():
            pytest.skip("needs two loopback addresses: ::1 and 127.0.0.1")

        async def scenario() -> None:
            async with await soyokaze.Server().serve(app_answering("taken"), [Port.TCP(0)]) as taken:
                with pytest.raises(BindError):
                    # The first server ([::1] and the socket) starts; the second fails.
                    await Serving.start(app_answering("hi"), ["tcp://[::1]:0", Bind.UDS(path), f"tcp://127.0.0.1:{taken.port}"], ServerConfig(reuseport=False))
            # The first server is closed: its socket file is gone, and the
            # path can be served again.
            assert not os.path.exists(path)
            async with await Serving.start(app_answering("again"), [Bind.UDS(path)]):
                assert b"again" in await asyncio.to_thread(get_over_unix, path)

        asyncio.run(scenario())

class TestAkikazeServe:
    def test_binds_as_text(self, short_dir: str) -> None:
        path = os.path.join(short_dir, "app.sock")
        events: List[str] = []

        @contextlib.asynccontextmanager
        async def lifespan(app: Akikaze) -> AsyncIterator[None]:
            events.append("start")
            yield
            events.append("stop")

        app = Akikaze(lifespan=lifespan)

        @app.get("/")
        async def root() -> dict:
            return {"ok": True}

        async def scenario() -> bytes:
            ready: asyncio.Future = asyncio.get_running_loop().create_future()
            server = asyncio.create_task(app.serve(["tcp://127.0.0.1:0", f"unix:{path}"], ready=ready.set_result))
            serving = await ready
            assert isinstance(serving, Serving) and serving.port != 0
            answer = await asyncio.to_thread(get_over_unix, path)
            server.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await server
            return answer

        head, _, body = asyncio.run(scenario()).partition(b"\r\n\r\n")
        assert head.startswith(b"HTTP/1.1 200") and json.loads(body) == {"ok": True}
        assert events == ["start", "stop"]
        assert not os.path.exists(path)

    def test_a_second_signal_does_not_cut_the_shutdown_short(self) -> None:
        events: List[str] = []

        @contextlib.asynccontextmanager
        async def lifespan(app: Akikaze) -> AsyncIterator[None]:
            events.append("start")
            yield
            # Signalled again while leaving the lifespan.
            os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.sleep(0.2)
            events.append("stop")

        app = Akikaze(lifespan=lifespan)

        async def scenario() -> None:
            ready: asyncio.Future = asyncio.get_running_loop().create_future()
            server = asyncio.create_task(app.serve_until_signalled([Bind.TCP(0)], ready=ready.set_result))
            await ready
            os.kill(os.getpid(), signal.SIGINT)
            await asyncio.wait_for(server, 10)

        asyncio.run(scenario())
        assert events == ["start", "stop"]
