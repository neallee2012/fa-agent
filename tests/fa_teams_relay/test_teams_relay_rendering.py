"""Every way Teams showed the relay's text wrong that a PR has fixed, in one place, plus sweeps over the whole class of
characters each fix was about. These fixes came one at a time (#1581, #1586, #1589, #1593, #1650, #1658): each PR fixed
the case it saw, and the next case of the same kind came back days later (#1589 fixed bold before CJK text, #1650 bold
before ``¥``). A new case belongs in ``CASES`` with the PR that fixed it. No Azure, Teams or model."""

import ast
import unicodedata

import pytest

from test_teams_relay_notify import NOTICE, RESULT, SOURCE, relay, relay_main, teams_error  # relay: fixture

HAIR = "\u200a"

# (PR that fixed it, what the API or the assistant wrote, what Teams must be sent): all through as_markdown().
CASES = [
    # Bold whose inner end is punctuation, next to a letter outside, printed its stars: Chinese has no spaces.
    (1589, "每天 **9:10（台北時間）**整理", "每天 **9:10（台北時間）**" + HAIR + "整理"),
    (1589, "設定**「重點」**：好", "設定" + HAIR + "**「重點」**：好"),
    (1589, "(a+b)**2 - (a-b)**2 = 4ab", "(a+b)**2 - (a-b)**2 = 4ab"),  # a formula is not bold
    (1589, "`**a）**b`", "`**a）**b`"),  # nor is code
    # Teams reads a non-ASCII symbol after the mark as a letter too.
    (1650, "**費用：**¥123，已付", "**費用：**" + HAIR + "¥123，已付"),
    (1650, "**費用：**$123", "**費用：**$123"),
    # Teams' own link ran on past Chinese punctuation to the next space.
    (1658, "網址 https://aka.ms/a，關聯 ID", "網址 <https://aka.ms/a>，關聯 ID"),
    (1658, "https://a.b/1、https://a.b/2；好", "<https://a.b/1>、<https://a.b/2>；好"),
    (1658, "https://zh.wikipedia.org/wiki/台北，好", "<https://zh.wikipedia.org/wiki/台北>，好"),
    (1658, "https://a.b/哈利·波特 好", "https://a.b/哈利·波特 好"),  # a space ends it already
    (1658, "`https://a.b/c，好`", "`https://a.b/c，好`"),
]


@pytest.mark.parametrize("pr, text, sent", CASES, ids=[f"#{pr}-{index}" for index, (pr, _, _) in enumerate(CASES)])
def test_each_case_a_pr_fixed_is_still_sent_as_teams_shows_it_right(pr, text, sent):
    assert relay_main.as_markdown(text) == sent, f"#{pr} fixed this case; as_markdown() no longer does"


def letters_and_symbols():
    """Every non-ASCII character of the Basic Multilingual Plane that is neither punctuation, space nor a control: what
    Teams takes for a letter next to a bold mark (``blocked``)."""
    return [chr(code) for code in range(0x80, 0x10000)
            if unicodedata.category(chr(code))[0] not in "CZP" and not chr(code).isspace()]


def test_no_letter_or_symbol_beside_a_bold_mark_leaks_its_stars():
    """#1589 fixed CJK after a bold mark; #1650 then found ¥. Every character of that class, either side."""
    characters = letters_and_symbols()
    after = [ch for ch in characters if relay_main.as_markdown(f"**費用：**{ch}1") != f"**費用：**{HAIR}{ch}1"]
    before = [ch for ch in characters if relay_main.as_markdown(f"1{ch}**「重點」**") != f"1{ch}{HAIR}**「重點」**"]
    assert not after and not before, (
        f"{len(after)} character(s) after and {len(before)} before a bold mark leave its ** showing in Teams, e.g. "
        f"{''.join((after + before)[:12])!r}: blocked() must take each for a letter")


def chinese_punctuation():
    """The punctuation of CJK Symbols and of the full-width forms, and the curly quotes, ellipsis and dash Chinese uses."""
    return [chr(code) for code in [*range(0x3000, 0x3020), *range(0xFF00, 0xFF65)]
            if unicodedata.category(chr(code)).startswith("P")] + list("“”‘’…—")


def test_no_chinese_punctuation_is_taken_into_a_bare_url():
    """#1658 found 「，」 run into the link; every mark of that class, not only the ones seen."""
    swallowed = [ch for ch in chinese_punctuation()
                 if relay_main.as_markdown(f"見 https://a.b/c{ch}好") != f"見 <https://a.b/c>{ch}好"]
    assert not swallowed, (f"Teams would make {''.join(swallowed)!r} part of the link before it: add them to URL_END, "
                           "which ended_urls() wraps a URL before")


def test_every_card_line_is_built_by_text_block():
    """#1581 let long URLs wrap on the approval card only (zero-width spaces in text_block()); the question card still ran
    past the card's edge until #1593 moved it to text_block(). A RichTextBlock written anywhere else skips that again."""
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    builders = {id(node): function.name for function in ast.walk(tree)
                if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)) for node in ast.walk(function)}
    outside = [f"main.py:{node.lineno} in {builders.get(id(node), 'module level')}" for node in ast.walk(tree)
               if isinstance(node, ast.Constant) and node.value == "RichTextBlock" and builders.get(id(node)) != "text_block"]
    assert not outside, (f"card text built outside text_block(): {', '.join(outside)}. Use text_block(), which lets a long "
                         "URL wrap instead of running past the card's edge")


STEP = {"tool": "shell", "target": "/srv/fa/files", "arguments": {"command": "rm 舊檔.txt"}}


@pytest.mark.parametrize("body, errors", [
    # No card fits whole (as test_teams_relay_notify's text_form), so the notice goes as its text and button cards.
    (NOTICE, ()),
    # Teams refuses the card, so the result goes as text.
    ({**RESULT, "text": "已處理告警。\n\n做了這些：", "steps": [STEP]}, (teams_error(400),))],
    ids=["card_notice as text", "result whose card teams refuses"])
def test_a_notice_sent_as_text_keeps_its_lines(relay, monkeypatch, body, errors):
    """A background notice went as text with ``textFormat: plain``, and Teams joined all its lines into one (#1586).
    Only a notice whose markup does not fit at all may still go plain (test_teams_relay_notify)."""
    monkeypatch.setattr(relay_main.CardNotice, "whole", lambda self, mode="execute": [(item, None) for item in self.cards],
                        raising=False)
    sent = relay(*errors)
    answer = sent.invoke(body).json()
    assert answer.get("state") == "sent", answer
    texts = [activity for activity in sent.teams.sent if activity.text and ("\n" in activity.text or "<br" in activity.text)]
    assert texts, "this notice goes as text with more than one line"
    joined = [activity.text for activity in texts
              if getattr(activity, "text_format", None) == "plain" and "\n" in activity.text]
    assert not joined, f"Teams drops every line break of a plain-text message; send it as xml with <br/>: {joined[:1]}"
