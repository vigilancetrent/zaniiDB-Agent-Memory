# Zanii Agent Skill

A portable **Agent Skill** that makes any AI coding assistant a Zanii expert. Drop
it into your agent's skills directory and, whenever a task involves verifiable AI
agents / proof-of-action / the `@zanii/*` or `zanii` SDKs, the model gets the right
mental model, real API signatures, and the rules it must follow — injected
automatically, so you don't re-explain Zanii every session.

Progressive disclosure: `SKILL.md` (short, always considered) points to
`reference/*.md` (loaded only when a task needs the depth).

```
skills/zanii/
  SKILL.md                 # mental model, workflow, what-to-use-when table, the rules
  reference/typescript.md  # @zanii/sdk (journals, paged export, errors) · core · runtime · mcp-proxy
  reference/python.md      # zanii · zanii.aio · zanii.errors · zanii.sql_journal · runtime · mcp_proxy
  reference/api.md         # the ledger HTTP API (incl. revocations, paged export, read policies)
  reference/patterns.md    # patterns + gotchas models get wrong
  reference/ecosystem.md   # optional packages; Certify / Blackbox / Underwrite and this release
```

## Install it

**Claude Code** — copy the folder into a skills directory:
```sh
# this project only
mkdir -p .claude/skills && cp -r skills/zanii .claude/skills/
# or for every project (personal)
mkdir -p ~/.claude/skills && cp -r skills/zanii ~/.claude/skills/
```
Claude Code discovers it by the `description` in `SKILL.md` and loads it when relevant.

**Codex / other agents** — point the agent's skill/instructions mechanism at
`skills/zanii/SKILL.md`, or paste its contents into the project's `AGENTS.md` (Codex
reads `AGENTS.md`). The reference files can be linked or included as needed.

**Any agent** — the skill is plain Markdown; include `SKILL.md` in the model's
context (system prompt / tool docs) and load `reference/*.md` on demand.

## Keep it accurate

The skill is written for the **published SDKs** released 2026-10-29: `@zanii/sdk` 0.6.0 or later
(with `@zanii/core` ^0.5.6, `@zanii/runtime` 0.4.0, `@zanii/cli` 0.3.0) and `zanii` 0.27.0 or later
— except the **Regulator Hub** modules, which need `zanii` **0.28.0** (same 2026-10-29 date), threat
signatures (`zanii` 0.29.0) and role CVs (`zanii` 0.31.0), both 2026-11-01. Two opt-in additions from
2026-12-06 need newer packages: post-quantum co-signatures (`@zanii/pq` 0.6.0, `@zanii/sdk` 0.7.0,
`zanii` 0.41.0 for receipts; `@zanii/pq` 0.8.0, `@zanii/sdk` 0.8.0, `zanii` 0.43.0 for interactions and
certificates) and Version 2 (`@zanii/core` 0.6.0, `@zanii/sdk` 0.9.0, `zanii` 0.44.0).
If the SDK API or the HTTP API changes, update `SKILL.md` and the matching `reference/*.md` in
the same change: the whole value of a skill is that it's *correct*. Run each new snippet against a
local log (the reference server or `services/log-server`), never the production ledger.

## Distribute it

- Ship it alongside the SDK docs, or publish it to a skills marketplace / plugin.
- Because it's self-contained Markdown, users need nothing installed to benefit:
  their coding agent just gets better at Zanii.
