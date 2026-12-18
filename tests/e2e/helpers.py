"""Disposable local Immich servers for explicit integration runs."""

import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager
from http.client import HTTPConnection
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def run(work, *args, extra=None, expected=0):
    env = {"PATH": os.environ["PATH"], "HOME": str(work), **(extra or {})}
    result = subprocess.run(args, cwd=work, env=env, capture_output=True, text=True, timeout=300)
    if result.returncode != expected:
        raise RuntimeError(f"{args[0]} failed\n{result.stdout}\n{result.stderr}")
    return result.stdout if not expected else result.stderr


def cli(work, command, *args):
    return run(work, sys.executable, ROOT / command, *args)


def wait_for(check, label):
    deadline = time.monotonic() + 120
    while not check():
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Waiting for {label}")
        time.sleep(1)


class Account:
    def __init__(self, work, name, port):
        self.work = work
        self.config = work / f"{name}.ini"
        self.port = port
        self.url = f"http://127.0.0.1:{port}"
        self.key = None

    def login(self, user, *, with_read_key=False):
        token = self.api("auth/login", user)["accessToken"]
        self.key = self.api("api-keys", dict(name="trial", permissions=["all"]), token=token)[
            "secret"
        ]
        if with_read_key:
            self.read_key = self.api(
                "api-keys",
                dict(name="read-only", permissions=["user.read", "asset.read", "album.read"]),
                token=token,
            )["secret"]
        self.config.write_text(f"[immich]\nserver = {self.url}\napi_key = {self.key}\n")
        self.owner = self.api("users/me")["id"]

    def api(self, path, data=None, method=None, *, token=None, file=None, raw=False):
        headers = {}
        if token:
            headers["Authorization"] = "Bearer " + token
        elif self.key:
            headers["x-api-key"] = self.key
        body = None
        if file:
            name, content = file
            boundary = secrets.token_hex(20)
            headers["Content-Type"] = "multipart/form-data; boundary=" + boundary
            prefix = f"--{boundary}\r\nContent-Disposition: form-data; "
            fields = "".join(f'{prefix}name="{k}"\r\n\r\n{v}\r\n' for k, v in data.items())
            fields += f'{prefix}name="assetData"; filename="{name}"\r\nContent-Type: application/octet-stream\r\n\r\n'
            body = fields.encode() + content + f"\r\n--{boundary}--\r\n".encode()
        elif data is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(data).encode()
        conn = HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            conn.request(method or ("POST" if body else "GET"), "/api/" + path, body, headers)
            response = conn.getresponse()
            payload = response.read()
            if not 200 <= response.status < 300:
                raise RuntimeError(f"{path} returned HTTP {response.status}")
            return payload if raw or not payload else json.loads(payload)
        finally:
            conn.close()

    def archive(self, folder):
        run(
            self.work,
            "immich-archiver",
            "--dir",
            folder,
            extra={"IMMICH_URL": self.url, "IMMICH_API_KEY": self.key},
        )

    def snapshot(self, label):
        folder = self.work / label
        folder.mkdir()
        cli(self.work, "backup/immich-snapshot", "--config", self.config, "--output-dir", folder)
        (path,) = folder.glob("*.json")
        return path, json.loads(path.read_text())


class Server(Account):
    def __init__(self, work, role):
        self.work = work
        self.role = role
        self.project = f"immich-e2e-{role}-{secrets.token_hex(6)}"
        self.env = work / f"{role}.env"
        self.env.write_text(f"DB_PASSWORD={secrets.token_hex(24)}\n")

    def compose(self, *args):
        return run(
            self.work,
            "docker",
            "compose",
            "-p",
            self.project,
            "-f",
            self.work / "docker-compose.yml",
            "--env-file",
            self.env,
            *args,
        )

    def start(self):
        print(f"Starting {self.project}", flush=True)
        self.compose("up", "-d", "--wait", "--wait-timeout", "150")
        address = self.compose("port", "immich-server", "2283").strip()
        host, port = address.split(":")
        if host != "127.0.0.1":
            raise RuntimeError("Expected loopback port")
        super().__init__(self.work, self.role, int(port))
        user = dict(email="test@example.org", password=secrets.token_hex(18))
        self.api("auth/admin-sign-up", dict(**user, name="Trial"))
        self.login(user)

    def add_user(self, name, *, with_read_key=False):
        user = dict(email=f"{name}@example.org", password=secrets.token_hex(18))
        self.api("admin/users", dict(**user, name=name, shouldChangePassword=False))
        account = Account(self.work, name, self.port)
        account.login(user, with_read_key=with_read_key)
        return account


@contextmanager
def trial():
    for tool in ("docker", "ffmpeg", "immich-archiver"):
        if not shutil.which(tool):
            raise RuntimeError(f"Missing {tool}")
    with ExitStack() as cleanup:
        work = Path(tempfile.mkdtemp(prefix="immich-e2e-"))
        cleanup.callback(shutil.rmtree, work)
        shutil.copy(Path(__file__).with_name("docker-compose.yml"), work)

        def start(role):
            server = Server(work, role)
            cleanup.callback(server.compose, "down", "-v")
            server.start()
            return server

        try:
            yield work, start
        except BaseException:
            if os.environ.get("KEEP_FAILED") == "1":
                cleanup.pop_all()
                print(f"Retained failed test in {work}", flush=True)
            raise
