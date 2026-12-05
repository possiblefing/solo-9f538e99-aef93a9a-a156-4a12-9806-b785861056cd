"""Cross-availability-zone volume provisioning drill (simulated CSI controller).

场景
----
一块 PVC 要落到某个可用区；每个可用区只有**一个样例节点**。控制器（本模块）
负责选区、下发建盘、最终允许 Pod 绑定。值班员控制：

* 每个节点是否可调度；
* 申请落区（留空 = 自动挑一个可调度区）；
* 已下发的**建盘**何时完成（手动确认）；
* 旧盘的**删盘**何时完成（手动确认）；
* 何时允许 Pod 绑定（只认当前有效的成功建盘）。

编码的业务规则
--------------
1. **只在有可调度节点时选区建盘。** 指定区的节点不可调度则拒绝（409）；
   自动选区跳过不可调度区；全部不可调度则拒绝（409）。
2. **建盘完成前节点被停调度，这次建盘就不能绑定。** 值班员在建盘在途期间
   把该区节点切到不可调度，会为这次建盘打上"冻结"标记；此后即使把节点恢复
   可调度，这次建盘仍是 `bindable=false`。确认建盘时节点若仍不可调度，同样
   视为冻结。
3. **另一区可调度时可换区：**
   * `wait`：旧单必须先收尾（旧盘的删盘确认完成），才接受新单；
   * `prebuild`：立刻在另一区建新盘，旧单退出为当前单并进入清理；
     只有**最新**的当前单建盘成功后才可绑定。
4. **绑定只认当前有效的成功建盘。** 被新单取代、或建盘期间被停调度的旧盘
   一律不可绑定，转入清理。
5. **旧盘从建出到删盘确认都计入本区实占。** `occupancy` 包含在途建盘、
   已建出但被取代/不可绑定的盘、以及软删后等待确认的盘；删盘确认才释放。
6. **试写**沿用单 PVC 扩容演练的规则（整段落在文件系统容量内才收下）。
   绑定前一律拒绝（无论范围）；绑定后行为与原演练完全一致。
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from .errors import ConflictError, NotFoundError, UnprocessableError
from .models import AZCreateRequest, AZNodeUpdate

_HISTORY_LIMIT = 80

# Order disk lifecycle (``create_state``):
#   queued     - wait-mode request parked until older disks finish cleanup
#   none       - initial value before a create is issued (never stays here)
#   creating   - disk create outstanding (counts as occupancy)
#   created    - disk exists, create confirmed (counts as occupancy)
#   cleaning   - disk soft-deleted, delete outstanding (counts as occupancy)
#   cleaned    - delete confirmed (no longer occupancy)
#   cancelled  - retired before any create was issued (never occupancy)
LIVE_STATES = ("creating", "created", "cleaning")


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class _Node:
    name: str
    schedulable: bool = True


@dataclass
class _Order:
    order_id: int
    requested_zone: str  # "" means auto
    zone: str
    create_state: str = "none"
    bindable: bool = False
    frozen_at_create: bool = False
    effective: bool = False
    note: str = ""
    create_op_id: Optional[int] = None
    delete_op_id: Optional[int] = None
    created_at: datetime = None  # type: ignore[assignment]
    updated_at: datetime = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.created_at is None:
            self.created_at = _now()
        if self.updated_at is None:
            self.updated_at = self.created_at

    def touch(self, note: Optional[str] = None) -> None:
        if note is not None:
            self.note = note
        self.updated_at = _now()

    @property
    def live(self) -> bool:
        return self.create_state in LIVE_STATES


@dataclass
class _DiskOp:
    op_id: int
    order_id: int
    zone: str
    kind: str  # "create" | "delete"
    state: str  # "creating" | "created" | "deleting" | "deleted"
    created_at: datetime
    updated_at: datetime

    def touch(self, state: str) -> None:
        self.state = state
        self.updated_at = _now()

    @property
    def outstanding(self) -> bool:
        return self.state in ("creating", "deleting")


@dataclass
class _Record:
    at: datetime
    kind: str
    detail: str


class AzStore:
    """Cross-AZ provisioning state, all mutations guarded by one lock."""

    def __init__(self, zones: List[str]) -> None:
        self._lock = asyncio.Lock()
        self.reset(zones)

    @property
    def lock(self) -> asyncio.Lock:
        return self._lock

    # ------------------------------------------------------------------ reset
    def reset(self, zones: List[str]) -> None:
        self.zones = list(zones)
        self.nodes: Dict[str, _Node] = {
            zone: _Node(name=f"node-{zone}") for zone in self.zones
        }
        self._orders: Dict[int, _Order] = {}
        self._ops: Dict[int, _DiskOp] = {}
        self._next_order_id = 1
        self._next_op_id = 1
        self.current_order_id: Optional[int] = None
        self.bound_order_id: Optional[int] = None
        self.bound_zone: Optional[str] = None
        self.bound_node: Optional[str] = None
        self.bound_at: Optional[datetime] = None
        self.allowed_writes = 0
        self.refused_writes = 0
        self.history: List[_Record] = []
        self._record("reset", f"zones {self.zones}; one sample node each")

    # ---------------------------------------------------------------- helpers
    def _record(self, kind: str, detail: str) -> None:
        self.history.append(_Record(at=_now(), kind=kind, detail=detail))
        if len(self.history) > _HISTORY_LIMIT:
            del self.history[:-_HISTORY_LIMIT]

    def _order_or_404(self, order_id: int) -> _Order:
        order = self._orders.get(order_id)
        if order is None:
            raise NotFoundError(f"unknown order #{order_id}")
        return order

    def _op_or_404(self, op_id: int) -> _DiskOp:
        op = self._ops.get(op_id)
        if op is None:
            raise NotFoundError(f"unknown disk operation #{op_id}")
        return op

    def _zone_or_404(self, zone: str) -> _Node:
        node = self.nodes.get(zone)
        if node is None:
            raise NotFoundError(
                f"unknown availability zone {zone!r}; known: {self.zones}")
        return node

    def _current(self) -> Optional[_Order]:
        if self.current_order_id is None:
            return None
        return self._orders.get(self.current_order_id)

    def _schedulable_zones(self) -> List[str]:
        return [z for z in self.zones if self.nodes[z].schedulable]

    def _occupancy_counts(self, zone: str) -> Tuple[int, int, int]:
        creating = created = cleaning = 0
        for order in self._orders.values():
            if order.zone != zone:
                continue
            if order.create_state == "creating":
                creating += 1
            elif order.create_state == "created":
                created += 1
            elif order.create_state == "cleaning":
                cleaning += 1
        return creating, created, cleaning

    def _zone_occupancy(self, zone: str) -> int:
        return sum(self._occupancy_counts(zone))

    def _unsettled(self, exclude: Optional[int] = None) -> List[_Order]:
        return [o for o in self._orders.values()
                if o.live and o.order_id != exclude]

    def _pick_zone(self, requested: str) -> str:
        """Rule 1: zone choice only considers schedulable nodes."""
        if requested:
            node = self._zone_or_404(requested)
            if not node.schedulable:
                raise ConflictError(
                    f"zone {requested!r} has no schedulable node; a disk may only "
                    "be created in a zone whose sample node is schedulable"
                )
            return requested
        schedulable = self._schedulable_zones()
        if not schedulable:
            raise ConflictError(
                "no schedulable node in any zone; cannot choose a zone to create "
                "a disk"
            )
        # Least-occupied schedulable zone, tie-broken by declaration order.
        return min(
            schedulable,
            key=lambda z: (self._zone_occupancy(z), self.zones.index(z)),
        )

    # -------------------------------------------------------------- new order
    async def request_volume(self, body: AZCreateRequest) -> dict:
        async with self._lock:
            mode = body.mode
            if mode not in ("auto", "wait", "prebuild"):
                raise UnprocessableError(
                    f"mode must be auto/wait/prebuild, got {mode!r}")
            if self.bound_order_id is not None:
                raise ConflictError(
                    f"volume already bound by order #{self.bound_order_id} in "
                    f"{self.bound_zone}; reset the drill to request another"
                )
            zone = self._pick_zone(body.zone)
            current = self._current()

            if mode == "auto":
                others = self._unsettled()
                if others:
                    raise ConflictError(
                        "auto mode requires prior disks to finish cleanup; "
                        "still unsettled: " + self._describe(others) +
                        ". Use mode='wait' to queue behind them, or "
                        "mode='prebuild' to create in another zone now.")
            elif mode == "wait":
                # Retire the previous live order so it can never bind; queue
                # the new order behind every still-unsettled disk. The create
                # starts only once those disks' deletes are confirmed.
                if current is not None and current.live:
                    self._retire(current, "retired by wait-mode takeover")
            elif mode == "prebuild":
                if current is not None and current.live:
                    if zone == current.zone:
                        raise ConflictError(
                            f"prebuild needs another zone; current order "
                            f"#{current.order_id} is already live in "
                            f"{current.zone}")
                    self._retire(current, "retired by prebuild takeover")

            order = _Order(
                order_id=self._next_order_id,
                requested_zone=body.zone,
                zone=zone,
            )
            self._next_order_id += 1
            self._orders[order.order_id] = order
            if current is not None:
                current.effective = False
            order.effective = True
            self.current_order_id = order.order_id
            # A newer request always wins the bind slot; any older queued order
            # that never started a create is cancelled so it cannot start later.
            for queued in self._orders.values():
                if (queued.order_id != order.order_id
                        and queued.create_state == "queued"):
                    queued.create_state = "cancelled"
                    queued.bindable = False
                    queued.touch("cancelled: a newer request took the current slot")
                    self._record(
                        "queue_cancel",
                        f"order #{queued.order_id}: queued create cancelled because "
                        f"order #{order.order_id} became current")

            if mode == "wait":
                others = self._unsettled(exclude=order.order_id)
                if others:
                    order.create_state = "queued"
                    order.touch("wait mode: queued behind " + self._describe(others)
                                + "; create starts after their disks are cleaned")
                    self._record("queue", f"order #{order.order_id} queued for "
                                          f"{zone} behind " + self._describe(others))
                else:
                    self._start_create(order, note="mode=wait")
                    self._record("request", f"order #{order.order_id} selected "
                                            f"{zone} (mode=wait) and issued create "
                                            f"op #{order.create_op_id}")
            else:
                self._start_create(order, note=f"mode={mode}")
                self._record("request", f"order #{order.order_id} selected {zone} "
                                        f"(mode={mode}) and issued create op "
                                        f"#{order.create_op_id}")
            return self._status_locked()

    def _describe(self, orders: List[_Order]) -> str:
        return ", ".join(
            f"#{o.order_id}({o.zone}:{self._order_status(o)})" for o in orders)

    def _start_create(self, order: _Order, note: str) -> None:
        op = _DiskOp(
            op_id=self._next_op_id,
            order_id=order.order_id,
            zone=order.zone,
            kind="create",
            state="creating",
            created_at=_now(),
            updated_at=_now(),
        )
        self._next_op_id += 1
        self._ops[op.op_id] = op
        order.create_op_id = op.op_id
        order.create_state = "creating"
        order.bindable = False
        order.touch(note)
        self._record(
            "disk_create",
            f"order #{order.order_id}: create op #{op.op_id} issued in "
            f"{order.zone}; completion is manual",
        )

    def _retire(self, order: _Order, reason: str) -> None:
        """Take an order out of the 'effective' slot and start its cleanup."""
        order.effective = False
        order.bindable = False
        order.touch(reason)
        if order.create_state == "creating":
            # The create op is still outstanding; when it is confirmed the
            # order becomes unbindable and cleanup starts then (occupancy is
            # counted the whole time). Nothing to delete *yet*.
            self._record(
                "retire",
                f"order #{order.order_id} retired ({reason}); outstanding "
                f"create op #{order.create_op_id} will land as unbindable",
            )
            return
        if order.create_state == "created":
            self._start_cleanup(order, reason)
            return
        self._record("retire",
                     f"order #{order.order_id} retired ({reason}); "
                     f"create_state={order.create_state}")

    def _start_cleanup(self, order: _Order, reason: str) -> None:
        """Soft-delete a created disk; it stays occupancy until confirmation."""
        if order.create_state != "created":
            return
        op = _DiskOp(
            op_id=self._next_op_id,
            order_id=order.order_id,
            zone=order.zone,
            kind="delete",
            state="deleting",
            created_at=_now(),
            updated_at=_now(),
        )
        self._next_op_id += 1
        self._ops[op.op_id] = op
        order.delete_op_id = op.op_id
        order.create_state = "cleaning"
        order.bindable = False
        order.touch(reason)
        self._record(
            "disk_delete",
            f"order #{order.order_id}: delete op #{op.op_id} issued in "
            f"{order.zone} ({reason}); disk keeps counting as occupancy until "
            "the delete is confirmed",
        )

    # --------------------------------------------- manual disk-op completion
    async def complete_disk_op(self, op_id: int) -> dict:
        async with self._lock:
            op = self._op_or_404(op_id)
            if not op.outstanding:
                raise ConflictError(
                    f"disk operation #{op_id} is {op.state}; only outstanding "
                    "creates/deletes can be completed")
            order = self._order_or_404(op.order_id)
            if op.kind == "create":
                self._confirm_create(op, order)
            else:
                self._confirm_delete(op, order)
            return self._status_locked()

    def _confirm_create(self, op: _DiskOp, order: _Order) -> None:
        op.touch("created")
        node = self.nodes[order.zone]
        # Rule 5 / 2: binding is only for the *current effective* create, and
        # not when the node was taken out of scheduling while it was in flight.
        if (not order.effective or not node.schedulable
                or order.frozen_at_create):
            order.bindable = False
            if not order.effective:
                why = "superseded by a newer order before the create completed"
            elif order.frozen_at_create or not node.schedulable:
                why = (
                    f"node {node.name} in {order.zone} was taken out of "
                    "scheduling before the create completed; this create cannot "
                    "bind even if the node is restored"
                )
            else:  # pragma: no cover - defensive
                why = "not bindable"
            order.create_state = "created"
            self._record("create_done",
                         f"order #{order.order_id}: create op #{op.op_id} "
                         f"confirmed in {order.zone} but cannot bind ({why})")
            self._start_cleanup(order, why)
            return
        order.create_state = "created"
        order.bindable = True
        order.touch(f"create op #{op.op_id} confirmed in {order.zone}; bindable")
        self._record(
            "create_done",
            f"order #{order.order_id}: create op #{op.op_id} confirmed in "
            f"{order.zone}; current effective create succeeded -> bindable",
        )

    def _confirm_delete(self, op: _DiskOp, order: _Order) -> None:
        op.touch("deleted")
        if order.create_state == "cleaning":
            order.create_state = "cleaned"
            order.bindable = False
            order.touch("delete confirmed; disk no longer counted as occupancy")
        self._record(
            "delete_done",
            f"order #{order.order_id}: delete op #{op.op_id} confirmed in "
            f"{op.zone}; zone occupancy released",
        )
        self._maybe_start_queued()

    def _maybe_start_queued(self) -> None:
        """Start the newest queued order once no older disk is still unsettled."""
        queued = [o for o in self._orders.values() if o.create_state == "queued"]
        if not queued:
            return
        for order in sorted(queued, key=lambda o: o.order_id):
            if self._unsettled(exclude=order.order_id):
                continue
            node = self.nodes[order.zone]
            if not node.schedulable:
                # The zone lost its schedulable node while the order was queued.
                order.create_state = "cancelled"
                order.bindable = False
                order.touch(
                    f"queued create cancelled: node {node.name} in {order.zone} "
                    "is no longer schedulable")
                self._record(
                    "queue_cancel",
                    f"order #{order.order_id}: queued create for {order.zone} "
                    "cancelled because the zone has no schedulable node")
                continue
            self._start_create(order, note="wait mode: cleanup done, create started")
            self._record(
                "request",
                f"order #{order.order_id}: queued wait-mode create op "
                f"#{order.create_op_id} started in {order.zone} after cleanup",
            )
            return

    # ------------------------------------------------------------------- bind
    async def bind(self, node_name: Optional[str]) -> dict:
        async with self._lock:
            order = self._current()
            if order is None:
                raise ConflictError("no volume request exists yet; nothing to bind")
            if self.bound_order_id is not None:
                raise ConflictError(
                    f"volume already bound by order #{self.bound_order_id} in "
                    f"{self.bound_zone}; reset to start a new drill")
            if order.create_state != "created" or not order.bindable:
                raise ConflictError(
                    f"current order #{order.order_id} is "
                    f"{self._order_status(order)} (bindable={order.bindable}); "
                    "binding requires a successful, current, effective create"
                )
            node = self.nodes[order.zone]
            if not node.schedulable:
                raise ConflictError(
                    f"node {node.name} in {order.zone} is not schedulable; a Pod "
                    "cannot be placed there to bind")
            if node_name is not None and node_name != node.name:
                raise ConflictError(
                    f"requested node {node_name!r} is not the sample node for "
                    f"{order.zone} ({node.name})")
            self.bound_order_id = order.order_id
            self.bound_zone = order.zone
            self.bound_node = node.name
            self.bound_at = _now()
            order.touch(f"bound by a Pod on {node.name}")
            self._record("bind",
                         f"order #{order.order_id} bound in {order.zone} on "
                         f"{node.name}")
            return self._status_locked()

    # ------------------------------------------------------------------- nodes
    async def set_node(self, zone: str, body: AZNodeUpdate) -> dict:
        async with self._lock:
            node = self._zone_or_404(zone)
            if body.schedulable is None:
                raise UnprocessableError("schedulable is required")
            node.schedulable = body.schedulable
            if not body.schedulable:
                # Rule 2: latch every create in flight in this zone. Restoring
                # the node later must not clear this.
                for order in self._orders.values():
                    if (order.zone == zone and order.create_state == "creating"
                            and not order.frozen_at_create):
                        order.frozen_at_create = True
                        order.touch(
                            f"node {node.name} taken out of scheduling while "
                            "create was in flight; create cannot bind"
                        )
                        self._record(
                            "freeze",
                            f"order #{order.order_id}: create op "
                            f"#{order.create_op_id} frozen out of binding "
                            f"(node {node.name} unschedulable)",
                        )
            self._record("node",
                         f"{node.name} in {zone} schedulable={body.schedulable}")
            return self._status_locked()

    # ------------------------------------------------------------- trial write
    async def guard_write(self, fn) -> dict:
        """Allow the shared trial write only after a successful bind."""
        async with self._lock:
            if self.bound_order_id is None:
                self.refused_writes += 1
                raise ConflictError(
                    "volume is not bound yet; trial writes are refused until a "
                    "Pod has bound the current successful create")
        result = await fn()
        async with self._lock:
            if result.get("accepted"):
                self.allowed_writes += 1
            else:
                self.refused_writes += 1
        return result

    # ------------------------------------------------------------------- read
    async def status(self) -> dict:
        async with self._lock:
            return self._status_locked()

    def config_snapshot(self) -> dict:
        return {"zones": list(self.zones)}

    def _order_status(self, order: _Order) -> str:
        if order.create_state == "created":
            return "created" if order.bindable else "created_unbindable"
        return order.create_state

    def _status_locked(self) -> dict:
        zones = []
        total = 0
        for zone in self.zones:
            creating, created, cleaning = self._occupancy_counts(zone)
            occupancy = creating + created + cleaning
            total += occupancy
            zones.append({
                "zone": zone,
                "node": self.nodes[zone].name,
                "schedulable": self.nodes[zone].schedulable,
                "creating": creating,
                "created": created,
                "cleaning": cleaning,
                "occupancy": occupancy,
            })
        orders = []
        for order in sorted(self._orders.values(), key=lambda o: o.order_id):
            orders.append({
                "order_id": order.order_id,
                "requested_zone": order.requested_zone or "auto",
                "zone": order.zone,
                "node": self.nodes[order.zone].name,
                "status": self._order_status(order),
                "create_state": order.create_state,
                "effective": order.effective,
                "bindable": order.bindable,
                "frozen_at_create": order.frozen_at_create,
                "disk_live": order.create_state in LIVE_STATES,
                "create_op_id": order.create_op_id,
                "delete_op_id": order.delete_op_id,
                "note": order.note,
                "created_at": order.created_at,
                "updated_at": order.updated_at,
            })
        ops = []
        for op in sorted(self._ops.values(), key=lambda o: o.op_id):
            ops.append({
                "op_id": op.op_id,
                "order_id": op.order_id,
                "zone": op.zone,
                "kind": op.kind,
                "state": op.state,
                "outstanding": op.outstanding,
                "created_at": op.created_at,
                "updated_at": op.updated_at,
            })
        current = self._current()
        selected_zone = current.zone if current is not None else None
        return {
            "zones": zones,
            "total_occupancy": total,
            "schedulable_zones": self._schedulable_zones(),
            "pod_zone_selection": {
                "selected_zone": selected_zone,
                "selected_node": (self.nodes[selected_zone].name
                                  if selected_zone else None),
                "candidates": self._schedulable_zones(),
                "would_bind": (
                    current is not None
                    and current.create_state == "created"
                    and current.bindable
                    and self.nodes[current.zone].schedulable
                ),
            },
            "current_order_id": self.current_order_id,
            "orders": orders,
            "disk_ops": ops,
            "bound": self.bound_order_id is not None,
            "bound_order_id": self.bound_order_id,
            "bound_zone": self.bound_zone,
            "bound_node": self.bound_node,
            "bound_at": self.bound_at,
            "allowed_writes": self.allowed_writes,
            "refused_writes": self.refused_writes,
            "history": [
                {"at": r.at, "kind": r.kind, "detail": r.detail}
                for r in self.history
            ],
        }
