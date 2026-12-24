"""`~/.config/cc/config.toml`: defaults, the full example, and every way the file can be wrong."""

from pathlib import Path

import pytest

from agent_sessions.config import (
    Config,
    Keepalive,
    Paths,
    config_path,
    expand,
    load_config,
    parse_config,
)
from agent_sessions.errors import ConfigError
from tests.conftest import FIXTURES


def test_no_file_means_generic_defaults(home: Path) -> None:
    config = load_config(home)
    assert config == Config(path=None)
    assert config.new.permission == ""
    assert config.new.detached_default_dir == "~"
    assert config.new.code_dir == "~"
    assert config.logs.dir == "~/.local/state/cc/logs"
    assert config.keepalive == ()


def test_full_example_round_trips(home: Path) -> None:
    path = config_path(home)
    path.parent.mkdir(parents=True)
    path.write_text((FIXTURES / "config_full.toml").read_text())
    config = load_config(home)
    assert config.path == path
    assert config.new.permission == "danger"
    assert config.new.model == "opus"
    assert config.new.rc_wait == 5
    assert config.list.show_stopped_days == 7
    assert config.logs.keep_days == 3
    assert config.supervise.tick == 20
    assert config.supervise.waiting_alert == 7
    assert config.supervise.waiting_repeat == [3, 10]
    assert config.keepalive[0] == Keepalive(
        key="launcher",
        permission="settings",
        name="demo-launcher",
        dir="~/work",
        agent="example:agent",
        restart="resume",
        debug_file="~/logs/legacy.log",
    )
    assert config.keepalive[1].key == "second"
    assert config.keepalive[1].dir == "~"


@pytest.mark.parametrize(
    ("text", "match"),
    [
        ("[nope]\nx = 1\n", "unknown section"),
        ("[new]\ncolour = 'red'\n", "unknown key new.colour"),
        ("[new]\npermission = 3\n", "new.permission must be str"),
        ("[list]\nshow_stopped_days = true\n", "list.show_stopped_days must be int"),
        ("[new]\nrc_wait = 'soon'\n", "new.rc_wait must be float"),
        ("[new]\npermission = 'yolo'\n", "not a permission mode"),
        ("new = 4\n", "new must be a table"),
        ("keepalive = 4\n", "keepalive must be an array"),
        ("keepalive = [4]\n", r"keepalive\[0\] must be a table"),
        ("[[keepalive]]\nkey = 'x'\n", r"keepalive\[0\] needs permission"),
        ("[[keepalive]]\npermission = 'plan'\n", r"keepalive\[0\] needs key"),
        ("[[keepalive]]\nkey = 'x'\npermission = 'wat'\n", r"keepalive\[0\].permission"),
        ("[[keepalive]]\nkey = 'x'\npermission = 'plan'\nrestart = 'bounce'\n", "restart must be"),
        ("[[keepalive]]\nkey = 'x'\npermission = 'plan'\n" * 2, "appears twice"),
        ("this is not toml", "config: <text>"),
    ],
)
def test_bad_config_is_refused_with_the_reason(text: str, match: str) -> None:
    with pytest.raises(ConfigError, match=match):
        parse_config(text)


def test_an_int_is_accepted_where_a_float_is_expected() -> None:
    assert parse_config("[new]\nrc_wait = 10\n").new.rc_wait == 10


def test_crew_defaults_and_overrides() -> None:
    defaults = parse_config("").crew
    assert defaults.approval_hook is True
    assert defaults.approval_timeout_s == 300
    assert (defaults.max_depth, defaults.max_children, defaults.base_ref) == (
        5,
        50,
        "upstream-default",
    )
    crew = parse_config('[crew]\nmax_depth = 3\nmax_children = 7\nbase_ref = "main"\n').crew
    assert (crew.max_depth, crew.max_children, crew.base_ref) == (3, 7, "main")
    crew = parse_config("[crew]\napproval_hook = false\napproval_timeout_s = 540\n").crew
    assert crew.approval_hook is False
    assert crew.approval_timeout_s == 540


@pytest.mark.parametrize("timeout", [0, 541])
def test_crew_approval_timeout_bounds(timeout: int) -> None:
    with pytest.raises(ConfigError, match="approval_timeout_s"):
        parse_config(f"[crew]\napproval_timeout_s = {timeout}\n")


@pytest.mark.parametrize("key", ["max_depth", "max_children"])
def test_crew_limits_must_be_positive(key: str) -> None:
    with pytest.raises(ConfigError, match="crew limits must be positive"):
        parse_config(f"[crew]\n{key} = 0\n")


def test_unreadable_file_is_an_error_not_defaults(home: Path) -> None:
    config_path(home).mkdir(parents=True)  # a directory where the file should be
    with pytest.raises(ConfigError, match="cannot read"):
        load_config(home)


def test_expand_is_relative_to_the_given_home() -> None:
    home = Path("/home/user")
    assert expand("~", home) == home
    assert expand("~/code", home) == home / "code"
    assert expand("/srv/x", home) == Path("/srv/x")
    assert expand("relative", home) == Path.cwd() / "relative"  # absolute, for the child's sake


def test_paths_follow_the_config(home: Path) -> None:
    paths = Paths.build(home, parse_config("[logs]\ndir = '~/logs/cc'\n"))
    assert paths.log_dir == home / "logs" / "cc"
    assert paths.debug_log("0a0a0a0a") == home / "logs" / "cc" / "0a0a0a0a.debug.log"
    assert paths.started_file == home / ".local" / "state" / "cc" / "started.json"
    assert paths.trusted_dirs == home / ".config" / "cc" / "trusted-dirs"
    assert paths.claude_json == home / ".claude.json"
