"""Observe real HTTP sends in a disposable restore process on Linux."""

import os
import resource
import signal
import socket
import sys
from http.client import HTTPConnection

from helpers import ROOT

sys.path.insert(0, str(ROOT))


def restore(mode, size, args):
    from immich_ctl.restore import main

    original = HTTPConnection.send
    upload = None
    attempts = 0
    sent = 0

    def send(conn, data):
        nonlocal upload, attempts, sent
        original(conn, data)
        if conn is not upload and data.startswith(b"POST /api/assets HTTP/"):
            upload = conn
            attempts += 1
            sent = 0
            print("upload started", file=sys.stderr, flush=True)
        elif conn is upload:
            sent += len(data)
            if mode in ("kill", "disconnect") and sent >= size // 2:
                # Count only writes that returned from the real socket send.
                if sent > size * 3 // 5:
                    raise AssertionError("Missed the mid-transfer boundary")
                print(f"interrupted {sent}", file=sys.stderr, flush=True)
                if mode == "kill":
                    os.kill(os.getpid(), signal.SIGKILL)
                conn.sock.shutdown(socket.SHUT_RDWR)

    HTTPConnection.send = send
    result = main(args)
    if mode == "resume" and (attempts != 1 or sent < size):
        raise AssertionError(
            f"Expected one full video upload, got {attempts} uploads, {sent} bytes"
        )
    print(f"peak KiB {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}")
    return result


if __name__ == "__main__":
    sys.exit(restore(sys.argv[1], int(sys.argv[2]), sys.argv[3:]))
