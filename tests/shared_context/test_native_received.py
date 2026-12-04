"""B's own list of conversations other Agents opened in it: the official State store page and its API route."""

import json

from shared_context.behavior_native_turn_wire import NativeReceivedPage, NativeReceivedRead
from test_native_turn_api import PREFIX, native_api
from test_native_turn_wire import agent_receive, submit
from test_native_turns import harness, local_env, native_retry_policy
from test_m3_auth import jwk_client, signing_key
from test_conversation_transfer_startup import synthetic_standing_v1


def received(harness, **selectors):
    response = harness.invoke(NativeReceivedRead(**selectors))
    assert response.status_code == 200, response.text
    return NativeReceivedPage.model_validate_json(response.content)


def test_received_lists_only_agent_requests_newest_first_from_the_original_receipts(harness):
    """Stage 2026-10-05: B's reply showed under A, but B listed only its owner's conversations."""
    harness.invoke(submit("human-rid"))
    human = harness.wait("human-rid", "completed")
    for rid in ("message-1", "message-2"):
        assert harness.invoke(agent_receive(rid=rid)).status_code == 202
        harness.wait(rid, "completed")
    # A message delivered into an existing conversation did not open one here.
    assert harness.invoke(agent_receive(rid="into-existing", cid=human.conversation_id)).status_code == 202
    harness.wait("into-existing", "completed")
    page = received(harness)
    assert page.agent_id == harness.runtime.identity.agent_id and page.next_after is None
    assert [item.request_id for item in page.items] == ["message-2", "message-1"]
    first = harness.call(harness.runtime.read, "message-1")
    assert page.items[1].model_dump() == {
        "request_id": "message-1", "conversation_id": first.conversation_id, "state_profile": first.state_profile,
        "status": "completed", "sender_agent_id": "sender-agent", "message_kind": "request"}
    assert page.items[0].conversation_id != page.items[1].conversation_id
    # Metadata only: the Agent brief stays in the original receipt and conversation reads.
    assert "Original Agent message" not in page.model_dump_json()

    seen, after = [], None
    for _ in range(8):
        page = received(harness, limit=1, **({} if after is None else {"after": after}))
        seen.extend(item.request_id for item in page.items)
        if page.next_after is None:
            break
        after = page.next_after
    assert seen == ["message-2", "message-1"] and page.next_after is None


def test_received_route_reads_one_owner_page_and_refuses_a_page_that_does_not_advance(native_api):
    case = native_api
    agent = case.remote.target.agent_id
    pages = {None: NativeReceivedPage(agent_id=agent, items=(), next_after="cursor-1"),
             "cursor-1": NativeReceivedPage(agent_id=agent, items=(), next_after="cursor-1")}
    case.remote.reply_override = lambda command: pages[command.after]
    first = case.client.get(PREFIX + "/received", headers=case.headers)
    assert first.status_code == 200, first.text
    assert first.json() == {"agent_id": agent, "items": [], "next_after": "cursor-1"}
    stuck = case.client.get(PREFIX + "/received?after=cursor-1&limit=5", headers=case.headers)
    assert stuck.status_code == 502 and stuck.json()["error"]["code"] == "NATIVE_STATE_INVALID"
    assert [command.model_dump(mode="json") for _, command in case.remote.calls
            if command.operation == "received"] == [
        {"operation": "received", "after": None, "limit": 50},
        {"operation": "received", "after": "cursor-1", "limit": 5}]
    case.remote.reply_override = lambda command: NativeReceivedPage(agent_id="another-agent", items=(), next_after=None)
    other = case.client.get(PREFIX + "/received", headers=case.headers)
    assert other.status_code == 502 and other.json()["error"]["code"] == "NATIVE_STATE_SCOPE"
    for query in ("?limit=0", "?limit=51", "?unexpected=1"):
        assert case.client.get(PREFIX + "/received" + query, headers=case.headers).status_code == 422
    assert all(command.operation not in {"submit", "agent_receive"} for _, command in case.remote.calls)
    assert json.loads(first.text)["items"] == []


def _overlapping_reads(monkeypatch, fail=None):
    import asyncio
    from azure.ai.agentserver.core.storage import FoundryStateStore

    read, seen, never = FoundryStateStore.get_item, {"running": 0, "most": 0, "order": 0}, asyncio.Event()

    async def overlapping(self, key, **kwargs):
        seen["running"] += 1
        seen["most"] = max(seen["most"], seen["running"])
        try:
            if fail is not None and key.startswith("rid:"):
                if key == fail:
                    await asyncio.sleep(0.01)
                    raise OSError("storage connection reset")
                await never.wait()  # only a cancel ends the page's other reads
            # Later keys finish first, so the page keeps key order only if results are matched by key.
            seen["order"] += 1
            await asyncio.sleep(0.05 / seen["order"])
            return await read(self, key, **kwargs)
        finally:
            seen["running"] -= 1
    monkeypatch.setattr(FoundryStateStore, "get_item", overlapping)
    return seen


def test_received_reads_its_receipts_together_and_keeps_their_order(harness, monkeypatch):
    for rid in ("message-1", "message-2", "message-3"):
        assert harness.invoke(agent_receive(rid=rid)).status_code == 202
        harness.wait(rid, "completed")
    one_by_one = received(harness)
    seen = _overlapping_reads(monkeypatch)
    assert received(harness) == one_by_one and len(one_by_one.items) == 3
    assert seen["most"] > 1, "the receipts were read one at a time"


def test_a_failed_receipt_read_stops_the_others_and_reports_the_store_as_unknown(harness, monkeypatch):
    for rid in ("message-1", "message-2", "message-3"):
        assert harness.invoke(agent_receive(rid=rid)).status_code == 202
        harness.wait(rid, "completed")
    seen = _overlapping_reads(monkeypatch, fail="rid:message-2")
    response = harness.invoke(NativeReceivedRead())
    assert response.status_code == 503 and "NATIVE_STATE_STORE_UNKNOWN" in response.text
    assert seen["running"] == 0, "no receipt read is left running after the page failed"


def _stored(harness, rid, change):
    from shared_context.native_checkpoint import open_durable_store
    from shared_context.native_turns import TURNS_STORE

    async def rewrite():
        async with await open_durable_store(TURNS_STORE, create=False) as store:
            stored = (await store.get_item("rid:" + rid)).value
            change(stored)
            await store.set_item("rid:" + rid, stored)

    harness.call(rewrite)


def test_a_dead_receipt_is_left_out_of_the_received_page(harness, caplog):
    """ADR-0018 實作 (dev 2026-12-04): an accepted receipt whose digested material the State store rewrote."""
    from shared_context.native_checkpoint import open_durable_store
    from shared_context.native_turns import TURNS_STORE, _json
    from test_native_open_rids import _clone

    assert harness.invoke(agent_receive(rid="message-1")).status_code == 202
    harness.wait("message-1", "completed")
    assert harness.invoke(submit("human-1")).status_code == 202
    harness.wait("human-1", "completed")
    sample = harness.call(harness.runtime._rid, "human-1").value

    async def dead():
        stored = _json(_clone(sample, "poisoned-alert", status="accepted", result=None))
        stored["receipt"]["command"]["content"] += " "
        async with await open_durable_store(TURNS_STORE, create=False) as store:
            await store.create_item("rid:poisoned-alert", stored)

    harness.call(dead)
    with caplog.at_level("WARNING"):
        page = received(harness)
    assert [item.request_id for item in page.items] == ["message-1"]
    assert "FA_NATIVE_RID_UNDECODABLE request_id_prefix=poisoned" in caplog.text


def test_a_completed_receipt_that_no_longer_matches_its_digests_still_stops_the_received_page(harness):
    """Only an accepted receipt is dead: a completed one did run, so it is never passed over."""
    assert harness.invoke(agent_receive(rid="message-1")).status_code == 202
    harness.wait("message-1", "completed")
    _stored(harness, "message-1", lambda stored: stored["receipt"]["command"].update(
        content=stored["receipt"]["command"]["content"] + " "))
    response = harness.invoke(NativeReceivedRead())
    assert response.status_code == 409 and response.json()["error"]["code"] == "NATIVE_STATE_INVALID"


def test_a_receipt_with_a_field_this_image_does_not_know_still_stops_the_received_page(harness):
    """A newer image's live receipt, not a dead one: it is never passed over."""
    from shared_context.native_turns import TURNS_STORE
    from shared_context.native_checkpoint import open_durable_store

    assert harness.invoke(agent_receive(rid="message-1")).status_code == 202
    harness.wait("message-1", "completed")

    async def newer():
        async with await open_durable_store(TURNS_STORE, create=False) as store:
            stored = (await store.get_item("rid:message-1")).value
            stored["from_a_newer_image"] = "x"
            await store.set_item("rid:message-1", stored)

    harness.call(newer)
    response = harness.invoke(NativeReceivedRead())
    assert response.status_code == 409 and response.json()["error"]["code"] == "NATIVE_STATE_INVALID"
