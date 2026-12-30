"""Opt-in Docker Desktop PostgreSQL transport for an unpublished local database.

Use the database container's network address (not a trusted Unix socket). The
PostgreSQL client still authenticates with its normal credentials. No Docker
settings or volumes are changed. Ports only live for the controller lifetime.
"""
from contextlib import contextmanager
import ipaddress
import os
import re
import socket
import socketserver
import subprocess
import threading

from psycopg.conninfo import make_conninfo
from pg_store import get_dsn


class _Relay(socketserver.BaseRequestHandler):
    def handle(self):
        proc = subprocess.Popen(self.server.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, bufsize=0,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

        def receive():
            try:
                while chunk := proc.stdout.read(65536):
                    self.request.sendall(chunk)
            except OSError:
                pass
            finally:
                try:
                    self.request.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

        worker = threading.Thread(target=receive, daemon=True)
        worker.start()
        try:
            while chunk := self.request.recv(65536):
                data = memoryview(chunk)
                while data:
                    data = data[proc.stdin.write(data):]
        except OSError:
            pass
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            worker.join(timeout=1)
            proc.stdout.close()


@contextmanager
def docker_postgres(container):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", container):
        raise ValueError("Invalid Docker container name")
    addr = subprocess.run(
        ["docker", "inspect", "--format", "{{range .NetworkSettings.Networks}}{{println .IPAddress}}{{end}}", container],
        encoding="utf-8", capture_output=True, timeout=12, check=True,
    ).stdout.strip().splitlines()
    ip = str(ipaddress.IPv4Address(addr[0]))
    original = os.environ.get("DATAFLOW_PG_DSN")
    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Relay) as server:
        server.daemon_threads = True
        server.command = ["docker", "exec", "-i", container, "nc", ip, "5432"]
        dsn = make_conninfo(get_dsn(), host="127.0.0.1", hostaddr="127.0.0.1",
                            port=server.server_address[1], connect_timeout=12)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        os.environ["DATAFLOW_PG_DSN"] = dsn
        try:
            yield
        finally:
            server.shutdown()
            if original is None:
                os.environ.pop("DATAFLOW_PG_DSN", None)
            else:
                os.environ["DATAFLOW_PG_DSN"] = original
