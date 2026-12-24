"""Contract test for app/dockerapi.py against a real unix-socket HTTP server.

The manager talks to dockerd over AF_UNIX with nothing but http.client. There is
no docker daemon here (and no SDK involved), so the only way to know the
transport actually works is to serve real HTTP over a real unix socket and point
the client at it — which is what this file does. It is the safety net for
replacing the docker SDK: every behaviour below is one the SDK gives us for free.

Run: python3 tests/test_dockerapi.py     (prints "N checks passed")
"""

from __future__ import annotations

import base64
import copy
import json
import os
import socket
import socketserver
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import dockerapi, dockercompat  # noqa: E402
from app.dockerapi import DockerAPI, DockerAPIError  # noqa: E402

CHECKS = 0
FAILED = 0


def check(name: str, ok: bool, detail: Any = "") -> None:
    global CHECKS, FAILED
    CHECKS += 1
    if not ok:
        FAILED += 1
        print(f"FAIL  {name}  {detail}")


# --- the fake daemon -------------------------------------------------------
CONTAINERS = [
    {"Id": "c0ffee" * 6 + "abcd", "Names": ["/sbx-crawl-a1b2"], "State": "running",
     "Labels": {"app.sandbox.managed": "true"}, "Image": "sandbox-runtime:latest"},
    {"Id": "dead" * 8, "Names": ["/sbx-idle-zzzz"], "State": "exited",
     "Labels": {"app.sandbox.managed": "true"}, "Image": "sandbox-runtime:latest"},
]
IMAGES = [{"Id": "sha256:aa", "RepoTags": ["sandbox-runtime:latest"],
           "RepoDigests": ["sandbox-runtime@sha256:l0cal0"]},
          {"Id": "sha256:bb", "RepoTags": ["<none>:<none>"]}]
VOLUMES = {"Volumes": [{"Name": "sbx-1-data"}, {"Name": "sbx-2-data"}]}
NETWORKS = [{"Name": "sandbox-net"}, {"Name": "sbx-net-1"}]
# docker writes the length big-endian: [stream][pad:3][size:4][payload]
FRAMED_LOGS = (b"\x01\x00\x00\x00\x00\x00\x00\x05hello"
               b"\x02\x00\x00\x00\x00\x00\x00\x06 world")
# exec output: stdout and stderr interleaved, as a real daemon sends it
FRAMED_EXEC = (b"\x01\x00\x00\x00\x00\x00\x00\x03hi\n"
               b"\x02\x00\x00\x00\x00\x00\x00\x04warn"
               b"\x01\x00\x00\x00\x00\x00\x00\x05tail\n")


def _tiny_tar() -> bytes:
    import io
    import tarfile

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        payload = b"file body\n"
        info = tarfile.TarInfo("note.txt")
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


TAR_BYTES = _tiny_tar()
PATH_STAT = base64.b64encode(json.dumps({"name": "note.txt", "size": 10}).encode()).decode()
# image pull progress: one event per line, an error arrives *inside* the stream
PULL_STREAM = (b'{"status":"Pulling from library/alpine"}\n'
               b'{"status":"Digest: sha256:feed"}\n'
               b'{"status":"Status: Downloaded newer image for alpine:3.20"}\n')
PULL_FAIL = b'{"status":"Pulling"}\n{"error":"manifest unknown"}\n'


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    seen: list[tuple[str, str]] = []
    last_body: bytes = b""

    def log_message(self, *args):  # keep the test output clean
        pass

    def _reply(self, status: int, body: Any, ctype: str = "application/json",
               headers: dict[str, str] | None = None) -> None:
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(raw)
        except BrokenPipeError:  # a client that gave up is not a test failure
            self.close_connection = True

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        Handler.last_body = raw
        return raw

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler contract
        Handler.seen.append(("GET", self.path))
        path = self.path.split("?")[0]
        if path == "/_ping":
            return self._reply(200, b"OK", "text/plain")
        if path == "/version":
            return self._reply(200, {"Version": "27.3.1", "ApiVersion": "1.47"})
        if path == "/info":
            return self._reply(200, {"Driver": "overlay2", "NCPU": 4})
        if path == "/containers/json":
            return self._reply(200, CONTAINERS)
        if path == "/images/json":
            return self._reply(200, IMAGES)
        if path == "/volumes":
            return self._reply(200, VOLUMES)
        if path == "/networks":
            return self._reply(200, NETWORKS)
        if path == "/system/df":
            return self._reply(200, {"LayersSize": 1234, "Images": IMAGES})
        parts = path.strip("/").split("/")
        if len(parts) == 3 and parts[0] == "containers":
            ident, tail = parts[1], parts[2]
            if ident == "gone":
                return self._reply(404, {"message": "No such container: gone"})
            if ident == "boom":
                return self._reply(500, {"message": "engine exploded"})
            if tail == "json":
                return self._reply(200, {"Id": ident, "State": {"Status": "running"},
                                         "Image": "sha256:feed",
                                         "Config": {"Image": "sandbox-runtime:latest",
                                                    "Labels": {"app.sandbox.managed": "true"}}})
            if tail == "logs":
                return self._reply(200, FRAMED_LOGS, "application/vnd.docker.raw-stream")
            if tail == "stats":
                return self._reply(200, {"memory_stats": {"usage": 4096, "limit": 1048576},
                                         "cpu_stats": {"cpu_usage": {"total_usage": 10}}})
            if tail == "archive":
                # GET returns the tar, PUT accepts one; the stat rides in a header
                if self.command == "PUT":
                    _ = self._read_body()
                    return self._reply(200, b"", "text/plain")
                if "path=%2Fmissing" in self.path:
                    return self._reply(404, {"message": "Could not find the file /missing"})
                return self._reply(200, TAR_BYTES, "application/x-tar",
                                   {"X-Docker-Container-Path-Stat": PATH_STAT})
        if len(parts) == 3 and parts[0] == "containers" and parts[2] == "exec":
            body = json.loads(self._read_body() or b"{}")
            Handler.seen.append(("EXEC-CREATE", json.dumps(body)))
            return self._reply(201, {"Id": "exec0a1b"})
        if len(parts) == 2 and parts[0] == "containers" and parts[1] == "create":
            body = json.loads(self._read_body() or b"{}")
            Handler.seen.append(("CREATE", json.dumps(body)))
            if "no-such-image" in json.dumps(body):
                return self._reply(404, {"message": "No such image: no-such-image"})
            if "?name=dup" in self.path:
                return self._reply(409, {"message": "Conflict. The container name /dup is already in use"})
            return self._reply(201, {"Id": "newc0ntainer0001", "Warnings": []})
        if len(parts) == 3 and parts[0] == "containers":
            ident, action = parts[1], parts[2]
            if ident == "gone":
                return self._reply(404, {"message": "No such container: gone"})
            if action in ("start", "stop", "kill"):
                _ = self._read_body()
                return self._reply(204, b"", "text/plain")
            if action == "wait":
                return self._reply(200, {"StatusCode": 3, "Error": None})
        if len(parts) == 2 and parts[0] == "containers" and parts[1] not in ("create",):
            if parts[1] == "gone":
                return self._reply(404, {"message": "No such container: gone"})
            Handler.seen.append(("REMOVE", self.path))
            return self._reply(204, b"", "text/plain")
        if len(parts) == 2 and parts[0] == "images" and parts[1] == "prune":
            Handler.seen.append(("IMAGE-PRUNE", self.path))
            return self._reply(200, {"ImagesDeleted": [{"Deleted": "sha256:zz"}],
                                     "SpaceReclaimed": 2048})
        if len(parts) == 2 and parts[0] == "images" and parts[1] != "create":
            Handler.seen.append(("IMAGE-REMOVE", self.path))
            return self._reply(200, [{"Deleted": parts[1]}])
        if len(parts) == 2 and parts[0] == "images" and parts[1] == "create":
            if "badref" in self.path:
                return self._reply(200, PULL_FAIL, "application/json")
            return self._reply(200, PULL_STREAM, "application/json")
        if len(parts) == 2 and parts[0] == "volumes" and parts[1] == "create":
            body = json.loads(self._read_body() or b"{}")
            Handler.seen.append(("VOLUME", json.dumps(body)))
            return self._reply(201, {"Name": body.get("Name", ""), "Driver": "local",
                                     "Labels": body.get("Labels") or {}})
        if len(parts) == 2 and parts[0] == "volumes":
            return self._reply(204, b"", "text/plain")
        if len(parts) == 2 and parts[0] == "networks" and parts[1] == "create":
            body = json.loads(self._read_body() or b"{}")
            Handler.seen.append(("NETWORK-CREATE", json.dumps(body)))
            return self._reply(201, {"Id": "net0a1b2c", "Warning": ""})
        if len(parts) == 3 and parts[0] == "networks" and parts[2] == "connect":
            Handler.seen.append(("NETWORK-CONNECT", self._read_body().decode() or "{}"))
            return self._reply(200, b"", "text/plain")
        if len(parts) == 2 and parts[0] == "networks":
            if parts[1] == "absent":
                return self._reply(404, {"message": "network absent not found"})
            return self._reply(200, {"Name": parts[1], "Id": "net0a1b2c",
                                     "Driver": "bridge", "Internal": True})
        if len(parts) == 3 and parts[0] == "distribution" and parts[2] == "json":
            if "nodist" in parts[1]:
                return self._reply(404, {"message": "manifest for nodist:1 not found"})
            return self._reply(200, {
                "Descriptor": {"mediaType": "application/vnd.oci.image.index.v1+json",
                               "digest": "sha256:regis7ry"},
                "Platforms": [{"architecture": "amd64", "os": "linux"}]})
        if len(parts) == 3 and parts[0] == "exec":
            if parts[2] == "start" and (self.headers.get("Upgrade") or "").lower() == "tcp":
                _ = self._read_body()
                Handler.seen.append(("HIJACK", self.path))
                if parts[1] == "execfail":
                    body = b'{"message":"exec already running"}'
                    self.send_response(500)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return None
                # A real upgrade: 101, then the connection is a duplex byte pipe.
                # "ready\n" rides in the same packet as the head on purpose — it
                # is what the client's replay buffer has to hand back first.
                self.wfile.write(
                    b"HTTP/1.1 101 UPGRADED\r\n"
                    b"Content-Type: application/vnd.docker.raw-stream\r\n"
                    b"Connection: Upgrade\r\n"
                    b"Upgrade: tcp\r\n\r\n"
                    b"ready\n")
                self.close_connection = True
                try:
                    while True:
                        line = self.rfile.readline()
                        if not line:
                            break
                        self.wfile.write(b"echo:" + line)
                except OSError:
                    pass
                return None
            if parts[2] == "start":
                # Not an upgrade: the same exec started as a plain stream.
                _ = self._read_body()
                if parts[1] == "execfail":
                    return self._reply(500, {"message": "exec already running"})
                return self._reply(200, FRAMED_EXEC, "application/vnd.docker.raw-stream")
            if parts[2] == "resize":
                Handler.seen.append(("RESIZE", self.path))
                _ = self._read_body()
                return self._reply(204, b"", "text/plain")
            if parts[2] == "json":
                return self._reply(200, {"ID": parts[1], "Running": False, "ExitCode": 7})
        return self._reply(404, {"message": f"no route for {path}"})

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler contract
        Handler.seen.append(("POST", self.path))
        self.do_GET()

    def do_PUT(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler contract
        Handler.seen.append(("PUT", self.path))
        self.do_GET()

    def do_DELETE(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler contract
        Handler.seen.append(("DELETE", self.path))
        self.do_GET()


class UnixServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True

    def get_request(self):
        request, _ = super().get_request()
        return request, ("unix", 0)


def start_server(sock_path: str) -> UnixServer:
    server = UnixServer(sock_path, Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def main() -> int:
    tmpdir = tempfile.mkdtemp()
    sock_path = os.path.join(tmpdir, "docker.sock")
    server = start_server(sock_path)
    api = DockerAPI(host="unix://" + sock_path, timeout=5)
    try:
        # --- host parsing ---------------------------------------------------
        check("unix:///path parses", dockerapi.unix_path("unix:///var/run/docker.sock")
              == "/var/run/docker.sock")
        check("the two-slash form parses too",
              dockerapi.unix_path("unix://var/run/docker.sock") == "/var/run/docker.sock")
        try:
            dockerapi.unix_path("tcp://1.2.3.4:2375")
            check("tcp:// is refused with a reason", False)
        except DockerAPIError as exc:
            check("tcp:// is refused with a reason", "unix" in str(exc), str(exc))
        check("an empty DOCKER_HOST is refused", _raises(lambda: dockerapi.unix_path("")))

        # --- transport ------------------------------------------------------
        check("ping over AF_UNIX", api.ping() is True)
        version = api.version()
        check("version is parsed", version["Version"] == "27.3.1"
              and version["ApiVersion"] == "1.47", version)
        check("info is parsed", api.info()["Driver"] == "overlay2")

        # --- read paths -----------------------------------------------------
        rows = api.containers(all=True)
        check("containers come back as plain dicts",
              len(rows) == 2 and rows[0]["Labels"]["app.sandbox.managed"] == "true", rows[:1])
        api.containers(filters={"label": "app.sandbox.managed=true"}, limit=5)
        query = Handler.seen[-1][1]
        check("filters travel as docker's json query parameter",
              "filters=%7B%22label%22" in query and "limit=5" in query and "all=1" in query, query)

        one = api.container("c0ffee")
        check("inspect by id", one["State"]["Status"] == "running", one)
        check("a missing container is a 404, not a crash",
              _status(lambda: api.container("gone")) == 404)
        check("an engine error keeps its status and message",
              _status(lambda: api.container("boom")) == 500)

        check("logs strip the 8-byte frame headers",
              api.logs("c0ffee", tail=10) == "hello world", repr(api.logs("c0ffee")))
        check("logs of a missing container is a 404", _status(lambda: api.logs("gone")) == 404)
        check("a tty stream is not mistaken for frames",
              dockerapi.demux(b"plain text") == "plain text")
        check("demux survives a truncated frame",
              dockerapi.demux(b"\x01\x00\x00\x00\x00\x00\x00\x09abc") == "abc")

        stats = api.stats("c0ffee")
        check("stats uses one-shot", stats["memory_stats"]["limit"] == 1048576, stats)
        check("stats asks the daemon not to stream",
              "stream=false" in Handler.seen[-1][1], Handler.seen[-1][1])

        check("images", len(api.images()) == 2)
        check("volumes unwrap the Volumes key", [v["Name"] for v in api.volumes()]
              == ["sbx-1-data", "sbx-2-data"])
        check("networks", len(api.networks()) == 2)
        check("disk usage", api.df()["LayersSize"] == 1234)

        # --- the probe the console shows ------------------------------------
        report = api.probe()
        check("probe is ok", report["ok"] is True and report["ping"] is True, report)
        check("probe reports the engine version", report["version"] == "27.3.1", report)
        check("probe counts what it listed",
              (report["containers"], report["images"], report["volumes"]) == (2, 2, 2), report)

        # --- the SDK-shaped facade over the same transport -------------------
        client = dockercompat.ApiClient(base_url="unix://" + sock_path)
        listed = client.containers.list(all=True)
        first = listed[0]
        check("facade: list returns wrapper objects", len(listed) == 2
              and isinstance(first, dockercompat.Container), listed)
        check("facade: the leading slash is stripped from names",
              first.name == "sbx-crawl-a1b2", first.name)
        check("facade: status comes from the summary's State string",
              first.status == "running" and listed[1].status == "exited",
              [c.status for c in listed])
        check("facade: labels come from the summary's top-level Labels",
              first.labels.get("app.sandbox.managed") == "true", first.labels)
        check("facade: short_id is the first 12 characters",
              first.short_id == first.id[:12] and len(first.short_id) == 12, first.short_id)

        inspected = client.containers.get("c0ffee")
        check("facade: inspect status comes from State.Status",
              inspected.status == "running", inspected.attrs)
        check("facade: inspect labels come from Config.Labels",
              inspected.labels.get("app.sandbox.managed") == "true", inspected.labels)
        check("facade: image tags survive both shapes",
              inspected.image.tags == ["sandbox-runtime:latest"], inspected.image.tags)
        check("facade: a missing container raises NotFound",
              isinstance(_boom(lambda: client.containers.get("gone")), dockercompat.NotFound))
        check("facade: images/volumes/networks/df/info/ping pass through",
              (len(client.images.list()), len(client.volumes.list()),
               len(client.networks.list()), client.df()["LayersSize"],
               client.info()["Driver"], client.ping()) == (2, 2, 2, 1234, "overlay2", True))
        # Unmigrated calls must say so, loudly, with a 501 — never return None
        # and let a caller believe something was stopped.
        for name, call in (
            ("container.attach", lambda: first.attach()),
            ("container.rename", lambda: first.rename("x")),
            ("client.events", lambda: client.events()),
        ):
            exc = _boom(call)
            check(f"facade: {name} refuses to pretend", isinstance(exc, dockerapi.DockerAPIError)
                  and exc.status_code == 501 and "not migrated" in str(exc), repr(exc))
        check("facade: dunder lookups stay AttributeError so copy() works",
              isinstance(_boom(lambda: first.__deepcopy__), AttributeError)
              and copy.copy(first).id == first.id)

        # --- stage 2: exec + archive ----------------------------------------
        exec_id = api.exec_create("c0ffee", ["sh", "-c", "echo hi"],
                                  user="sandbox", workdir="/workspace")
        check("exec_create returns the id the way the SDK does",
              exec_id == {"Id": "exec0a1b"}, exec_id)
        sent = json.loads(Handler.seen[-1][1])
        check("exec_create sends the SDK's field names",
              sent == {"AttachStdout": True, "AttachStderr": True, "Tty": False,
                       "Cmd": ["sh", "-c", "echo hi"], "User": "sandbox",
                       "WorkingDir": "/workspace"}, sent)

        pairs = list(api.exec_stream("exec0a1b"))
        check("exec_stream separates stdout from stderr",
              pairs == [(b"hi\n", b""), (b"", b"warn"), (b"tail\n", b"")], pairs)
        # app/sandbox.py's exec path uses exactly this call: stream=True, demux=True.
        demuxed = list(api.exec_start("exec0a1b", stream=True, demux=True))
        check("exec_start(stream=True, demux=True) yields (out, err) pairs",
              demuxed == [(b"hi\n", b""), (b"", b"warn"), (b"tail\n", b"")], demuxed)
        merged = list(api.exec_start("exec0a1b", stream=True, demux=False))
        check("exec_start(demux=False) merges in arrival order",
              merged == [b"hi\n", b"warn", b"tail\n"], merged)
        check("exec_inspect carries the exit code",
              api.exec_inspect("exec0a1b")["ExitCode"] == 7)

        result = inspected.exec_run(["sh", "-c", "x"], user="root")
        check("facade: exec_run combines output and reports the exit code",
              (result.exit_code, result.output) == (7, b"hi\nwarntail\n"), result)
        demuxed = inspected.exec_run("echo hi", demux=True)
        check("facade: exec_run(demux=True) hands back a (out, err) pair",
              demuxed.output == (b"hi\ntail\n", b"warn"), demuxed.output)
        exc = _boom(lambda: inspected.exec_run(["ls"], stdin=True))
        check("facade: exec_run refuses the kwargs it cannot honour",
              isinstance(exc, dockerapi.DockerAPIError) and exc.status_code == 501
              and "stdin" in str(exc), repr(exc))
        check("a failed exec start is an engine error, not a hang",
              _status(lambda: api.exec_start("execfail")) == 500)

        _ = api.get_archive("c0ffee", "/workspace/note.txt")
        check("get_archive streams the tar and reads the stat header",
              b"".join(_[0]) == TAR_BYTES and _[1] == {"name": "note.txt", "size": 10}, _[1])
        check("a missing path on get_archive is a 404",
              _status(lambda: api.get_archive("c0ffee", "/missing")) == 404)

        check("put_archive reports success", api.put_archive("c0ffee", "/workspace", TAR_BYTES))
        check("put_archive sends the tar verbatim with a known length",
              Handler.last_body == TAR_BYTES, len(Handler.last_body))
        check("a missing container on put_archive is a 404",
              _status(lambda: api.put_archive("gone", "/workspace", TAR_BYTES)) == 404)

        stream, stat = inspected.get_archive("/workspace/note.txt")
        check("facade: get_archive hands back the SDK's (stream, stat) pair",
              b"".join(stream) == TAR_BYTES and stat["size"] == 10, stat)
        check("facade: put_archive passes through",
              inspected.put_archive("/workspace", TAR_BYTES) is True)
        check("facade: logs decode the frame headers",
              inspected.logs(tail=5) == b"hello world")

        # --- stage 2, third cut: lifecycle + pull ---------------------------
        created = client.containers.create(
            "sandbox-runtime:latest",
            ["sleep", "infinity"],
            name="sbx-new",
            labels={"app.sandbox.managed": "true", "sandbox.id": "abc123"},
            environment={"HOME": "/home/sandbox", "SANDBOX_ID": "abc123"},
            working_dir="/workspace",
            hostname="sbx-new",
            volumes={"sbx-home": {"bind": "/home/sandbox", "mode": "rw"},
                     "sbx-work": {"bind": "/workspace", "mode": "rw"}},
            ports={"22/tcp": ("127.0.0.1", 2222)},
            mem_limit="2g",
            memswap_limit="2g",
            nano_cpus=2_000_000_000,
            pids_limit=512,
            read_only=True,
            tmpfs={"/tmp": "size=64m"},
            cap_drop=["ALL"],
            cap_add=["CHOWN"],
            security_opt=["no-new-privileges:true"],
            log_config={"type": "json-file", "config": {"max-size": "10m"}},
            init=True,
            network="sandbox-net",
        )
        sent = json.loads(Handler.seen[-1][1])
        host = sent.get("HostConfig") or {}
        check("create: the container id comes back wrapped",
              created.id == "newc0ntainer0001", created.id)
        check("create: name travels as a query parameter", "name=sbx-new" in Handler.seen[-1][1]
              or "?name=sbx-new" in [s for k, s in Handler.seen if k == "POST"][-1], Handler.seen[-1])
        check("create: binds are docker's source:target:mode strings",
              host.get("Binds") == ["sbx-home:/home/sandbox:rw", "sbx-work:/workspace:rw"],
              host.get("Binds"))
        check("create: ports become PortBindings plus ExposedPorts",
              host.get("PortBindings") == {"22/tcp": [{"HostIp": "127.0.0.1", "HostPort": "2222"}]}
              and sent.get("ExposedPorts") == {"22/tcp": {}},
              (host.get("PortBindings"), sent.get("ExposedPorts")))
        check("create: limits land on the HostConfig names docker uses",
              (host.get("Memory"), host.get("MemorySwap"), host.get("NanoCpus"),
               host.get("PidsLimit")) == ("2g", "2g", 2000000000, 512), host)
        check("create: read-only rootfs, tmpfs, caps and security_opt map across",
              (host.get("ReadonlyRootfs"), host.get("Tmpfs"), host.get("CapDrop"),
               host.get("CapAdd"), host.get("SecurityOpt"))
              == (True, {"/tmp": "size=64m"}, ["ALL"], ["CHOWN"],
                  ["no-new-privileges:true"]), host)
        check("create: log config keeps type and options",
              host.get("LogConfig") == {"Type": "json-file", "Config": {"max-size": "10m"}},
              host.get("LogConfig"))
        check("create: init and the network ride along",
              host.get("Init") is True and host.get("NetworkMode") == "sandbox-net"
              and sent.get("NetworkingConfig") == {"EndpointsConfig": {"sandbox-net": {}}}, sent)
        check("create: env is the SDK's KEY=value list",
              sent.get("Env") == ["HOME=/home/sandbox", "SANDBOX_ID=abc123"], sent.get("Env"))
        check("create: working dir, hostname and labels are top-level",
              (sent.get("WorkingDir"), sent.get("Hostname"),
               sent.get("Labels", {}).get("sandbox.id")) == ("/workspace", "sbx-new", "abc123"), sent)

        exc = _boom(lambda: client.containers.create("no-such-image"))
        check("create: a missing image is NotFound",
              isinstance(exc, dockercompat.NotFound), repr(exc))
        exc = _boom(lambda: client.containers.create("img", name="dup"))
        check("create: a taken name is Conflict",
              isinstance(exc, dockercompat.Conflict), repr(exc))
        exc = _boom(lambda: client.containers.create("img", pid_mode="host"))
        check("create: unmapped kwargs refuse instead of silently dropping",
              isinstance(exc, dockerapi.DockerAPIError) and exc.status_code == 501
              and "pid_mode" in str(exc), repr(exc))

        created.start()
        check("lifecycle: start flips the local status", created.status == "running")
        created.stop(timeout=3)
        check("lifecycle: stop flips it back", created.status == "exited")
        check("lifecycle: wait returns the exit code docker reports",
              created.wait(timeout=30)["StatusCode"] == 3)
        created.reload()
        check("lifecycle: reload re-reads inspect into the same object",
              created.status == "running" and created.labels.get("app.sandbox.managed") == "true",
              created.attrs)
        created.remove(force=True, v=True)
        check("lifecycle: remove asks for force and volume cleanup",
              any(k == "REMOVE" and "force=1" in s and "v=1" in s for k, s in Handler.seen),
              Handler.seen[-1])
        exc = _boom(lambda: client.containers.get("gone").remove(force=True))
        check("lifecycle: removing a gone container is NotFound",
              isinstance(exc, dockercompat.NotFound), repr(exc))

        pulled = client.images.pull("alpine:3.20")
        check("pull: returns the resolved reference", pulled.tags == ["alpine:3.20"], pulled.tags)
        check("pull: asks for the tag separately", "tag=3.20" in
              [s for k, s in Handler.seen if k == "POST" and "/images/create" in s][-1])
        exc = _boom(lambda: client.images.pull("badref:1.0"))
        check("pull: an error inside the progress stream becomes an exception",
              isinstance(exc, dockerapi.DockerAPIError) and "manifest unknown" in str(exc),
              repr(exc))
        check("images.remove passes force/noprune",
              client.images.remove("sandbox-runtime:latest", noprune=True) is not None
              and "noprune=1" in [s for k, s in Handler.seen if k == "IMAGE-REMOVE"][-1])

        # --- stage 2: digests without a pull, and the update path's shapes ---
        pulls_before = len([s for k, s in Handler.seen if k == "POST" and "/images/create" in s])
        check("registry: the digest is read off /distribution, not a pull",
              api.image_registry_data("alpine:3.20") == "sha256:regis7ry")
        check("registry: no layer download was triggered",
              len([s for k, s in Handler.seen if k == "POST" and "/images/create" in s])
              == pulls_before)
        exc = _boom(lambda: api.image_registry_data("nodist:1"))
        check("registry: an unknown manifest is NotFound",
              isinstance(exc, dockerapi.NotFound), repr(exc))

        reg = client.images.get_registry_data("sandbox-runtime:latest")
        check("facade: get_registry_data exposes the digest as .id like docker-py",
              reg.id == "sha256:regis7ry", reg.id)
        check("facade: get_registry_data also answers RepoDigests, so both readers agree",
              reg.attrs["RepoDigests"] == ["sandbox-runtime:latest@sha256:regis7ry"], reg.attrs)

        image = client.images.get("sandbox-runtime:latest")
        check("facade: images.get carries attrs, not a bare summary dict",
              isinstance(image.attrs, dict) and image.attrs.get("Id") == "sha256:aa",
              getattr(image, "attrs", None))
        check("facade: images.get reads RepoDigests for the local digest check",
              image.attrs.get("RepoDigests") == ["sandbox-runtime@sha256:l0cal0"], image.attrs)
        check("facade: images.get accepts an id prefix",
              client.images.get("sha256:aa").id == "sha256:aa")
        exc = _boom(lambda: client.images.get("nothing:0"))
        check("facade: images.get on an absent ref is NotFound",
              isinstance(exc, dockercompat.NotFound), repr(exc))

        client.containers.create(
            "sandbox-runtime:latest", name="helper-1", entrypoint=["bash", "-lc", "true"],
            volumes_from=["sbx-1-data"], remove=True, user="root", network_mode="none")
        created = json.loads([s for k, s in Handler.seen if k == "CREATE"][-1])
        host = created["HostConfig"]
        check("create: volumes_from maps to HostConfig.VolumesFrom",
              host.get("VolumesFrom") == ["sbx-1-data"], host.get("VolumesFrom"))
        check("create: run(remove=True) maps to AutoRemove so the daemon cleans up",
              host.get("AutoRemove") is True, host.get("AutoRemove"))

        _ = inspected.logs()
        check("logs: the default tail means all, the way docker-py does it",
              "tail=all" in [s for k, s in Handler.seen if "/logs" in s][-1],
              [s for k, s in Handler.seen if "/logs" in s][-1])

        # --- stage 2 finale: the interactive terminal's hijacked tty --------
        tty_exec = api.exec_create("c0ffee", ["bash", "-l"], stdin=True, tty=True,
                                   user="sandbox", workdir="/workspace",
                                   environment={"TERM": "xterm-256color"})
        body = json.loads([s for k, s in Handler.seen if k == "EXEC-CREATE"][-1])
        check("tty: exec_create attaches stdin when the terminal needs to type",
              body["AttachStdin"] is True and body["Tty"] is True, body)
        check("tty: exec_create keeps the tty id the SDK returns",
              tty_exec == {"Id": "exec0a1b"}, tty_exec)

        tty = api.exec_start(tty_exec["Id"], socket=True, tty=True)
        check("tty: exec_start(socket=True) hijacks instead of raising 501",
              isinstance(tty, dockerapi.HijackedSocket), type(tty))
        check("tty: the request really asked for an upgrade",
              any(k == "HIJACK" for k, _ in Handler.seen))
        first = tty.recv(64)
        check("tty: bytes that arrived with the 101 are replayed first",
              first == b"ready\n", first)
        tty.sendall(b"ping\n")
        echoed = tty.recv(64)
        check("tty: the socket is a live duplex pipe after the upgrade",
              echoed == b"echo:ping\n", echoed)
        tty.close()
        check("tty: closing twice is not an error",
              _boom(lambda: tty.close()) is None)

        check("tty: exec_resize posts h/w so the shell gets SIGWINCH",
              api.exec_resize(tty_exec["Id"], height=30, width=100) is True
              and "h=30" in [s for k, s in Handler.seen if k == "RESIZE"][-1]
              and "w=100" in [s for k, s in Handler.seen if k == "RESIZE"][-1],
              [s for k, s in Handler.seen if k == "RESIZE"])

        exc = _boom(lambda: api.exec_start("execfail", socket=True, tty=True))
        check("tty: a refused upgrade surfaces the engine's own message",
              isinstance(exc, dockerapi.DockerAPIError) and "exec already running" in str(exc),
              repr(exc))

        volume = client.volumes.create(name="sbx-home", labels={"app.sandbox.managed": "true"})
        check("volumes: create returns the named volume", volume.name == "sbx-home", volume.name)
        check("volumes: labels travel in the create body",
              json.loads([s for k, s in Handler.seen if k == "VOLUME"][-1])["Labels"]
              == {"app.sandbox.managed": "true"})
        client.volumes.get("sbx-1-data").remove(force=True)
        check("volumes: get + remove by name",
              any(k == "DELETE" and "/volumes/sbx-1-data" in s and "force=1" in s
                  for k, s in Handler.seen))

        net = client.networks.create("sbx-net", driver="bridge", internal=True,
                                     labels={"app.sandbox.managed": "true"})
        check("networks: create returns a handle", net.name == "sbx-net" and net.id == "net0a1b2c",
              (net.name, net.id))
        body = json.loads([s for k, s in Handler.seen if k == "NETWORK-CREATE"][-1])
        check("networks: internal + driver + dedupe flag are sent",
              body["Internal"] is True and body["Driver"] == "bridge"
              and body["CheckDuplicate"] is True, body)
        net.remove()
        check("networks: remove by name",
              any(k == "DELETE" and "/networks/sbx-net" in s for k, s in Handler.seen))
        exc = _boom(lambda: client.networks.get("absent"))
        check("networks: a missing network is NotFound",
              isinstance(exc, dockercompat.NotFound), repr(exc))
        check("networks: get reads the live object",
              client.networks.get("sandbox-net").attrs["Internal"] is True)
        # 1.8.6: the manager's own call sites, exercised through the facade the
        # way app/sandbox.py uses them (raw rows are not enough for any of these).
        volumes = client.volumes.list(filters={"label": "app.sandbox.managed=true"})
        check("volumes: list returns objects, not rows",
              [v.name for v in volumes] == ["sbx-1-data", "sbx-2-data"] and
              all(hasattr(v, "attrs") for v in volumes), volumes)
        last = [s for k, s in Handler.seen if k == "GET" and s.startswith("/volumes?")][-1]
        import urllib.parse as _up
        sent = json.loads(_up.parse_qs(_up.urlparse(last).query)["filters"][0])
        check("volumes: filters are encoded the way the engine wants them",
              sent == {"label": ["app.sandbox.managed=true"]}, sent)

        imgs = client.images.list(name="sandbox-runtime")
        check("images: list(name=) matches on the repository part",
              [i.id for i in imgs] == ["sha256:aa"], [i.id for i in imgs])
        check("images: list returns objects with tags",
              imgs[0].tags == ["sandbox-runtime:latest"], imgs[0].tags)
        dangling = client.images.list(filters={"dangling": True})
        last = [s for k, s in Handler.seen if k == "GET" and s.startswith("/images/json")][-1]
        sent = json.loads(_up.parse_qs(_up.urlparse(last).query)["filters"][0])
        check("images: a bool filter becomes [\"true\"]",
              sent == {"dangling": ["true"]}, sent)
        check("images: the filter is read back as an object list",
              len(dangling) == len(IMAGES), dangling)
        report = client.images.prune(filters={"dangling": True})
        check("images: prune reports what the engine reclaimed",
              report.get("SpaceReclaimed") == 2048 and
              report.get("ImagesDeleted") == [{"Deleted": "sha256:zz"}], report)
        check("images: prune sends its filter", any(
            k == "IMAGE-PRUNE" and "filters=" in s for k, s in Handler.seen))

        nets = client.networks.list(names=["sandbox-net"])
        check("networks: list(names=) filters client-side",
              [n.name for n in nets] == ["sandbox-net"], [n.name for n in nets])
        check("networks: list returns objects with attrs",
              nets[0].attrs["Name"] == "sandbox-net", nets[0].attrs)
        check("networks: list(names=) with no match is empty",
              client.networks.list(names=["nope"]) == [])
        client.networks.get("sandbox-net").connect("c0ffee")
        conn = [s for k, s in Handler.seen if k == "NETWORK-CONNECT"][-1]
        check("networks: connect posts the container id", json.loads(conn) == {"Container": "c0ffee"},
              conn)

        exc = _boom(lambda: client.containers.run("img", detach=False))
        check("run(detach=False) refuses instead of pretending to wait",
              isinstance(exc, dockerapi.DockerAPIError) and exc.status_code == 501, repr(exc))
    finally:
        server.shutdown()
        server.server_close()

    # --- failure modes are answers, not tracebacks --------------------------
    dead = DockerAPI(host="unix:///nonexistent/docker.sock", timeout=2)
    check("a missing socket is a 503", _status(dead.ping) == 503)
    dead_report = dead.probe()
    check("probe explains a missing socket instead of raising",
          dead_report["ok"] is False and "does not exist" in dead_report["reason"], dead_report)

    # A socket that exists but never answers must not hang forever.
    quiet_path = os.path.join(tempfile.mkdtemp(), "quiet.sock")
    quiet = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    quiet.bind(quiet_path)
    quiet.listen(1)  # accept-ish but never respond
    try:
        slow = DockerAPI(host="unix://" + quiet_path, timeout=1)
        check("a silent socket times out as 504", _status(slow.ping) == 504)
    finally:
        quiet.close()

    print(f"{CHECKS} checks passed" if not FAILED else f"{FAILED} FAILED of {CHECKS}")
    return 1 if FAILED else 0


def _raises(fn) -> bool:
    try:
        fn()
    except DockerAPIError:
        return True
    return False


def _boom(fn):
    """Run fn, returning whatever it raised (or None if it returned)."""
    try:
        fn()
    except BaseException as exc:  # noqa: BLE001 - the point is to inspect it
        return exc
    return None


def _status(fn) -> int:
    try:
        fn()
    except DockerAPIError as exc:
        return exc.status_code
    return 0


if __name__ == "__main__":
    sys.exit(main())
