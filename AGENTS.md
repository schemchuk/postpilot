# AGENTS.md — postpilot (working name)

Uses Volodymyr's brain: his rules for coding agents (language, gates, interview, git, merge,
safety, secrets, several agents) come into every Claude Code session from the brain plugin.
Agents without the plugin (Codex) read `~/.local/share/brain/rules/*.md` at session start.
This file holds project facts and project rules only; where it says more than the brain,
this file wins here.

## His texts
Volodymyr writes his own texts in Ukrainian in Telegram. Never rewrite his texts beyond what
the spec allows (translation, length limits) without asking.

## Project
A personal-brand content pipeline for Volodymyr, built as a portfolio project for automation roles
in Germany (and Ukraine from 2029-01-01). It must show real engineering: agents in production,
CI/CD, tests, documentation and decision records, not a demo.

Content sources:
1. Weekly AI-written posts about Volodymyr's GitHub activity (4 per month, mandatory).
2. Texts Volodymyr writes in Telegram (Ukrainian), extra posts on demand.

Outputs: LinkedIn (text, length as in the current agent), Threads (text only, shortened),
a HeyGen avatar video based on the LinkedIn version, published to Instagram Reels and Facebook Reels
with separate credentials. Every post is previewed and approved in Telegram before publishing.

Prior art (learn from it, do not copy blindly):
- `work_in_Linkedin` — the former LinkedIn agent (Python, systemd). Removed 2026-11-21 (ADR 018
  amendment): GitHub repo private + archived, local backup `~/backups/work_in_Linkedin-2026-11-21.tar.gz`.
- `../../../handmake` — process only (spec-driven gates, ADRs, STATUS.md handoff). Take NO code, assets,
  accounts or secrets from it: they belong to someone else's accounts. Only Volodymyr's own GitHub
  access is shared.

## Team
Lives in `~/VS_Code_projects/studio/team/postpilot` since 2026-12-03 (the old path is a
symlink). Part of the studio team led by the producer (`../producer`): postpilot is built to
be directed by it, the order of its work follows the producer's needs, and the producer may
change this repo by its rules and gates (his word, 2026-12-03).

## Project constraints
- Channels are pluggable: nothing in the core depends on a specific network.
- No auto-publishing without an explicit approval in Telegram. Only exception: allowlisted projects with
  `approval = "auto"` (ADR 024, ADR 025; today the factory), approved in that project and published at
  their release time.
- Stack: Python (decided in interview round 2). Runs in the cloud, not on Volodymyr's laptop.
- No time box: scope is not cut to fit a deadline (round 2). Still keep tasks small.

## Handoff
`docs/STATUS.md` fields: Active agent, Current task, Branch, Last commit, Next step, Blocked on,
Open questions for Volodymyr. How a task is handed to Codex when he names it for that task:
docs/HANDOFF.md.

## Project git rules
- Commit trailer `Agent: claude-code` or `Agent: codex`.
- A PR that adds an `auto` project or widens `config/projects.toml` (ADR 025) fails `projects-guard`
  until Volodymyr adds `projects-ok`. Agents never add or remove that label. Agents use Volodymyr's
  `gh` login, so the label is an audit trail and a stop for honest mistakes, not a security boundary.

## Tasks
Each task in docs/03-tasks.md has Owner, Reviewer, an `ADRs:` line, acceptance criteria and tests;
every binding ADR rule the task reaches is its own acceptance criterion, and review checks it.
