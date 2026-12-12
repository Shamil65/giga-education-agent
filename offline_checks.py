"""Run local tests with outgoing connections to external hosts blocked."""
import socket
import unittest
from unittest.mock import patch


def local_only(connect):
    def guarded(sock, address):
        # Windows asyncio creates a socket pair over loopback.
        if sock.family in (socket.AF_INET, socket.AF_INET6) and address[0] not in (
            "127.0.0.1", "::1", "localhost"
        ):
            raise AssertionError("External network forbidden during offline tests")
        return connect(sock, address)

    return guarded


if __name__ == "__main__":
    with (
        patch.object(socket.socket, "connect", local_only(socket.socket.connect)),
        patch.object(socket.socket, "connect_ex", local_only(socket.socket.connect_ex)),
    ):
        suite = unittest.defaultTestLoader.discover("tests")
        result = unittest.TextTestRunner(verbosity=1).run(suite)
    raise SystemExit(not result.wasSuccessful())
