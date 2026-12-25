"""Request / response schemas."""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field

from . import config


class CreateSandboxRequest(BaseModel):
    name: Optional[str] = Field(
        default=None,
        max_length=40,
        description="Human readable label, used only to build the container name.",
    )
    ttl_seconds: Optional[int] = Field(
        default=None,
        ge=0,
        le=7 * 24 * 3600,
        description="Lifetime in seconds. 0 = never auto-collect (permanent). "
        "None = SANDBOX_DEFAULT_TTL, capped by SANDBOX_MAX_TTL.",
    )
    cpus: float = Field(default=config.DEFAULT_CPUS, gt=0, le=8)
    memory: str = Field(default=config.DEFAULT_MEMORY, max_length=16)
    pids_limit: int = Field(default=config.DEFAULT_PIDS, ge=16, le=4096)
    network: Literal["default", "none"] = "default"
    ssh: bool = Field(default=True, description="Expose an sshd endpoint for this sandbox.")
    template: Optional[str] = Field(
        default="base",
        max_length=32,
        description="Image preset from SANDBOX_TEMPLATES (base / python / node, or your own).",
    )
    requested_by: Optional[str] = Field(default=None, max_length=64)
    labels: dict[str, str] = Field(default_factory=dict)


class KeyCreateRequest(BaseModel):
    label: str = Field(min_length=1, max_length=48, description="Who or what this key is for.")
    scope: Literal["read", "write", "admin"] = Field(
        default="write", description="read = inspect, write = everything a sandbox needs"
    )
    max_sandboxes: Optional[int] = Field(
        default=None, ge=0, le=1000, description="How many sandboxes this key may own (0/None = no cap)."
    )
    max_ttl: Optional[int] = Field(
        default=None, ge=0, le=7 * 24 * 3600, description="Hard ceiling on ttl_seconds (0/None = no cap)."
    )
    rpm: Optional[int] = Field(
        default=None, ge=0, le=100000, description="Requests per minute allowed for this key."
    )


class SessionRequest(BaseModel):
    key: str = Field(min_length=8, max_length=200, description="A valid API key; traded for a cookie.")


class PruneRequest(BaseModel):
    images: bool = True
    snapshots: bool = False
    dry_run: bool = False


class SnapshotRequest(BaseModel):
    label: Optional[str] = Field(default=None, max_length=32)


class RestoreRequest(BaseModel):
    snapshot_id: str = Field(min_length=6, max_length=32)


class SnapshotNoteRequest(BaseModel):
    """1.12.0：给一份快照起个名字、写一句备注。只动这两列，别的都别碰。"""

    label: Optional[str] = Field(None, max_length=40)
    note: Optional[str] = Field(None, max_length=200)


class CloneRequest(BaseModel):
    """Fork a sandbox out of one of its own snapshots."""

    snapshot_id: str = Field(min_length=6, max_length=32)
    name: Optional[str] = Field(default=None, max_length=40)
    ttl_seconds: Optional[int] = Field(default=None, ge=0, le=7 * 24 * 3600)


class TLSRequest(BaseModel):
    hosts: list[str] = Field(default_factory=list, max_length=8)
    regenerate: bool = Field(default=False, description="Overwrite the existing pair.")


class RestoreTrashRequest(BaseModel):
    """从回收站恢复：名字可以改，寿命可以重给，其余照旧（形状来自删除时的整行）。

    名字不能叫 `RestoreRequest`——那个已经属于「从快照还原」了，ruff 会报重定义。
    """

    name: Optional[str] = Field(None, min_length=1, max_length=40)
    ttl_seconds: Optional[int] = Field(None, gt=0, le=7 * 24 * 3600)


class RenewRequest(BaseModel):
    ttl_seconds: int = Field(ge=0, le=7 * 24 * 3600, description="0 = make it permanent")


class UpdateRequest(BaseModel):
    restart: bool = Field(
        default=False,
        description="Restart the manager container after a successful pull, "
        "so the new build actually loads.",
    )


class ExecRequest(BaseModel):
    command: str = Field(min_length=1, max_length=100_000)
    timeout: int = Field(default=config.EXEC_DEFAULT_TIMEOUT, ge=1, le=config.EXEC_MAX_TIMEOUT)
    workdir: Optional[str] = Field(default=None, max_length=512)


class ExecResult(BaseModel):
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool = False
    truncated: bool = False
    duration_ms: int
    cwd: Optional[str] = None


class SshInfo(BaseModel):
    host: str
    port: int
    user: str = "sandbox"
    public_key: Optional[str] = None
    private_key: Optional[str] = None
    command: Optional[str] = None


class SandboxInfo(BaseModel):
    id: str
    name: str
    container_id: str
    status: str
    created_at: str
    expires_at: Optional[str] = None
    ttl_remaining: Optional[int] = None
    permanent: bool = False
    cpus: float
    memory: str
    pids_limit: int
    workspace_volume: str
    home_volume: str
    requested_by: Optional[str] = None
    share_token: Optional[str] = None
    ssh: Optional[SshInfo] = None
    image: Optional[str] = None
    template: Optional[str] = None
    # docker HEALTHCHECK state (healthy/unhealthy/starting/unknown), when present
    health: Optional[str] = None
    # True while this process is running a long call on the sandbox (an exec, a
    # snapshot copy). `status: running` means the container is up; `busy` means
    # something is *using* it, so the idle sweep is keeping its hands off.
    busy: bool = False
    # What it is busy with, for the card only: "exec" | "snapshot" | "restore".
    # `busy` still answers the only question that matters (keep your hands off);
    # these two just let the UI say "执行中 3 分钟" instead of a bare chip.
    # Both None when not busy, and both go away with the call — nothing is stored.
    busy_kind: Optional[str] = None
    busy_since: Optional[float] = None
    # operator bookkeeping: free-form key/value labels + a one-line note, kept in
    # the database only (docker labels are frozen at container creation).
    labels: dict = Field(default_factory=dict)
    note: Optional[str] = None


class SandboxPatch(BaseModel):
    """Everything an operator may change after the fact. Absent = leave alone."""

    name: Optional[str] = Field(None, min_length=1, max_length=64)
    note: Optional[str] = None
    labels: Optional[dict] = None


class SandboxPublic(BaseModel):
    """What the owner of a share link is allowed to see."""

    name: str
    status: str
    created_at: str
    expires_at: Optional[str] = None
    ttl_remaining: Optional[int] = None
    permanent: bool = False
    cpus: float
    memory: str


class MkdirRequest(BaseModel):
    path: str = Field(..., min_length=1)


class RenameRequest(BaseModel):
    path: str = Field(..., min_length=1)
    to: str = Field(..., min_length=1)
