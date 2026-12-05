"""ADR-0021: with ``FA_TEAMS_RELAY_IMAGES=1`` a message's own completed reply names its turn's screenshots and the relay
that sent it reads their bytes through ``/teams-relay/v1/images``. Hosted and the platform are offline doubles."""

import base64
import hashlib
import json
import os
import struct
import zlib

import httpx
import pytest

from shared_context.assistant_image_wire import ImageEntry
from shared_context.behavior_native_turn_wire import NATIVE_REQUEST
from shared_context.m3_models import PNG_SIGNATURE
from shared_context.native_card_notice import WORKBENCH_URL_ENV
from shared_context.native_image_wire import NativeImageContent, NativeTurnImages
from shared_context.native_teams_relay import AGENTS_ENV, ENABLED_ENV, IMAGES_ENV, IMAGES_PATH
from shared_context.native_teams_relay import TeamsRelay
from test_native_alert_suggestion_card import alerted, pick_rid
from test_native_result_notice import TURN, allow, notified_case
from test_native_teams_relay import RELAY, STRANGER, complete, relay_case, rid
from test_native_responses_api import responses_api
from test_native_turn_api import NativeTransport, native_api
from test_conversation_transfer_startup import synthetic_standing_v1
from instruction_flow_helpers import instruction_models
from test_m3_auth import jwk_client, signing_key, token

SECOND = "0e0e0e0e-0000-4000-8000-000000000003"
DONE = "三件事。"
RUNNING = {"state": "running", "text": "這一輪還在跑，完成後結果在工作台。"}
WORKBENCH = "https://workbench.example/fa"


def png(width, rows):
    """A complete RGB PNG; stored (not compressed) so ``rows`` decides its size."""

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    raw = b"".join(b"\x00" + row for row in rows)
    return (PNG_SIGNATURE + chunk(b"IHDR", struct.pack(">IIBBBBB", width, len(rows), 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 0)) + chunk(b"IEND", b""))


SMALL = png(1, [b"\x10\x20\x30"])
OTHER = png(1, [b"\x40\x50\x60"])
# Past the default 128 KiB reply bound once in base64, still under the 512 KiB screenshot bound.
LARGE = png(300, [os.urandom(900) for _ in range(300)])


def version(data):
    return hashlib.sha256(data).hexdigest()[:32]


def entries(images):
    return tuple(ImageEntry(version_id=version(data), number=number, sha256=hashlib.sha256(data).hexdigest(),
                            byte_length=len(data)) for number, data in enumerate(images, 1))


@pytest.fixture
def hosted(monkeypatch):
    """Hosted's ``images``/``image`` reads over ``stored`` (RID -> PNG bytes in order); ``asked`` lists them."""
    state = type("Hosted", (), {"stored": {}, "asked": [], "fail": None})()
    handle = NativeTransport.__call__

    def serve(self, request):
        command = NATIVE_REQUEST.validate_json(request.content)
        if command.operation not in {"images", "image"}:
            return handle(self, request)
        state.asked.append((command.operation, command.request_id))
        if state.fail is not None:
            return httpx.Response(state.fail, json={"error": {"code": "NATIVE_UPSTREAM", "message": "private"}})
        receipt = self.records[command.request_id]
        scope = {"agent_id": receipt.agent_id, "conversation_id": receipt.conversation_id,
                 "request_id": receipt.request_id, "submit_sha256": receipt.submit_digest}
        images = state.stored.get(command.request_id, ())
        listed = entries(images)
        if command.operation == "images":
            value = NativeTurnImages(**scope, entries=listed)
        else:
            found = [(entry, data) for entry, data in zip(listed, images) if entry.version_id == command.version_id]
            if not found:
                return httpx.Response(404, json={"error": {"code": "IMAGE_DELIVERY_NO_IMAGE", "message": "private"}})
            entry, data = found[0]
            value = NativeImageContent(**scope, entry=entry, png_base64=base64.b64encode(data).decode("ascii"))
        return httpx.Response(200, content=value.model_dump_json().encode("utf-8"), headers={
            "content-type": "application/json", "x-agent-invocation-id": "platform-image",
            "x-agent-session-id": self.target.session_id})

    monkeypatch.setattr(NativeTransport, "__call__", serve)
    return state


def environ(env, flag="1", **extra):
    return {ENABLED_ENV: "1", AGENTS_ENV: json.dumps({RELAY: env.case.remote.target.agent_id}), IMAGES_ENV: flag,
            **extra}


def case(responses_api, signing_key, monkeypatch, **extra):
    return relay_case(responses_api, signing_key, monkeypatch, environ(responses_api, **extra))


def fetch(relay, signing_key, version_id, *, activity="act-1", chat="conv_teams_a", user="owner", oid=RELAY,
          delegated=False, request_id=None):
    signed = (token(signing_key, {"oid": oid, "scp": "Behavior.Read"}) if delegated else
              token(signing_key, {"oid": oid, "idtyp": "app"}, remove=("scp", "appid")))
    body = {"activity_id": activity, "chat_id": chat, "version_id": version_id,
            **({} if user is None else {"user_oid": relay.owner if user == "owner" else user}),
            **({} if request_id is None else {"request_id": request_id})}
    return relay.env.case.client.post(IMAGES_PATH, json=body, headers={"Authorization": "Bearer " + signed})


def done_with(relay, hosted, images):
    assert relay.post().json()["state"] == "running"
    complete(relay.env, rid("act-1"), DONE)
    hosted.stored[rid("act-1")] = images


def refused(response, caplog, status, code):
    """The relay sees the status and the API's public code; the exact cause is logged (404s are not)."""
    public = {403: "BEHAVIOR_ACCESS_DENIED", 404: "BEHAVIOR_NOT_FOUND", 409: "BEHAVIOR_CONFLICT"}[status]
    assert (response.status_code, response.json()["error"]["code"]) == (status, public), response.text
    if status != 404:
        assert f'"code":"{code}"' in caplog.text


def test_with_the_flag_off_the_done_reply_and_routes_are_exactly_as_before(responses_api, signing_key, monkeypatch,
                                                                           hosted):
    relay = case(responses_api, signing_key, monkeypatch, flag="0")
    done_with(relay, hosted, [SMALL])
    assert relay.post().json() == {"state": "done", "text": DONE}
    assert hosted.asked == []
    assert fetch(relay, signing_key, version(SMALL)).status_code in {404, 405}


def test_the_flag_accepts_only_absent_0_or_1(responses_api, signing_key, monkeypatch):
    with pytest.raises(ValueError, match=IMAGES_ENV):
        case(responses_api, signing_key, monkeypatch, flag="yes")


def test_a_done_reply_names_the_turns_images_in_order_with_the_workbench(responses_api, signing_key, monkeypatch,
                                                                         hosted):
    relay = case(responses_api, signing_key, monkeypatch, **{WORKBENCH_URL_ENV: WORKBENCH})
    done_with(relay, hosted, [SMALL, OTHER])
    assert relay.post().json() == {"state": "done", "text": DONE, "images": [
        {"version_id": version(SMALL), "media_type": "image/png", "byte_length": len(SMALL)},
        {"version_id": version(OTHER), "media_type": "image/png", "byte_length": len(OTHER)},
    ], "workbench_url": WORKBENCH}


def test_without_a_workbench_url_the_done_reply_names_the_images_alone(responses_api, signing_key, monkeypatch,
                                                                       hosted):
    relay = case(responses_api, signing_key, monkeypatch)
    done_with(relay, hosted, [SMALL])
    assert relay.post().json() == {"state": "done", "text": DONE, "images": [
        {"version_id": version(SMALL), "media_type": "image/png", "byte_length": len(SMALL)}]}


def test_a_relay_that_acknowledges_gets_the_images_with_its_confirm(responses_api, signing_key, monkeypatch, hosted):
    relay = case(responses_api, signing_key, monkeypatch)
    relay.acks = True
    done_with(relay, hosted, [SMALL])
    assert relay.post().json() == {"state": "done", "text": DONE, "confirm": [rid("act-1")], "images": [
        {"version_id": version(SMALL), "media_type": "image/png", "byte_length": len(SMALL)}]}


def test_a_running_reply_reads_no_images_and_a_turn_without_images_names_none(responses_api, signing_key, monkeypatch,
                                                                             hosted):
    relay = case(responses_api, signing_key, monkeypatch, **{WORKBENCH_URL_ENV: WORKBENCH})
    assert relay.post().json() == RUNNING
    assert hosted.asked == []
    complete(relay.env, rid("act-1"), DONE)
    assert relay.post().json() == {"state": "done", "text": DONE}
    assert hosted.asked == [("images", rid("act-1"))]


def test_an_images_read_failure_still_returns_the_done_text(responses_api, signing_key, monkeypatch, hosted, caplog):
    relay = case(responses_api, signing_key, monkeypatch)
    done_with(relay, hosted, [SMALL])
    hosted.fail = 503
    reply = relay.post()
    assert reply.status_code == 200, reply.text
    assert reply.json() == {"state": "done", "text": DONE}
    assert "FA_TEAMS_RELAY_IMAGES_SKIPPED" in caplog.text


@pytest.mark.parametrize("data", [SMALL, LARGE], ids=["small", "past-the-default-reply-bound"])
def test_the_relay_reads_its_own_messages_image_bytes(responses_api, signing_key, monkeypatch, hosted, data):
    relay = case(responses_api, signing_key, monkeypatch)
    done_with(relay, hosted, [OTHER, data])
    reply = fetch(relay, signing_key, version(data))
    assert reply.status_code == 200, reply.text
    body = reply.json()
    assert set(body) == {"version_id", "media_type", "png_base64"}
    assert (body["version_id"], body["media_type"]) == (version(data), "image/png")
    assert base64.b64decode(body["png_base64"]) == data


@pytest.mark.parametrize("caller", [{"oid": STRANGER}, {"delegated": True}])
def test_an_identity_outside_the_relay_allowlist_is_denied(responses_api, signing_key, monkeypatch, hosted, caller,
                                                           caplog):
    relay = case(responses_api, signing_key, monkeypatch)
    done_with(relay, hosted, [SMALL])
    reply = fetch(relay, signing_key, version(SMALL), **caller)
    refused(reply, caplog, 403, "TEAMS_RELAY_DENIED")
    assert hosted.asked == []


@pytest.mark.parametrize("user", [STRANGER, None])
def test_only_the_owner_reads_images(responses_api, signing_key, monkeypatch, hosted, user, caplog):
    relay = case(responses_api, signing_key, monkeypatch)
    done_with(relay, hosted, [SMALL])
    reply = fetch(relay, signing_key, version(SMALL), user=user)
    refused(reply, caplog, 403, "TEAMS_RELAY_NOT_OWNER")
    assert hosted.asked == []


def test_the_same_activity_in_another_chat_names_no_turn(responses_api, signing_key, monkeypatch, hosted, caplog):
    relay = case(responses_api, signing_key, monkeypatch)
    done_with(relay, hosted, [SMALL])
    reply = fetch(relay, signing_key, version(SMALL), chat="conv_teams_b")
    refused(reply, caplog, 404, "NATIVE_RID_MISSING")
    assert hosted.asked == []


def test_another_relay_of_the_same_agent_never_reads_this_relays_turn(responses_api, signing_key, monkeypatch, hosted,
                                                                      caplog):
    agent_id = responses_api.case.remote.target.agent_id
    relay = case(responses_api, signing_key, monkeypatch, **{AGENTS_ENV: json.dumps({RELAY: agent_id, SECOND: agent_id})})
    done_with(relay, hosted, [SMALL])
    reply = fetch(relay, signing_key, version(SMALL), oid=SECOND)
    refused(reply, caplog, 404, "NATIVE_RID_MISSING")
    assert hosted.asked == []


def test_a_relay_of_another_agent_is_refused(responses_api, signing_key, monkeypatch, hosted, caplog):
    agents = {RELAY: responses_api.case.remote.target.agent_id, SECOND: "agent-elsewhere"}
    relay = case(responses_api, signing_key, monkeypatch, **{AGENTS_ENV: json.dumps(agents)})
    done_with(relay, hosted, [SMALL])
    reply = fetch(relay, signing_key, version(SMALL), oid=SECOND)
    refused(reply, caplog, 403, "AGENT_SCOPE_DENIED")
    assert hosted.asked == []


def test_an_unknown_version_is_no_image(responses_api, signing_key, monkeypatch, hosted, caplog):
    relay = case(responses_api, signing_key, monkeypatch)
    done_with(relay, hosted, [SMALL])
    reply = fetch(relay, signing_key, version(OTHER))
    refused(reply, caplog, 404, "IMAGE_DELIVERY_NO_IMAGE")
    assert hosted.asked == [("image", rid("act-1"))]


def test_a_turn_still_running_has_no_images_yet(responses_api, signing_key, monkeypatch, hosted, caplog):
    relay = case(responses_api, signing_key, monkeypatch)
    assert relay.post().json() == RUNNING
    hosted.stored[rid("act-1")] = [SMALL]
    reply = fetch(relay, signing_key, version(SMALL))
    refused(reply, caplog, 409, "TEAMS_RELAY_IMAGE_NOT_READY")
    assert hosted.asked == []


def test_a_malformed_version_is_refused_before_hosted(responses_api, signing_key, monkeypatch, hosted):
    relay = case(responses_api, signing_key, monkeypatch)
    done_with(relay, hosted, [SMALL])
    calls = len(relay.env.calls)
    reply = fetch(relay, signing_key, "A" * 32)
    assert reply.status_code == 422, reply.text
    assert len(relay.env.calls) == calls


# An approval decision's reply carries the images of the turn it decided, each naming that turn (ADR-0021 addendum).

CODE = "301355"


def image_refs(data, *, turn=None):
    return [{"version_id": version(item), "media_type": "image/png", "byte_length": len(item),
             "request_id": turn or rid("act-1")} for item in data]


def decided(relay, hosted, images):
    """One turn waiting on card a (code 301355), allowed while it ran, then completed with ``images``."""
    assert relay.post().json()["state"] == "running"
    relay.hitl.card("a" * 64, rid("act-1"))
    first = relay.decide(CODE).json()
    assert (first["state"], first["card"]) == ("running", "allowed")
    complete(relay.env, rid("act-1"), DONE)
    hosted.stored[rid("act-1")] = images


def test_a_decision_reply_names_the_decided_turns_images_each_with_its_request_id(responses_api, signing_key,
                                                                                 monkeypatch, hosted):
    relay = case(responses_api, signing_key, monkeypatch, **{WORKBENCH_URL_ENV: WORKBENCH})
    decided(relay, hosted, [SMALL, OTHER])
    assert relay.decide(CODE).json() == {"state": "done", "text": DONE, "card": "allowed",
                                         "images": image_refs([SMALL, OTHER]), "workbench_url": WORKBENCH}
    assert hosted.asked == [("images", rid("act-1"))]


def test_a_decision_reply_keeps_its_confirm_with_the_images(responses_api, signing_key, monkeypatch, hosted):
    relay = case(responses_api, signing_key, monkeypatch)
    relay.acks = True
    decided(relay, hosted, [SMALL])
    reply = relay.decide(CODE).json()
    assert reply["confirm"] == [rid("act-1")] and reply["images"] == image_refs([SMALL])


def test_a_decision_while_the_turn_runs_or_with_a_deny_reads_no_images(responses_api, signing_key, monkeypatch, hosted):
    relay = case(responses_api, signing_key, monkeypatch)
    assert relay.post().json()["state"] == "running"
    relay.hitl.card("a" * 64, rid("act-1"))
    assert relay.decide(CODE, "deny").json() == {"state": "done", "text": "已拒絕，這一步沒有執行。", "card": "denied"}
    assert hosted.asked == []


def test_a_decision_reply_without_images_is_as_before(responses_api, signing_key, monkeypatch, hosted):
    relay = case(responses_api, signing_key, monkeypatch)
    decided(relay, hosted, [])
    assert relay.decide(CODE).json() == {"state": "done", "text": DONE, "card": "allowed"}


def test_with_the_flag_off_a_decision_reply_reads_and_names_no_images(responses_api, signing_key, monkeypatch, hosted):
    relay = case(responses_api, signing_key, monkeypatch, flag="0")
    decided(relay, hosted, [SMALL])
    assert relay.decide(CODE).json() == {"state": "done", "text": DONE, "card": "allowed"}
    assert hosted.asked == []


def test_a_decision_images_read_failure_still_returns_the_done_text(responses_api, signing_key, monkeypatch, hosted,
                                                                   caplog):
    relay = case(responses_api, signing_key, monkeypatch)
    decided(relay, hosted, [SMALL])
    hosted.fail = 503
    reply = relay.decide(CODE)
    assert reply.status_code == 200 and reply.json() == {"state": "done", "text": DONE, "card": "allowed"}
    assert "FA_TEAMS_RELAY_IMAGES_SKIPPED" in caplog.text


def test_a_turn_reply_still_names_no_request_id(responses_api, signing_key, monkeypatch, hosted):
    relay = case(responses_api, signing_key, monkeypatch)
    done_with(relay, hosted, [SMALL])
    [image] = relay.post().json()["images"]
    assert "request_id" not in image


@pytest.mark.parametrize("data", [SMALL, LARGE], ids=["small", "past-the-default-reply-bound"])
def test_the_relay_reads_the_decided_turns_image_by_its_request_id(responses_api, signing_key, monkeypatch, hosted, data):
    relay = case(responses_api, signing_key, monkeypatch)
    decided(relay, hosted, [OTHER, data])
    reply = fetch(relay, signing_key, version(data), activity="act-2", request_id=rid("act-1"))
    assert reply.status_code == 200, reply.text
    assert base64.b64decode(reply.json()["png_base64"]) == data
    assert hosted.asked == [("image", rid("act-1"))]


def test_a_request_id_read_still_needs_a_completed_turn(responses_api, signing_key, monkeypatch, hosted, caplog):
    relay = case(responses_api, signing_key, monkeypatch)
    assert relay.post().json()["state"] == "running"
    hosted.stored[rid("act-1")] = [SMALL]
    reply = fetch(relay, signing_key, version(SMALL), activity="act-2", request_id=rid("act-1"))
    refused(reply, caplog, 409, "TEAMS_RELAY_IMAGE_NOT_READY")
    assert hosted.asked == []


@pytest.mark.parametrize("user", [STRANGER, None])
def test_only_the_owner_reads_images_by_request_id(responses_api, signing_key, monkeypatch, hosted, user, caplog):
    relay = case(responses_api, signing_key, monkeypatch)
    decided(relay, hosted, [SMALL])
    reply = fetch(relay, signing_key, version(SMALL), activity="act-2", request_id=rid("act-1"), user=user)
    refused(reply, caplog, 403, "TEAMS_RELAY_NOT_OWNER")
    assert hosted.asked == []


@pytest.mark.parametrize("caller", [{"oid": STRANGER}, {"delegated": True}])
def test_an_identity_outside_the_allowlist_never_reads_by_request_id(responses_api, signing_key, monkeypatch, hosted,
                                                                    caller, caplog):
    relay = case(responses_api, signing_key, monkeypatch)
    decided(relay, hosted, [SMALL])
    refused(fetch(relay, signing_key, version(SMALL), request_id=rid("act-1"), **caller), caplog, 403,
            "TEAMS_RELAY_DENIED")
    assert hosted.asked == []


def test_a_relay_of_another_agent_never_reads_by_request_id(responses_api, signing_key, monkeypatch, hosted, caplog):
    agents = {RELAY: responses_api.case.remote.target.agent_id, SECOND: "agent-elsewhere"}
    relay = case(responses_api, signing_key, monkeypatch, **{AGENTS_ENV: json.dumps(agents)})
    decided(relay, hosted, [SMALL])
    reply = fetch(relay, signing_key, version(SMALL), request_id=rid("act-1"), oid=SECOND)
    refused(reply, caplog, 403, "AGENT_SCOPE_DENIED")
    assert hosted.asked == []


def test_a_request_id_that_is_no_turn_of_this_agent_reads_nothing(responses_api, signing_key, monkeypatch, hosted,
                                                                  caplog):
    relay = case(responses_api, signing_key, monkeypatch)
    decided(relay, hosted, [SMALL])
    reply = fetch(relay, signing_key, version(SMALL), activity="act-2", request_id=rid("act-9"))
    refused(reply, caplog, 404, "NATIVE_RID_MISSING")
    assert hosted.asked == []


def test_a_receipt_of_another_agent_is_never_read_even_if_the_store_returns_it(responses_api, signing_key, monkeypatch,
                                                                            hosted, caplog):
    relay = case(responses_api, signing_key, monkeypatch)
    decided(relay, hosted, [SMALL])
    other = responses_api.case.remote.records[rid("act-1")].model_copy(update={"agent_id": "agent-elsewhere"})
    monkeypatch.setattr(TeamsRelay, "_read", staticmethod(lambda gateway, owner, key: (other, None)))
    reply = fetch(relay, signing_key, version(SMALL), activity="act-2", request_id=rid("act-1"))
    assert reply.status_code == 404
    assert hosted.asked == []


@pytest.mark.parametrize("request_id", ["", "-" + "a" * 5, "a" * 65, "a b", "a/b"])
def test_a_malformed_request_id_is_refused_before_hosted(responses_api, signing_key, monkeypatch, hosted, request_id):
    relay = case(responses_api, signing_key, monkeypatch)
    decided(relay, hosted, [SMALL])
    calls = len(relay.env.calls)
    reply = fetch(relay, signing_key, version(SMALL), activity="act-2", request_id=request_id)
    assert reply.status_code == 422, reply.text
    assert len(relay.env.calls) == calls


def test_a_background_allow_that_carries_the_result_names_the_turns_images(responses_api, signing_key, monkeypatch,
                                                                         hosted):
    c = notified_case(responses_api, signing_key, monkeypatch, **{IMAGES_ENV: "1"})
    assert allow(c)["state"] == "running"
    complete(c.env, TURN, "機密的三件事。")
    hosted.stored[TURN] = [SMALL]
    reply = allow(c)
    assert reply["state"] == "done" and reply["confirm"] == [TURN]
    assert reply["images"] == image_refs([SMALL], turn=TURN)
    assert hosted.asked == [("images", TURN)]


# A suggestion press's turn is not the one its message started, so its images name that turn the same way.


def test_a_suggestion_press_names_its_turns_images_and_the_relay_reads_them_by_request_id(responses_api, signing_key,
                                                                                          monkeypatch, hosted):
    c = alerted(responses_api, signing_key, monkeypatch, **{IMAGES_ENV: "1"})
    assert c.press().json()["card"] == "sent"
    complete(c.env, pick_rid(), DONE)
    hosted.stored[pick_rid()] = [SMALL]
    assert c.press().json() == {"state": "done", "text": DONE, "card": "sent",
                                "images": image_refs([SMALL], turn=pick_rid())}
    reply = fetch(c, signing_key, version(SMALL), activity="press-1", request_id=pick_rid())
    assert reply.status_code == 200 and base64.b64decode(reply.json()["png_base64"]) == SMALL
