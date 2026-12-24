"""Contract test for app/dockerapi.py against a real unix-socket HTTP server.

The manager talks to dockerd over AF_UNIX with nothing but http.client. There is
no docker daemon here (and no SDK involved), so the only way to know the
transport actually works is to serve real HTTP over a real unix socket and point
the client at it — which is what this file does. It is the safety net for
replacing the docker SDK: every behaviour below is one the SDK gives us for free.

Run: python3 tests/test_dockerapi.py     (prints "N checks passed")
"""

from __future__ import annotations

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
IMAGES = [{"Id": "sha256:aa", "RepoTags": ["sandbox-runtime:latest"]},
          {"Id": "sha256:bb", "RepoTags": ["<none>:<none>"]}]
VOLUMES = {"Volumes": [{"Name": "sbx-1-data"}, {"Name": "sbx-2-data"}]}
NETWORKS = [{"Name": "sandbox-net"}, {"Name": "sbx-net-1"}]
# docker writes the length big-endian: [stream][pad:3][size:4][payload]
FRAMED_LOGS = (b"\x01\x00\x00\x00\x00\x00\x00\x05hello"
               b"\x02\x00\x00\x00\x00\x00\x00\x06 world")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    seen: list[tuple[str, str]] = []

    def log_message(self, *args):  # keep the test output clean
        pass

    def _reply(self, status: int, body: Any, ctype: str = "application/json") -> None:
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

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
        return self._reply(404, {"message": f"no route for {path}"})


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
            ("container.stop", lambda: first.stop()),
            ("containers.run", lambda: client.containers.run("img")),
            ("images.pull", lambda: client.images.pull("img")),
            ("client.events", lambda: client.events()),
        ):
            exc = _boom(call)
            check(f"facade: {name} refuses to pretend", isinstance(exc, dockerapi.DockerAPIError)
                  and exc.status_code == 501 and "not migrated" in str(exc), repr(exc))
        check("facade: dunder lookups stay AttributeError so copy() works",
              isinstance(_boom(lambda: first.__deepcopy__), AttributeError)
              and copy.copy(first).id == first.id)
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
