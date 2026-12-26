"""Reading a course caller's message, and matching it to the roster."""

import os
from types import SimpleNamespace

import pytest

from fakes import ROOT, FakeStore

os.chdir(ROOT)

from start_list import (  # noqa: E402
    Mention,
    StartListReading,
    build_prompt,
    extract_start_list,
    message_kind,
    resolve_mentions,
)

ROSTER = FakeStore().roster()


def m(name=None, sail=None, heard="x", conf="high"):
    return Mention(as_heard=heard, boat_name=name, sail_number=sail, confidence=conf)


def test_matches_by_number_name_and_close_spelling():
    matches, unresolved = resolve_mentions([
        m(sail="one two seven four"),           # words, not digits: cannot be matched
        m(sail="1274"),                          # digits without a prefix
        m(name="second wind"),                   # case and spacing ignored
        m(name="Gus Buster"),                    # misheard, close to Gust Buster
    ], ROSTER)
    by = {x.boat_name: x.method for x in matches}
    assert by == {"Gust Buster": "sail_number", "Second Wind": "boat_name"}
    assert [u.reason for u in unresolved] == ["not in the roster"]  # the number spoken in words


def test_fuzzy_match_is_labelled_and_exact_matches_win():
    matches, _ = resolve_mentions([m(name="Gus Buster")], ROSTER)
    assert matches[0].boat_name == "Gust Buster" and matches[0].method == "fuzzy_name"


def test_unknown_boats_are_returned_not_guessed():
    matches, unresolved = resolve_mentions(
        [m(name="Mystery Boat", heard="Mystery Boat"), m(sail="USA 9999"), m()], ROSTER)
    assert matches == []
    assert [u.reason for u in unresolved] == ["not in the roster", "not in the roster",
                                              "no name or number"]


def test_name_and_number_that_disagree_need_a_person():
    matches, unresolved = resolve_mentions([m(name="Second Wind", sail="USA 1274")], ROSTER)
    assert matches == [] and "points to" in unresolved[0].reason


def test_a_name_close_to_two_boats_is_not_guessed():
    roster = [dict(ROSTER[0], boat_name="Sea Breeze", sail_number="USA 1"),
              dict(ROSTER[1], boat_name="Sea Breezy", sail_number="USA 2")]
    matches, unresolved = resolve_mentions([m(name="Sea Breezi")], roster)
    assert matches == [] and "more than one boat" in unresolved[0].reason


def test_a_boat_said_twice_is_listed_once():
    matches, _ = resolve_mentions([m(name="Second Wind"), m(sail="USA 1411")], ROSTER)
    assert len(matches) == 1


def test_the_prompt_lists_the_roster_for_spelling():
    prompt = build_prompt(ROSTER)
    assert "Gust Buster (USA 1274)" in prompt and "Never invent" in prompt


class FakeClient:
    def __init__(self, reading):
        self.calls = []
        self.models = SimpleNamespace(generate_content=self._gen)
        self._reading = reading

    def _gen(self, model, contents, config):
        self.calls.append((model, contents, config))
        return SimpleNamespace(parsed=self._reading, text="")


READING = StartListReading(starters=[m(name="Second Wind")], other_notes="Gust Buster retired")


def test_audio_memo_is_sent_with_its_mime_type(tmp_path):
    memo = tmp_path / "start.m4a"
    memo.write_bytes(b"not really audio")
    client = FakeClient(READING)
    out = extract_start_list(client, "gemini-2.5-flash", ROSTER, path=memo)
    assert out.other_notes == "Gust Buster retired"
    part = client.calls[0][1][0]
    assert part.inline_data.mime_type == "audio/m4a"
    assert message_kind(memo) == "audio"


def test_photo_and_text_inputs(tmp_path):
    photo = tmp_path / "sheet.jpg"
    photo.write_bytes(b"jpeg")
    client = FakeClient(READING)
    extract_start_list(client, "m", ROSTER, path=photo)
    assert client.calls[0][1][0].inline_data.mime_type == "image/jpeg"
    extract_start_list(client, "m", ROSTER, text="Second Wind and Gust Buster started")
    assert "Second Wind and Gust Buster" in client.calls[1][1][0].text
    assert message_kind(None) == "text" and message_kind(photo) == "image"


@pytest.mark.parametrize("name,fragment", [("p.heic", "HEIC"), ("p.xyz", "Unsupported")])
def test_unusable_files_are_explained(tmp_path, name, fragment):
    f = tmp_path / name
    f.write_bytes(b"x")
    with pytest.raises(ValueError, match=fragment):
        extract_start_list(FakeClient(READING), "m", ROSTER, path=f)


def test_needs_exactly_one_source(tmp_path):
    with pytest.raises(ValueError):
        extract_start_list(FakeClient(READING), "m", ROSTER)
    f = tmp_path / "a.txt"
    f.write_text("x")
    with pytest.raises(ValueError):
        extract_start_list(FakeClient(READING), "m", ROSTER, path=f, text="y")


def test_unparseable_model_output_is_an_error():
    with pytest.raises(ValueError, match="Unparseable"):
        extract_start_list(FakeClient(None), "m", ROSTER, text="hi")


def test_video_prompt_names_the_craft_that_are_not_in_the_race():
    from analyze_finish import build_prompt as video_prompt

    prompt = " ".join(video_prompt("the finish line").lower().split())  # undo line wrapping
    for craft in ("fishing boats", "jet skis", "kayaks", "stand up paddleboards", "e-foils",
                  "windsurfers", "powerboats", "wing foils"):
        assert craft in prompt
    assert "only sailboats can be in this race" in prompt
    assert "motored" in prompt  # a sailboat under engine is still reported, then flagged
