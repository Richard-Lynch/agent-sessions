"""The view parser v1 against real recordings: the prompt line, idle / busy / permission / shell."""

import pytest

from agent_sessions.claude import screen, view
from tests.conftest import screen_fixture


def rendered(name: str) -> tuple[list[str], list[frozenset[int]]]:
    path = screen_fixture(name)
    if path.suffix == ".bin":
        s = screen.render(path.read_bytes(), columns=120, lines=40)
        return s.rows(), s.faint()
    rows = path.read_text().splitlines()
    return rows, [frozenset()] * len(rows)


@pytest.mark.parametrize(
    ("name", "kind", "empty", "text"),
    [
        ("real_idle", view.IDLE, True, ""),
        ("real_done", view.IDLE, True, ""),
        ("real_suggestion", view.IDLE, True, ""),  # `❯ run it again`, a dimmed suggestion
        ("real_shell", view.SHELL, True, ""),
        ("real_midturn_bash", view.BUSY, True, ""),
        (
            "real_typed",
            view.IDLE,
            False,
            (
                "Use the Write tool to create the file /tmp/demo-recording/hello.txt "
                "containing the single word hi. Do nothing else."
            ),
        ),
        ("queued", view.BUSY, True, ""),
    ],
)
def test_screens_with_a_prompt_line(name: str, kind: str, empty: bool, text: str) -> None:
    rows, faint = rendered(name)
    seen = view.parse_view(rows, faint)
    assert seen.kind == kind
    assert seen.input_box
    assert seen.input_empty is empty
    assert seen.input_text == text
    assert seen.recognised


@pytest.mark.parametrize("name", ["real_permission", "real_permission_moved", "real_midturn"])
def test_permission_prompts(name: str) -> None:
    rows, faint = rendered(name)
    seen = view.parse_view(rows, faint)
    assert seen.kind == view.PERMISSION
    assert not seen.input_box
    assert not seen.input_empty


def test_without_faint_information_a_suggestion_reads_as_text() -> None:
    rows, _ = rendered("real_suggestion")
    seen = view.parse_view(rows)
    assert seen.kind == view.IDLE
    assert seen.input_text == "run it again"
    assert not seen.input_empty


def test_unrecognised_screen_refuses_everything() -> None:
    seen = view.parse_view(rendered("garbage")[0])
    assert seen.kind == view.UNRECOGNISED
    assert not seen.recognised
    assert not seen.input_box
    assert not seen.input_empty  # never "empty" when there is no prompt line to be empty
    assert seen.as_dict()["recognised"] is False
    assert view.parse_view([]).kind == view.UNRECOGNISED


def test_an_echoed_message_is_not_the_prompt_line() -> None:
    rows, faint = rendered("real_midturn_bash")
    assert any(row.startswith("\u276f Use the Bash tool") for row in rows)
    seen = view.parse_view(rows, faint)
    assert seen.input_text == ""


def test_queued_text_and_contains() -> None:
    rows, faint = rendered("queued")
    rows = [row.replace("{text}", "run the tests") for row in rows]
    seen = view.parse_view(rows, faint)
    assert seen.queued == ("run the tests  (queued, sends when the turn ends)",)
    assert view.contains(list(seen.queued), "run   the tests")
    assert not view.contains(rows, "something else")
    assert not view.contains(rows, "   ")


def test_a_multiline_draft_with_a_blank_first_line_is_not_empty() -> None:
    sep = "\u2500" * 80
    rows = [f"{sep[:-7]} demo \u2500", "\u276f", "second line of a draft", sep, "  status"]
    seen = view.parse_view(rows)
    assert seen.kind == view.IDLE
    assert not seen.input_empty
    assert seen.input_text == "second line of a draft"
    faint = [frozenset()] * 2 + [frozenset(range(80))] + [frozenset()] * 2
    assert view.parse_view(rows, faint).input_empty  # all faint: a hint, not a draft


def test_a_bare_prompt_without_separators_is_still_found() -> None:
    seen = view.parse_view(["some output", "\u276f\u00a0typed here"])
    assert seen.kind == view.IDLE
    assert seen.input_text == "typed here"
    busy = view.parse_view(["\u2736 Thinking\u2026 (2s \u00b7 \u2193 1 tokens)", "> "])
    assert busy.kind == view.BUSY


@pytest.mark.parametrize(
    "name",
    [
        "real_done",
        "real_idle",
        "real_midturn",
        "real_midturn_bash",
        "real_permission",
        "real_permission_moved",
        "real_shell",
        "real_suggestion",
        "real_typed",
    ],
)
def test_rendering_at_the_sessions_own_size_reads_the_same_view(name: str) -> None:
    data = screen_fixture(name).read_bytes()
    fitted = screen.render_logs(data)
    fixed = screen.render(data, columns=120, lines=40)
    assert view.parse_view(fitted.rows(), fitted.faint()) == view.parse_view(
        fixed.rows(), fixed.faint()
    )


# --- elements, for the preview pane ---------------------------------------------------------------


def elements(name: str) -> list[tuple[str, int, int]]:
    """(kind, first row, last row) of every block that is not blank."""
    rows = screen.render_logs(screen_fixture(name).read_bytes()).rows()
    found = view.blocks(rows)
    assert [r for b in found for r in range(b.start, b.stop)] == list(range(len(rows)))
    return [(b.kind, b.start, b.stop - 1) for b in found if b.kind != view.BLANK]


def test_blocks_of_a_finished_turn() -> None:
    assert elements("real_done") == [
        (view.BANNER, 1, 3),
        (view.NOTICE, 5, 5),
        (view.USER, 7, 7),
        (view.TOOL_CALL, 9, 9),
        (view.TOOL_OUTPUT, 10, 11),
        (view.DONE, 13, 13),
        (view.HINT, 35, 35),
        (view.INPUT_BOX, 36, 38),
        (view.STATUS, 39, 39),
    ]


def test_blocks_of_a_permission_prompt_and_a_running_tool() -> None:
    assert (view.PERMISSION_BLOCK, 11, 23) in elements("real_permission")
    running = elements("real_midturn_bash")
    assert (view.TOOL_CALL, 9, 9) in running
    assert (view.SPINNER, 34, 34) in running
    assert (view.ASSISTANT, 11, 11) in elements("real_suggestion")


def test_the_permission_prompt_is_the_last_question_with_options() -> None:
    rows = [
        "⏺ Do you want to see the plan first?",
        "",
        "─" * 20,
        " Do you want to create a.txt?",
        " ❯ 1. Yes",
        "   2. No",
        " Esc to cancel",
    ]
    assert [(b.kind, b.start, b.stop) for b in view.blocks(rows)][-1] == (
        view.PERMISSION_BLOCK,
        2,
        7,
    )


def test_a_todo_list_and_a_long_reply_are_blocks_of_their_own() -> None:
    rows = [
        "⏺ Update Todos",
        "  ⎿  ☒ Read the spec",
        "     ☐ Write the tests",
        "",
        "⏺ Here is the plan,",
        "  over two rows.",
        "",
        "plain text",
    ]
    kinds = [(b.kind, b.start, b.stop) for b in view.blocks(rows)]
    assert kinds == [
        (view.TOOL_CALL, 0, 1),
        (view.TODO, 1, 3),
        (view.BLANK, 3, 4),
        (view.ASSISTANT, 4, 6),
        (view.BLANK, 6, 7),
        (view.OTHER, 7, 8),
    ]


RULE = "\u2500" * 60
BOX = [RULE, "\u276f ", RULE]
HINT = " " * 44 + "draft stashed"


@pytest.mark.parametrize(
    ("rows", "stashed"),
    [
        ([HINT, *BOX, "  -- INSERT --"], True),  # through `claude attach`
        (["    /effort \u00b7 draft stashed", *BOX, "  -- INSERT --"], True),
        ([*BOX, "  my status" + HINT, "  -- INSERT --"], True),  # in the terminal itself
        ([*BOX, "  -- INSERT --"], False),
        ([HINT, "", "", "", "", *BOX, "  -- INSERT --"], False),  # somewhere in the transcript
        ([*BOX, "  a status", "  -- INSERT --", "  Image in clipboard" + HINT, "   /rc"], True),
        ([*BOX, "  a status", "  line of two rows", "  -- INSERT --", HINT, "  tmux"], True),
        (["\u23fa I left your draft stashed", *BOX, "  -- INSERT --"], True),  # refuses: safe
    ],
)
def test_a_stashed_draft_is_seen_on_either_side_of_the_box(
    rows: list[str], *, stashed: bool
) -> None:
    seen = view.parse_view(rows)
    assert (seen.input_empty, seen.stashed) == (True, stashed)
