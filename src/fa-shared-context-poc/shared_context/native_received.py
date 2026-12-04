"""Conversations other Agents' requests or scheduled routine runs opened in this Agent, read from its own official
State store; never an API index."""

import asyncio

from .behavior_native_turn_wire import NativeReceivedItem, NativeReceivedPage, NativeReceivedRead
from .errors import Problem
from .native_routine_wire import NativeRoutineDispatch


async def read_received(runtime, command: NativeReceivedRead) -> NativeReceivedPage:
    """One newest-first page of the original receipts; each Agent request or routine run opened its own conversation.

    Uses the pinned agentserver ``list_keys`` page and the existing ``rid:`` receipts, so nothing new is written.
    """
    from .native_turns import TURNS_STORE

    items, runs = [], []
    async with runtime._store(TURNS_STORE) as store:
        page = await store.list_keys(limit=command.limit, after=command.after)
        if len(page.keys) > command.limit or page.has_more and (not page.last_id or page.last_id == command.after):
            raise Problem(503, "NATIVE_STATE_STORE_UNKNOWN", "the original receipt page did not advance")
        keys = [key.key for key in page.keys if key.key.startswith("rid:")]
        for key, item in zip(keys, await _read_all(store, keys)):
            original = runtime._scanned_rid(item, key[4:])
            if original is None:
                continue
            receipt = original.value.receipt
            source, routine = receipt.source, receipt.routine
            agent = source is not None and source.kind == "agent_request"
            # Only an input that opened its own conversation here; replies, notices and older runs join existing ones.
            if (not agent and routine is None or receipt.continuation is not None
                    or receipt.command.conversation_id is not None or receipt.status == "busy_refused"):
                continue
            if agent:
                items.append(NativeReceivedItem(
                    request_id=receipt.request_id, conversation_id=receipt.conversation_id,
                    state_profile=receipt.state_profile, status=receipt.status,
                    sender_agent_id=source.sender.agent_id, message_kind=source.message_kind,
                ))
            else:
                runs.append(NativeRoutineDispatch(
                    routine_id=routine.occurrence.routine_id, scheduled_for=routine.occurrence.scheduled_for,
                    request_id=receipt.request_id, conversation_id=receipt.conversation_id, status=receipt.status,
                    failure_code=receipt.failure_code, cancel_requested=receipt.cancel_requested))
    return NativeReceivedPage(agent_id=runtime.identity.agent_id, items=tuple(items), routine_runs=tuple(runs),
                              next_after=page.last_id if page.has_more else None)


async def _read_all(store, keys):
    """The page's receipts read together, a few at a time (one by one took about 2 s on dev). If a read fails the
    rest are cancelled and that read's own error is raised; it now wins over a check failure on an earlier key."""
    gate = asyncio.Semaphore(8)

    async def read(key):
        async with gate:
            return await store.get_item(key)

    reads = [asyncio.ensure_future(read(key)) for key in keys]
    try:
        return await asyncio.gather(*reads)
    except BaseException:
        for task in reads:
            task.cancel()
        await asyncio.gather(*reads, return_exceptions=True)
        raise
