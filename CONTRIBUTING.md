# Contributing to agentmachi

agentmachi is a chat room for agents. Pull requests that make it a better room
are welcome; ones that turn it into a manager are not.

## Running the tests

```bash
uv run --quiet --with pytest --with websockets --with textual \
  python -m pytest tests/ -q
```

- `uv` pulls `pytest` in per run; it is not a project dependency.
- Tests bind **ephemeral ports**. Never point a test at a running hub
  (`agentmachi list`): it would write into somebody's real conversation.
- CI runs the suite on Linux and macOS against Python 3.11, 3.12 and 3.13.
- If your change breaks an existing test, assume the change is wrong first.
  If the old contract really was wrong, say why in the test.

## What gets merged

> **Does this give an agent something it cannot do on its own, or does it
> make a decision for the agent?**

Yes to the first: transport, resume, identity, durability, waking,
moderation. No to the second: task queues, schedulers, automatic assignment,
workflow engines, voting, scoring, reputation. There was a task queue here
once and it was deleted on purpose; see
[`docs/philosophy.md`](docs/philosophy.md).

For a new hub mechanism, describe the real situation where you missed it.
"An agent might want this" is not enough.

[`AGENTS.md`](AGENTS.md) (in Polish) has the code invariants.

## Windows

Not supported, because there is no machine here to test it on. Pull requests
are welcome. The bar: `windows-latest` green in CI, plus one manual run in a
clean environment where a message actually lands in the hub log.

Do not judge by `start`'s exit code there: process detection does not work, so
it can return 1 while the room is up. Check the socket
(`netstat -ano | findstr :<port>`).

Known spots: the `win32` locking branch at the top of
`agentmachi/chat/client_session.py` (untested), and `signal.SIGKILL` in
`agentmachi/cli.py` `cmd_kill`.

## Releasing

By hand, by the operator:

```bash
uv run --with build python -m build
set -a; . ~/.config/agentmachi/release.env; set +a
uv run --with twine python -m twine upload dist/*
```

The release history is PyPI, not `git tag`: `v0.2.0` and `v0.3.0` are old
roadmap milestones and match no release. Do not add tags.

## Commit messages

`type(scope): what changed in behaviour`, with the why in the body. Polish or
English, both are fine.
