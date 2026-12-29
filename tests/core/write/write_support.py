"""A local shop with fault injection, and the real stack around the writer.

Real parts: SQLite store and kernel (leases, begin_commit), HTTP egress, commit
gate, safety policy and the writer. Test parts: the shop server, a read executor
(the real one is another engineer's) and a quoter.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from hydra_aci.core.kernel import SqliteKernel
from hydra_aci.core.net import AllowList, HttpEgress
from hydra_aci.core.ports import BoundArg, ExecutionContext, FetchRequest, StepResult
from hydra_aci.core.safety import Basket, CommitGate, HydraPolicy, Line
from hydra_aci.core.schema import (ActionSummary, Capability, Decision, Evidence, Expectation, FreshnessClass,
                                   HttpBinding, IdentityMode, Method, Observation, OperationVerb, OutputSchema,
                                   PauseAnswer, Rung, ShapePredicate, SideEffect, SourcePolicy, SourceRef, TaskRecord,
                                   TimedValue, Verdict, BodyTemplate)
from hydra_aci.core.store import SqliteStore, UuidIds
from hydra_aci.core.testing import FakeClock, FakePauseChannel, RecordingSink, make_capability, make_key, make_param
from hydra_aci.core.write import (ApprovalDesk, CapabilityReadBack, HttpSender, HydraWriter, Quote, StoreInverses,
                                  TaskJournal)

PRODUCTS = {"mug": 18.0, "lamp": 45.0, "kettle": 60.0}
SHIPPING = 6.0


@dataclass
class Shop:
    """Server-side state: the oracle every test checks."""

    prices: dict[str, float] = field(default_factory=lambda: dict(PRODUCTS))
    orders: list[dict[str, Any]] = field(default_factory=list)
    posts: list[tuple[str, dict[str, Any], dict[str, str]]] = field(default_factory=list)
    faults: dict[str, str] = field(default_factory=dict)  # path kind -> fault
    late: list[dict[str, Any]] = field(default_factory=list)
    extra_fee: float = 0.0
    broken_list: bool = False
    next_id: int = 100
    lock: threading.Lock = field(default_factory=threading.Lock)

    def total(self, product: str, quantity: int) -> float:
        return round(self.prices[product] * quantity + SHIPPING + self.extra_fee, 2)

    def make(self, product: str, quantity: int) -> dict[str, Any]:
        self.next_id += 1
        return {"id": f"SM-{self.next_id}", "product_id": product, "quantity": quantity,
                "total": self.total(product, quantity), "currency": "CHF", "status": "processing"}

    def release_late(self) -> None:
        """A request still in flight lands now (a late commit)."""

        with self.lock:
            self.orders.extend(self.late)
            self.late.clear()

    def commits(self, kind: str = "/api/orders") -> int:
        return sum(1 for path, _, _ in self.posts if path == kind)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: Any

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass

    def _send(self, status: int, payload: Any) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _drop(self) -> None:
        self.close_connection = True

    def do_GET(self) -> None:  # noqa: N802
        shop: Shop = self.server.shop
        parts = urlsplit(self.path)
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        if parts.path == "/api/orders":
            if shop.broken_list:
                self._send(503, {"error": "unavailable"})
                return
            self._send(200, {"orders": shop.orders})
        elif parts.path == "/api/quote":
            product, quantity = query["product_id"], int(query["quantity"])
            self._send(200, {"total": shop.total(product, quantity), "currency": "CHF", "fee": shop.extra_fee})
        else:
            self._send(404, {})

    def do_POST(self) -> None:  # noqa: N802
        shop: Shop = self.server.shop
        length = int(self.headers.get("Content-Length") or 0)
        data = json.loads(self.rfile.read(length) or b"{}")
        path = urlsplit(self.path).path
        with shop.lock:
            shop.posts.append((path, data, {k.lower(): v for k, v in self.headers.items()}))
            if path == "/api/orders":
                self._place(shop, data)
            elif path.startswith("/api/orders/") and path.endswith("/cancel"):
                self._cancel(shop, path.split("/")[3])
            elif path == "/api/messages":
                shop.orders.append({"id": f"MSG-{len(shop.orders)}", "to": data["to"], "body": data["body"]})
                self._send(201, {"ok": True})
            else:
                self._send(404, {})

    def _place(self, shop: Shop, data: dict[str, Any]) -> None:
        fault = shop.faults.pop("place", None)
        if fault == "drop_before_commit":
            self._drop()
            return
        if fault == "reject":
            self._send(422, {"error": "card declined"})
            return
        order = shop.make(data["product_id"], int(data["quantity"]))
        if fault == "late_commit":
            shop.late.append(order)
            self._drop()
            return
        shop.orders.append(order)
        if fault == "lose_reply":
            self._drop()
        elif fault == "redirect_after_commit":
            self.send_response(307)
            self.send_header("Location", "http://localhost:9/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif fault == "error_after_commit":
            self._send(500, {"error": "boom"})
        elif fault == "twice":
            shop.orders.append(shop.make(data["product_id"], int(data["quantity"])))
            self._send(201, order)
        elif fault == "wrong_total":
            order["total"] = order["total"] + 29.0
            self._send(201, {"id": order["id"]})
        else:
            self._send(201, order)

    def _cancel(self, shop: Shop, order_id: str) -> None:
        fault = shop.faults.pop("cancel", None)
        order = next((o for o in shop.orders if o["id"] == order_id), None)
        if order is None or fault == "reject":
            self._send(409 if order is None else 422, {"error": "cannot cancel"})
            return
        order["status"] = "cancelled"
        self._send(200, order)


class ShopServer:
    def __init__(self) -> None:
        self.shop = Shop()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.server.daemon_threads = True
        self.server.shop = self.shop  # type: ignore[attr-defined]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.site = f"127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def commands(shop_server: ShopServer) -> dict[str, Capability]:
    base, site = shop_server.base, shop_server.site
    list_orders = make_capability(
        key=make_key(OperationVerb.LIST, "Order", site, SideEffect.READ), params=(), name="list-orders",
        binding=HttpBinding(method=Method.GET, url=f"{base}/api/orders"),
        output=OutputSchema(schema_={"type": "object"}))
    create = make_capability(
        key=make_key(OperationVerb.CREATE, "Order", site, SideEffect.FINANCIAL), name="create-order",
        params=(make_param("product_id"), make_param("quantity", "integer", minimum=1)),
        binding=HttpBinding(method=Method.POST, url=f"{base}/api/orders",
                            body=BodyTemplate(template={"product_id": "{product_id}", "quantity": "{quantity}"})),
        expected=Expectation(response=ShapePredicate(status=(200, 201))))
    cancel = make_capability(
        key=make_key(OperationVerb.CANCEL, "Order", site, SideEffect.DESTRUCTIVE), name="cancel-order",
        params=(make_param("order_id", policy=SourcePolicy.PAGE_OPTION),),
        binding=HttpBinding(method=Method.POST, url=f"{base}/api/orders/{{order_id}}/cancel"),
        expected=Expectation(response=ShapePredicate(status=(200,))))
    return {"list": list_orders, "create": create, "cancel": cancel}


class ReadExecutor:
    """Run an HTTP read through egress and stamp rows, as the executor does."""

    def __init__(self, store: SqliteStore, egress: HttpEgress, clock: FakeClock, ids: UuidIds) -> None:
        self.store, self.egress, self.clock, self.ids = store, egress, clock, ids
        self.runs = 0

    async def run(self, capability: Capability, args: Mapping[str, BoundArg],
                  context: ExecutionContext) -> StepResult:
        self.runs += 1
        assert isinstance(capability.binding, HttpBinding)
        response = await self.egress.fetch(FetchRequest(url=capability.binding.url, identity=IdentityMode.AGENT))
        if response.status != 200:
            return StepResult(Verdict.FAILED, (), detail=f"status {response.status}")
        rows = json.loads(response.body)["orders"]
        now = self.clock.now()
        evidence = Evidence(id=self.ids.new_id("ev"), node=context.node_id, step=context.step, at=now, read_at=now,
                            rung=Rung.L3, capability=capability.id, action=ActionSummary(verb="call"),
                            observed=Observation(kind="response", value=rows, status=200),
                            source=SourceRef(url=capability.binding.url))
        await self.store.append_evidence(context.task_id, evidence)
        stamped = tuple({f"orders[{i}].{k}": TimedValue(name=f"orders[{i}].{k}", value=v,
                                                        class_=FreshnessClass.BALANCE_STATUS, read_at=now,
                                                        evidence=evidence.id) for k, v in row.items()}
                        for i, row in enumerate(rows))
        return StepResult(Verdict.PASSED, (evidence,), rows=stamped)

    async def run_step(self, *args: Any) -> StepResult:
        raise NotImplementedError


class ShopQuoter:
    """The review page: total, currency and fee, read without sending anything."""

    def __init__(self, egress: HttpEgress, clock: FakeClock, ids: UuidIds) -> None:
        self.egress, self.clock, self.ids = egress, clock, ids

    async def quote(self, capability: Capability, args: Mapping[str, BoundArg], context: ExecutionContext) -> Quote:
        if capability.name != "create-order":
            return Quote()
        product, quantity = args["product_id"].value, args["quantity"].value
        assert isinstance(capability.binding, HttpBinding)
        base = capability.binding.url.rsplit("/api/", 1)[0]
        url = f"{base}/api/quote?product_id={product}&quantity={quantity}"
        data = json.loads((await self.egress.fetch(FetchRequest(url=url))).body)
        now = self.clock.now()
        evidence = Evidence(id=self.ids.new_id("ev"), node=context.node_id, step=context.step, at=now, read_at=now,
                            rung=Rung.L3, action=ActionSummary(verb="read"), source=SourceRef(url=url),
                            observed=Observation(kind="response", value=data, status=200))
        total = TimedValue(name="total", value={"amount": data["total"], "currency": data["currency"]},
                           class_=FreshnessClass.PRICE, read_at=now, evidence=evidence.id)
        lines = [Line(str(product), quantity=quantity)]
        if data["fee"]:
            lines.append(Line("handling fee", amount=data["fee"], kind="fee"))
        return Quote(values=(total,), basket=Basket(lines=tuple(lines), total=data["total"], currency="CHF"),
                     evidence=(evidence,))


@dataclass
class World:
    server: ShopServer
    store: SqliteStore
    kernel: SqliteKernel
    clock: FakeClock
    ids: UuidIds
    egress: HttpEgress
    gate: CommitGate
    channel: FakePauseChannel
    events: RecordingSink
    caps: dict[str, Capability]
    executor: ReadExecutor

    @property
    def shop(self) -> Shop:
        return self.server.shop

    def writer(self, *, readback: bool = True, quoter: bool = True, **changes: Any) -> HydraWriter:
        """A writer over the persistent parts; call again to act as a restarted process."""

        desk = ApprovalDesk(self.store, clock=self.clock, ids=self.ids, channel=self.channel, events=self.events)
        options: dict[str, Any] = dict(
            ledger=self.store, evidence=self.store, leases=self.kernel.leases, desk=desk,
            policy=HydraPolicy(clock=self.clock), sender=HttpSender(self.egress, clock=self.clock, ids=self.ids),
            clock=self.clock, ids=self.ids, commands=self.store, tasks=self.store,
            quoter=ShopQuoter(self.egress, self.clock, self.ids) if quoter else None,
            readback=CapabilityReadBack(self.store, self.executor) if readback else None,
            inverses=StoreInverses(self.store), recorder=self.kernel, fence=self.kernel.leases.fence,
            events=self.events, settle_reads_s=(0.0, 1.0), lease_wait_s=4.0)
        options.update(changes)
        return HydraWriter(**options)

    def journal(self, writer: HydraWriter) -> TaskJournal:
        return TaskJournal(self.store, self.store, self.store, writer, clock=self.clock)

    async def task(self, task_id: str = "task_1", goal: str = "buy one mug") -> str:
        now = self.clock.now()
        await self.store.put_task(TaskRecord(id=task_id, goal=goal, created_at=now, updated_at=now))
        await self.kernel.apply_task(task_id, "plan")
        await self.kernel.apply_task(task_id, "start")
        return task_id

    def context(self, task_id: str = "task_1", *, attended: bool = True, step: int = 1) -> ExecutionContext:
        return ExecutionContext(task_id=task_id, node_id="node_1", step=step, asked_by=_person(), attended=attended,
                                gate=self.gate)

    async def answer(self, pause_id: str, decision: Decision = Decision.APPROVE) -> None:
        record = await self.store.get_pause(pause_id)
        assert record is not None
        desk = ApprovalDesk(self.store, clock=self.clock, ids=self.ids)
        await desk.record(pause_id, PauseAnswer(decision=decision, version_seen=record.version, device="laptop",
                                                at=self.clock.now()))


def _person() -> Any:
    from hydra_aci.core.schema import PERSON

    return PERSON


def order_args(product: str = "mug", quantity: int = 1) -> dict[str, BoundArg]:
    return {"product_id": BoundArg(product, SourcePolicy.GOAL), "quantity": BoundArg(quantity, SourcePolicy.GOAL)}


async def make_world(tmp: Path) -> World:
    server = ShopServer()
    clock = FakeClock()
    ids = UuidIds()
    store = SqliteStore(tmp / "core" / "store.db", clock=clock)
    await store.__aenter__()
    kernel = SqliteKernel(store, clock=clock, contexts=2, poll_s=0.01)
    gate = CommitGate(clock=clock)
    egress = HttpEgress(allow=AllowList.of("127.0.0.1"), gate=gate, clock=clock,
                        min_interval_s={IdentityMode.AGENT: 0.0, IdentityMode.PERSON_SESSION: 0.0})
    caps = commands(server)
    for capability in caps.values():
        await store.put_capability(capability)
    world = World(server, store, kernel, clock, ids, egress, gate, FakePauseChannel(clock=clock), RecordingSink(),
                  caps, ReadExecutor(store, egress, clock, ids))
    return world


async def close_world(world: World) -> None:
    await world.egress.aclose()
    await world.store.__aexit__(None, None, None)
    await asyncio.to_thread(world.server.close)
