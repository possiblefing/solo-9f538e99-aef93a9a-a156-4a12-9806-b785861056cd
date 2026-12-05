#!/usr/bin/env python3
"""End-to-end self-test for the cross-availability-zone provisioning drill.

Stdlib only (urllib). Covers the operator brief:

* zone selection only among zones with a schedulable sample node;
* normal bind after a successful current create, trial-write gating before
  bind and the original fs-capacity rule after bind;
* freezing a node while its disk create is in flight: the create can never
  bind, even after the node is restored, and the disk occupies the zone until
  its delete is confirmed;
* switching zones with ``wait`` (old order must finish cleanup first, the new
  order is queued and starts automatically on delete confirmation) and with
  ``prebuild`` (new disk created immediately while the old disk is retired and
  still counted as occupancy);
* an older/superseded create can never bind, and only the newest current
  successful create counts as bindable;
* per-zone occupancy (creating / created / cleaning) and Pod zone selection
  from ``GET /az``.

Usage:  python scripts/selftest_az.py [base_url]
"""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

GIB = 1024 ** 3
PASS = "\033[32mPASS\033[0m"
FAIL = "\033[31mFAIL\033[0m"
INFO = "\033[36mINFO\033[0m"


class Client:
    def __init__(self, base: str) -> None:
        self.base = base.rstrip("/")

    def call(self, method: str, path: str, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read() or b"null")
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return e.code, json.loads(raw or b"{}")
            except json.JSONDecodeError:
                raise AssertionError(
                    f"non-JSON {e.code} from {method} {path}: {raw[:300]!r}"
                ) from None


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  {PASS} {name}" + (f" — {detail}" if detail else ""))
    else:
        print(f"  {FAIL} {name}" + (f" — {detail}" if detail else ""))
        raise SystemExit(1)


def zone(status, name):
    return next(z for z in status["zones"] if z["zone"] == name)


def order(status, oid):
    return next(o for o in status["orders"] if o["order_id"] == oid)


def op(status, op_id):
    return next(o for o in status["disk_ops"] if o["op_id"] == op_id)


def complete(c, status, op_id):
    st, status2 = c.call("POST", f"/az/disk-ops/{op_id}/complete")
    check(f"confirm disk op #{op_id} accepted", st == 200, f"HTTP {st}")
    return status2


def main() -> None:
    base = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
    c = Client(base)
    print(f"{INFO} reset both drills")
    st, _ = c.call("POST", "/admin/reset")
    check("reset accepted", st == 200)

    # ------------------------------------------------------ normal happy path
    print(f"\n{INFO} 1. normal path: choose a schedulable zone, create, bind")
    st, s = c.call("POST", "/az/volume-requests", {"mode": "auto"})
    check("auto request accepted", st == 201)
    check("chosen zone is schedulable",
          zone(s, s["pod_zone_selection"]["selected_zone"])["schedulable"])
    check("Pod zone selection reports the selected zone",
          s["pod_zone_selection"]["selected_zone"] is not None
          and s["pod_zone_selection"]["would_bind"] is False)
    oid = s["current_order_id"]
    create_op = order(s, oid)["create_op_id"]
    check("create outstanding in the chosen zone",
          op(s, create_op)["state"] == "creating"
          and zone(s, order(s, oid)["zone"])["creating"] == 1)

    st, w = c.call("POST", "/pvc/trial-write", {"offset": 0, "length": 4096})
    check("trial write refused before binding (409)",
          st == 409 and "not bound" in w["detail"])

    s = complete(c, s, create_op)
    check("current create confirmed as bindable",
          order(s, oid)["status"] == "created" and order(s, oid)["bindable"])
    st, s = c.call("POST", "/az/bind", {})
    check("bind accepted after successful current create", st == 200)
    check("bound zone/node match the chosen zone",
          s["bound_zone"] == order(s, oid)["zone"]
          and s["bound_node"] == order(s, oid)["node"])

    st, w = c.call("POST", "/pvc/trial-write", {"offset": 0, "length": 4096})
    check("write inside fs accepted after bind", st == 200 and w["accepted"])
    st, w = c.call("POST", "/pvc/trial-write",
                   {"offset": 10 * GIB - 10, "length": 20})
    check("write crossing fs boundary rejected after bind (original rule)",
          st == 200 and w["accepted"] is False and "filesystem" in w["reason"])

    # ------------------------------------- freeze in flight, restore, no bind
    print(f"\n{INFO} 2. node frozen while create in flight cannot bind, even "
          "after restore; disk occupies until delete confirmed")
    c.call("POST", "/admin/reset")
    st, s = c.call("POST", "/az/volume-requests", {"zone": "az-a", "mode": "auto"})
    check("request az-a accepted", st == 201)
    oid = s["current_order_id"]
    create_op = order(s, oid)["create_op_id"]
    st, s = c.call("PATCH", "/az/zones/az-a/node", {"schedulable": False})
    check("az-a node set unschedulable", st == 200)
    check("in-flight create latched unbindable (frozen_at_create)",
          order(s, oid)["frozen_at_create"] is True)
    st, s = c.call("PATCH", "/az/zones/az-a/node", {"schedulable": True})
    check("az-a node restored", st == 200)
    check("restore does not clear the freeze",
          order(s, oid)["frozen_at_create"] is True)
    s = complete(c, s, create_op)
    check("confirmed create stays unbindable after restore and enters cleanup",
          order(s, oid)["bindable"] is False
          and order(s, oid)["status"] in ("created_unbindable", "cleaning")
          and order(s, oid)["frozen_at_create"] is True)
    del_op = order(s, oid)["delete_op_id"]
    check("unbindable disk enters cleaning and still occupies az-a",
          del_op is not None and op(s, del_op)["state"] == "deleting"
          and zone(s, "az-a")["cleaning"] == 1
          and zone(s, "az-a")["occupancy"] == 1)
    st, b = c.call("POST", "/az/bind", {})
    check("bind refused for the unbindable current order", st == 409)
    s = complete(c, s, del_op)
    check("delete confirmation releases the zone occupancy",
          zone(s, "az-a")["cleaning"] == 0 and zone(s, "az-a")["occupancy"] == 0)

    # ------------------------------------------------ wait: queue behind old
    print(f"\n{INFO} 3. wait mode queues the new order until the old disk "
          "cleanup is confirmed")
    c.call("POST", "/admin/reset")
    st, s = c.call("POST", "/az/volume-requests", {"zone": "az-a", "mode": "auto"})
    oid1 = s["current_order_id"]
    s = complete(c, s, order(s, oid1)["create_op_id"])
    st, s = c.call("POST", "/az/volume-requests", {"zone": "az-b", "mode": "wait"})
    check("wait request accepted", st == 201)
    oid2 = s["current_order_id"]
    check("old order retired into cleaning, still counted as occupancy",
          order(s, oid1)["status"] == "cleaning"
          and zone(s, "az-a")["occupancy"] == 1)
    check("new order queued without a create op yet",
          order(s, oid2)["status"] == "queued"
          and order(s, oid2)["create_op_id"] is None
          and zone(s, "az-b")["creating"] == 0)
    check("old order is no longer bindable and new one is not either",
          order(s, oid1)["bindable"] is False
          and order(s, oid2)["bindable"] is False)
    s = complete(c, s, order(s, oid1)["delete_op_id"])
    check("after old delete confirmation the queued create starts",
          order(s, oid2)["status"] == "creating"
          and order(s, oid2)["create_op_id"] is not None
          and zone(s, "az-a")["occupancy"] == 0
          and zone(s, "az-b")["creating"] == 1)
    create2 = order(s, oid2)["create_op_id"]
    s = complete(c, s, create2)
    check("new current create is bindable", order(s, oid2)["bindable"])
    st, s = c.call("POST", "/az/bind", {})
    check("bind succeeds in the new zone", st == 200 and s["bound_zone"] == "az-b")

    # --------------------------------------------- prebuild: concurrent create
    print(f"\n{INFO} 4. prebuild creates in the other zone immediately while the "
          "old disk is retired and still counted until delete confirmation")
    c.call("POST", "/admin/reset")
    st, s = c.call("POST", "/az/volume-requests", {"zone": "az-a", "mode": "auto"})
    oid1 = s["current_order_id"]
    create1 = order(s, oid1)["create_op_id"]
    st, s = c.call("POST", "/az/volume-requests", {"zone": "az-b", "mode": "prebuild"})
    check("prebuild accepted while az-a create is still in flight", st == 201)
    oid2 = s["current_order_id"]
    check("old az-a create still counted as occupancy (creating)",
          zone(s, "az-a")["creating"] == 1 and zone(s, "az-a")["occupancy"] == 1)
    check("new az-b create also counted as occupancy",
          zone(s, "az-b")["creating"] == 1 and zone(s, "az-b")["occupancy"] == 1)
    check("old order retired, new order is the only effective one",
          order(s, oid1)["effective"] is False
          and order(s, oid2)["effective"] is True)
    s = complete(c, s, create1)
    check("retired in-flight create lands unbindable and starts cleanup",
          order(s, oid1)["bindable"] is False
          and order(s, oid1)["delete_op_id"] is not None)
    check("old disk keeps occupying az-a while deleting",
          zone(s, "az-a")["occupancy"] == 1
          and zone(s, "az-a")["cleaning"] == 1)
    create2 = order(s, oid2)["create_op_id"]
    s = complete(c, s, create2)
    check("only the newest current create is bindable",
          order(s, oid2)["bindable"] is True
          and order(s, oid1)["bindable"] is False)
    st, s = c.call("POST", "/az/bind", {})
    check("bind uses the new current create", st == 200 and s["bound_zone"] == "az-b")

    # ------------------------------------------------------ scheduling rules
    print(f"\n{INFO} 5. zone choice only among schedulable nodes")
    c.call("POST", "/admin/reset")
    c.call("PATCH", "/az/zones/az-a/node", {"schedulable": False})
    st, s = c.call("POST", "/az/volume-requests", {"mode": "auto"})
    check("auto skips the unschedulable zone", st == 201
          and s["pod_zone_selection"]["selected_zone"] == "az-b")
    c.call("POST", "/admin/reset")
    c.call("PATCH", "/az/zones/az-a/node", {"schedulable": False})
    st, b = c.call("POST", "/az/volume-requests", {"zone": "az-a", "mode": "auto"})
    check("explicit unschedulable zone refused", st == 409)
    c.call("POST", "/admin/reset")
    c.call("PATCH", "/az/zones/az-a/node", {"schedulable": False})
    c.call("PATCH", "/az/zones/az-b/node", {"schedulable": False})
    st, b = c.call("POST", "/az/volume-requests", {"mode": "auto"})
    check("no schedulable node anywhere -> refused", st == 409)
    check("read shows empty candidate set",
          (c.call("GET", "/az")[1])["schedulable_zones"] == [])

    print(f"\n{PASS} ALL AZ CHECKS PASSED")


if __name__ == "__main__":
    main()
