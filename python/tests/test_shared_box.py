"""`shared_box` against a model of claude's input box, and `claims`.

The model does what was measured with claude 2.1.345: one stash, Ctrl+S puts the draft there or
brings it back into an empty box, and submitting brings it back by itself.
"""

import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from agent_sessions import claims, shared_box
from agent_sessions.claude import view
from agent_sessions.config import Config, Paths
from agent_sessions.errors import CcError, NotConfirmedError, NotTypedError

SID = "00000000-0000-4000-8000-000000000001"
TIMING = shared_box.Timing(
    quiet=0.03, quiet_wait=0.3, step=0.1, confirm=0.1, poll=0.005, sleep=time.sleep
)


@dataclass
class Model:
    """The box, with `person` called at each step so that a test can type at that moment."""

    text: str = ""
    stash_text: str = ""
    kind: str = view.IDLE
    submitted: list[str] = field(default_factory=list)
    steps: list[str] = field(default_factory=list)
    person: Callable[["Model", str], None] = lambda _box, _step: None
    collapse: bool = False  # a long paste shows as a placeholder
    stash_works: bool = True
    paste_works: bool = True
    restores: bool = True

    def look(self) -> view.View:
        self.person(self, "look")
        return view.View(self.kind, True, self.text, not self.text, (), bool(self.stash_text))

    def paste(self, text: str) -> None:
        self.steps.append("paste")
        if not self.paste_works:
            msg = "the client went away"
            raise NotTypedError(msg)
        self.text += "[Pasted text #1 +11 lines]" if self.collapse else text
        self.person(self, "paste")

    def enter(self) -> None:
        self.steps.append("enter")
        self.submitted.append(self.text)
        self.text = ""
        self.kind = view.BUSY
        if self.restores:
            self.text, self.stash_text = self.stash_text, ""

    def stash(self) -> None:
        self.steps.append("stash")
        if not self.stash_works:
            return
        if self.text:
            self.text, self.stash_text = "", self.text
        else:
            self.text, self.stash_text = self.stash_text, ""
        self.person(self, "stash")


def send(box: Model, text: str = "run the tests") -> shared_box.Sent:
    taken = shared_box.take(box, TIMING)
    return shared_box.submit(
        box, text, taken, lambda _, seen: "busy" if seen.kind is view.BUSY else "", TIMING
    )


def test_an_empty_box_is_typed_into_and_nothing_is_stashed() -> None:
    box = Model()
    assert send(box).draft == shared_box.NONE
    assert (box.submitted, box.steps) == (["run the tests"], ["paste", "enter"])


def test_a_draft_is_put_aside_and_comes_back() -> None:
    box = Model(text="my precious draft")
    assert send(box).draft == shared_box.RESTORED
    assert box.submitted == ["run the tests"]
    assert (box.text, box.stash_text) == ("my precious draft", "")


@pytest.mark.parametrize("draft", ["[Pasted text #7 +40 lines]", "run the tests"])
def test_a_draft_that_looks_like_the_message_does_not_stop_the_confirmation(draft: str) -> None:
    box = Model(text=draft)
    assert send(box).draft == shared_box.RESTORED
    assert box.text == draft


def test_a_draft_that_does_not_come_back_is_reported() -> None:
    box = Model(text="my draft", restores=False)
    assert send(box).draft == shared_box.MISSING
    assert box.stash_text == "my draft"


def test_a_long_message_shown_as_a_placeholder_is_submitted() -> None:
    box = Model(collapse=True)
    assert send(box, "line\n" * 12).how == "busy"


def test_a_second_draft_is_never_stashed_over_the_first() -> None:
    box = Model(text="second", stash_text="first")
    with pytest.raises(CcError, match="another one is stashed already"):
        send(box)
    assert (box.text, box.stash_text, box.steps) == ("second", "first", [])


def test_a_stash_that_does_not_work_types_nothing() -> None:
    box = Model(text="my draft", stash_works=False)
    with pytest.raises(CcError, match="could not be stashed"):
        send(box)
    assert (box.text, box.submitted, box.steps) == ("my draft", [], ["stash"])


def test_someone_typing_before_the_send_is_waited_for_then_refused() -> None:
    def types_on(box: Model, step: str) -> None:
        if step == "look":
            box.text += "x"

    box = Model(text="a", person=types_on)
    with pytest.raises(CcError, match="someone is typing in it"):
        send(box)
    assert box.steps == []


def test_someone_typing_right_after_the_stash_is_not_typed_over() -> None:
    def types_after_stash(box: Model, step: str) -> None:
        if step == "stash":
            box.text = "more"

    box = Model(text="my draft", person=types_after_stash)
    with pytest.raises(CcError, match="typed meanwhile"):
        send(box)
    assert (box.text, box.stash_text, box.submitted) == ("more", "my draft", [])


@pytest.mark.parametrize("collapse", [False, True])
def test_typing_mixed_into_the_message_is_never_submitted(collapse: bool) -> None:
    def types_with_the_paste(box: Model, step: str) -> None:
        if step == "paste":
            box.text += " oops"

    box = Model(text="my draft", person=types_with_the_paste, collapse=collapse)
    with pytest.raises(NotConfirmedError, match="NOT submitted") as caught:
        send(box, "line\n" * 12)
    assert "Ctrl+S in an empty box" in str(caught.value)
    assert (box.submitted, box.stash_text) == ([], "my draft")


def test_typing_while_the_message_waits_for_enter_is_noticed() -> None:
    looks: list[str] = []

    def types_late(box: Model, step: str) -> None:
        if step == "look" and "paste" in box.steps:
            looks.append(box.text)
            if len(looks) == 2:
                box.text += " oops"

    box = Model(person=types_late)
    with pytest.raises(NotConfirmedError, match="NOT submitted"):
        send(box)
    assert box.submitted == []


def test_a_paste_that_typed_nothing_brings_the_draft_back() -> None:
    box = Model(text="my draft", paste_works=False)
    with pytest.raises(NotTypedError):
        send(box)
    assert (box.text, box.stash_text) == ("my draft", "")


def test_a_client_that_went_away_says_where_the_draft_is() -> None:
    def client_dies(box: Model, step: str) -> None:
        if step == "look" and "paste" in box.steps:
            msg = "the client went away"
            raise CcError(msg)

    box = Model(text="my draft", paste_works=False, person=client_dies)
    with pytest.raises(NotTypedError, match=r"went away\. Their draft is stashed"):
        send(box)


def test_a_turn_that_ends_before_enter_is_judged_from_there() -> None:
    """The message starts a new turn then; it is not queued."""

    def turn_ends(box: Model, step: str) -> None:
        if step == "paste":
            box.kind = view.IDLE

    box = Model(kind=view.BUSY, person=turn_ends)
    taken = shared_box.take(box, TIMING)
    before: list[str] = []

    def accepted(last: view.View, _seen: view.View) -> str:
        before.append(last.kind)
        return "busy"

    shared_box.submit(box, "hi", taken, accepted, TIMING)
    assert set(before) == {view.IDLE}


def test_a_placeholder_is_not_a_short_message() -> None:
    box = Model(collapse=True)
    with pytest.raises(NotConfirmedError, match="NOT submitted"):
        send(box, "hi")


@pytest.mark.parametrize("kind", [view.PERMISSION, view.SHELL, view.SCROLLED])
def test_a_screen_that_is_not_a_prompt_is_refused(kind: str) -> None:
    box = Model(kind=kind)
    with pytest.raises(CcError, match=f"shows a {kind}"):
        send(box)
    assert box.steps == []


@pytest.mark.parametrize("kind", [view.PERMISSION, view.SHELL])
@pytest.mark.parametrize("when", ["stash", "paste"])
def test_enter_is_never_pressed_once_the_screen_is_something_else(kind: str, when: str) -> None:
    """Enter on a permission prompt would answer it."""

    def comes_up(box: Model, step: str) -> None:
        if step == when:
            box.kind = kind

    box = Model(text="my draft", person=comes_up)
    with pytest.raises(CcError):
        send(box)
    assert "enter" not in box.steps
    assert (when == "paste") == ("paste" in box.steps)
    assert box.stash_text == "my draft"


def test_scrolling_back_as_enter_is_pressed_proves_nothing() -> None:
    def scrolls(box: Model, step: str) -> None:
        if step == "look" and "enter" in box.steps:
            box.kind = view.SCROLLED

    taken = shared_box.take(box := Model(person=scrolls), TIMING)
    with pytest.raises(NotConfirmedError, match="could not confirm"):
        shared_box.submit(box, "hi", taken, lambda *_: "busy", TIMING)


def test_a_message_nobody_took_is_not_confirmed() -> None:
    taken = shared_box.take(box := Model(), TIMING)
    with pytest.raises(NotConfirmedError, match="could not confirm"):
        shared_box.submit(box, "hi", taken, lambda *_: "", TIMING)


# --- claims ---------------------------------------------------------------------------------------


def test_a_claim_is_there_while_the_block_runs_and_expires(home: Path) -> None:
    paths = Paths.build(home, Config())
    note = claims.path(paths, SID)
    with claims.claimed(paths, SID):
        until, what = note.read_text().splitlines()
        assert time.time() < int(until) <= time.time() + claims.LIFETIME
        assert what == claims.NOTICE
    assert not note.exists()


def test_a_claim_goes_away_when_the_send_fails(home: Path) -> None:
    paths = Paths.build(home, Config())

    def refused_send() -> None:
        with claims.claimed(paths, SID):
            msg = "refused"
            raise CcError(msg)

    with pytest.raises(CcError):
        refused_send()
    assert list((paths.state_dir / "claims").iterdir()) == []


def test_a_claim_that_cannot_be_written_stops_nothing(home: Path) -> None:
    paths = Paths.build(home, Config())
    paths.state_dir.mkdir(parents=True, exist_ok=True)
    (paths.state_dir / "claims").write_text("a file, not a folder")
    with claims.claimed(paths, SID):
        pass
    with claims.claimed(paths, "../escape"):
        assert not (paths.state_dir / "escape").exists()


def test_a_claim_left_by_a_killed_ccs_is_swept(home: Path) -> None:
    paths = Paths.build(home, Config())
    with claims.claimed(paths, SID):
        pass
    left = paths.state_dir / "claims" / "00000000-0000-4000-8000-000000000002"
    left.write_text("1000\nold\n")
    folder = left.with_name("a-folder")
    folder.mkdir()
    os.utime(folder, (1000, 1000))
    os.utime(left, (1000, 1000))
    with claims.claimed(paths, SID):
        assert not left.exists()
        assert claims.path(paths, SID).exists()  # whatever could not be swept
