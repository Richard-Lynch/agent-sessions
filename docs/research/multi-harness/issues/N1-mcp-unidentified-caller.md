# N1: an unidentified MCP caller gets no session access (fix the crew rule before a second harness exists)

Labels: `crew`, `multi-harness`, `agent-ready`. Size: S. Spec change only; no product code.

## Context

The crew epic (#46, shared rules repeated in #47-#55) says:

> When neither identifies a session (the CLI, or an MCP client that is not Claude Code), the caller
> is "the owner" (`origin: "cli"`): it has no lineage, may act on any managed session

Caller identity in that design comes from Claude Code specifics: the MCP server's parent pid being
the calling `claude` process, and `CLAUDE_CODE_SESSION_ID` (#47 D2).

Once the ccs MCP server is registered in another harness (Codex with `codex mcp add`, pi with
`pi mcp add`), a session there is "an MCP client that is not Claude Code". Under the rule as written
it would be treated as the owner and could stop, message or read any managed session.

Today's shipped MCP tools are not affected: they are deliberately guarded
(`python/src/agent_sessions/mcp_server.py:1-12`). This issue is about the planned rule.

Evidence: `docs/research/multi-harness/findings/00-current-architecture.md` section 6, quote 13;
`docs/research/multi-harness/REPORT.md` section 10.8.

## Requirements

1. Change the shared rule in #46 and in each of #47-#55 that repeats it:
   1. The **CLI** run by a person in a terminal is the owner.
   2. An **MCP caller that ccs cannot identify** is not the owner. It gets no access to any session:
      crew tools return a clear refusal naming why ("caller not identified; register the server
      through `ccs mcp install` for this harness").
   3. Identity is two things, both required: an authenticated credential or transport that ccs
      issued (per launched session, or per account registration), and caller metadata saying which
      session is calling. Metadata alone never authorises anything.
2. Record, in #47, the per-harness identity sources known so far, each marked verified or not:
   1. Claude Code: parent pid and `CLAUDE_CODE_SESSION_ID` (taken from #47; not re-probed).
   2. Codex: MCP tool calls carry `threadId` and `sessionId` in request metadata
      (`codex-rs/core/src/mcp_tool_call.rs`, constants `MCP_TOOL_THREAD_ID_META_KEY`,
      `MCP_TOOL_SESSION_ID_META_KEY`); to be confirmed live by gate G1.
   3. pi: `PI_SESSION_ID` is injected into shell tools only, not into MCP server processes; pi needs
      an explicit scoped registration, and its session can be replaced under one process (`/new`,
      `/resume`, `/fork`).
3. State that the worker permission ceiling in #48 D3 is defined on Claude Code's modes and is not
   yet defined for other harnesses; cross-harness spawn is refused until it is.

## Acceptance

1. #46 and #47-#55 no longer contain the owner-by-default sentence for non-Claude MCP callers.
2. #47 has the identity table above.
3. #48 says cross-harness spawn is refused until a neutral ceiling exists.
4. No code changes; `make check` is not needed for an issue-text change.

## Out of scope

Implementing credentials or scopes; that belongs to the build chosen after the gates.
