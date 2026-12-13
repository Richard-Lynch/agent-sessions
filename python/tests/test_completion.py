"""Shell completion: which sessions, accounts, pools and keepalive entries each argument offers."""

from pathlib import Path
from typing import Never

import pytest
from typer.testing import CliRunner

from agent_sessions import cli, core
from agent_sessions.config import Config, parse_config
from agent_sessions.errors import ConfigError
from tests.conftest import FakeClaude, fixture_json
from tests.test_accounts_core import CONFIG, SUB2_DIR, agents_on, write_config
from tests.test_core_new import record

NOW = 1_700_000_000.0  # the fixtures' startedAt values are relative to this
LIVE, RESUMABLE, ADOPTABLE = (
    core.CompletionKind.LIVE,
    core.CompletionKind.RESUMABLE,
    core.CompletionKind.ADOPTABLE,
)


def candidates(
    ctx: core.Context, kind: core.CompletionKind, incomplete: str = ""
) -> dict[str, str]:
    return dict(core.completion_candidates(kind, incomplete, load=lambda: ctx, now=NOW))


def unloadable() -> Never:
    msg = "config: unusable"
    raise ConfigError(msg)


@pytest.fixture
def multi(fake_claude: FakeClaude, home: Path) -> core.Context:
    """Two accounts, `sub1` (home) and `sub2`, from the accounts tests' config."""
    (home / ".claude").mkdir()
    (home / SUB2_DIR).mkdir()
    (fake_claude.root / "accounts" / SUB2_DIR).mkdir(parents=True)
    write_config(home)
    return core.Context.load(home, tmux_dir=fake_claude.tools.tmux_dir)


def test_live_offers_live_background_names_described(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    found = core.completion_candidates(LIVE, "", load=lambda: ctx, now=NOW)
    values = [value for value, _ in found]
    assert values[:3] == ["waiting-one", "busy-one", "shell-one"]  # `cc list` order
    assert "editor-one" not in values  # interactive
    assert "0a0a0a0a" not in values  # named and unique: the name is enough
    assert dict(found)["demo"] == "idle · project · 9h"
    assert fake_claude.argvs() == [["agents", "--json"]]  # live state only, no --all


def test_live_prefix_and_ids_once_typed(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents(fixture_json("agents_live.json"))
    assert candidates(ctx, LIVE, "bu") == {"busy-one": "busy · busy · 3h"}
    assert candidates(ctx, LIVE, "0a") == {"0a0a0a0a": "demo · idle · project · 9h"}


def test_unnamed_and_shared_names_offer_the_id(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.agents(
        [
            record("", id="11111111", cwd="/w/a"),
            record("twin", id="22222222", startedAt=1_699_999_000_000),
            record("twin", id="33333333"),
        ]
    )
    found = candidates(ctx, LIVE)
    assert found["11111111"] == "(unnamed) · idle · a · 0s"
    assert found["twin"] == "2 sessions, use the id"
    assert found["33333333"] == "twin · idle · project · 0s"
    assert found["22222222"].startswith("twin · idle")
    assert "" not in found


def test_resumable_offers_ended_background_sessions(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents(fixture_json("agents_all.json"), include_all=True)
    found = candidates(ctx, RESUMABLE)
    assert set(found) == {"sofa", "t1", "exited-one", "dead-one", "ancient"}
    assert found["sofa"].startswith("stopped · the-sofa-room")
    assert found["dead-one"].startswith("dead · ")
    assert fake_claude.argvs() == [["agents", "--json", "--all"]]


def test_adoptable_offers_live_interactive_sessions_by_name_or_pid(
    ctx: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents(
        [
            *fixture_json("agents_live.json"),
            {"kind": "interactive", "sessionId": "x", "name": "", "cwd": "/w/b", "pid": 3001},
        ]
    )
    found = candidates(ctx, ADOPTABLE)
    assert {"editor-one", "demo", "no-status", "3001"} == set(found)
    assert found["3001"].startswith("(unnamed) · unknown · b")
    assert candidates(ctx, ADOPTABLE, "20") == {
        "2001": "editor-one · idle · dotfiles · 1h",
        "2002": "demo · busy · project · 2h",
        "2003": "no-status · unknown · project · 30s",
    }


def test_unreadable_completes_to_nothing(ctx: core.Context, fake_claude: FakeClaude) -> None:
    fake_claude.set("agents_cmd", rc=2)
    assert candidates(ctx, LIVE) == {}
    assert core.completion_candidates(LIVE, "", load=unloadable) == []


def test_multi_account_names_the_account_and_tolerates_a_bad_one(
    multi: core.Context, fake_claude: FakeClaude
) -> None:
    fake_claude.agents([record("home-one", id="11111111")])
    agents_on(fake_claude, [record("sub-one", id="22222222")], include_all=False)
    found = candidates(multi, LIVE)
    assert found["home-one"] == "idle · sub1 · project · 0s"
    assert found["sub-one"] == "idle · sub2 · project · 0s"
    (fake_claude.root / "accounts" / SUB2_DIR / "agents.json").write_text("not json")
    assert set(candidates(multi, LIVE)) == {"home-one"}


def config_of(text: str) -> Config:
    return parse_config(text, Path("config.toml"))


def test_account_candidates_describe_accounts_and_pools() -> None:
    text = CONFIG.replace('config_dir = ""', 'config_dir = ""\nlabel = "Work"', 1)
    text = text.replace("[accounts]\n", '[accounts]\ndefault = "subs"\n', 1)
    config = config_of(text)
    assert core.account_candidates("", pools=False, load=lambda: config) == [
        ("sub1", "Work (home)"),
        ("sub2", "account"),
    ]
    assert core.account_candidates("", pools=True, load=lambda: config)[-1] == (
        "subs",
        "pool: sub1, sub2 · default",
    )
    assert core.account_candidates("sub2", pools=True, load=lambda: config) == [("sub2", "account")]


def test_account_candidates_empty_without_accounts_or_config() -> None:
    assert core.account_candidates("", pools=True, load=lambda: config_of("")) == []
    assert core.account_candidates("", pools=True, load=unloadable) == []
    assert core.keepalive_candidates("", load=unloadable) == []


def test_keepalive_candidates_offer_keys_and_names() -> None:
    entries = """
[[keepalive]]
key = "launcher"
name = "cc-launcher"
dir = "~/code"
permission = "auto"
"""
    config = config_of(CONFIG + entries.replace("dir =", 'account = "sub2"\ndir ='))
    assert core.keepalive_candidates("", load=lambda: config) == [
        ("launcher", "keepalive · ~/code · sub2"),
        ("cc-launcher", "keepalive launcher · ~/code"),
    ]
    assert core.keepalive_candidates("cc", load=lambda: config_of(entries)) == [
        ("cc-launcher", "keepalive launcher · ~/code")
    ]


@pytest.fixture
def code_dir(home: Path) -> Path:
    """`[new] code_dir = "~/code"` holding two repos, a hidden folder and a plain file."""
    config = home / ".config" / "cc" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text('[new]\ncode_dir = "~/code"\n')
    code = home / "code"
    for name in ("alpha", "beta", ".cache"):
        (code / name).mkdir(parents=True)
    (code / "notes.txt").write_text("")
    return code


def test_dir_candidates_offer_folders_under_code_dir(code_dir: Path) -> None:
    assert core.dir_candidates("") == [("alpha", "~/code/alpha"), ("beta", "~/code/beta")]
    assert core.dir_candidates("a") == [("alpha", "~/code/alpha")]
    assert code_dir.exists()


def test_dir_candidates_leave_paths_and_misses_to_the_shell(code_dir: Path) -> None:
    for word in ("./", ".", "~/co", "alpha/", "/usr", "zzz", "notes"):
        assert core.dir_candidates(word) == [], word
    (code_dir.parent / ".config" / "cc" / "config.toml").write_text("[new\n")  # not valid TOML
    assert core.dir_candidates("a") == []


def test_dir_candidates_skip_a_name_that_exists_here(
    code_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    here = tmp_path / "here"
    (here / "alpha").mkdir(parents=True)
    monkeypatch.chdir(here)
    assert core.dir_candidates("") == [("beta", "~/code/beta")]  # `new alpha` means ./alpha
    assert code_dir.exists()


def test_dir_candidates_without_code_dir(home: Path) -> None:
    config = home / ".config" / "cc" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text('[new]\ncode_dir = "~/missing"\n')
    assert core.dir_candidates("") == []


def zsh_complete(words: str, monkeypatch: pytest.MonkeyPatch) -> str:
    """What `ccs` prints for zsh when TAB is pressed after `words`."""
    monkeypatch.setenv("_CCS_COMPLETE", "complete_zsh")
    monkeypatch.setenv("_TYPER_COMPLETE_ARGS", words)
    return CliRunner().invoke(cli.app, [], prog_name="ccs").output


def test_new_dir_completes_code_dir_names_then_paths(
    code_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert code_dir.exists()
    found = zsh_complete("ccs new a", monkeypatch)
    assert '"alpha"' in found
    assert "beta" not in found
    assert zsh_complete("ccs new ./", monkeypatch).strip() == "_files"
    assert zsh_complete("ccs new zzz", monkeypatch).strip() == "_files"
