"""The fakes behave like the real parts must, and match the ports' shapes."""

from __future__ import annotations

import inspect
import json
from datetime import timedelta

import pytest

from hydra_aci.core import ports, testing
from hydra_aci.core import schema as s
from hydra_aci.core.testing import FakeClock, make_capability, make_element, make_evidence


def _protocol_members(protocol: type) -> set[str]:
    members: set[str] = set()
    for klass in protocol.__mro__:
        if klass in (object, ports.Protocol):
            continue
        members |= {n for n in vars(klass) if not n.startswith("_")}
        members |= {n for n in getattr(klass, "__annotations__", {}) if not n.startswith("_")}
    return members


@pytest.mark.parametrize("protocol,fake", [
    (ports.Clock, FakeClock), (ports.IdSource, testing.SequentialIds), (ports.EventSink, testing.RecordingSink),
    (ports.Store, testing.MemoryStore), (ports.Kernel, testing.MemoryKernel), (ports.LeaseTable, testing.MemoryLeases),
    (ports.RateLimiter, testing.MemoryRateLimiter), (ports.RequestGate, testing.ScriptedGate),
    (ports.Egress, testing.FakeEgress), (ports.Page, testing.FakePage), (ports.BrowserHost, testing.FakeBrowserHost),
    (ports.ModelProvider, testing.FakeModelProvider), (ports.Extractor, testing.FakeExtractor),
    (ports.Retriever, testing.FakeRetriever), (ports.PauseChannel, testing.FakePauseChannel),
    (ports.SecretVault, testing.FakeVault), (ports.Verifier, testing.ScriptedVerifier),
    (ports.Executor, testing.ScriptedExecutor),
])
def test_fakes_offer_every_port_method_with_the_same_parameters(protocol: type, fake: type) -> None:
    for name in _protocol_members(protocol):
        declared = getattr(protocol, name, None)
        if not inspect.isfunction(declared):
            continue
        real = getattr(fake, name, None)
        assert real is not None, f"{fake.__name__} lacks {name}"
        assert inspect.iscoroutinefunction(declared) == inspect.iscoroutinefunction(real), name
        wanted = list(inspect.signature(declared).parameters)
        assert list(inspect.signature(real).parameters) == wanted, f"{fake.__name__}.{name}"


@pytest.mark.asyncio
async def test_memory_store_keeps_the_first_pinned_name_and_refuses_stale_pause_writes() -> None:
    """SCH-38; A5: no answer is lost to a stale write."""

    store = testing.MemoryStore()
    assert await store.pin_name("x.example", "Flying from", "origin") == "origin"
    assert await store.pin_name("x.example", "Flying from", "city") == "origin"
    card = s.PauseCard(reason=s.PauseReason.SEND, title="Send", site="x.example")
    record = s.PauseRecord(id="p", task="t", card=card, created_at=testing.START)
    await store.put_pause(record)
    answered = record.record(s.PauseAnswer(decision="approve", version_seen=1, device="d", at=testing.START),
                             testing.START)
    assert await store.update_pause(answered, expected_version=1)
    assert not await store.update_pause(answered, expected_version=1)
    assert await store.consume_pause("p") and not await store.consume_pause("p")
    await store.append_evidence("t", make_evidence())
    with pytest.raises(ValueError, match="append only"):
        await store.append_evidence("t", make_evidence())
    command = make_capability()
    await store.put_capability(command)
    await store.alias_capability("cap_old", command.id)
    assert await store.get_capability("cap_old") == command
    assert await store.find_command("flights.example", "search-flights") == command
    with pytest.raises(s.SecretValueError):
        await store.put_constraints("t", s.ConstraintLedger(constraints=(
            s.Constraint(id="c", text="my card 4111 1111 1111 1111"),)))


@pytest.mark.asyncio
async def test_one_writer_per_account_and_a_suspended_holder_yields() -> None:
    """SPN-96, SPN-99, SPN-103."""

    clock = FakeClock()
    leases = testing.MemoryLeases(clock)
    account = s.AccountRef(site="shop.example", identity="person_session", account_id="a")
    assert await leases.try_acquire(account, "t1", attended=True)
    assert await leases.try_acquire(account, "t2", attended=True) is None
    await leases.suspend("t1")
    assert await leases.try_acquire(account, "t2", attended=False) is None
    assert (await leases.try_acquire(account, "t2", attended=True)).task == "t2"
    clock.advance(s.constants.LEASE_TTL_S + 1)
    assert await leases.holder(account) is None
    with pytest.raises(s.IllegalTransition):
        await leases.release(account, "t2")


@pytest.mark.asyncio
async def test_memory_kernel_and_limiter_follow_the_rules() -> None:
    kernel = testing.MemoryKernel()
    assert await kernel.apply_node("t", "n", "ready") is s.NodeStatus.READY
    with pytest.raises(s.IllegalTransition):
        await kernel.apply_node("t", "n", "finish", to=s.NodeStatus.DONE)
    assert len(kernel.rejected) == 1 and await kernel.state_of(s.KernelUnit.NODE, "n") == "ready"
    clock = FakeClock()
    limiter = testing.MemoryRateLimiter(clock)
    assert await limiter.acquire("x.example", s.IdentityMode.AGENT) == 0
    assert await limiter.acquire("x.example", s.IdentityMode.AGENT) == pytest.approx(1.0)
    assert limiter.penalize("x.example", s.IdentityMode.AGENT) == 60
    assert await limiter.acquire("x.example", s.IdentityMode.AGENT) == pytest.approx(60.0)


@pytest.mark.asyncio
async def test_fakes_never_pass_answer_or_send_by_default() -> None:
    """A state change needs an intent; unscripted checks are unsure; unscripted calls fail."""

    egress = testing.FakeEgress()
    with pytest.raises(ports.EgressRefused):
        await egress.fetch(ports.FetchRequest(url="https://x.example/buy", method="POST"))
    assert (await egress.fetch(ports.FetchRequest(url="https://x.example/none"))).status == 404
    gate = testing.ScriptedGate()
    post = ports.OutgoingRequest(method="POST", url="https://x.example/buy", body=json.dumps({"qty": 1}).encode())
    assert not gate.check(post).allow
    gate.expect("intent_1", [ports.ExpectedRequest("POST", "https://x.example/buy", {"$.qty": 2})])
    assert not gate.check(post).allow
    gate.expect("intent_1", [ports.ExpectedRequest("POST", "https://x.example/buy", {"$.qty": 1})])
    assert gate.check(post).allow and len(gate.held) == 2
    verifier = testing.ScriptedVerifier()
    assert (await verifier.check(s.Expectation(url="/done"), ports.VerifyContext())).verdict is s.Verdict.UNSURE
    model = testing.FakeModelProvider()
    with pytest.raises(AssertionError, match="unscripted"):
        await model.choose(ports.ChooseRequest(question="?", options=()))


@pytest.mark.asyncio
async def test_fake_page_checks_exact_parts_and_leaves_the_rest_unsure() -> None:
    search = make_element("button", "Search")
    page = testing.FakePage(ports.Snapshot(url="https://x.example/results", title="r", epoch=1,
                                           state=s.PageState.LOADED,
                                           elements=(ports.ElementCandidate("h1", search),), text="3 flights"))
    ok = await page.check(s.Expectation(url="/results", element=search, region_text=("main", "3 flights")))
    assert ok.verdict is s.Verdict.PASSED
    assert (await page.check(s.Expectation(element_gone=search))).verdict is s.Verdict.FAILED
    assert (await page.check(s.Expectation(response=s.ShapePredicate()))).verdict is s.Verdict.UNSURE
    assert (await page.check(s.Expectation(text="looks right"))).verdict is s.Verdict.UNSURE
    assert (await page.resolve(search)).handle == "h1"
    assert (await page.resolve(make_element("link", "Search"))).handle is None


@pytest.mark.asyncio
async def test_the_scripted_person_answers_and_codes_stay_out_of_records() -> None:
    clock = FakeClock()
    person = testing.FakePauseChannel([s.Decision.VALUE], secret="123456", clock=clock)
    card = s.PauseCard(reason=s.PauseReason.SECRET, title="Code", site="bank.example")
    record = s.PauseRecord(id="p", task="t", card=card, created_at=clock.now())
    await person.present(record)
    reply = await person.wait("p", timeout_s=60)
    assert reply is not None and reply.secret is not None
    stored = record.record(reply.answer, clock.now())
    assert "123456" not in stored.to_json().decode() and "123456" not in repr(reply)
    assert await person.wait("p", timeout_s=30) is None and clock.now() == testing.START + timedelta(seconds=30)
