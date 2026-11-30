from __future__ import annotations

import os
import socket
import socketserver
import stat
import threading

import pytest

from robe_svc_communication_email_gmail.pubsub_socket_proxy import create_server


class _EchoHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        payload = self.request.recv(1024)
        self.request.sendall(b"echo:" + payload)
        self.request.shutdown(socket.SHUT_WR)


def test_unix_socket_relay_is_user_only_and_forwards_grpc_bytes(tmp_path) -> None:
    os.chmod(tmp_path, 0o700)
    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), _EchoHandler) as upstream:
        upstream_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        upstream_thread.start()
        socket_path = tmp_path / "pubsub.sock"
        relay = create_server(socket_path, "127.0.0.1", upstream.server_address[1])
        relay_thread = threading.Thread(target=relay.serve_forever, daemon=True)
        relay_thread.start()
        try:
            assert stat.S_IMODE(socket_path.stat().st_mode) == 0o600
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.connect(str(socket_path))
                client.sendall(b"request")
                client.shutdown(socket.SHUT_WR)
                response = bytearray()
                while chunk := client.recv(1024):
                    response.extend(chunk)
            assert response == b"echo:request"
        finally:
            relay.shutdown()
            relay.server_close()
            relay_thread.join(timeout=2)
            upstream.shutdown()
            upstream_thread.join(timeout=2)
            if socket_path.exists():
                socket_path.unlink()


def test_unix_socket_relay_rejects_shared_runtime_directory(tmp_path) -> None:
    os.chmod(tmp_path, 0o755)
    with pytest.raises(RuntimeError, match="mode 0700"):
        create_server(tmp_path / "pubsub.sock", "127.0.0.1", 8085)
