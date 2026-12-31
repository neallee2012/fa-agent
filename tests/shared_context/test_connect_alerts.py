"""deploy/azd/connect_alerts.py against the onboarding check's fake `az`, offline and synthetic: one secure webhook per
enabled Azure binding, which the onboarding check then accepts, and nothing that is already there is written again."""

import json
from pathlib import Path
import subprocess

import pytest

import test_onboarding_check as CASES

connect = CASES.load("fa_connect_alerts", CASES.ROOT / "deploy" / "azd" / "connect_alerts.py")
WEBHOOK = "/alerts/v1/bindings/"


def view(binding_id, **change):
    return {"webhook_path": WEBHOOK + binding_id,
            "binding": {"binding_id": binding_id, "enabled": True, "scopes": [CASES.SCOPE], **change}}


class Azure(CASES.Azure):
    """No action group yet; a PUT adds the one its body describes."""

    def __init__(self):
        super().__init__()
        self.created, self.refusal = [], None
        self.answers[CASES.GROUPS] = {"value": []}
        self.bindings(view(CASES.BINDING))
        self.answers[f"{CASES.API}/alerts/v1/agents/{CASES.OTHER}/bindings"] = {"bindings": []}

    def bindings(self, *views):
        self.answers[f"{CASES.API}/alerts/v1/agents/{CASES.AGENT}/bindings"] = {"bindings": list(views)}

    def __call__(self, args, **options):
        if args[:3] == ["azd", "env", "get-values"]:
            return self.ok(CASES.VALUES)
        if "account" in args:
            return self.ok({"id": CASES.BASE.SUBSCRIPTION, "tenantId": CASES.BASE.TENANT})
        if "put" not in args:
            return super().__call__(args, **options)
        if isinstance(self.refusal, Exception):
            raise self.refusal
        if self.refusal:
            return self.refusal
        url = args[args.index("--url") + 1]
        assert url.startswith(CASES.check.ARM + CASES.SUB) and url.endswith("?api-version=2023-01-01")
        group_id = url.removeprefix(CASES.check.ARM).split("?")[0]
        body = json.loads(Path(args[args.index("--body") + 1][1:]).read_text(encoding="utf-8"))
        assert len(body["properties"]["groupShortName"]) <= 12
        self.created.append(group_id)
        group = {"id": group_id, "name": group_id.rsplit("/", 1)[1], **body}
        self.answers[CASES.GROUPS]["value"].append(group)
        return self.ok(group)

    @staticmethod
    def ok(value):
        return CASES.check.fa_azd.Result(0, json.dumps(value), "")


@pytest.fixture
def azure():
    return Azure()


def test_the_group_it_creates_passes_the_onboarding_check_and_a_rerun_writes_nothing(azure, capsys):
    assert connect.main([], run=azure) == 0
    [group] = azure.answers[CASES.GROUPS]["value"]
    assert group["id"].lower() in capsys.readouterr().out.lower()
    azure.answers[CASES.METRIC] = CASES.rule("cpu", [{"actionGroupId": group["id"]}])
    assert CASES.check.main([], run=azure) == 0
    assert connect.main([], run=azure) == 0
    assert len(azure.created) == 1


def test_each_enabled_azure_binding_gets_its_own_group(azure):
    azure.bindings(view(CASES.BINDING), view(CASES.BINDING_2), view("off", enabled=False), view("events", scopes=[]))
    assert connect.main([], run=azure) == 0
    uris = [group["properties"]["webhookReceivers"][0]["serviceUri"] for group in azure.answers[CASES.GROUPS]["value"]]
    assert uris == [CASES.API + WEBHOOK + binding for binding in (CASES.BINDING, CASES.BINDING_2)]


def test_a_group_made_in_the_portal_is_kept(azure):
    azure.answers[CASES.GROUPS] = CASES.Azure().answers[CASES.GROUPS]
    assert connect.main([], run=azure) == 0
    assert azure.created == []


def test_a_group_of_that_name_that_points_elsewhere_is_never_replaced(azure):
    connect.main([], run=azure)
    azure.answers[CASES.GROUPS]["value"][0]["properties"]["webhookReceivers"] = []
    with pytest.raises(SystemExit, match="沒有指到這個綁定"):
        connect.main([], run=azure)
    assert len(azure.created) == 1


def test_without_an_enabled_binding_it_says_what_to_do_first(azure, capsys):
    azure.bindings()
    assert connect.main([], run=azure) == 1
    assert "沒有啟用中的 Azure 告警綁定" in capsys.readouterr().out


@pytest.mark.parametrize("code,hint", [("AadWebhookResourceNotOwnedByCaller", "owner"), ("AuthorizationFailed", "Contributor")])
def test_a_refused_write_names_who_can_fix_it(azure, code, hint):
    azure.refusal = CASES.check.fa_azd.Result(1, "", f"ERROR: ({code}) message")
    with pytest.raises(SystemExit) as stopped:
        connect.main([], run=azure)
    assert code in str(stopped.value) and hint in str(stopped.value).split(code)[1]


@pytest.mark.parametrize("url", [CASES.GROUPS, CASES.APPS, *(f"{CASES.API}/alerts/v1/agents/{agent}/bindings" for agent in (CASES.AGENT, CASES.OTHER))])
def test_nothing_is_written_when_a_read_it_needs_fails(azure, url):
    azure.answers[url] = CASES.error("Forbidden", "Forbidden")
    with pytest.raises(SystemExit, match="讀不到"):
        connect.main([], run=azure)
    assert azure.created == []


def test_a_write_without_an_answer_says_to_run_again(azure):
    azure.refusal = subprocess.TimeoutExpired("az", 120)
    with pytest.raises(SystemExit, match="不確定有沒有建好"):
        connect.main([], run=azure)
