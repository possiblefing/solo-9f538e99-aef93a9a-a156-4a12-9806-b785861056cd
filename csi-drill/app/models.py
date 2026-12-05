"""Pydantic request/response schemas.

Capacity fields exposed over HTTP are integer GiB. Bytes are included in
status responses for exact accounting.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import List, Literal, Optional

from pydantic import BaseModel, Field

# Receipt lifecycle:
#   pending    - accepted, at least one expansion step still unfinished
#   completed  - both cloud disk and filesystem reached this target
#   superseded - a newer, larger target was accepted before this one finished
ReceiptStatus = Literal["pending", "completed", "superseded"]

# Expansion step names surfaced to the operator.
StepName = Literal[
    "idle",
    "disk_resizing",
    "disk_resize_failed",
    "fs_resizing",
    "fs_resize_failed",
    "completed",
]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class ExpandRequest(BaseModel):
    target_gib: int = Field(..., ge=1, description="Desired PVC capacity in GiB")
    idempotency_key: Optional[str] = Field(
        default=None,
        max_length=128,
        description="Replaying the same key returns the original receipt "
        "without creating a new one.",
    )


class Receipt(BaseModel):
    receipt_id: int
    idempotency_key: Optional[str]
    target_gib: int
    target_bytes: int
    status: ReceiptStatus
    created_at: datetime
    updated_at: datetime
    failure: Optional[str] = None


class WriteRequest(BaseModel):
    offset: int = Field(..., ge=0, description="Write offset inside the volume, bytes")
    length: int = Field(..., ge=1, description="Bytes to write; the whole range "
                                                "must fit in the filesystem capacity")
    pattern: int = Field(default=0x5A, ge=0, le=255)


class WriteRecord(BaseModel):
    offset: int
    length: int
    end: int
    pattern: int
    receipt_id_at_write: Optional[int] = None


class WriteResponse(BaseModel):
    accepted: bool
    reason: Optional[str]
    written: Optional[WriteRecord]
    fs_capacity_bytes: int


class PhaseEvent(BaseModel):
    at: datetime
    step: StepName
    detail: str


class StatusResponse(BaseModel):
    disk_capacity_gib: int
    disk_capacity_bytes: int
    fs_capacity_gib: int
    fs_capacity_bytes: int
    target_gib: int
    target_bytes: int
    current_step: StepName
    blocked_step: Optional[StepName]
    last_error: Optional[str]
    fs_expand_count: int
    disk_expand_count: int
    active_receipt_id: Optional[int]
    receipts: List[Receipt]
    phase_history: List[PhaseEvent]
    writes: List[WriteRecord]


class ConfigResponse(BaseModel):
    disk_resize_delay_s: int
    fs_resize_delay_s: int
    worker_poll_interval_s: float
    fail_next_fs_expansions: int
    fail_next_disk_expansions: int


class FailureInjection(BaseModel):
    fail_next_fs_expansions: int = Field(default=0, ge=0, le=99)
    fail_next_disk_expansions: int = Field(default=0, ge=0, le=99)


# ---------------------------------------------------------------------------
# Cross-availability-zone provisioning drill
# ---------------------------------------------------------------------------

OrderStatus = Literal[
    "queued",            # wait-mode request parked until older disks clean up
    "none",              # request accepted, create not issued yet (transient)
    "creating",          # disk create outstanding (manual completion)
    "created",           # create confirmed and bindable
    "created_unbindable",# create confirmed but cannot bind (frozen/superseded)
    "cleaning",          # soft delete outstanding; still counts as occupancy
    "cleaned",           # delete confirmed; occupancy released
    "cancelled",         # retired before any disk was created
]


class AZCreateRequest(BaseModel):
    zone: str = Field(
        default="",
        description="Target availability zone. Leave empty to auto-pick among "
                    "zones whose sample node is schedulable.",
    )
    mode: Literal["auto", "wait", "prebuild"] = Field(
        default="auto",
        description=(
            "auto: only when the previous order is settled. "
            "wait: switch zones only after the old order's disk cleanup is "
            "confirmed. prebuild: create in another zone now while the old "
            "disk is retired and cleaned up."),
    )


class AZNodeUpdate(BaseModel):
    schedulable: Optional[bool] = Field(
        default=None, description="Whether the sample node accepts Pods")


class AZBindRequest(BaseModel):
    node: Optional[str] = Field(
        default=None,
        description="Optional sample-node name to bind on; must match the "
                    "selected zone's node.",
    )


class AZZone(BaseModel):
    zone: str
    node: str
    schedulable: bool
    creating: int
    created: int
    cleaning: int
    occupancy: int


class AZPodSelection(BaseModel):
    selected_zone: Optional[str]
    selected_node: Optional[str]
    candidates: List[str]
    would_bind: bool


class AZOrder(BaseModel):
    order_id: int
    requested_zone: str
    zone: str
    node: str
    status: OrderStatus
    create_state: str
    effective: bool
    bindable: bool
    frozen_at_create: bool
    disk_live: bool
    create_op_id: Optional[int]
    delete_op_id: Optional[int]
    note: str
    created_at: datetime
    updated_at: datetime


class AZDiskOp(BaseModel):
    op_id: int
    order_id: int
    zone: str
    kind: Literal["create", "delete"]
    state: Literal["creating", "created", "deleting", "deleted"]
    outstanding: bool
    created_at: datetime
    updated_at: datetime


class AZHistoryEvent(BaseModel):
    at: datetime
    kind: str
    detail: str


class AZStatusResponse(BaseModel):
    zones: List[AZZone]
    total_occupancy: int
    schedulable_zones: List[str]
    pod_zone_selection: AZPodSelection
    current_order_id: Optional[int]
    orders: List[AZOrder]
    disk_ops: List[AZDiskOp]
    bound: bool
    bound_order_id: Optional[int]
    bound_zone: Optional[str]
    bound_node: Optional[str]
    bound_at: Optional[datetime]
    allowed_writes: int
    refused_writes: int
    history: List[AZHistoryEvent]


class AZConfigResponse(BaseModel):
    zones: List[str]
    note: str = ("Each zone has one sample node. Disk create/delete completion "
                 "and binding are manual; no wall-clock timing is simulated.")
