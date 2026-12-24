"""Accounts (issue #14): the config parser, the launch context, paths, identity and the override."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from agent_sessions import accounts, core
from agent_sessions.claude.process import Claude, clean_env
from agent_sessions.config import (
    SHAREABLE,
    Account,
    Accounts,
    Config,
    Paths,
    config_path,
    parse_config,
)
from agent_sessions.errors import CcError, ConfigError

TWO = """
[accounts]
[accounts.sub1]
config_dir = ""
label = "personal"
[accounts.sub2]
config_dir = "~/.claude-sub2"
[pools.subs]
accounts = ["sub1", "sub2"]
"""


def parsed(text: str = TWO) -> Config:
    return parse_config(text)


# --- the parser -----------------------------------------------------------------------------------


def test_no_accounts_table_is_single_account_mode() -> None:
    config = parse_config("[new]\nmodel = 'opus'\n")
    assert config.accounts is None
    assert not accounts.multi(config)


def test_two_accounts_and_a_pool() -> None:
    table = parsed().accounts
    assert table is not None
    assert [a.name for a in table.accounts] == ["sub1", "sub2"]
    assert table.home.name == "sub1"
    assert table.default == "sub1"  # no `default`: the home account
    assert table.pool("subs") == ("sub1", "sub2")
    assert table.share == SHAREABLE
    assert all(a.repo_selectable for a in table.accounts)  # default true
    assert table.account("sub1") == Account("sub1", "", "personal", repo_selectable=True)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("[accounts]\n[accounts.a]\nconfig_dir = '~/.a'\n", "found 0"),
        (
            "[accounts.a]\nconfig_dir = ''\n[accounts.b]\nconfig_dir = ''\n",
            "found 2: a, b",
        ),
        ("[accounts.A]\nconfig_dir = ''\n", "not a usable name"),
        ("[accounts.a]\nconfig_dir = ''\n[accounts.b]\nconfig_dir = 'rel'\n", "absolute"),
        ("[accounts.a]\nconfig_dir = ''\n[accounts.b]\nconfig_dir = '~/.b/'\n", "end in '/'"),
        ("[accounts.a]\nconfig_dir = ''\n[accounts.b]\nconfig_dir = '/x/../b'\n", "'..'"),
        ("[accounts.a]\nconfig_dir = ''\n[accounts.b]\nconfig_dir = '/x//b'\n", "'//'"),
        ("[accounts.a]\nlabel = 'x'\n", "needs config_dir"),
        ("[accounts.a]\nconfig_dir = ''\ncolour = 1\n", "unknown key accounts.a.colour"),
        ("[accounts.a]\nconfig_dir = ''\nrepo_selectable = 'no'\n", "must be bool"),
        ("[accounts.a]\nconfig_dir = 3\n", "must be str"),
        ("[accounts]\nnope = 1\n[accounts.a]\nconfig_dir = ''\n", "unknown key accounts.nope"),
        ("[accounts]\nshare = ['projects']\n[accounts.a]\nconfig_dir = ''\n", "cannot list"),
        ("[accounts]\nshare = 'x'\n[accounts.a]\nconfig_dir = ''\n", "list of names"),
        (
            "[accounts]\nshare = ['skills', 'skills']\n[accounts.a]\nconfig_dir = ''\n",
            "twice",
        ),
        ("[accounts.share]\nconfig_dir = ''\n", "reserved"),
        ("[accounts]\ndefault = 'zz'\n[accounts.a]\nconfig_dir = ''\n", "default = 'zz'"),
        ("[pools.p]\naccounts = ['a']\n", "[pools] needs [accounts]"),
        ("[repos]\n'~/x' = 'a'\n", "[repos] needs [accounts]"),
        ("[accounts.a]\nconfig_dir = ''\n[pools.a]\naccounts = ['a']\n", "one namespace"),
        ("[accounts.a]\nconfig_dir = ''\n[pools.p]\naccounts = ['zz']\n", "not an account"),
        ("[accounts.a]\nconfig_dir = ''\n[pools.p]\naccounts = []\n", "non-empty"),
        ("[accounts.a]\nconfig_dir = ''\n[pools.p]\naccounts = ['a', 'a']\n", "twice"),
        ("[accounts.a]\nconfig_dir = ''\n[pools.p]\nx = 1\n", "takes the keys accounts and choose"),
        ("[accounts.a]\nconfig_dir = ''\n[repos]\n'~/x' = 'zz'\n", "not an account or pool"),
        (
            "[[keepalive]]\nkey = 'k'\npermission = 'plan'\naccount = 'a'\n",
            "keepalive[0].account needs [accounts]",
        ),
        (
            TWO + "[[keepalive]]\nkey = 'k'\npermission = 'plan'\naccount = 'subs'\n",
            "is a pool",
        ),
        (
            TWO + "[[keepalive]]\nkey = 'k'\npermission = 'plan'\naccount = 'zz'\n",
            "not an account",
        ),
    ],
)
def test_refused_configs(text: str, message: str) -> None:
    with pytest.raises(ConfigError, match=None) as raised:
        parse_config(text)
    assert message in str(raised.value)


def test_keepalive_account_and_repos_parse() -> None:
    text = (
        TWO
        + "[repos]\n'~/code/dotfiles' = 'sub1'\n'~/code/*' = 'subs'\n"
        + "[[keepalive]]\nkey = 'k'\npermission = 'plan'\naccount = 'sub2'\n"
        + "[[keepalive]]\nkey = 'j'\npermission = 'plan'\n"
    )
    config = parse_config(text)
    assert config.accounts is not None
    assert config.accounts.repos == (("~/code/dotfiles", "sub1"), ("~/code/*", "subs"))
    assert [e.account for e in config.keepalive] == ["sub2", ""]


def write_config(home: Path, text: str = TWO) -> None:
    path = config_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_physical_aliases_are_refused_at_load(home: Path) -> None:
    (home / ".claude").mkdir()
    (home / "real").mkdir()
    (home / ".claude-sub2").symlink_to(home / "real")
    (home / ".claude-sub3").symlink_to(home / "real")
    write_config(home, TWO + "[accounts.sub3]\nconfig_dir = '~/.claude-sub3'\n")
    with pytest.raises(ConfigError, match="sub2 and sub3 are the same directory"):
        core.Context.load(home)


def test_nesting_and_the_home_directory_are_refused(home: Path) -> None:
    (home / ".claude").mkdir()
    write_config(home, TWO + "[accounts.sub3]\nconfig_dir = '~/.claude-sub2/inner'\n")
    with pytest.raises(ConfigError, match="nested"):
        core.Context.load(home)
    (home / "alias").symlink_to(home / ".claude")
    write_config(home, TWO.replace("~/.claude-sub2", "~/alias"))
    with pytest.raises(ConfigError, match="the home account's directory"):
        core.Context.load(home)


# --- the launch context ---------------------------------------------------------------------------


def account(name: str = "sub2", config_dir: str = "~/.claude-sub2") -> Account:
    return Account(name=name, config_dir=config_dir)


def test_no_accounts_env_is_clean_env(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/elsewhere")
    config = parse_config("")
    assert accounts.account_env(config, None, home) == clean_env()
    assert accounts.inherited_env(config, None, home) is None
    claude = Claude(Path("/bin/claude"))
    assert accounts.claude_for(claude, config, None, home) is claude


def test_home_account_unsets_an_inherited_config_dir(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An MCP server running under sub2 asked for sub1: sub1 it is.
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude-sub2"))
    monkeypatch.setenv("CLAUDE_SECURESTORAGE_CONFIG_DIR", "/x")
    monkeypatch.setenv("CLAUDE_CODE_ACCOUNT_UUID", "someone")
    config = parsed()
    env = accounts.account_env(config, account("sub1", ""), home)
    assert "CLAUDE_CONFIG_DIR" not in env
    assert "CLAUDE_SECURESTORAGE_CONFIG_DIR" not in env
    assert "CLAUDE_CODE_ACCOUNT_UUID" not in env
    other = accounts.account_env(config, account(), home)
    assert other["CLAUDE_CONFIG_DIR"] == f"{home}/.claude-sub2"  # exactly its own string


def test_ccs_account_names_the_chosen_account_on_every_path(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CCS_ACCOUNT", "stale")
    config = parsed()
    for chosen in (account("sub1", ""), account()):
        assert accounts.account_env(config, chosen, home)["CCS_ACCOUNT"] == chosen.name
        inherited = accounts.inherited_env(config, chosen, home)
        assert inherited is not None
        assert inherited["CCS_ACCOUNT"] == chosen.name
        child = accounts.claude_for(Claude(Path("/bin/claude")), config, chosen, home).child_env()
        assert child["CCS_ACCOUNT"] == chosen.name


def test_ccs_account_is_removed_without_accounts(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = parse_config("")
    assert "CCS_ACCOUNT" not in accounts.account_env(config, None, home)
    assert accounts.inherited_env(config, None, home) is None  # nothing inherited, exec unchanged
    monkeypatch.setenv("CCS_ACCOUNT", "stale")
    assert "CCS_ACCOUNT" not in accounts.account_env(config, None, home)
    assert "CCS_ACCOUNT" not in Claude(Path("/bin/claude")).child_env()
    env = accounts.inherited_env(config, None, home)
    assert env is not None
    assert "CCS_ACCOUNT" not in env


def test_inherited_env_keeps_everything_but_the_account(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDECODE", "1")  # clean_env would drop it; an exec inherits it
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/elsewhere")
    env = accounts.inherited_env(parsed(), account(), home)
    assert env is not None
    assert env["CLAUDECODE"] == "1"
    assert env["CLAUDE_CONFIG_DIR"] == f"{home}/.claude-sub2"


def test_credential_variables_are_named_never_valued() -> None:
    env = {"ANTHROPIC_API_KEY": "sk-secret", "PATH": "/bin"}
    assert accounts.credential_vars(env) == ["ANTHROPIC_API_KEY"]


# --- claude_paths ---------------------------------------------------------------------------------


def test_claude_paths(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    single = parse_config("")
    fixed = accounts.claude_paths(single, None, home)
    assert fixed.global_config == home / ".claude.json"
    assert fixed.projects == home / ".claude" / "projects"
    config = parsed()
    assert accounts.claude_paths(config, account("sub1", ""), home) == fixed
    sub2 = accounts.claude_paths(config, account(), home)
    assert sub2.global_config == home / ".claude-sub2" / ".claude.json"
    assert sub2.jobs == home / ".claude-sub2" / "jobs"
    monkeypatch.setenv("CLAUDE_CODE_CUSTOM_OAUTH_URL", "https://example.invalid")
    oauth = accounts.claude_paths(config, account(), home)
    assert oauth.global_config.name == ".claude-custom-oauth.json"
    (home / ".claude-sub2").mkdir()
    (home / ".claude-sub2" / ".config.json").write_text("{}")
    assert accounts.claude_paths(config, account(), home).global_config.name == ".config.json"


def test_entry_problems_name_links(home: Path) -> None:
    base = home / ".claude-sub2"
    base.mkdir()
    (home / "elsewhere").mkdir()
    (base / "projects").symlink_to(home / "elsewhere")
    (base / ".claude.json").symlink_to(home / "elsewhere" / "x.json")
    problems = accounts.entry_problems(account(), home)
    assert len(problems) == 2
    assert all("is a link" in p for p in problems)
    assert accounts.entry_problems(account("sub1", ""), home) == []


def test_share_state_and_linking(home: Path) -> None:
    (home / ".claude").mkdir()
    base = home / ".claude-sub2"
    base.mkdir()
    table = Accounts(accounts=(account(),), default="sub2", share=("skills", "CLAUDE.md"))
    assert accounts.share_state(account(), table, home) == {
        "skills": "missing",
        "CLAUDE.md": "missing",
    }
    assert accounts.link_shared(account(), table, home) == ["skills", "CLAUDE.md"]
    assert accounts.share_state(account(), table, home) == {"skills": "ok", "CLAUDE.md": "ok"}
    (base / "skills").unlink()
    (base / "skills").mkdir()
    assert accounts.share_state(account(), table, home)["skills"] == "diverged"
    with pytest.raises(CcError, match="not replacing it"):
        accounts.link_shared(account(), table, home)
    assert accounts.share_state(account("sub1", ""), table, home) == {}


# --- identity -------------------------------------------------------------------------------------


def status(**fields: object) -> accounts.AuthStatus:
    base: dict[str, object] = {
        "loggedIn": True,
        "authMethod": "claude.ai",
        "configDirectory": "/h/.claude-sub2",
        "email": "login-a",
        "orgId": "org-1",
        "subscriptionType": "max",
    }
    base.update(fields)
    return accounts.parse_auth_status(json.dumps({k: v for k, v in base.items() if v is not None}))


def test_parse_auth_status_keeps_only_a_hash() -> None:
    parsed_status = status()
    assert parsed_status.fingerprint == accounts.fingerprint("login-a", "org-1")
    assert "login-a" not in json.dumps(parsed_status.as_dict())
    with pytest.raises(CcError, match="did not print JSON"):
        accounts.parse_auth_status("nope")
    with pytest.raises(CcError, match="not print an object"):
        accounts.parse_auth_status("[]")
    assert accounts.parse_auth_status('{"loggedIn": true}').fingerprint == ""


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"loggedIn": False}, "not logged in"),
        ({"authMethod": "api_key"}, "authMethod is api_key"),
        ({"apiKeySource": "apiKeyHelper"}, "from apiKeyHelper"),
        ({"configDirectory": "/h/.claude-sub2/"}, "configDirectory is /h/.claude-sub2/"),
        ({"email": "login-b"}, "differs from the one pinned"),
    ],
)
def test_identity_refuses_each_failing_field(fields: dict[str, object], message: str) -> None:
    home = Path("/h")
    pinned = {"fingerprint": status().fingerprint}
    problems = accounts.identity_problems(account(), home, status(**fields), pinned)
    assert any(message in p for p in problems), problems


def test_identity_needs_a_pin_and_passes_when_everything_matches() -> None:
    home = Path("/h")
    assert "no login pinned" in accounts.identity_problems(account(), home, status(), None)[0]
    good = accounts.identity_problems(
        account(), home, status(), {"fingerprint": status().fingerprint}
    )
    assert good == []
    assert accounts.fingerprint_state(status(), None) == "not pinned"


def test_settings_flags_need_force() -> None:
    assert accounts.settings_problem(("--settings", "x.json"), force=False)
    assert accounts.settings_problem(("--setting-sources=user",), force=False)
    assert accounts.settings_problem(("--settings", "x"), force=True) is None
    assert accounts.settings_problem(("--model", "opus"), force=False) is None


def test_pins_file_is_private_and_strict(home: Path) -> None:
    paths = Paths.build(home, Config())
    accounts.pin(paths, "sub2", status())
    file = accounts.pins_file(paths)
    assert file.stat().st_mode & 0o777 == 0o600
    stored = json.loads(file.read_text())
    assert set(stored["sub2"]) == {"fingerprint", "subscription_type", "pinned_at"}
    assert "login-a" not in file.read_text()
    with pytest.raises(CcError, match="no email/org"):
        accounts.pin(paths, "x", accounts.parse_auth_status('{"loggedIn": true}'))
    file.write_text("nope")
    with pytest.raises(CcError, match="not JSON"):
        accounts.read_pins(paths)
    file.write_text("[]")
    with pytest.raises(CcError, match="not an object"):
        accounts.read_pins(paths)


# --- the override ---------------------------------------------------------------------------------

NOW = datetime(2026, 12, 12, 14, 30, tzinfo=UTC)


def paths_for(home: Path) -> Paths:
    return Paths.build(home, Config())


def test_override_round_trip_and_expiry(home: Path) -> None:
    paths, config = paths_for(home), parsed()
    written = accounts.set_override(
        config, paths, "sub2", until=NOW + timedelta(hours=5), set_by="cli", now=NOW
    )
    file = accounts.override_file(paths)
    assert file.stat().st_mode & 0o777 == 0o600
    read = accounts.read_override(paths)
    assert read == written
    assert accounts.active_override(config, paths, NOW) == written
    assert accounts.active_override(config, paths, NOW + timedelta(hours=6)) is None
    accounts.drop_expired(paths, NOW + timedelta(hours=6))
    assert not file.exists()


def test_override_replaces_and_clears(home: Path) -> None:
    paths, config = paths_for(home), parsed()
    accounts.set_override(config, paths, "sub2", until=None, set_by="cli", now=NOW)
    accounts.set_override(config, paths, "subs", until=None, set_by="mcp", now=NOW)
    found = accounts.read_override(paths)
    assert found is not None
    assert (found.target, found.until, found.set_by) == ("subs", None, "mcp")
    assert "until cleared" in found.describe()
    assert "from the phone" in found.describe()
    assert accounts.clear_override(paths)
    assert not accounts.clear_override(paths)


def test_override_refuses_unknown_targets_and_the_past(home: Path) -> None:
    paths, config = paths_for(home), parsed()
    with pytest.raises(CcError, match="not an account or pool"):
        accounts.set_override(config, paths, "zz", until=None, set_by="cli", now=NOW)
    with pytest.raises(CcError, match="not in the future"):
        accounts.set_override(config, paths, "sub2", until=NOW, set_by="cli", now=NOW)


def test_a_bad_override_file_fails_closed(home: Path) -> None:
    paths, config = paths_for(home), parsed()
    file = accounts.override_file(paths)
    file.parent.mkdir(parents=True)
    for text in ("not toml [", "[other]\nx = 1\n", "[default]\nset_at = 'x'\n"):
        file.write_text(text)
        with pytest.raises(accounts.OverrideError, match="--clear"):
            accounts.active_override(config, paths, NOW)
    file.write_text("[default]\ntarget = 'sub2'\nset_at = 'yesterday'\n")
    with pytest.raises(accounts.OverrideError, match="not an ISO time"):
        accounts.read_override(paths)
    file.write_text("[default]\ntarget = 'gone'\nset_at = '2026-12-12T14:30:00Z'\n")
    with pytest.raises(accounts.OverrideError, match="no longer defines"):
        accounts.active_override(config, paths, NOW)


def test_durations_and_times() -> None:
    assert accounts.parse_duration("5h") == timedelta(hours=5)
    assert accounts.parse_duration("1h30m") == timedelta(minutes=90)
    assert accounts.parse_duration("2d") == timedelta(days=2)
    for bad in ("", "5x", "0m"):
        with pytest.raises(CcError):
            accounts.parse_duration(bad)
    local = datetime(2026, 12, 12, 14, 30).astimezone()
    later = accounts.parse_until("19:30", local)
    assert (later.hour, later.minute, later.date()) == (19, 30, local.date())
    earlier = accounts.parse_until("09:00", local)
    assert earlier.date() == local.date() + timedelta(days=1)
    iso = accounts.parse_until("2026-12-13T09:00", local)
    assert iso.tzinfo is not None
    for bad in ("25:00", "2020-01-01T00:00", "soon"):
        with pytest.raises(CcError):
            accounts.parse_until(bad, local)


def test_override_file_never_touches_other_config(home: Path) -> None:
    paths = paths_for(home)
    assert accounts.override_file(paths) == home / ".config" / "cc" / "overrides.toml"
    assert accounts.pins_file(paths).name == "accounts.json"
