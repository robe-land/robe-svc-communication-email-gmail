from __future__ import annotations

import os
import logging
import socket
import socketserver
import stat
import threading
from pathlib import Path

BUFFER_SIZE = 64 * 1024
CONNECT_TIMEOUT_SECONDS = 5
LOGGER = logging.getLogger(__name__)


def _relay(source: socket.socket, destination: socket.socket) -> None:
    try:
        while chunk := source.recv(BUFFER_SIZE):
            destination.sendall(chunk)
    except OSError as error:
        LOGGER.debug("Pub/Sub relay read/write ended with socket error %s.", error.errno)
        return
    try:
        destination.shutdown(socket.SHUT_WR)
    except OSError as error:
        LOGGER.debug("Pub/Sub relay half-close ended with socket error %s.", error.errno)


class _RelayHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        server = self.server
        with socket.create_connection(
            (server.upstream_host, server.upstream_port),
            timeout=CONNECT_TIMEOUT_SECONDS,
        ) as upstream:
            upstream.settimeout(None)
            reverse = threading.Thread(
                target=_relay,
                args=(upstream, self.request),
                daemon=True,
            )
            reverse.start()
            _relay(self.request, upstream)
            reverse.join()


class _UnixRelayServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, socket_path: Path, upstream_host: str, upstream_port: int):
        self.upstream_host = upstream_host
        self.upstream_port = upstream_port
        super().__init__(str(socket_path), _RelayHandler)


def _validate_runtime_directory(path: Path) -> None:
    directory = path.parent.stat()
    if directory.st_uid != os.getuid() or stat.S_IMODE(directory.st_mode) != 0o700:
        raise RuntimeError(
            "The Pub/Sub socket directory must be owned by this user with mode 0700."
        )


def _remove_stale_socket(path: Path) -> None:
    try:
        existing = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(existing.st_mode):
        raise RuntimeError("Refusing to replace a non-socket Pub/Sub path.")
    path.unlink()


def create_server(
    socket_path: Path, upstream_host: str, upstream_port: int
) -> _UnixRelayServer:
    _validate_runtime_directory(socket_path)
    _remove_stale_socket(socket_path)
    previous_umask = os.umask(0o177)
    try:
        server = _UnixRelayServer(socket_path, upstream_host, upstream_port)
    finally:
        os.umask(previous_umask)
    os.chmod(socket_path, 0o600)
    return server


def main() -> None:
    socket_path = Path(os.environ["PUBSUB_SOCKET_PATH"])
    upstream_host = os.environ["PUBSUB_UPSTREAM_HOST"]
    upstream_port = int(os.environ["PUBSUB_UPSTREAM_PORT"])
    server = create_server(socket_path, upstream_host, upstream_port)
    socket_identity = socket_path.stat().st_ino
    try:
        server.serve_forever()
    finally:
        server.server_close()
        try:
            current = socket_path.lstat()
        except FileNotFoundError:
            return
        if stat.S_ISSOCK(current.st_mode) and current.st_ino == socket_identity:
            socket_path.unlink()


if __name__ == "__main__":
    main()
