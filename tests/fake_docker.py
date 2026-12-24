"""A tiny in-process stand-in for the Docker Engine API.

It exists so the manager can be exercised end-to-end (create / exec / file IO /
delete / GC) on machines where a real docker daemon cannot run — CI, nested
containers, restricted VMs.

It does NOT provide isolation: commands run as the current user inside a temp
directory. Never use it outside tests.
"""

from __future__ import annotations

import io
import os
import posixpath
import random
import shutil
import subprocess
import tarfile
import time
from pathlib import Path
from types import SimpleNamespace

# The fake raises the manager's own not-found type, which is now the only
# member of NOT_FOUND_ERRORS (the SDK left in 1.8.6).
from app.dockerapi import NotFound
from app.dockerapi import NotFound as ImageNotFound


class FakeImage:
    def __init__(self, name: str, digest: str = "sha256:" + "0" * 64) -> None:
        self.name = name
        self.id = digest
        self.tags = [name]
        repo = name.split("@", 1)[0].rsplit(":", 1)[0]
        self.attrs = {
            "RepoTags": [name],
            "Id": digest,
            "RepoDigests": [f"{repo}@{digest}"],
            "Created": int(time.time()) - 3600,
            "Size": 512 * 1024 * 1024,
        }


class FakeVolume:
    def __init__(self, client: "FakeDockerClient", name: str, labels: dict) -> None:
        self._client = client
        self.name = name
        self.attrs = {"Name": name, "Labels": dict(labels)}
        self.path = client.root / "volumes" / name
        self.path.mkdir(parents=True, exist_ok=True)

    def remove(self, force: bool = False) -> None:
        self._client._drop_volume(self.name)


class FakeNetwork:
    def __init__(self, client: "FakeDockerClient", name: str, labels: dict) -> None:
        self._client = client
        self.name = name
        self.attrs = {"Name": name, "Labels": dict(labels)}

    def remove(self) -> None:
        self._client._drop_network(self.name)


class FakeExecStream:
    def __init__(self, frames: list[tuple[bytes, bytes]]) -> None:
        self._frames = frames
        self._closed = False

    def __iter__(self):
        for out, err in self._frames:
            yield (out or None, err or None)

    def close(self) -> None:
        self._closed = True


class FakeAPI:
    """The subset of docker.APIClient that app/sandbox.py actually calls."""

    def __init__(self, client: "FakeDockerClient") -> None:
        self._client = client
        self._execs: dict[str, dict] = {}

    def exec_create(self, container, cmd, stdout=True, stderr=True, tty=False,
                    stdin=False, user="", workdir=None, **_kwargs) -> dict:
        exec_id = f"exec-{len(self._execs):04d}"
        self._execs[exec_id] = {
            "container": container,
            "cmd": list(cmd),
            "user": user or "root",
            "workdir": workdir,
            "exit_code": None,
            "frames": [],
        }
        return {"Id": exec_id}

    def exec_start(self, exec_id, detach=False, tty=False, stream=False,
                   socket=False, demux=False) -> FakeExecStream:
        record = self._execs[exec_id]
        container = self._client._containers[record["container"]]
        frames, code = container._run_argv(
            record["cmd"], record["user"], record["workdir"]
        )
        record["exit_code"] = code
        return FakeExecStream(frames)

    def exec_inspect(self, exec_id) -> dict:
        record = self._execs[exec_id]
        return {"ExitCode": record["exit_code"], "Running": record["exit_code"] is None}

    def exec_resize(self, exec_id, height=24, width=80) -> None:
        """The fake has no pty; resizing is a no-op, like ttyd without a client."""
        return None


class FakeContainerLogs:
    def __init__(self) -> None:
        self.status = "running"

    def reload(self) -> None:
        return None


class FakeContainer:
    def __init__(self, client: "FakeDockerClient", config: dict, image: str) -> None:
        self._client = client
        self.id = "c" + "".join(random.choice("0123456789abcdef") for _ in range(63))
        self.name = config.get("name") or f"fake_{self.id[:8]}"
        self.labels = dict(config.get("labels") or {})
        self.status = "created"
        self.attrs = {
            "Id": self.id,
            "Name": self.name,
            "State": {"Status": "created"},
            "Config": {"Labels": self.labels},
            "NetworkSettings": {"Networks": {"sandbox-net": {"IPAddress": "172.28.0.9"}}},
        }
        self._config = config
        self._env = dict(config.get("environment") or {})
        self._read_only = bool(config.get("read_only"))
        self.dir = client.root / "containers" / self.id
        (self.dir / "workspace").mkdir(parents=True)
        (self.dir / "home").mkdir(parents=True)
        self._binds = {}
        for vol_name, bind in (config.get("volumes") or {}).items():
            host = client._volumes[vol_name].path if vol_name in client._volumes else Path(vol_name)
            self._binds[bind["bind"]] = Path(host)
        # Docker lets a command walk from a shared parent (tar -C /vol work home),
        # so mirror that parent inside the fake engine. Ordinary commands see
        # symlinks to the binds; a tar command gets real copies swapped in for
        # the duration (see _materialise), because a tar of a symlink stores the
        # link, not the volume's files.
        self._mirrors: dict[str, tuple[Path, dict[str, Path]]] = {}
        for parent in {posixpath.dirname(root) for root in list(self._binds)}:
            if not parent or parent == "/" or parent in self._binds:
                continue
            vroot = (self.dir / parent.lstrip("/")).resolve()
            vroot.mkdir(parents=True, exist_ok=True)
            children: dict[str, Path] = {}
            for child, host in list(self._binds.items()):
                if posixpath.dirname(child) != parent:
                    continue
                host.mkdir(parents=True, exist_ok=True)
                children[posixpath.basename(child)] = host
                link = vroot / posixpath.basename(child)
                if not link.exists() and not link.is_symlink():
                    link.symlink_to(host, target_is_directory=True)
            self._mirrors[parent] = (vroot, children)
            self._binds[parent] = vroot
        self.attrs["Mounts"] = [
            {"Source": str(host), "Destination": bind}
            for bind, host in self._binds.items()
            if bind in ("/workspace", "/home/sandbox")
        ]
        self._entrypoint = config.get("entrypoint")
        self._exit_code = 0
        self.logs_text = b""

    # -- docker-py surface --------------------------------------------------

    def start(self) -> None:
        self.status = "running"
        self.attrs["State"]["Status"] = "running"
        if self._entrypoint:
            frames, self._exit_code = self._run_argv(list(self._entrypoint), "root", "/")
            self.logs_text = b"".join(f[0] + f[1] for f in frames)
            if self._exit_code != 0:
                self.status = "exited"

    def stop(self, timeout: int | None = None) -> None:
        self.status = "exited"
        self.attrs["State"]["Status"] = "exited"

    def pause(self) -> None:
        self.status = "paused"
        self.attrs["State"]["Status"] = "paused"
        self.attrs["State"]["Paused"] = True

    def unpause(self) -> None:
        self.status = "running"
        self.attrs["State"]["Status"] = "running"
        self.attrs["State"]["Paused"] = False

    def wait(self, timeout: int | None = None) -> dict:
        return {"StatusCode": self._exit_code}

    def logs(self, tail=None, timestamps=False, stdout=True, stderr=True, since=None) -> bytes:
        text = self.logs_text or b"fake log line\n"
        if tail:
            lines = text.decode("utf-8", "replace").splitlines()[-int(tail):]
            text = ("\n".join(lines) + "\n").encode()
        return text

    def reload(self) -> None:
        self.attrs["State"]["Status"] = self.status

    def stats(self, stream: bool = False) -> dict:
        """Deterministic sample: 2 cpus online, 40 % busy, 512 MiB of 2 GiB used."""
        return {
            "read": "2026-11-30T00:00:00Z",
            "cpu_stats": {
                "cpu_usage": {"total_usage": 400_000_000, "percpu_usage": [1, 2]},
                "system_cpu_usage": 1_000_000_000,
                "online_cpus": 2,
            },
            "precpu_stats": {
                "cpu_usage": {"total_usage": 300_000_000, "percpu_usage": [1, 2]},
                "system_cpu_usage": 900_000_000,
                "online_cpus": 2,
            },
            "memory_stats": {
                "usage": 768 * 1024 * 1024,
                "limit": 2 * 1024 * 1024 * 1024,
                "stats": {"cache": 256 * 1024 * 1024},
            },
            "pids_stats": {"current": 7},
            "networks": {"eth0": {"rx_bytes": 4096, "tx_bytes": 2048}},
        }

    def remove(self, force: bool = False) -> None:
        self._client._drop_container(self.id)

    def exec_run(self, cmd, user="", workdir=None, demux=False, **_kwargs):
        frames, code = self._run_argv(list(cmd), user or "root", workdir)
        out = b"".join(f[0] for f in frames)
        err = b"".join(f[1] for f in frames)
        if demux:
            return SimpleNamespace(exit_code=code, output=(out, err))
        return SimpleNamespace(exit_code=code, output=out + err)

    def get_archive(self, path: str):
        host = self._translate(path)
        if not host.exists():
            raise NotFound(f"no such file: {path}")
        if host.is_dir():
            raise NotFound("fake engine only archives single files")
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as tar:
            info = tarfile.TarInfo(name=posixpath.basename(path.rstrip("/")))
            payload = host.read_bytes()
            info.size = len(payload)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(payload))
        buffer.seek(0)
        return iter([buffer.getvalue()]), {"name": path, "size": host.stat().st_size}

    def put_archive(self, path: str, data: bytes) -> bool:
        host = self._translate(path)
        if not host.exists():
            raise NotFound(f"no such directory: {path}")
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            for member in tar.getmembers():
                if not member.isfile():
                    continue
                handle = tar.extractfile(member)
                target = host / posixpath.basename(member.name)
                target.write_bytes(handle.read() if handle else b"")
                os.chmod(target, member.mode or 0o644)
        return True

    # -- helpers ------------------------------------------------------------

    def _translate(self, path: str) -> Path:
        # Already a host path (e.g. `$PWD` reported back by a command that ran
        # inside this fake engine): keep it verbatim instead of nesting it.
        engine = str(self._client.root)
        if path == engine or path.startswith(engine + "/"):
            return Path(path)
        for root, host in self._binds.items():
            if path == root or path.startswith(root + "/"):
                rest = path[len(root):].lstrip("/")
                return host / rest if rest else host
        return self.dir / posixpath.normpath(path).lstrip("/")

    def _materialise(self) -> list[tuple[Path, Path]]:
        """Swap the mirror's symlinks for real copies (so tar archives files)."""
        swapped: list[tuple[Path, Path]] = []
        for vroot, children in self._mirrors.values():
            for name, host in children.items():
                link = vroot / name
                if link.is_symlink():
                    link.unlink()
                if not link.exists():
                    host.mkdir(parents=True, exist_ok=True)
                    shutil.copytree(host, link, dirs_exist_ok=True, symlinks=True)
                swapped.append((link, host))
        return swapped

    def _dematerialise(self, swapped: list[tuple[Path, Path]], writeback: bool) -> None:
        """Copy any extraction back into the volume, then restore the symlinks."""
        for link, host in swapped:
            if writeback and link.is_dir() and not link.is_symlink():
                shutil.rmtree(host, ignore_errors=True)
                host.mkdir(parents=True, exist_ok=True)
                shutil.copytree(link, host, dirs_exist_ok=True, symlinks=True)
            if link.is_dir() and not link.is_symlink():
                shutil.rmtree(link, ignore_errors=True)
            if link.is_symlink():
                link.unlink()
            host.mkdir(parents=True, exist_ok=True)
            link.symlink_to(host, target_is_directory=True)

    def _run_argv(self, argv: list[str], user: str, workdir: str | None):
        argv = list(argv)

        # The manager asks the container to canonicalise a path before touching
        # it (`sh -c 'realpath -m ...'`). Answer it the way a container would:
        # resolve the symlink chain, then translate the answer back into
        # container space. Without that translation a legit `/workspace/x` would
        # come back as a host path and every file call would be refused; with it,
        # a link pointing at the host's /etc comes back as `/etc` and the guard
        # fires exactly like it does against a real daemon.
        if len(argv) >= 5 and argv[0] == "sh" and argv[1] == "-c" and "realpath -m" in argv[2]:
            asked = argv[4]
            real = Path(os.path.realpath(self._translate(asked)))
            for root, host in self._binds.items():
                if root == "/":
                    continue
                base = Path(os.path.realpath(host))
                if real == base or str(real).startswith(str(base) + os.sep):
                    tail = str(real)[len(str(base)):]
                    return [((root.rstrip("/") + tail).encode(), b"")], 0
            return [(str(real).encode(), b"")], 0

        # `chown` is a no-op here; everything already belongs to the caller.
        if argv and argv[0] in {"chown", "chown -R"}:
            return [], 0

        limit = None
        if argv and argv[0] == "timeout":
            limit = float(argv[3])
            argv = argv[4:]

        # In a real container the volumes are mounted at these paths; here we
        # rewrite them to the fake engine's directories, including inside shell
        # scripts (`bash -lc 'tar -C /vol ...'`).
        for root, host in self._binds.items():
            if root == "/":
                continue
            argv = [a.replace(root, str(host)) for a in argv]

        argv = [
            str(self._translate(a))
            if a.startswith("/") and any(
                a == root or a.startswith(root + "/") for root in self._binds
            )
            else a
            for a in argv
        ]
        cwd = self._translate(workdir) if workdir else (
            self._binds.get("/workspace")
            or next(iter(self._binds.values()), self.dir)
        )
        cwd.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env.update({k: v for k, v in self._env.items() if k in {"HOME", "USER", "LANG", "TERM"}})
        env["HOME"] = str(self._binds.get("/home/sandbox", self.dir / "home"))

        # `tar -C /vol work home` must see real files, not the mirror's symlinks.
        swapped: list[tuple[Path, Path]] = []
        extracting = any("tar" in a and " -x" in a for a in argv)
        if self._mirrors and any("tar" in a for a in argv):
            swapped = self._materialise()
        try:
            proc = subprocess.run(
                argv,
                cwd=str(cwd),
                env=env,
                capture_output=True,
                timeout=limit,
            )
            return [(proc.stdout, proc.stderr)], proc.returncode
        except subprocess.TimeoutExpired as exc:
            return [(exc.stdout or b"", exc.stderr or b"")], 124
        except FileNotFoundError as exc:
            return [(b"", str(exc).encode())], 127
        finally:
            if swapped:
                self._dematerialise(swapped, extracting)


class FakeDockerClient:
    """Mimics docker.DockerClient / docker.APIClient closely enough for the manager."""

    def __init__(self, root: str | Path, image: str = "sandbox-runtime:latest") -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.image = image
        self._containers: dict[str, FakeContainer] = {}
        self._volumes: dict[str, FakeVolume] = {}
        self._networks: dict[str, FakeNetwork] = {}
        self.api = FakeAPI(self)
        # Self-update testing: what the "registry" serves, and what is cached
        # locally. A pull moves the local digest onto the registry one.
        self.remote_digest = "sha256:" + "0" * 64
        self.local_digest = "sha256:" + "0" * 64
        self.pull_count = 0
        self.images = SimpleNamespace(
            get=self._get_image,
            pull=self._pull_image,
            list=lambda **_: [FakeImage(image, self.local_digest)],
            get_registry_data=self._get_registry_data,
            prune=self._prune_images,
            remove=self._remove_image,
        )
        self.containers = SimpleNamespace(
            create=self._create_container,
            get=self._get_container,
            list=self._list_containers,
        )
        self.volumes = SimpleNamespace(
            create=self._create_volume,
            get=self._get_volume,
            list=self._list_volumes,
        )
        self.networks = SimpleNamespace(
            create=self._create_network,
            get=self._get_network,
            list=self._list_networks,
        )

    # -- images / ping ------------------------------------------------------

    def ping(self) -> bool:
        return True

    def info(self) -> dict:
        return {
            "ServerVersion": "fake-24.0",
            "NCPU": 8,
            "MemTotal": 16 * 1024 ** 3,
            "Containers": len(self._containers),
            "Images": 1,
            "Driver": "overlay2",
            "OperatingSystem": "Fake Linux",
        }

    def _pull_image(self, name: str, **_kwargs) -> FakeImage:
        if name != self.image:
            raise ImageNotFound(f"no such image: {name}")
        self.pull_count += 1
        # A pull only moves the tag when the registry moved; re-pulling an
        # unchanged tag keeps the local digest as it is.
        self.local_digest = self.remote_digest
        return FakeImage(name, self.local_digest)

    def _prune_images(self, filters=None) -> dict:
        self.prune_count = getattr(self, "prune_count", 0) + 1
        return {"ImagesDeleted": [{"Deleted": "sha256:dead"}], "SpaceReclaimed": 1024 * 1024}

    def _remove_image(self, name: str, force: bool = False, noprune: bool = False) -> None:
        # Only the manager's own extra tags are droppable; the runtime tag stays.
        if name == self.image:
            raise APIError("conflict: image is in use by a container")
        self.removed_tags = getattr(self, "removed_tags", [])
        self.removed_tags.append(name)

    def df(self) -> dict:
        return {
            "Images": [{"Size": 512 * 1024 * 1024}],
            "Volumes": [{"UsageData": {"Size": 32 * 1024 * 1024}}],
            "Containers": [],
            "BuildCache": [],
        }

    def _get_image(self, name: str) -> FakeImage:
        if name != self.image:
            raise ImageNotFound(f"no such image: {name}")
        return FakeImage(name, self.local_digest)

    def _get_registry_data(self, name: str):
        if name != self.image:
            raise ImageNotFound(f"no such image: {name}")
        return SimpleNamespace(id=self.remote_digest)

    # -- containers ---------------------------------------------------------

    def _create_container(self, image, name=None, **kwargs) -> FakeContainer:
        self._get_image(image)
        if any(c.name == name for c in self._containers.values()):
            raise ValueError(f"name conflict: {name}")
        for vol_name in (kwargs.get("volumes") or {}):
            if vol_name.startswith("/"):
                Path(vol_name).mkdir(parents=True, exist_ok=True)
                continue
            self._get_volume(vol_name)
        config = dict(kwargs)
        config["name"] = name
        container = FakeContainer(self, config, image)
        self._containers[container.id] = container
        return container

    def _get_container(self, ident: str) -> FakeContainer:
        for key, container in self._containers.items():
            if ident in (key, container.name, container.id):
                return container
        raise NotFound(f"no such container: {ident}")

    def _list_containers(self, all: bool = False, filters: dict | None = None):
        wanted = (filters or {}).get("label")
        items = list(self._containers.values())
        if wanted:
            key, _, value = wanted.partition("=")
            items = [c for c in items if c.labels.get(key) == value]
        return [c for c in items if all or c.status == "running"]

    def _drop_container(self, ident: str) -> None:
        container = self._get_container(ident)
        if container.status == "running":
            container.status = "removed"
        shutil.rmtree(container.dir, ignore_errors=True)
        self._containers.pop(container.id, None)

    # -- volumes ------------------------------------------------------------

    def _create_volume(self, name: str, labels: dict | None = None) -> FakeVolume:
        if name in self._volumes:
            return self._volumes[name]
        volume = FakeVolume(self, name, labels or {})
        self._volumes[name] = volume
        return volume

    def _get_volume(self, name: str) -> FakeVolume:
        if name not in self._volumes:
            raise NotFound(f"no such volume: {name}")
        return self._volumes[name]

    def _list_volumes(self, filters: dict | None = None):
        wanted = (filters or {}).get("label")
        items = list(self._volumes.values())
        if wanted:
            key, _, value = wanted.partition("=")
            items = [v for v in items if v.attrs["Labels"].get(key) == value]
        return items

    def _drop_volume(self, name: str) -> None:
        volume = self._get_volume(name)
        shutil.rmtree(volume.path, ignore_errors=True)
        self._volumes.pop(name, None)

    # -- networks -----------------------------------------------------------

    def _create_network(self, name: str, driver="bridge", internal=False,
                        labels: dict | None = None) -> FakeNetwork:
        if name in self._networks:
            return self._networks[name]
        network = FakeNetwork(self, name, labels or {})
        network.attrs["Driver"] = driver
        network.attrs["Internal"] = internal
        self._networks[name] = network
        return network

    def _get_network(self, name: str) -> FakeNetwork:
        if name not in self._networks:
            raise NotFound(f"no such network: {name}")
        return self._networks[name]

    def _list_networks(self, names: list[str] | None = None, filters: dict | None = None):
        items = list(self._networks.values())
        if names:
            items = [n for n in items if any(w in n.name for w in names)]
        return items

    def _drop_network(self, name: str) -> None:
        self._get_network(name)
        self._networks.pop(name, None)

    # -- misc ---------------------------------------------------------------

    def close(self) -> None:
        return None
