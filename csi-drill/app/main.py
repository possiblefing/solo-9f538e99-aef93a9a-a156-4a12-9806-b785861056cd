"""FastAPI entrypoint for the CSI drills.

Two drills share one small in-memory world:

* ``/pvc/*`` -- single-PVC online expansion (cloud disk vs filesystem layers).
* ``/az/*``  -- cross-availability-zone provisioning (zone choice, node
  schedulability, manual disk create/delete completion, binding).

The AZ drill's trial write reuses the expansion drill's write rule, but is
refused until a Pod has bound the current effective create.
"""
from __future__ import annotations

import contextlib
from asyncio import create_task

from fastapi import FastAPI, Response
from fastapi.responses import JSONResponse

from . import config
from .az_store import AzStore
from .errors import ConflictError, NotFoundError, UnprocessableError
from .models import (
    AZBindRequest,
    AZConfigResponse,
    AZCreateRequest,
    AZNodeUpdate,
    AZStatusResponse,
    ConfigResponse,
    ExpandRequest,
    FailureInjection,
    Receipt,
    StatusResponse,
    WriteRequest,
    WriteResponse,
)
from .store import PvcStore

store = PvcStore(config.INITIAL_GIB)
az = AzStore(config.AZ_NAMES)


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    task = create_task(store.run_worker())
    try:
        yield
    finally:
        task.cancel()


app = FastAPI(
    title="CSI Drills: single-PVC expansion + cross-AZ provisioning",
    version="2.0.0",
    description=(
        "Two simulated CSI drills on one PVC: (1) online expansion with a "
        "cloud-disk layer and a filesystem layer, injectable delays/failures; "
        "(2) cross-availability-zone provisioning with one sample node per "
        "zone, manual disk create/delete completion, scheduling toggles and "
        "binding. Trial writes come from the single-PVC drill and are refused "
        "until the cross-AZ volume is bound."
    ),
    lifespan=lifespan,
)


@app.exception_handler(ConflictError)
async def conflict_handler(_request, exc: ConflictError):
    return JSONResponse(status_code=409, content={"detail": str(exc)})


@app.exception_handler(UnprocessableError)
async def unprocessable_handler(_request, exc: UnprocessableError):
    return JSONResponse(status_code=422, content={"detail": str(exc)})


@app.exception_handler(NotFoundError)
async def not_found_handler(_request, exc: NotFoundError):
    return JSONResponse(status_code=404, content={"detail": str(exc)})


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@app.post("/pvc/expand", response_model=Receipt,
          summary="Raise target capacity (old receipts cannot lower it)")
async def expand(body: ExpandRequest, response: Response):
    rc, created = await store.expand(body.target_gib, body.idempotency_key)
    # 201 for a genuinely new receipt, 200 for replays / same-target no-ops.
    response.status_code = 201 if created else 200
    return rc


@app.post("/pvc/retry", response_model=Receipt,
          summary="Resume from a failed step; only unfinished work runs")
async def retry_expansion():
    return await store.retry()


@app.get("/pvc", response_model=StatusResponse,
         summary="Target, two-layer capacities, blocked step, fs expand count")
async def get_status():
    return await store.snapshot()


@app.post("/pvc/trial-write", response_model=WriteResponse,
          summary="Write a sample range; refused before binding, then only if "
                  "it fully fits in the *filesystem* capacity")
async def trial_write(body: WriteRequest):
    return await az.guard_write(
        lambda: store.trial_write(body.offset, body.length, body.pattern)
    )


@app.get("/config", response_model=ConfigResponse, summary="Drill timing/failure config")
async def get_config():
    return store.config_snapshot()


@app.patch("/config/failures", response_model=FailureInjection,
           summary="Arm simulated failures for the next N resizes per layer")
async def arm_failures(body: FailureInjection):
    return await store.inject_failures(body)


@app.post("/admin/reset", status_code=200,
          summary="Reset both drills to a fresh PVC and fresh zones")
async def reset_drill():
    async with store.lock:
        store.reset(config.INITIAL_GIB)
    async with az.lock:
        az.reset(config.AZ_NAMES)
    store.wake.set()
    return {
        "detail": "reset",
        # Keep the single-PVC fields at the top level for compatibility.
        **(await store.snapshot()),
        "az": await az.status(),
    }


# ---------------------------------------------------------------------------
# Cross-availability-zone provisioning drill
# ---------------------------------------------------------------------------


@app.get("/az", response_model=AZStatusResponse,
         summary="Zone selection, orders, disk ops, binding, per-zone occupancy")
async def az_status():
    return await az.status()


@app.get("/az/config", response_model=AZConfigResponse,
         summary="Zones available in this drill")
async def az_config():
    return az.config_snapshot()


@app.post("/az/volume-requests", response_model=AZStatusResponse, status_code=201,
          summary="Request a volume in a zone (auto/wait/prebuild)")
async def az_request_volume(body: AZCreateRequest):
    return await az.request_volume(body)


@app.patch("/az/zones/{zone}/node", response_model=AZStatusResponse,
           summary="Toggle whether the sample node in a zone is schedulable")
async def az_set_node(zone: str, body: AZNodeUpdate):
    return await az.set_node(zone, body)


@app.post("/az/disk-ops/{op_id}/complete", response_model=AZStatusResponse,
          summary="Manually confirm an outstanding disk create/delete")
async def az_complete_disk_op(op_id: int):
    return await az.complete_disk_op(op_id)


@app.post("/az/bind", response_model=AZStatusResponse,
          summary="Bind the current successful create (current effective order only)")
async def az_bind(body: AZBindRequest | None = None):
    return await az.bind(body.node if body else None)
