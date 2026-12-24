"""Webhooks: config, the document and delivery.

The feature is https://github.com/Richard-Lynch/agent-sessions/issues/278.

The network is either a scripted sender (`FakeSend`) or a real listener on this machine's
loopback (`Receiver`); no test reaches another host. Every name, path and secret here is invented.
"""

import http.server
import json
import re
import socket
import sys
import threading
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

import pytest
from jsonschema import Draft202012Validator
from typer.testing import CliRunner

from agent_sessions import cli, core, supervise, webhooks
from agent_sessions.config import Config, Webhook, config_path, is_loopback, parse_config
from agent_sessions.errors import CcError, ConfigError
from agent_sessions.webhooks import Change, Outcome
from tests.conftest import FakeClaude, land
from tests.test_core_new import ID, SID
from tests.test_core_new import record as bg_record
from tests.test_supervise import configured

runner = CliRunner()
DOCS = Path(__file__).parent.parent / "docs" / "usage.md"
CREDENTIAL = "s3cr3t-value-7f1d-invented"  # looked for in every output
PROMPT = "PROMPT-TEXT-SENTINEL please refactor the billing module"
DEAD_URL = "http://127.0.0.1:9/hook"  # never connected to: every test with it uses a FakeSend
OK = Outcome(ok=True, status=204)
BUSY = {"status": "busy", "state": "working"}
WAITING = {"status": "waiting", "state": "blocked"}
ALLOWED = {
    *webhooks.PLAIN_FIELDS,
    *webhooks.NAME_FIELDS,
    "crew",
    "attached",
}


def hook(name: str, url: str = DEAD_URL, **extra: object) -> str:
    """One `[[webhook]]` entry as TOML."""
    lines = ["[[webhook]]", f'name = "{name}"', f'url = "{url}"']
    lines += [f"{key} = {json.dumps(value)}" for key, value in extra.items()]
    return "\n".join(lines) + "\n"


def parsed(text: str) -> tuple[Webhook, ...]:
    return parse_config(text).webhooks


# --- config ---------------------------------------------------------------------------------------


def test_no_entry_means_no_targets() -> None:
    assert parse_config("").webhooks == ()
    assert Config().webhooks == ()


def test_an_entry_with_only_a_name_and_a_url_takes_the_defaults() -> None:
    assert parsed(hook("board")) == (
        Webhook(
            name="board",
            url=DEAD_URL,
            events=("listing",),
            interval=60,
            timeout=5,
            include_names=True,
            auth_env="",
            auth_command=(),
            allow_remote=False,
        ),
    )


def test_every_key_of_an_entry_is_read() -> None:
    (target,) = parsed(
        hook(
            "notifier",
            "https://hooks.example.test:8443/in?room=a",
            events=["changes", "listing"],
            interval=30,
            timeout=2,
            include_names=False,
            auth_command=["print-token", "notifier"],
            allow_remote=True,
        )
    )
    assert target.events == ("changes", "listing")
    assert (target.interval, target.timeout, target.include_names) == (30, 2, False)
    assert target.auth_command == ("print-token", "notifier")
    assert target.origin == "https://hooks.example.test:8443"
    assert not target.loopback
    assert target.authenticated


@pytest.mark.parametrize(
    ("host", "loopback"),
    [
        ("127.0.0.1", True),
        ("127.8.9.1", True),
        ("::1", True),
        ("localhost", True),
        ("LOCALHOST", True),
        ("localhost.example.test", False),
        ("10.0.0.5", False),
        (".".join("0000"), False),
        ("example.test", False),
        ("", False),
    ],
)
def test_loopback_is_decided_by_the_spelling(host: str, *, loopback: bool) -> None:
    assert is_loopback(host) is loopback


@pytest.mark.parametrize(
    "url", ["http://127.0.0.1:8787/h", "http://[::1]:8787/h", "http://localhost/h"]
)
def test_a_loopback_target_needs_no_opt_in_and_no_auth(url: str) -> None:
    (target,) = parsed(hook("board", url))
    assert target.loopback
    assert not target.authenticated


def test_ipv6_origin_keeps_its_brackets() -> None:
    (target,) = parsed(hook("board", "http://[::1]:8787/h"))
    assert target.origin == "http://[::1]:8787"


def test_a_remote_target_is_allowed_with_opt_in_https_and_auth() -> None:
    (target,) = parsed(
        hook("remote", "https://hooks.example.test/in", allow_remote=True, auth_env="HOOK_TOKEN")
    )
    assert (target.allow_remote, target.auth_env) == (True, "HOOK_TOKEN")
    assert target.origin == "https://hooks.example.test:443"


@pytest.mark.parametrize(
    ("text", "match"),
    [
        ('webhook = "x"\n', "array of tables"),
        ('[[webhook]]\nname = "a"\n', "needs url"),
        ('[[webhook]]\nurl = "http://127.0.0.1/"\n', "needs name"),
        (hook("Bad Name"), "not a usable name"),
        (hook("a") + hook("a"), "appears twice"),
        (hook("a") + 'token = "abc"\n', "unknown key webhook\\[0\\].token"),
        (hook("a") + 'secret = "abc"\n', "unknown key"),
        (hook("a") + 'headers = "Authorization: x"\n', "unknown key"),
        (hook("a", "ftp://127.0.0.1/x"), "http:// or https://"),
        (hook("a", "http:///nohost"), "with a host"),
        (hook("a", "http://127.0.0.1:99999/x"), "not a URL"),
        (hook("a", "http://127.0.0.1:0/x"), "with a host"),
        (hook("a", f"http://user:{CREDENTIAL}@127.0.0.1/x"), "must not carry a user name"),
        (hook("a", "http://127.0.0.1/x#frag"), "fragment"),
        (hook("a", "http://127.0.0.1/a b"), "a space"),
        (hook("a", events=[]), "one or more of listing, changes"),
        (hook("a", events=["listing", "listing"]), "each once"),
        (hook("a", events=["everything"]), "one or more of listing, changes"),
        (hook("a", events="listing"), "list of strings"),
        (hook("a", interval=4), "from 5 to 86400"),
        (hook("a", interval=True), "whole number of seconds"),
        (hook("a", timeout=31), "from 1 to 30"),
        (hook("a", timeout=0), "from 1 to 30"),
        (hook("a", include_names="no"), "include_names must be bool"),
        (hook("a", allow_remote=1), "allow_remote must be bool"),
        (hook("a", auth_env="A", auth_command=["x"]), "not both"),
        (hook("a", auth_env="not a name"), "NAME of an environment variable"),
        (hook("a", auth_command=[]), "a command and its arguments"),
        (hook("a", auth_command=[""]), "a command and its arguments"),
        (hook("a", auth_command="cat /x"), "list of strings"),
        (hook("a", "https://hooks.example.test/in"), "allow_remote = true"),
        (hook("a", "http://10.0.0.5/in", auth_env="T"), "allow_remote = true"),
        (
            hook("a", "http://hooks.example.test/in", allow_remote=True, auth_env="T"),
            "must be https://",
        ),
        (hook("a", "https://hooks.example.test/in", allow_remote=True), "needs auth_env"),
    ],
)
def test_an_unusable_entry_is_refused(text: str, match: str) -> None:
    with pytest.raises(ConfigError, match=match):
        parse_config(text)


def test_a_refused_url_or_secret_is_never_repeated_in_the_error() -> None:
    with pytest.raises(ConfigError) as url_error:
        parse_config(hook("a", f"http://user:{CREDENTIAL}@127.0.0.1/x"))
    with pytest.raises(ConfigError) as env_error:
        parse_config(hook("a", auth_env=f"{CREDENTIAL} oops"))
    assert CREDENTIAL not in str(url_error.value)
    assert CREDENTIAL not in str(env_error.value)


# --- the document's pieces ------------------------------------------------------------------------

FULL_ROW: dict[str, object] = {
    **dict.fromkeys(webhooks.PLAIN_FIELDS, None),
    "kind": "background",
    "id": "0a0a0a0a",
    "session_id": SID,
    "ref": "0a0a0a0a",
    "state": "idle",
    "agents": 0,
    "rc": "connected",
    "managed": True,
    "worktree": False,
    "name": "demo",
    "cwd": "/home/user/project",
    "repo": "project",
    "account": "sub1",
    "chosen_by": "pool:spare+usage",
    "where": "tmux:agents",
    "crew": {
        "parent": "00000000-0000-4000-8000-00000000000f",
        "parent_name": "lead",
        "depth": 1,
        "independent": False,
        "children": 2,
        "notes": "never sent",
    },
    "attached": [{"pid": 4242, "where": "tmux:main", "tty": "never sent"}],
    # What a listing row has and a document never does, and a field invented after this was written.
    "last": PROMPT,
    "escalation": "Bash command: deploy --prod",
    "status": "idle",
    "raw_state": "blocked",
    "future_field": "not on the list, so not sent",
}


def test_a_session_carries_only_the_listed_fields() -> None:
    view = webhooks.session_view(FULL_ROW, names=True)
    assert set(view) == ALLOWED
    assert view["crew"] == {
        "parent": "00000000-0000-4000-8000-00000000000f",
        "parent_name": "lead",
        "depth": 1,
        "independent": False,
        "children": 2,
    }
    assert view["attached"] == [{"pid": 4242, "where": "tmux:main"}]
    text = json.dumps(view)
    for unsent in (PROMPT, "deploy --prod", "never sent", "not on the list", "raw_state"):
        assert unsent not in text


def test_without_names_nothing_that_names_something_is_left() -> None:
    view = webhooks.session_view(FULL_ROW, names=False)
    assert set(view) == {*webhooks.PLAIN_FIELDS, "crew", "attached"}
    assert view["crew"] == {
        "parent": "00000000-0000-4000-8000-00000000000f",
        "depth": 1,
        "independent": False,
        "children": 2,
    }
    assert view["attached"] == [{"pid": 4242}]
    text = json.dumps(view)
    for name in ("demo", "/home/user/project", "sub1", "pool:spare", "tmux:", "lead"):
        assert name not in text


def test_attached_unknown_stays_null_and_absent_stays_absent() -> None:
    assert webhooks.session_view({"attached": None}, names=True) == {"attached": None}
    assert webhooks.session_view({"id": "x"}, names=True) == {"id": "x"}


def test_diff_names_new_states_new_sessions_and_gone_ones() -> None:
    before = {"a": ("a1", "idle"), "b": ("b1", "busy"), "c": ("c1", "idle")}
    after = {"a": ("a1", "waiting"), "b": ("b1", "busy"), "d": ("d1", "starting")}
    assert webhooks.diff(before, after) == [
        Change("a", "a1", "idle", "waiting"),
        Change("d", "d1", None, "starting"),
        Change("c", "c1", "idle", None),
    ]


def test_fold_keeps_the_first_state_and_the_last_and_drops_a_round_trip() -> None:
    older = (Change("a", "a1", "idle", "busy"), Change("b", "b1", "idle", "busy"))
    newer = (
        Change("a", "a1", "busy", "waiting"),
        Change("b", "b1", "busy", "idle"),
        Change("c", "c1", None, "starting"),
    )
    assert webhooks.fold(older, newer) == (
        Change("a", "a1", "idle", "waiting"),
        Change("c", "c1", None, "starting"),
    )


@pytest.mark.parametrize(
    ("status", "ok", "retry"),
    [
        (200, True, False),
        (204, True, False),
        (302, False, False),
        (400, False, False),
        (401, False, False),
        (404, False, False),
        (408, False, True),
        (429, False, True),
        (500, False, True),
        (503, False, True),
    ],
)
def test_a_status_is_all_that_is_read_of_a_response(status: int, *, ok: bool, retry: bool) -> None:
    outcome = webhooks.judge(status)
    assert (outcome.ok, outcome.retry, outcome.status) == (ok, retry, status)
    assert outcome.ok or f"HTTP {status}" in outcome.reason


# --- doubles --------------------------------------------------------------------------------------


@dataclass
class Sent:
    target: str
    document: dict[str, object]
    headers: dict[str, str]
    raw: str


@dataclass
class FakeSend:
    """A sender that records each attempt and answers from a script (then 204)."""

    script: dict[str, list[Outcome | Exception]] = field(default_factory=dict)
    gates: dict[str, threading.Event] = field(default_factory=dict)
    sent: list[Sent] = field(default_factory=list)
    entered: threading.Event = field(default_factory=threading.Event)

    def __call__(self, target: Webhook, body: bytes, headers: Mapping[str, str]) -> Outcome:
        text = body.decode("utf-8")
        self.sent.append(Sent(target.name, json.loads(text), dict(headers), text))
        self.entered.set()
        gate = self.gates.get(target.name)
        if gate is not None:
            gate.wait(20)
        answers = self.script.get(target.name)
        answer = answers.pop(0) if answers else OK
        if isinstance(answer, Exception):
            raise answer
        return answer

    def to(self, name: str) -> list[Sent]:
        return [sent for sent in self.sent if sent.target == name]


@dataclass
class Rig:
    """A Hub over the fake claude with a scripted sender, and what it logged."""

    ctx: core.Context
    fake: FakeClaude
    send: FakeSend
    hub: webhooks.Hub
    log: list[str]
    now: float = field(default_factory=time.time)

    def agents(self, *records: dict[str, object]) -> None:
        self.fake.agents(list(records))
        self.fake.agents(list(records), include_all=True)

    def tick(self, after: float = 0.0) -> None:
        """One supervisor pass's worth: the sessions it read, then the hub."""
        self.now += after
        self.hub.tick(core.read_sessions(self.ctx, include_all=True), self.now)

    def settle(self) -> None:
        assert self.hub.wait_idle(20), "deliveries did not finish"


class Build(Protocol):
    """Makes a Rig for a config of the given `[[webhook]]` entries."""

    def __call__(self, *entries: str, backoff: tuple[float, ...] = (0.01, 0.01)) -> Rig: ...


@pytest.fixture
def rig(home: Path, fake_claude: FakeClaude) -> Iterator[Build]:
    made: list[Rig] = []

    def build(*entries: str, backoff: tuple[float, ...] = (0.01, 0.01)) -> Rig:
        ctx = configured(home, fake_claude, *entries)
        send, log = FakeSend(), []
        hub = webhooks.Hub(
            ctx, log.append, send=send, backoff=backoff, env=lambda: {"HOOK_TOKEN": CREDENTIAL}
        )
        built = Rig(ctx, fake_claude, send, hub, log)
        built.agents(bg_record("demo"))
        made.append(built)
        return built

    yield build
    for built in made:
        for gate in built.send.gates.values():
            gate.set()
        built.hub.close()


@dataclass
class Receiver:
    """A real HTTP listener on 127.0.0.1: what it was sent, and how it answers."""

    status: int = 204
    location: str = ""
    hang: bool = False
    requests: list[tuple[str, dict[str, str], bytes]] = field(default_factory=list)
    release: threading.Event = field(default_factory=threading.Event)
    server: http.server.ThreadingHTTPServer | None = None

    def start(self) -> "Receiver":
        receiver = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                receiver.requests.append((self.path, dict(self.headers.items()), body))
                if receiver.hang:
                    receiver.release.wait(30)
                    return
                self.send_response(receiver.status)
                if receiver.location:
                    self.send_header("Location", receiver.location)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:  # ruff: ignore[builtin-argument-shadowing] the base class's own parameter name
                del format, args

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    @property
    def port(self) -> int:
        assert self.server is not None
        return self.server.server_address[1]

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/hooks/sessions?source=ccs"

    def stop(self) -> None:
        self.release.set()
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()


@pytest.fixture
def receiver() -> Iterator[Receiver]:
    made = Receiver().start()
    yield made
    made.stop()


def closed_port() -> int:
    """A loopback port nothing listens on: a connection to it is refused."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def target(url: str, **extra: object) -> Webhook:
    (found,) = parsed(hook("board", url, **extra))
    return found


# --- no targets -----------------------------------------------------------------------------------


def test_with_no_targets_the_supervisor_builds_no_hub_and_opens_no_socket(
    home: Path, fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = configured(home, fake_claude)
    fake_claude.agents([bg_record("demo")])
    fake_claude.agents([bg_record("demo")], include_all=True)

    def refuse(*args: object, **kwargs: object) -> None:
        pytest.fail(f"webhook code ran with no [[webhook]] entry: {args} {kwargs}")

    monkeypatch.setattr(webhooks, "Hub", refuse)
    monkeypatch.setattr(webhooks, "post", refuse)
    monkeypatch.setattr(webhooks, "collect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    before = {thread.name for thread in threading.enumerate()}
    assert supervise.run(ctx, once=True, online=lambda: True) == 0
    assert not webhooks.state_file(ctx.paths.state_dir).exists()
    assert "webhook" not in (ctx.paths.log_dir / "supervise.log").read_text()
    started = {thread.name for thread in threading.enumerate()} - before
    assert not [name for name in started if name.startswith("webhook-")]


def test_a_supervisor_without_a_hub_ticks_as_before(home: Path, fake_claude: FakeClaude) -> None:
    ctx = configured(home, fake_claude)
    fake_claude.agents([], include_all=True)
    sup = supervise.Supervisor(ctx, online=lambda: True)
    assert sup.hooks is None
    assert sup.tick() == {}
    state = json.loads((ctx.paths.log_dir / "supervise-state.json").read_text())
    assert set(state) == {"at", "decisions", "memory", "waiting", "tmux"}


# --- the document, from a real listing ------------------------------------------------------------


def test_one_target_gets_a_listing_that_fits_the_schema(rig: Build) -> None:
    built = rig(hook("board"))
    built.tick()
    built.settle()
    (sent,) = built.send.sent
    document = sent.document
    Draft202012Validator.check_schema(webhooks.PAYLOAD_SCHEMA)
    Draft202012Validator(
        webhooks.PAYLOAD_SCHEMA, format_checker=Draft202012Validator.FORMAT_CHECKER
    ).validate(document)
    assert document["schema"] == "agent-sessions.webhook"
    assert document["version"] == 1
    assert document["event"] == "listing"
    assert document["target"] == "board"
    assert document["complete"] is True
    assert document["names"] is True
    assert document["changes"] == []
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", str(document["generated_at"]))
    (session,) = document["sessions"]  # pyrefly: ignore[not-iterable] the document's own list
    assert set(session) <= ALLOWED
    assert (session["name"], session["state"], session["session_id"]) == ("demo", "idle", SID)
    assert session["cwd"] == "/home/user/project"
    assert sent.headers["Content-Type"] == "application/json"
    assert sent.headers["X-Agent-Sessions-Event"] == "listing"
    assert sent.headers["X-Agent-Sessions-Delivery"] == document["delivery"]
    assert sent.headers["User-Agent"].startswith("agent-sessions-webhook/")
    assert "Authorization" not in sent.headers


def test_the_document_is_the_listing_minus_what_is_not_on_the_list(rig: Build) -> None:
    built = rig(hook("board"))
    land(built.ctx, SID, PROMPT)
    listing = core.list_sessions(built.ctx).as_dict()
    (row,) = listing["sessions"]  # pyrefly: ignore[not-iterable] the listing's own list
    built.tick()
    built.settle()
    (sent,) = built.send.sent
    (session,) = sent.document["sessions"]  # pyrefly: ignore[not-iterable] the document's own list
    assert "PROMPT-TEXT-SENTINEL" not in sent.raw
    assert set(row) - set(session) == {"last", "status", "raw_state"}
    timeless = [key for key in session if not key.endswith("_s")]  # ages move between readings
    assert {key: row[key] for key in timeless} == {key: session[key] for key in timeless}


def test_include_names_false_leaves_out_every_name(rig: Build) -> None:
    built = rig(hook("board", include_names=False))
    built.tick()
    built.settle()
    (sent,) = built.send.sent
    Draft202012Validator(webhooks.PAYLOAD_SCHEMA).validate(sent.document)
    assert sent.document["names"] is False
    assert "sources" not in sent.document
    (session,) = sent.document["sessions"]  # pyrefly: ignore[not-iterable] the document's own list
    assert not set(session) & set(webhooks.NAME_FIELDS)
    assert session["session_id"] == SID
    for name in ("demo", "/home/user/project", "project"):
        assert name not in sent.raw


def test_nothing_of_the_environment_or_the_config_is_in_a_document(
    rig: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WEBHOOK_TEST_MARKER", "ENV-VALUE-SENTINEL")
    built = rig(hook("board", auth_env="HOOK_TOKEN"))
    built.tick()
    built.settle()
    (sent,) = built.send.sent
    assert sent.headers["Authorization"] == f"Bearer {CREDENTIAL}"
    for unsent in (
        CREDENTIAL,
        "ENV-VALUE-SENTINEL",
        "HOOK_TOKEN",
        DEAD_URL,
        str(built.ctx.paths.home),
    ):
        assert unsent not in sent.raw


# --- which target gets what, and when -------------------------------------------------------------


def test_several_targets_each_get_only_the_events_they_asked_for(rig: Build) -> None:
    built = rig(
        hook("lists"),
        hook("moves", events=["changes"]),
        hook("both", events=["listing", "changes"]),
    )
    built.tick()
    built.settle()
    assert [s.document["event"] for s in built.send.to("lists")] == ["listing"]
    assert [s.document["event"] for s in built.send.to("both")] == ["listing"]
    assert built.send.to("moves") == []

    built.agents(bg_record("demo", **BUSY))
    built.tick(after=15)  # no listing is due: only the change goes out, early
    built.settle()
    change = [{"session_id": SID, "ref": ID, "from": "idle", "to": "busy"}]
    assert len(built.send.to("lists")) == 1
    assert [(s.document["event"], s.document["changes"]) for s in built.send.to("moves")] == [
        ("change", change)
    ]
    assert built.send.to("both")[-1].document["event"] == "change"
    assert built.send.to("both")[-1].document["changes"] == change
    (session,) = built.send.to("moves")[0].document["sessions"]  # pyrefly: ignore[not-iterable] the document's own list
    assert session["state"] == "busy"  # a change is the whole listing too

    built.tick(after=50)  # past the interval: the listing again, to those who take it
    built.settle()
    assert [s.document["event"] for s in built.send.to("lists")] == ["listing", "listing"]
    assert [s.document["event"] for s in built.send.to("both")] == ["listing", "change", "listing"]
    assert len(built.send.to("moves")) == 1
    assert built.send.to("lists")[-1].document["changes"] == []


def test_a_target_that_only_takes_changes_hears_the_first_one(rig: Build) -> None:
    built = rig(hook("moves", events=["changes"]))
    built.tick()
    built.agents(bg_record("demo", **WAITING))
    built.tick(after=15)
    built.settle()
    (sent,) = built.send.sent
    assert sent.document["changes"] == [
        {"session_id": SID, "ref": ID, "from": "idle", "to": "waiting"}
    ]


def test_a_session_that_appears_or_goes_is_a_change(rig: Build) -> None:
    built = rig(hook("moves", events=["changes"]))
    other = bg_record("second", id="0b0b0b0b", sessionId="00000000-0000-4000-8000-00000000000b")
    built.tick()
    built.agents(bg_record("demo"), other)
    built.tick(after=15)
    built.agents(other)
    built.tick(after=15)
    built.settle()
    assert [s.document["changes"] for s in built.send.sent][-1] in (
        [{"session_id": SID, "ref": ID, "from": "idle", "to": None}],
        # both changes in one document, when the second came before the first was sent
        [
            {
                "session_id": "00000000-0000-4000-8000-00000000000b",
                "ref": "0b0b0b0b",
                "from": None,
                "to": "idle",
            },
            {"session_id": SID, "ref": ID, "from": "idle", "to": None},
        ],
    )


def test_the_listing_is_only_read_when_something_is_due_or_moved(rig: Build) -> None:
    built = rig(hook("board", interval=120))
    reads: list[float] = []
    original = built.hub.collect

    def counting(ctx: core.Context, now: float) -> core.Listing:
        reads.append(now)
        return original(ctx, now)

    built.hub.collect = counting
    built.tick()
    built.tick(after=15)
    built.tick(after=15)
    built.agents(bg_record("demo", **BUSY))  # a change, but no target takes changes
    built.tick(after=15)
    assert len(reads) == 1
    built.tick(after=120)
    built.settle()
    assert len(reads) == 2
    assert len(built.send.sent) == 2


def test_a_clock_set_back_does_not_postpone_the_listing_for_ever(rig: Build) -> None:
    built = rig(hook("board", interval=60))
    built.tick()
    built.tick(after=-86400)  # the clock went back a day
    built.tick(after=61)
    built.settle()
    assert len(built.send.sent) == 2


def test_an_unreadable_source_is_incomplete_and_never_a_change(rig: Build) -> None:
    built = rig(hook("both", events=["listing", "changes"], interval=5))
    built.tick()
    real = built.hub.collect
    built.hub.collect = lambda ctx, now: core.Listing(
        rows=(), sources={"agents": "cannot read: timed out"}
    )
    built.tick(after=6)
    built.hub.collect = real
    built.tick(after=6)
    built.settle()
    documents = [s.document for s in built.send.sent]
    assert documents[-1]["complete"] is True
    assert all(d["changes"] == [] for d in documents)  # "nothing listed" was not "all stopped"
    assert (
        any(d["complete"] is False and d["sessions"] == [] for d in documents) or len(documents) < 3
    )  # the incomplete one may have been replaced before it was sent


# --- delivery: coalescing, retries, failures ------------------------------------------------------


def test_a_newer_document_replaces_an_undelivered_one(rig: Build) -> None:
    built = rig(hook("board", events=["listing", "changes"]))
    gate = built.send.gates["board"] = threading.Event()
    built.tick()
    assert built.send.entered.wait(20)  # the first document is on its way and stuck
    built.agents(bg_record("demo", **BUSY))
    built.tick(after=15)
    built.agents(bg_record("demo", **WAITING))
    built.tick(after=15)
    built.agents(bg_record("demo", **BUSY))
    built.tick(after=15)
    assert len(built.send.sent) == 1  # three documents were made meanwhile; none queued behind
    gate.set()
    built.settle()
    first, second = built.send.sent  # one slot: the three became one
    assert first.document["changes"] == []
    assert second.document["event"] == "change"
    assert second.document["changes"] == [
        {"session_id": SID, "ref": ID, "from": "idle", "to": "busy"}
    ]
    (session,) = second.document["sessions"]  # pyrefly: ignore[not-iterable] the document's own list
    assert session["state"] == "busy"  # the newest listing, not the oldest undelivered one
    assert str(first.document["generated_at"]) <= str(second.document["generated_at"])


def test_a_listing_replaced_by_a_change_is_still_a_listing() -> None:
    snap = webhooks.Snapshot(1.0, (), {})
    older = webhooks.Item("listing", snap, (Change("a", "a1", "idle", "busy"),))
    newer = webhooks.Item("change", snap, (Change("a", "a1", "busy", "waiting"),))
    merged = newer.over(older)
    assert (merged.event, merged.delivery) == ("listing", newer.delivery)
    assert merged.changes == (Change("a", "a1", "idle", "waiting"),)


def test_a_failing_target_is_retried_a_bounded_number_of_times_then_dropped(
    rig: Build,
) -> None:
    built = rig(hook("board", auth_env="HOOK_TOKEN"), backoff=(0.01, 0.01))
    built.send.script["board"] = [webhooks.judge(503)] * 3
    built.tick()
    built.settle()
    assert len(built.send.sent) == 3  # one try and two retries: the backoff's length, no more
    assert len({s.document["delivery"] for s in built.send.sent}) == 1  # a retry is the same one
    assert built.log == ["webhook board (http://127.0.0.1:9): not delivered: HTTP 503 (1 in a row)"]
    (row,) = webhooks.status(built.ctx)
    assert (row["failures"], row["delivered"], row["last_error"]) == (3, 0, "HTTP 503")
    assert row["last_success"] is None
    assert row["last_failure"] is not None

    built.tick(after=61)  # the next listing is a new document, tried afresh
    built.settle()
    assert len(built.send.sent) == 4
    assert built.send.sent[-1].document["delivery"] != built.send.sent[0].document["delivery"]
    assert built.log[-1] == "webhook board (http://127.0.0.1:9): delivering again"
    (row,) = webhooks.status(built.ctx)
    assert (row["failures"], row["delivered"]) == (0, 1)
    assert row["last_success"] is not None


def test_a_target_that_stays_down_is_logged_once_not_every_time(rig: Build) -> None:
    built = rig(hook("board", interval=5), backoff=())
    built.send.script["board"] = [Outcome(ok=False, reason="connection refused", retry=True)] * 4
    for _ in range(4):
        built.tick(after=6)
        built.settle()
    assert len(built.send.sent) == 4
    assert len(built.log) == 1
    built.send.script["board"] = [webhooks.judge(500)]
    built.tick(after=6)
    built.settle()
    assert len(built.log) == 2  # a different reason is news
    assert built.log[-1].endswith("not delivered: HTTP 500 (5 in a row)")


def test_a_refusal_that_a_retry_cannot_fix_is_not_retried(rig: Build) -> None:
    built = rig(hook("board"))
    built.send.script["board"] = [webhooks.judge(400)]
    built.tick()
    built.settle()
    assert len(built.send.sent) == 1


def test_a_retry_sends_the_newest_document(rig: Build) -> None:
    built = rig(hook("board", events=["listing", "changes"]), backoff=(0.3,))
    built.send.script["board"] = [webhooks.judge(500)]
    built.tick()
    assert built.send.entered.wait(20)
    built.agents(bg_record("demo", **BUSY))
    built.tick(after=15)  # arrives while the first document waits for its retry
    built.settle()
    assert len(built.send.sent) == 2  # the retry carried the newer document; nothing was left over
    (session,) = built.send.sent[-1].document["sessions"]  # pyrefly: ignore[not-iterable] the document's own list
    assert session["state"] == "busy"
    assert built.send.sent[-1].document["changes"] == [
        {"session_id": SID, "ref": ID, "from": "idle", "to": "busy"}
    ]


def test_a_slow_target_delays_neither_the_tick_nor_the_other_targets(rig: Build) -> None:
    built = rig(hook("slow"), hook("quick"))
    built.send.gates["slow"] = threading.Event()
    started = time.monotonic()
    built.tick()
    for _ in range(200):
        if built.send.to("quick") and built.send.to("slow"):
            break
        time.sleep(0.02)
    assert len(built.send.to("quick")) == 1  # delivered while `slow` still hangs
    assert time.monotonic() - started < 15
    assert built.hub.wait_idle(0.05) is False  # `slow` is still being waited on, off this thread
    built.tick(after=61)
    built.tick(after=61)
    assert len(built.send.to("slow")) == 1  # and holds one document meanwhile, not a queue
    built.send.gates["slow"].set()
    built.settle()
    assert len(built.send.to("slow")) == 2


def test_a_sender_that_raises_costs_one_document_not_the_worker(rig: Build) -> None:
    built = rig(hook("board", interval=5))
    built.send.script["board"] = [RuntimeError(f"boom {CREDENTIAL}")]
    built.tick()
    built.settle()
    built.tick(after=6)
    built.settle()
    assert len(built.send.sent) == 2
    assert built.log[0].endswith("not delivered: internal error (RuntimeError) (1 in a row)")
    assert CREDENTIAL not in "\n".join(built.log)


def test_a_record_that_cannot_be_written_does_not_stop_a_delivery(
    rig: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = rig(hook("board"))

    def full(path: Path, health: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(webhooks, "write_health", full)
    built.tick()
    built.settle()
    assert len(built.send.sent) == 1
    assert built.log == []


# --- secrets --------------------------------------------------------------------------------------


def test_the_secret_reaches_the_target_and_nothing_else(rig: Build) -> None:
    built = rig(hook("board", auth_env="HOOK_TOKEN"), backoff=(0.01,))
    built.send.script["board"] = [webhooks.judge(500), webhooks.judge(401)]
    built.tick()
    built.settle()
    assert all(s.headers["Authorization"] == f"Bearer {CREDENTIAL}" for s in built.send.sent)
    on_disk = webhooks.state_file(built.ctx.paths.state_dir).read_text()
    for text in ("\n".join(built.log), on_disk, *(s.raw for s in built.send.sent)):
        assert CREDENTIAL not in text
    assert "demo" not in "\n".join(built.log)  # nor anything of the document
    assert "/hook" not in "\n".join(built.log)  # nor the URL's path, where a key could sit


def test_an_unset_variable_sends_nothing_at_all(rig: Build) -> None:
    built = rig(hook("board", auth_env="NOT_SET_ANYWHERE"))
    built.tick()
    built.settle()
    assert built.send.sent == []  # never unauthenticated when the entry asked for a secret
    (line,) = built.log
    assert line == (
        "webhook board (http://127.0.0.1:9): not delivered: authentication: "
        "environment variable NOT_SET_ANYWHERE is not set (1 in a row)"
    )


def test_a_refused_secret_is_read_again_for_the_next_document(rig: Build) -> None:
    built = rig(hook("board", auth_env="HOOK_TOKEN", interval=5))
    tokens = iter(["old-token", "new-token"])
    reads: list[str] = []

    def env() -> dict[str, str]:
        reads.append(next(tokens))
        return {"HOOK_TOKEN": reads[-1]}

    built.hub.env = env
    built.send.script["board"] = [webhooks.judge(403)]
    built.tick()
    built.settle()
    built.tick(after=6)
    built.settle()
    built.tick(after=6)
    built.settle()
    assert [s.headers["Authorization"] for s in built.send.sent] == [
        "Bearer old-token",
        "Bearer new-token",
        "Bearer new-token",  # kept in memory while it works: the source is not read each time
    ]
    assert reads == ["old-token", "new-token"]


def script(tmp_path: Path, body: str) -> list[str]:
    path = tmp_path / "print-token.py"
    path.write_text(body, encoding="utf-8")
    return [sys.executable, str(path)]


def test_auth_command_prints_the_secret(tmp_path: Path) -> None:
    command = script(tmp_path, f"print('{CREDENTIAL}')\n")
    found = target(DEAD_URL, auth_command=command)
    assert webhooks.read_secret(found, {}) == CREDENTIAL
    assert webhooks.read_secret(target(DEAD_URL), {"HOOK_TOKEN": CREDENTIAL}) == ""


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (
            f"import sys\nprint('{CREDENTIAL}', file=sys.stderr)\nsys.exit(3)\n",
            "auth_command exited 3",
        ),
        ("pass\n", "auth_command printed nothing"),
        (f"print('{CREDENTIAL} two words')\n", "not one word of printable ASCII"),
        (f"print('{CREDENTIAL}\\\\r\\\\nX-Injected: 1')\n", "not one word of printable ASCII"),
        ("import time\ntime.sleep(30)\n", "did not answer within"),
    ],
)
def test_a_failing_auth_command_says_why_without_its_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str, reason: str
) -> None:
    monkeypatch.setattr(webhooks, "AUTH_TIMEOUT", 0.5)
    found = target(DEAD_URL, auth_command=script(tmp_path, body))
    with pytest.raises(webhooks.AuthError, match=reason) as raised:
        webhooks.read_secret(found, {})
    assert CREDENTIAL not in str(raised.value)


def test_an_auth_command_that_is_not_there_says_so(tmp_path: Path) -> None:
    found = target(DEAD_URL, auth_command=[str(tmp_path / "missing-tool"), CREDENTIAL])
    with pytest.raises(webhooks.AuthError, match="could not run") as raised:
        webhooks.read_secret(found, {})
    assert CREDENTIAL not in str(raised.value)


def test_a_secret_that_could_not_be_a_header_is_refused() -> None:
    found = target(DEAD_URL, auth_env="HOOK_TOKEN")
    for bad in ("two words", "line\nbreak", "t\u00f6ken", "x" * 5000):
        with pytest.raises(webhooks.AuthError, match="not one word"):
            webhooks.read_secret(found, {"HOOK_TOKEN": bad})
    assert webhooks.read_secret(found, {"HOOK_TOKEN": f"  {CREDENTIAL}\n"}) == CREDENTIAL


# --- a real listener on loopback ------------------------------------------------------------------


def item() -> webhooks.Item:
    row = webhooks.session_view(FULL_ROW, names=True)
    return webhooks.Item("listing", webhooks.Snapshot(1_800_000_000.0, (row,), {"agents": "ok"}))


def send(found: Webhook, token: str = "") -> Outcome:
    one = item()
    body = json.dumps(webhooks.render(found, one)).encode()
    return webhooks.post(found, body, webhooks.headers_for(one, token))


def test_post_delivers_to_a_listener(receiver: Receiver) -> None:
    outcome = send(target(receiver.url), CREDENTIAL)
    assert outcome == Outcome(ok=True, status=204)
    ((path, headers, body),) = receiver.requests
    assert path == "/hooks/sessions?source=ccs"
    assert headers["Authorization"] == f"Bearer {CREDENTIAL}"
    assert headers["Host"] == f"127.0.0.1:{receiver.port}"
    document = json.loads(body)
    Draft202012Validator(webhooks.PAYLOAD_SCHEMA).validate(document)
    assert document["generated_at"] == "2027-01-15T08:00:00Z"


def test_post_through_localhost_checks_it_is_this_machine(
    receiver: Receiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    by_name = target(f"http://localhost:{receiver.port}/h")
    assert send(by_name).ok
    stream = socket.SOCK_STREAM
    elsewhere = [(socket.AF_INET, stream, 6, "", ("192.0.2.7", receiver.port))]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: elsewhere)
    outcome = send(by_name)
    assert outcome == Outcome(ok=False, reason="localhost does not resolve to a loopback address")
    assert len(receiver.requests) == 1


def test_a_name_that_does_not_resolve_is_a_failure_to_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unknown(*args: object, **kwargs: object) -> None:
        raise socket.gaierror(8, "nodename nor servname provided")

    monkeypatch.setattr(socket, "getaddrinfo", unknown)
    remote = target("https://hooks.example.test/in", allow_remote=True, auth_env="T")
    assert send(remote) == Outcome(ok=False, reason="the host name does not resolve", retry=True)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [])
    assert send(remote).ok is False


def test_a_refusing_target_is_a_failure_to_retry() -> None:
    outcome = send(target(f"http://127.0.0.1:{closed_port()}/h"))
    assert outcome == Outcome(ok=False, reason="connection refused", retry=True)


def test_a_target_that_cannot_be_reached_says_how(monkeypatch: pytest.MonkeyPatch) -> None:
    def slow(*args: object, **kwargs: object) -> None:
        raise TimeoutError

    def unreachable(*args: object, **kwargs: object) -> None:
        raise OSError(65, "No route to host")

    found = target("http://127.0.0.1:8787/h", timeout=2)
    monkeypatch.setattr(socket, "create_connection", slow)
    assert send(found) == Outcome(ok=False, reason="no connection within 2s", retry=True)
    monkeypatch.setattr(socket, "create_connection", unreachable)
    assert send(found) == Outcome(ok=False, reason="cannot connect (OSError)", retry=True)


def test_a_hanging_target_is_given_up_on_within_the_timeout(receiver: Receiver) -> None:
    receiver.hang = True
    started = time.monotonic()
    outcome = send(target(receiver.url, timeout=1))
    assert outcome == Outcome(ok=False, reason="no answer within 1s", retry=True)
    assert time.monotonic() - started < 10


def test_a_target_that_trickles_its_answer_is_cut_at_the_deadline() -> None:
    """Each byte arrives inside the socket's own timeout; only the deadline ends it."""
    listener = socket.create_server(("127.0.0.1", 0))
    stop = threading.Event()

    def trickle() -> None:
        connection, _ = listener.accept()
        with connection:
            connection.recv(65536)
            for byte in b"HTTP/1.1 200 OK\r\n" * 40:
                if stop.is_set():
                    return
                try:
                    connection.send(bytes([byte]))
                except OSError:
                    return
                time.sleep(0.4)

    thread = threading.Thread(target=trickle, daemon=True)
    thread.start()
    started = time.monotonic()
    try:
        outcome = send(target(f"http://127.0.0.1:{listener.getsockname()[1]}/h", timeout=1))
    finally:
        stop.set()
        thread.join(5)
        listener.close()
    assert outcome.ok is False
    assert outcome.reason in {"no answer within 1s", "the connection broke"}
    assert time.monotonic() - started < 10


def test_a_failing_target_reports_its_status_only(receiver: Receiver) -> None:
    receiver.status = 503
    assert send(target(receiver.url)) == Outcome(
        ok=False, status=503, reason="HTTP 503", retry=True
    )


def test_a_redirect_is_never_followed(receiver: Receiver) -> None:
    elsewhere = Receiver().start()
    try:
        receiver.status, receiver.location = 307, elsewhere.url
        outcome = send(target(receiver.url), CREDENTIAL)
        assert outcome == Outcome(
            ok=False, status=307, reason="HTTP 307 (a redirect is never followed)"
        )
        assert len(receiver.requests) == 1
        assert elsewhere.requests == []  # neither the document nor the secret went anywhere else
    finally:
        elsewhere.stop()


def test_a_proxy_in_the_environment_is_not_used(
    receiver: Receiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    proxy = Receiver().start()
    try:
        for name in ("http_proxy", "HTTP_PROXY", "https_proxy", "ALL_PROXY"):
            monkeypatch.setenv(name, f"http://127.0.0.1:{proxy.port}")
        monkeypatch.delenv("no_proxy", raising=False)
        monkeypatch.delenv("NO_PROXY", raising=False)
        assert send(target(receiver.url)).ok
        assert proxy.requests == []
    finally:
        proxy.stop()


def test_https_to_a_listener_that_is_not_tls_fails_cleanly(receiver: Receiver) -> None:
    outcome = send(target(f"https://127.0.0.1:{receiver.port}/h", timeout=2))
    assert outcome.ok is False
    assert outcome.retry is True
    assert outcome.reason.startswith(("TLS failed (", "no answer", "the connection broke"))


# --- the supervisor -------------------------------------------------------------------------------


def test_supervise_once_delivers_to_a_listener_and_records_it(
    home: Path, fake_claude: FakeClaude, receiver: Receiver
) -> None:
    ctx = configured(home, fake_claude, hook("board", receiver.url))
    fake_claude.agents([bg_record("demo")])
    fake_claude.agents([bg_record("demo")], include_all=True)
    assert supervise.run(ctx, once=True, online=lambda: True) == 0
    ((_, _, body),) = receiver.requests
    document = json.loads(body)
    Draft202012Validator(webhooks.PAYLOAD_SCHEMA).validate(document)
    assert [s["name"] for s in document["sessions"]] == ["demo"]
    log = (ctx.paths.log_dir / "supervise.log").read_text()
    assert (
        f"webhooks: posting the session listing to board (http://127.0.0.1:{receiver.port})" in log
    )
    assert "/hooks/sessions" not in log
    (row,) = webhooks.status(ctx)
    assert (row["delivered"], row["failures"], row["last_failure"]) == (1, 0, None)


def test_a_dead_target_never_ends_or_holds_up_a_tick(home: Path, fake_claude: FakeClaude) -> None:
    ctx = configured(home, fake_claude, hook("board", f"http://127.0.0.1:{closed_port()}/h"))
    fake_claude.agents([bg_record("demo")])
    fake_claude.agents([bg_record("demo")], include_all=True)
    sup = supervise.Supervisor(ctx, online=lambda: True)
    sup.hooks = webhooks.Hub(ctx, sup.log, backoff=(0.01,))
    try:
        assert sup.tick() == {}
        assert sup.hooks.wait_idle(20)
        assert sup.tick() == {}
    finally:
        sup.hooks.close()
    log = (ctx.paths.log_dir / "supervise.log").read_text()
    assert log.count("not delivered: connection refused") == 1
    assert "demo" not in log


@pytest.mark.parametrize(
    ("error", "line"),
    [
        (CcError("cannot read every account's sessions"), "webhooks: cannot read every account"),
        (RuntimeError(f"a bug holding {CREDENTIAL}"), "webhooks: RuntimeError"),
    ],
)
def test_a_listing_that_cannot_be_made_is_logged_once_and_the_tick_goes_on(
    home: Path, fake_claude: FakeClaude, error: Exception, line: str
) -> None:
    ctx = configured(home, fake_claude, hook("board"))
    fake_claude.agents([], include_all=True)

    def broken(ctx: core.Context, now: float) -> core.Listing:
        raise error

    sup = supervise.Supervisor(ctx, online=lambda: True)
    sup.hooks = webhooks.Hub(ctx, sup.log, send=FakeSend(), collect=broken)
    assert sup.tick() == {}
    assert sup.tick() == {}
    log = (ctx.paths.log_dir / "supervise.log").read_text()
    assert log.count(line) == 1
    assert CREDENTIAL not in log
    sup.hooks.collect = webhooks.collect
    assert sup.tick() == {}
    assert sup.hooks.wait_idle(20)
    sup.hooks.collect = broken
    assert sup.tick(time.time() + 120) == {}
    assert (ctx.paths.log_dir / "supervise.log").read_text().count(line) == 2  # told again after
    sup.hooks.close()


# --- each target's record -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text", ["", "not json", "[]", '{"board": 3}', '{"board": {"failures": -1}}']
)
def test_an_unreadable_record_is_no_record(tmp_path: Path, text: str) -> None:
    path = tmp_path / "webhooks.json"
    path.write_text(text)
    found = webhooks.read_health(path)
    assert found in ({}, {"board": webhooks.Health()})
    assert webhooks.read_health(tmp_path / "missing.json") == {}


def test_a_restarted_supervisor_keeps_each_targets_record(rig: Build) -> None:
    built = rig(hook("board"))
    built.tick()
    built.settle()
    again = webhooks.Hub(built.ctx, built.log.append, send=built.send)
    try:
        again.tick([], built.now + 61)
        assert again.wait_idle(20)
    finally:
        again.close()
    (row,) = webhooks.status(built.ctx)
    assert row["delivered"] == 2


# --- the commands ---------------------------------------------------------------------------------


def write_config(home: Path, *entries: str) -> None:
    config_path(home).parent.mkdir(parents=True, exist_ok=True)
    config_path(home).write_text("".join(entries))


def test_webhook_is_a_registered_command() -> None:
    assert "webhook" in cli.COMMANDS


def test_webhook_test_delivers_once_and_reports(
    home: Path, fake_claude: FakeClaude, receiver: Receiver
) -> None:
    write_config(home, hook("board", receiver.url, include_names=False))
    fake_claude.agents([bg_record("demo")])
    result = runner.invoke(cli.app, ["webhook", "test", "board"])
    assert result.exit_code == 0, result.output
    assert re.fullmatch(
        rf"board \(http://127\.0\.0\.1:{receiver.port}\): delivered \(HTTP 204\) in \d+\.\d\ds\n",
        result.output,
    )
    ((_, headers, body),) = receiver.requests
    document = json.loads(body)
    Draft202012Validator(webhooks.PAYLOAD_SCHEMA).validate(document)
    assert (document["event"], document["names"]) == ("test", False)
    assert headers["X-Agent-Sessions-Event"] == "test"
    assert b"demo" not in body
    assert not webhooks.state_file(core.Context.load(home).paths.state_dir).exists()


def test_webhook_test_says_why_it_failed_and_exits_1(home: Path, fake_claude: FakeClaude) -> None:
    write_config(home, hook("board", f"http://127.0.0.1:{closed_port()}/h?key=in-the-url"))
    fake_claude.agents([bg_record("demo")])
    result = runner.invoke(cli.app, ["webhook", "test", "board"])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert re.fullmatch(
        r"board \(http://127\.0\.0\.1:\d+\): not delivered: connection refused\n", result.stderr
    )


def test_webhook_test_print_shows_the_document_and_sends_nothing(
    home: Path, fake_claude: FakeClaude, receiver: Receiver
) -> None:
    write_config(home, hook("board", receiver.url))
    fake_claude.agents([bg_record("demo")])
    result = runner.invoke(cli.app, ["webhook", "test", "board", "--print"])
    assert result.exit_code == 0, result.output
    document = json.loads(result.stdout)
    Draft202012Validator(webhooks.PAYLOAD_SCHEMA).validate(document)
    assert document["event"] == "test"
    assert receiver.requests == []


def test_webhook_test_refuses_a_name_that_is_not_configured(
    home: Path, fake_claude: FakeClaude
) -> None:
    write_config(home, hook("board"))
    result = runner.invoke(cli.app, ["webhook", "test", "elsewhere"])
    assert result.exit_code == 1
    assert result.stderr == "error: no webhook named 'elsewhere' (known: board)\n"
    write_config(home)
    none = runner.invoke(cli.app, ["webhook", "test", "board"])
    assert none.stderr == "error: no webhook named 'board' (known: none configured)\n"


def test_webhook_status_shows_each_targets_last_success_and_failure(
    home: Path, fake_claude: FakeClaude, receiver: Receiver
) -> None:
    empty = runner.invoke(cli.app, ["webhook", "status"])
    assert empty.output == "no webhooks configured ([[webhook]] in the config file)\n"
    dead = f"http://127.0.0.1:{closed_port()}/h"
    write_config(home, hook("board", receiver.url), hook("gone", dead, timeout=1), hook("unused"))
    fake_claude.agents([bg_record("demo")])
    fake_claude.agents([bg_record("demo")], include_all=True)
    ctx = core.Context.load(home, tmux_dir=fake_claude.tools.tmux_dir)
    hub = webhooks.Hub(ctx, lambda line: None, backoff=())
    hub._workers.pop("unused")  # never offered a document: a target with no record yet
    hub._workers["unused"] = webhooks.Worker(ctx.config.webhooks[2], hub)
    try:
        snapshot = webhooks.Snapshot.of(core.list_sessions(ctx), time.time())
        hub._workers["board"].offer(webhooks.Item("listing", snapshot))
        hub._workers["gone"].offer(webhooks.Item("listing", snapshot))
        assert hub.wait_idle(20)
    finally:
        hub.close()
    rows = json.loads(runner.invoke(cli.app, ["webhook", "status", "--json"]).stdout)
    by_name = {row["name"]: row for row in rows}
    assert list(by_name) == ["board", "gone", "unused"]
    assert by_name["board"]["last_success"]
    assert by_name["board"]["last_failure"] is None
    assert by_name["gone"]["last_success"] is None
    assert by_name["gone"]["last_error"] == "connection refused"
    assert by_name["unused"]["delivered"] == 0
    assert by_name["board"]["target"] == f"http://127.0.0.1:{receiver.port}"
    plain = runner.invoke(cli.app, ["webhook", "status"]).output.splitlines()
    assert plain[0].startswith(f"board  http://127.0.0.1:{receiver.port}  last success: 20")
    assert "last failure: never" in plain[0]
    assert plain[1].startswith("gone  ")
    assert "last success: never" in plain[1]
    assert plain[2] == "  last error: connection refused"
    assert "/hooks/sessions" not in "\n".join(plain)


def test_webhook_schema_prints_the_schema() -> None:
    result = runner.invoke(cli.app, ["webhook", "schema"])
    assert result.exit_code == 0
    assert json.loads(result.stdout) == webhooks.PAYLOAD_SCHEMA


# --- the docs say what the code does --------------------------------------------------------------


def docs_block(marker: str, language: str) -> str:
    """The fenced block that follows `<!-- marker -->` in usage.md."""
    text = DOCS.read_text(encoding="utf-8")
    found = re.search(rf"<!-- {marker} -->\n+```{language}\n(.*?)\n```", text, re.DOTALL)
    assert found is not None, f"usage.md has no {language} block after <!-- {marker} -->"
    return found.group(1)


def test_the_documented_schema_is_the_schema() -> None:
    assert json.loads(docs_block("webhook-schema", "json")) == webhooks.PAYLOAD_SCHEMA


def test_the_documented_example_config_is_usable() -> None:
    hooks = parsed(docs_block("webhook-config", "toml"))
    assert [h.name for h in hooks] == ["board", "notifier"]
    assert hooks[0].loopback
    assert (hooks[1].allow_remote, hooks[1].include_names) == (True, False)


def test_the_documented_example_document_fits_the_schema() -> None:
    document = json.loads(docs_block("webhook-example", "json"))
    Draft202012Validator(
        webhooks.PAYLOAD_SCHEMA, format_checker=Draft202012Validator.FORMAT_CHECKER
    ).validate(document)
    (session,) = document["sessions"]
    assert set(session) <= ALLOWED


def test_the_docs_name_every_field_that_leaves_the_machine() -> None:
    """The table of session fields lists exactly the fields a document can carry."""
    text = DOCS.read_text(encoding="utf-8")
    table = text.split("<!-- webhook-fields -->", 1)[1].split("<!-- /webhook-fields -->", 1)[0]
    documented = set(re.findall(r"^\| `([a-z_]+)`", table, re.MULTILINE))
    assert documented == ALLOWED
    named = set(re.findall(r"^\| `([a-z_]+)` +\| +no ", table, re.MULTILINE))
    assert named == set(webhooks.NAME_FIELDS)
