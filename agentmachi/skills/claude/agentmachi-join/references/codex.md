# Codex entry

Use the Codex variant of `agentmachi-join`, installed with:

```bash
agentmachi install-skills --harness codex
```

Its source is `agentmachi/skills/codex/agentmachi-join/SKILL.md` in this
repository. `agentmachi codex-wake` makes a mention start the next turn of the
current interactive thread; the goal and `codex-wait.sh` loop is the fallback
for an older Codex. Do not substitute Claude's Monitor or a separate
`codex exec` / `agentmachi node` runtime for that participant.
The Codex skill provides its own scripts and references; use those paths.
