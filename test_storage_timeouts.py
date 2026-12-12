"""Real TCP peers that accept connections but never answer must not stall fallback."""
from contextlib import contextmanager
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading

import pytest


@contextmanager
def silent_peer(reply_first_ping=False):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.settimeout(0.1)
    stop = threading.Event()
    accepted = []
    handlers = []
    def handshake(conn):
        # Minimal real RESP negotiation, then withhold the second PING response.
        # Tests exercise established sockets as well as initial connection reads.
        try:
            with conn.makefile("rb") as stream:
                pings = 0
                while not stop.is_set():
                    line = stream.readline()
                    if not line:
                        break
                    count = int(line[1:])
                    args = []
                    for _ in range(count):
                        size = int(stream.readline()[1:])
                        args.append(stream.read(size))
                        stream.read(2)
                    if args[0].upper() == b"HELLO":
                        conn.sendall(b"%1\r\n+proto\r\n:3\r\n")
                    elif args[0].upper() == b"PING":
                        pings += 1
                        if pings == 1:
                            conn.sendall(b"+PONG\r\n")
                        else:
                            stop.wait()
                    else:
                        conn.sendall(b"+OK\r\n")
        except (OSError, ValueError):
            pass
    def serve():
        while not stop.is_set():
            try:
                conn, _ = listener.accept()
                accepted.append(conn)
                if reply_first_ping:
                    handler = threading.Thread(target=handshake, args=(conn,), daemon=True)
                    handlers.append(handler)
                    handler.start()
            except socket.timeout:
                pass
            except OSError:
                break
    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield listener.getsockname()[1]
    finally:
        stop.set()
        listener.close()
        thread.join(timeout=1)
        for conn in accepted:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            conn.close()
        for handler in handlers:
            handler.join(timeout=1)


@pytest.mark.parametrize("mode,deadline", [("working", 4), ("short", 4), ("mysql", 6),
                                            ("working-command", 4), ("short-command", 4),
                                            ("working-url", 4), ("short-url", 4)])
def test_silent_dependency_returns_to_fallback_within_deadline(mode, deadline):
    code = '''
import asyncio, os
mode = os.environ['PROBE_MODE']
if mode.startswith('working'):
    from memory.working_memory import WorkingMemory
    client = WorkingMemory(redis_url=os.environ['REDIS_URL'])._get_redis()
    if mode.endswith('command'):
        from redis.exceptions import TimeoutError
        assert client is not None
        try:
            client.ping()
        except TimeoutError:
            pass
        else:
            raise AssertionError('silent peer unexpectedly answered second command')
        finally:
            client.close()
    else:
        assert client is None
elif mode.startswith('short'):
    from memory.short_term import ShortTermMemory
    async def probe():
        client = await ShortTermMemory(redis_url=os.environ['REDIS_URL'])._get_redis()
        if mode.endswith('command'):
            from redis.exceptions import TimeoutError
            assert client is not None
            try:
                await client.ping()
            except TimeoutError:
                pass
            else:
                raise AssertionError('silent peer unexpectedly answered second command')
            finally:
                await client.aclose()
        else:
            assert client is None
    asyncio.run(probe())
else:
    from storage.mysql_store import MySQLStore, MySQLUnavailableError
    try:
        MySQLStore()._get_conn()
    except MySQLUnavailableError:
        pass
    else:
        raise AssertionError('silent MySQL unexpectedly connected')
print('BOUNDED')
'''
    with silent_peer(reply_first_ping=mode.endswith('command')) as port:
        env = dict(os.environ, PROBE_MODE=mode, REDIS_URL=f"redis://127.0.0.1:{port}/0",
                   MYSQL_HOST="127.0.0.1", MYSQL_PORT=str(port), MYSQL_USER="probe", MYSQL_PASSWORD="dummy")
        if mode.endswith('url'):
            env['REDIS_URL'] += '?socket_timeout=30&socket_connect_timeout=30&retry_on_timeout=True'
        try:
            result = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).parent,
                                    env=env, capture_output=True, timeout=deadline)
        except subprocess.TimeoutExpired:
            pytest.fail(f"{mode} stalled beyond {deadline}s against an accepted TCP connection")
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert b"BOUNDED" in result.stdout
