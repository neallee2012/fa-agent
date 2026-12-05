"""ADR-0021: a done reply's images reach Teams after its text. The relay's real ASGI app against a fake FA API that
answers by path and a fake Bot Connector; no Azure, Teams or model."""

import asyncio
import base64
import io
import json
import random
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image
from starlette.testclient import TestClient

from test_teams_relay import API, AUDIENCE, CHAT, GROUP, OWNER, TENANT, Clock, Connector, Credential, relay_main
from test_teams_relay_approval_buttons import Logged, submit_press
from test_teams_relay_invoke import Bot, SlowApi, direct, drain, invoke_body, start

TEXT = "已附上截圖。"
TURNS, IMAGES, ACKS = relay_main.PATH, relay_main.IMAGES_PATH, relay_main.ACKS_PATH
A, B = "a" * 32, "b" * 32
WORKBENCH = "https://workbench.example.test/conversations/1"


def png(width, height, *, noise=False):
    """A screenshot-like gradient that compresses well, or random noise that hardly compresses at all."""
    if noise:
        image = Image.frombytes("RGB", (width, height), random.Random(7).randbytes(width * height * 3))
    else:
        image = Image.merge("RGB", [Image.linear_gradient("L").resize((width, height)),
                                    Image.linear_gradient("L").rotate(90).resize((width, height)),
                                    Image.new("L", (width, height), 128)])
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


def listed(images, url=None, state="done"):
    return {"state": state, "text": TEXT, "images": [
        {"version_id": version, "media_type": "image/png", "byte_length": len(data)} for version, data in images.items()],
        **({} if url is None else {"workbench_url": url})}


class ImagesApi:
    """The FA API by path: the turn reply for every other route; for /images each version's answer, bytes as a 200,
    a status as itself, None as a dropped connection and "hang" as no answer."""

    def __init__(self, reply, answers):
        self.reply, self.answers, self.paths, self.bodies = reply, answers, [], []

    async def __call__(self, request):
        body = json.loads(request.content)
        self.paths.append(request.url.path)
        self.bodies.append(body)
        if request.url.path != IMAGES:
            return httpx.Response(200, json=self.reply)
        answer = self.answers[body["version_id"]]
        if answer is None:
            raise httpx.ConnectError("synthetic dropped connection", request=request)
        if answer == "hang":
            await asyncio.sleep(30)
        if isinstance(answer, int):
            return httpx.Response(answer, json={"error": {"code": "SYNTHETIC"}})
        return httpx.Response(200, json={"version_id": body["version_id"], "media_type": "image/png",
                                         "png_base64": base64.b64encode(answer).decode()})


@pytest.fixture
def chat(monkeypatch):
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    clients = []

    def start(reply, answers=None, *, reject_images=False):
        fake, clock = ImagesApi(reply, answers or {}), Clock()
        connector = Connector(clock)
        api = relay_main.FaApi(API, AUDIENCE, Credential(), transport=httpx.MockTransport(fake))
        host = relay_main.build_app(api, clock=clock, sleep=clock.sleep)

        async def send(context, activities):
            if reject_images and any(activity.attachments for activity in activities):
                raise RuntimeError("synthetic Teams refusal")
            return await connector(context, activities)

        host.adapter.send_activities = send
        client = TestClient(host).__enter__()
        clients.append(client)

        def say(text="給我看截圖", *, conversation=CHAT, kind="personal"):
            """What Teams received for one message: its message activities, in order."""
            body = {"type": "message", "id": "act-1", "text": text, "channelId": "msteams",
                    "serviceUrl": "https://smba.example.test/teams/", "from": {"id": "29:user"},
                    "recipient": {"id": "28:relay"},
                    "conversation": {"id": conversation, "conversationType": kind, "tenantId": TENANT}}
            response = client.post("/activity/messages", json=body, headers={"x-agent-user-id": OWNER})
            assert response.status_code == 202, response.text
            return [activity for activity in connector.sent if activity.type == "message"]

        return SimpleNamespace(say=say, fake=fake)

    yield start
    for client in clients:
        client.__exit__(None, None, None)


def picture(activity):
    """The image one message carries: its content type, data URI prefix, file name and decoded bytes."""
    assert activity.text is None
    [attachment] = activity.attachments
    prefix, payload = attachment.content_url.split(",", 1)
    return SimpleNamespace(content_type=attachment.content_type, prefix=prefix, name=attachment.name,
                           payload=payload, data=base64.b64decode(payload))


def fallback(count, url=None):
    return f"這則回覆有 {count} 張圖片，請到工作台查看" + (f"：{url}" if url else "。")


def summary(out):
    [line] = [line for line in out.splitlines() if line.startswith("FA_RELAY_IMAGES ")]
    return line


def test_a_reply_without_images_from_an_older_api_is_only_its_text(chat):
    case = chat({"state": "done", "text": TEXT})
    assert [message.text for message in case.say()] == [TEXT]
    assert case.fake.paths == [TURNS]


def test_a_small_png_follows_the_text_unchanged(chat, capsys):
    data = png(320, 200)
    case = chat(listed({A: data}), {A: data})
    text, image = case.say()
    assert text.text == TEXT and not text.attachments
    shown = picture(image)
    assert (shown.content_type, shown.prefix, shown.name) == ("image/png", "data:image/png;base64", "image-1.png")
    assert shown.data == data
    assert case.fake.paths == [TURNS, IMAGES]
    assert case.fake.bodies[1] == {"activity_id": "act-1", "chat_id": CHAT, "user_oid": OWNER, "version_id": A}
    assert summary(capsys.readouterr().out) == "FA_RELAY_IMAGES count=1 sent=1 resized=0 failed=0"


def test_a_large_png_is_sent_as_a_jpeg_within_the_side_and_size_bounds(chat, capsys):
    data = png(2400, 1600)
    case = chat(listed({A: data}), {A: data})
    text, image = case.say()
    shown = picture(image)
    assert (shown.content_type, shown.prefix, shown.name) == ("image/jpeg", "data:image/jpeg;base64", "image-1.jpg")
    assert len(shown.payload) <= relay_main.IMAGE_BASE64_BYTES
    with Image.open(io.BytesIO(shown.data)) as decoded:
        assert decoded.format == "JPEG" and decoded.size == (1024, 683)
    assert summary(capsys.readouterr().out) == "FA_RELAY_IMAGES count=1 sent=1 resized=1 failed=0"


@pytest.mark.parametrize("url", [None, WORKBENCH])
def test_an_image_that_cannot_fit_leaves_one_line_pointing_to_the_workbench(chat, url):
    data = png(640, 640, noise=True)
    case = chat(listed({A: data}, url), {A: data})
    assert [message.text for message in case.say()] == [TEXT, fallback(1, url)]


@pytest.mark.parametrize("failure", [503, None], ids=["5xx", "dropped"])
def test_a_failed_fetch_still_sends_the_other_image_then_the_line_counts_both(chat, capsys, failure):
    data = png(320, 200)
    case = chat(listed({A: data, B: data}), {A: failure, B: data})
    text, image, line = case.say()
    assert picture(image).data == data and picture(image).name == "image-2.png"
    assert line.text == fallback(2)
    assert summary(capsys.readouterr().out) == "FA_RELAY_IMAGES count=2 sent=1 resized=0 failed=1"


def test_an_image_whose_bytes_do_not_match_the_listed_length_is_not_sent(chat):
    data = png(320, 200)
    case = chat(listed({A: data}), {A: data + b"\0"})
    assert [message.text for message in case.say()] == [TEXT, fallback(1)]


def test_a_hung_fetch_is_bounded_and_the_next_image_still_goes(chat, monkeypatch):
    monkeypatch.setattr(relay_main, "IMAGE_FETCH_SECONDS", 0.1)
    data = png(320, 200)
    case = chat(listed({A: data, B: data}), {A: "hang", B: data})
    text, image, line = case.say()
    assert picture(image).data == data and line.text == fallback(2)


def test_the_whole_image_phase_is_bounded(chat, monkeypatch):
    monkeypatch.setattr(relay_main, "IMAGES_SECONDS", 0.1)
    data = png(320, 200)
    case = chat(listed({A: data, B: data}), {A: "hang", B: data})
    assert [message.text for message in case.say()] == [TEXT, fallback(2)]
    assert case.fake.paths == [TURNS, IMAGES]


def test_teams_refusing_the_image_still_leaves_the_text_and_one_line(chat, capsys):
    data = png(320, 200)
    case = chat(listed({A: data}), {A: data}, reject_images=True)
    assert [message.text for message in case.say()] == [TEXT, fallback(1)]
    assert summary(capsys.readouterr().out) == "FA_RELAY_IMAGES count=1 sent=0 resized=0 failed=1"


@pytest.mark.parametrize("kind", ["groupChat", "channel"])
def test_outside_a_one_to_one_chat_only_the_line_follows_the_text(chat, kind):
    data = png(320, 200)
    case = chat(listed({A: data}, WORKBENCH), {A: data})
    assert [message.text for message in case.say(conversation=GROUP, kind=kind)] == [TEXT, fallback(1, WORKBENCH)]
    assert case.fake.paths == [TURNS]


def test_only_the_first_four_images_are_fetched(chat):
    data = png(64, 64)
    versions = ["%032x" % index for index in range(6)]
    case = chat(listed({version: data for version in versions}), {version: data for version in versions})
    messages = case.say()
    assert [body["version_id"] for body in case.fake.bodies[1:]] == versions[:4]
    assert [picture(message).name for message in messages[1:5]] == [f"image-{n}.png" for n in range(1, 5)]
    assert [message.text for message in messages[::5]] == [TEXT, fallback(6)] and len(messages) == 6


REF = {"version_id": A, "media_type": "image/png", "byte_length": 10}


@pytest.mark.parametrize("images", [
    "a.png", {"0": REF}, [{**REF, "version_id": "A" * 32}], [{**REF, "version_id": "a" * 31}],
    [{**REF, "media_type": "image/jpeg"}], [{**REF, "byte_length": "10"}], [{**REF, "byte_length": 0}],
    [{**REF, "extra": 1}], [{"version_id": A}], [REF, None]],
    ids=["string", "dict", "upper-hex", "short-id", "jpeg", "string-length", "zero-length", "extra-field",
         "missing-fields", "null-item"])
def test_a_malformed_image_list_is_logged_and_the_reply_is_only_its_text(chat, capsys, images):
    case = chat({"state": "done", "text": TEXT, "images": images})
    assert [message.text for message in case.say()] == [TEXT]
    assert case.fake.paths == [TURNS]
    out = capsys.readouterr().out
    assert "FA_RELAY_IMAGES_INVALID" in out and "FA_RELAY_IMAGES " not in out


def test_a_workbench_url_that_is_not_https_makes_the_list_malformed(chat):
    data = png(64, 64)
    case = chat(listed({A: data}, "http://workbench.example.test/"), {A: data})
    assert [message.text for message in case.say()] == [TEXT] and case.fake.paths == [TURNS]


@pytest.mark.parametrize("state", ["needs_approval", "failed"])
def test_only_a_done_reply_sends_images(chat, state):
    data = png(64, 64)
    case = chat(listed({A: data}, state=state), {A: data})
    assert [message.text for message in case.say()] == [TEXT] and case.fake.paths == [TURNS]


TURN_RID = "tr-" + "2" * 40


def decided_with(images, url=None, state="done"):
    """A decision's reply: each image names the turn it belongs to."""
    reply = listed(images, url, state)
    return {**reply, "card": "allowed", "images": [{**ref, "request_id": TURN_RID} for ref in reply["images"]]}


def test_a_decision_reply_sends_its_images_naming_the_decided_turn(chat, capsys):
    data = png(320, 200)
    case = chat(decided_with({A: data}), {A: data})
    text, image = case.say("允許 123456")
    assert text.text == TEXT and picture(image).data == data
    assert case.fake.paths == [relay_main.DECISIONS_PATH, IMAGES]
    # The decision's own activity is sent too, and the turn it decided is named by request_id.
    assert case.fake.bodies[1] == {"activity_id": "act-1", "chat_id": CHAT, "user_oid": OWNER, "version_id": A,
                                   "request_id": TURN_RID}
    assert summary(capsys.readouterr().out) == "FA_RELAY_IMAGES count=1 sent=1 resized=0 failed=0"


def test_a_decision_reply_whose_image_cannot_be_fetched_still_ends_with_the_workbench_line(chat):
    data = png(320, 200)
    case = chat(decided_with({A: data}, WORKBENCH), {A: 503})
    assert [message.text for message in case.say("允許 123456")] == [TEXT, fallback(1, WORKBENCH)]


def test_a_decision_reply_in_a_group_chat_sends_only_the_line(chat):
    data = png(320, 200)
    case = chat(decided_with({A: data}, WORKBENCH), {A: data})
    assert [message.text for message in case.say("允許 123456", conversation=GROUP, kind="groupChat")] == [
        TEXT, fallback(1, WORKBENCH)]
    assert case.fake.paths == [relay_main.DECISIONS_PATH]


@pytest.mark.parametrize("bad", ["a b", "", "x" * 65, 5])
def test_a_decision_reply_with_a_malformed_request_id_is_only_its_text(chat, capsys, bad):
    data = png(64, 64)
    reply = decided_with({A: data})
    reply["images"][0]["request_id"] = bad
    case = chat(reply, {A: data})
    assert [message.text for message in case.say("允許 123456")] == [TEXT]
    assert case.fake.paths == [relay_main.DECISIONS_PATH]
    assert "FA_RELAY_IMAGES_INVALID" in capsys.readouterr().out


@pytest.mark.parametrize("state", ["needs_approval", "failed"])
def test_only_a_done_decision_reply_sends_images(chat, state):
    data = png(64, 64)
    case = chat(decided_with({A: data}, state=state), {A: data})
    assert [message.text for message in case.say("允許 123456")] == [TEXT] and case.fake.paths == [
        relay_main.DECISIONS_PATH]


def test_a_decision_reply_without_images_sends_none(chat):
    case = chat({"state": "done", "text": TEXT, "card": "allowed"})
    assert [message.text for message in case.say("允許 123456")] == [TEXT]
    assert case.fake.paths == [relay_main.DECISIONS_PATH]


def test_a_turn_reply_names_no_request_id_when_fetching(chat):
    data = png(64, 64)
    case = chat(listed({A: data}), {A: data})
    case.say()
    assert "request_id" not in case.fake.bodies[1]


class ImageSlowApi(SlowApi):
    """SlowApi: the decision waits for the gate; ``/images`` answers at once with the PNG."""

    def __init__(self, reply, data):
        super().__init__((200, reply))
        self.data = data

    async def __call__(self, request):
        if request.url.path == IMAGES:
            self.posts.append(json.loads(request.content))
            return httpx.Response(200, json={"version_id": A, "media_type": "image/png",
                                             "png_base64": base64.b64encode(self.data).decode()})
        return await super().__call__(request)


def image_messages(log):
    return [item for kind, item in log if kind == "send" and item.type == "message" and item.attachments]


def test_two_joined_submit_presses_send_the_images_once(direct):
    data = png(64, 64)

    async def scenario():
        api, board, log = ImageSlowApi(decided_with({A: data}), data), relay_main.Board(), []
        presses = [submit_press(api, board, activity, log) for activity in ("inv-1", "inv-2")]
        await asyncio.sleep(0.05)
        api.gate.set()
        await asyncio.gather(*presses)
        assert [body for body in api.posts if "version_id" in body] == [
            {"activity_id": "inv-1", "chat_id": CHAT, "user_oid": OWNER, "version_id": A, "request_id": TURN_RID}]
        assert len(image_messages(log)) == 1

    direct(scenario)


def test_an_execute_press_sends_the_images_after_its_reply_and_a_joined_submit_press_adds_none(direct):
    data = png(64, 64)

    async def scenario():
        api, board, log = ImageSlowApi(decided_with({A: data}), data), relay_main.Board(), []
        bot = Bot()
        bot.sent, bot.updates = Logged("send", log), Logged("update", log)
        executed, _ = start(api, board, bot, invoke_body(activity="inv-1"))
        await executed
        submitted = submit_press(api, board, "inv-2", log)
        await asyncio.sleep(0.05)
        api.gate.set()
        await submitted
        await drain(board)
        assert len(image_messages(log)) == 1
        sends = [item for kind, item in log if kind == "send" and item.type == "message"]
        first_image = next(index for index, item in enumerate(sends) if item.attachments)
        assert sends[0].text == TEXT and first_image > 0  # the reply text goes before the image

    direct(scenario)


def test_when_every_image_fails_the_text_still_goes_and_its_confirm_is_acknowledged(chat):
    data = png(320, 200)
    rids = ["tr-" + "1" * 40]
    case = chat({**listed({A: data, B: data}), "confirm": rids}, {A: 500, B: None})
    assert [message.text for message in case.say()] == [TEXT, fallback(2)]
    assert case.fake.paths == [TURNS, ACKS, IMAGES, IMAGES]
    assert case.fake.bodies[1] == {"chat_id": CHAT, "user_oid": OWNER, "request_ids": rids}


def decoded(fitted):
    media_type, payload = fitted
    assert len(payload) <= relay_main.IMAGE_BASE64_BYTES
    image = Image.open(io.BytesIO(base64.b64decode(payload)))
    assert image.format == {"image/png": "PNG", "image/jpeg": "JPEG"}[media_type]
    assert max(image.size) <= relay_main.IMAGE_MAX_SIDE
    return media_type, image


def test_fit_keeps_a_png_within_bounds_and_makes_anything_else_a_bounded_jpeg():
    assert decoded(relay_main.fit_image(png(1024, 300)))[0] == "image/png"
    media_type, image = decoded(relay_main.fit_image(png(300, 3000)))
    assert media_type == "image/jpeg" and image.size == (102, 1024)


def test_fit_flattens_transparency_on_white():
    out = io.BytesIO()
    Image.new("RGBA", (2000, 100), (0, 0, 0, 0)).save(out, "PNG")
    media_type, image = decoded(relay_main.fit_image(out.getvalue()))
    assert media_type == "image/jpeg" and min(image.convert("RGB").getpixel((10, 10))) >= 250


def test_fit_refuses_noise_that_fits_no_size_and_an_image_too_large_to_decode():
    assert relay_main.fit_image(png(640, 640, noise=True)) is None
    out = io.BytesIO()
    Image.new("1", (8000, 6000)).save(out, "PNG")  # 48 million pixels in a few kilobytes
    assert relay_main.fit_image(out.getvalue()) is None


def test_a_failed_execute_follow_up_text_sends_no_images(direct, monkeypatch, capsys):
    data = png(64, 64)

    async def scenario():
        api, board, log = ImageSlowApi(decided_with({A: data}), data), relay_main.Board(), []
        bot = Bot()
        bot.sent, bot.updates = Logged("send", log), Logged("update", log)

        async def refuse(self, activity):
            raise RuntimeError("synthetic Teams refusal")

        monkeypatch.setattr(type(bot).continue_conversation.__globals__["Later"], "send_activity", refuse)
        executed, _ = start(api, board, bot, invoke_body(activity="inv-1"))
        await executed
        api.gate.set()
        await drain(board)
        assert image_messages(log) == [] and [body for body in api.posts if "version_id" in body] == []

    direct(scenario)
    assert "FA_RELAY_SEND_FAILED" in capsys.readouterr().out
