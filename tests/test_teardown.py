"""Deleting a sandbox must succeed in one shot, even when the host pushes back.

`SandboxManager.delete` = pre-delete snapshot (best effort) -> `_teardown`
(container + volumes + network) -> `store.delete`. Before 1.8.8 the volume and
network steps only caught "not found", so any other engine answer — `409` while
a snapshot/restore helper still mounts the volume, a `500` from a wedged daemon,
`403` on a stale socket — bubbled out as a 500 *after* the container had already
been force-removed. The result was the worst of both worlds:

* the row stayed in sqlite, so the sandbox still showed up in the console,
* its container was gone, so `drift` reported it forever and every retry of
  `DELETE /api/sandboxes/{id}` hit the same volume and failed again,
* the only way out was editing the database by hand.

Now every step degrades to "log it, keep going", leftovers come back as names
and are logged plus alerted, and `drift` still lists the orphan volumes.

Run: python3 tests/test_teardown.py     (prints "N checks passed")
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import sandbox as sandbox_mod  # noqa: E402
from app.dockerapi import Conflict, DockerAPIError, NotFound  # noqa: E402
from app.sandbox import SandboxManager  # noqa: E402

CHECKS = 0
FAILED = 0


def check(name: str, ok: bool, detail: object = "") -> None:
    global CHECKS, FAILED
    CHECKS += 1
    if not ok:
        FAILED += 1
        print(f"FAIL  {name}  {detail}")


class FakeVolume:
    def __init__(self, name: str, owner: "FakeClient") -> None:
        self.name = name
        self._owner = owner

    def remove(self, force: bool = False) -> None:
        self._owner.calls.append(("volume.remove", self.name, force))
        exc = self._owner.volume_error.get(self.name)
        if exc is not None:
            raise exc


class FakeNetwork:
    def __init__(self, name: str, owner: "FakeClient") -> None:
        self.name = name
        self._owner = owner

    def remove(self) -> None:
        self._owner.calls.append(("network.remove", self.name))
        exc = self._owner.network_error.get(self.name)
        if exc is not None:
            raise exc


class FakeContainer:
    def __init__(self, cid: str, owner: "FakeClient") -> None:
        self.id = cid
        self._owner = owner

    def remove(self, force: bool = False) -> None:
        self._owner.calls.append(("container.remove", self.id, force))
        exc = self._owner.container_error
        if exc is not None:
            raise exc


class _Collection:
    def __init__(self, owner: "FakeClient", kind: str) -> None:
        self._owner = owner
        self._kind = kind

    def get(self, name: str):
        self._owner.calls.append((f"{self._kind}.get", name))
        errors = {
            "container": self._owner.container_get_error,
            "volume": self._owner.volume_get_error,
            "network": self._owner.network_get_error,
        }[self._kind]
        if errors is not None:
            raise errors
        if self._kind == "container":
            return FakeContainer(name, self._owner)
        if self._kind == "volume":
            return FakeVolume(name, self._owner)
        return FakeNetwork(name, self._owner)


class FakeClient:
    """Just enough docker surface for `_teardown`, with per-call failure injection."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.volume_error: dict[str, Exception] = {}
        self.network_error: dict[str, Exception] = {}
        self.container_error: Exception | None = None
        self.container_get_error: Exception | None = None
        self.volume_get_error: Exception | None = None
        self.network_get_error: Exception | None = None
        self.containers = _Collection(self, "container")
        self.volumes = _Collection(self, "volume")
        self.networks = _Collection(self, "network")


class FakeStore:
    def __init__(self, records: list[dict]) -> None:
        self.records = {r["id"]: dict(r) for r in records}
        self.deleted: list[str] = []

    def get(self, sid: str):
        return self.records.get(sid)

    def delete(self, sid: str) -> None:
        self.deleted.append(sid)
        self.records.pop(sid, None)

    def list(self):
        return list(self.records.values())


def record(sid: str = "sbx1") -> dict:
    return {
        "id": sid,
        "name": "demo",
        "container_id": f"cid-{sid}",
        "home_volume": f"vol-{sid}-home",
        "work_volume": f"vol-{sid}-work",
        "network_name": f"net-{sid}",
        "image": "sandbox-runtime:latest",
    }


def manager_with(store: FakeStore, client: FakeClient) -> SandboxManager:
    mgr = SandboxManager.__new__(SandboxManager)  # no engine, no sqlite
    mgr._client = client
    mgr._store = store
    mgr._status_cache = (0.0, None) if hasattr(mgr, "_status_cache") else None
    return mgr


def test_clean_delete() -> None:
    client = FakeClient()
    store = FakeStore([record()])
    mgr = manager_with(store, client)
    raised = None
    try:
        mgr.delete("sbx1")
    except Exception as exc:  # noqa: BLE001
        raised = exc
    check("a clean delete does not raise", raised is None, raised)
    check("a clean delete removes the row", store.deleted == ["sbx1"], store.deleted)
    check("container is force-removed",
          ("container.remove", "cid-sbx1", True) in client.calls, client.calls)
    check("both volumes are force-removed",
          ("volume.remove", "vol-sbx1-home", True) in client.calls
          and ("volume.remove", "vol-sbx1-work", True) in client.calls, client.calls)
    check("the network is removed", ("network.remove", "net-sbx1") in client.calls, client.calls)

    clean = FakeClient()
    check("a clean teardown reports no leftovers",
          manager_with(FakeStore([record("sbx2")]), clean)._teardown(record("sbx2")) == [],
          clean.calls)


def test_volume_conflict() -> None:
    """The 1.8.8 bug: a 409 on the volume used to abort the delete with a 500."""
    client = FakeClient()
    client.volume_error["vol-sbx1-home"] = Conflict("volume is in use")
    store = FakeStore([record()])
    mgr = manager_with(store, client)
    raised = None
    try:
        mgr.delete("sbx1")
    except Exception as exc:  # noqa: BLE001 - the point is that it must not happen
        raised = exc
    check("a volume 409 does not abort DELETE", raised is None, raised)
    check("the row is still dropped", store.deleted == ["sbx1"], store.deleted)
    check("the failing volume is attempted and the other one still succeeds",
          ("volume.remove", "vol-sbx1-work", True) in client.calls, client.calls)
    check("the network is still removed", ("network.remove", "net-sbx1") in client.calls,
          client.calls)


def test_network_and_container_failures() -> None:
    client = FakeClient()
    client.network_error["net-sbx1"] = DockerAPIError("daemon said 500", 500)
    client.container_error = DockerAPIError("cannot remove a running container", 409)
    store = FakeStore([record()])
    mgr = manager_with(store, client)
    raised = None
    try:
        mgr.delete("sbx1")
    except Exception as exc:  # noqa: BLE001
        raised = exc
    check("a network 500 does not abort DELETE", raised is None, raised)
    check("a container 409 does not abort DELETE", raised is None, raised)
    check("the row is dropped even when nothing could be removed",
          store.deleted == ["sbx1"], store.deleted)


def test_lookups_that_raise() -> None:
    """`containers.get` failing is not the same as "already gone"."""
    client = FakeClient()
    client.volume_get_error = DockerAPIError("unix socket timeout", 503)
    store = FakeStore([record()])
    mgr = manager_with(store, client)
    raised = None
    try:
        mgr.delete("sbx1")
    except Exception as exc:  # noqa: BLE001
        raised = exc
    check("a volume lookup timeout does not abort DELETE", raised is None, raised)
    check("the row is dropped after a volume lookup timeout",
          store.deleted == ["sbx1"], store.deleted)


def test_teardown_reports_leftovers() -> None:
    client = FakeClient()
    client.volume_error["vol-sbx1-home"] = Conflict("in use")
    client.network_error["net-sbx1"] = DockerAPIError("busy", 409)
    store = FakeStore([record()])
    mgr = manager_with(store, client)
    leftover = mgr._teardown(record())
    check("leftover volume is reported by name", "vol-sbx1-home" in leftover, leftover)
    check("leftover network is reported by name", "net-sbx1" in leftover, leftover)
    check("a volume that was removed is not reported", "vol-sbx1-work" not in leftover, leftover)
    check("`_teardown` returns a list", isinstance(leftover, list), type(leftover))


def test_already_gone_is_quiet() -> None:
    client = FakeClient()
    client.volume_error["vol-sbx1-home"] = NotFound("no such volume")
    client.network_error["net-sbx1"] = NotFound("no such network")
    client.container_error = NotFound("no such container")
    store = FakeStore([record()])
    mgr = manager_with(store, client)
    leftover = mgr._teardown(record())
    check("already-gone volumes are not leftovers", leftover == [], leftover)
    check("already-gone containers are not leftovers", leftover == [], leftover)


def test_reconcile_drops_dead_records() -> None:
    """Startup reconcile has the same "never leave a zombie row" contract."""
    client = FakeClient()
    client.container_get_error = NotFound("container removed outside the manager")
    client.volume_error["vol-sbx1-home"] = Conflict("in use")
    store = FakeStore([record()])
    mgr = manager_with(store, client)
    raised = None
    try:
        mgr._reconcile()
    except Exception as exc:  # noqa: BLE001
        raised = exc
    check("reconcile does not raise on a refused volume", raised is None, raised)
    check("reconcile drops the record whose container vanished",
          store.deleted == ["sbx1"], store.deleted)


def test_gc_survives_leftovers() -> None:
    client = FakeClient()
    client.volume_error["vol-sbx1-home"] = Conflict("in use")
    store = FakeStore([record()])
    store.expired = lambda now: list(store.records.values())  # type: ignore[attr-defined]
    store.purge_share_links = lambda _age: 0  # type: ignore[attr-defined]
    mgr = manager_with(store, client)
    mgr._prune_snapshots = lambda: 0  # type: ignore[method-assign]
    mgr._status_cache = None  # 1.6.x managers cache here; 1.8.x uses _invalidate_status
    removed = mgr.collect_garbage()
    check("GC still counts the sandbox as reaped", removed == 1, removed)
    check("GC still drops the row", store.deleted == ["sbx1"], store.deleted)


def test_alert_on_leftovers() -> None:
    """The operator hears about leftover volumes once, not on every retry."""
    sent: list[tuple] = []
    original = sandbox_mod.notify.alert

    def capture(event, dedupe_key=None, **fields):
        sent.append((event, dedupe_key, fields))

    sandbox_mod.notify.alert = capture  # type: ignore[assignment]
    try:
        client = FakeClient()
        client.volume_error["vol-sbx1-home"] = Conflict("in use")
        store = FakeStore([record()])
        mgr = manager_with(store, client)
        mgr.delete("sbx1")
        # A clean delete on a healthy client must stay silent.
        mgr2 = manager_with(FakeStore([record("sbx9")]), FakeClient())
        mgr2.delete("sbx9")
    finally:
        sandbox_mod.notify.alert = original
    check("a delete with leftovers raises one alert", len(sent) == 1, sent)
    if sent:
        event, dedupe_key, fields = sent[0]
        check("the alert event is sandbox_leftovers", event == "sandbox_leftovers", event)
        check("the alert is deduped per sandbox", dedupe_key == "sbx1", dedupe_key)
        check("the alert names the leftover volume",
              fields.get("names") == "vol-sbx1-home", fields.get("names"))


def main() -> int:
    logging.disable(logging.CRITICAL)  # these tests log failures on purpose
    test_clean_delete()
    test_volume_conflict()
    test_network_and_container_failures()
    test_lookups_that_raise()
    test_teardown_reports_leftovers()
    test_already_gone_is_quiet()
    test_reconcile_drops_dead_records()
    test_gc_survives_leftovers()
    test_alert_on_leftovers()
    print(f"{CHECKS} checks passed" if not FAILED else f"{FAILED} FAILED of {CHECKS}")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
