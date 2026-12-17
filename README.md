# codex-checkpoint

Keep working in the same Codex CLI chat after context compaction. Before the context window fills up, the agent saves a local checkpoint with the task, decisions, verification results, and next step. Once Codex confirms compaction, the wrapper can start the next turn with that checkpoint.

Designed for interactive Codex CLI sessions on macOS. The integration test uses Codex CLI 0.178.0 with a local Responses API fixture. A live model's choice of when to save and compact remains unverified.

## Install

You need Python 3.11 or later, uv, and a working Codex CLI installation with `--remote` support. From the repository root, run the following commands.

```sh
uv tool install --editable .
codex-checkpoint
```

The editable installation uses this checkout. Keep the directory in place. To install a standalone copy instead, use `uv tool install .`.

Start a new task or reopen an existing chat with the usual Codex arguments.

```sh
codex-checkpoint "Investigate the failing tests and fix the regression"
codex-checkpoint resume
codex-checkpoint resume --last
```

### Use the wrapper by default in zsh

Add this function to `~/.zshrc` after your PATH setup.

```sh
codex() {
    codex-checkpoint "$@"
}
```

Open a new terminal or run `source ~/.zshrc`. New interactive `codex` sessions launched from that shell now use the wrapper in any project. For an already running session, exit and reopen it with `codex resume`. The wrapper cannot attach to a running CLI or Codex Desktop.

Run `command codex` to bypass the function for one invocation. Noninteractive commands such as `codex exec` pass through to the original CLI. To select a particular Codex executable, set `CODEX_CHECKPOINT_CODEX` to its absolute path.

### Enable recovery for manual and automatic compaction

Agent-requested compaction works with the wrapper alone. To also restore saved context after `/compact` or Codex's built-in automatic compaction, install the optional hooks.

```sh
codex-checkpoint-hooks install
```

This merges handlers into `$CODEX_HOME/hooks.json`, which defaults to `~/.codex/hooks.json`. Review the handlers in `/hooks` and approve them if Codex requests trust. They exit immediately outside a wrapped session.

After manual compaction, the summary can arrive with your next prompt. During automatic compaction, Codex can continue the active turn with the summary. Neither path requires an extra turn from the wrapper.

## How checkpointing works

Each launch connects the original terminal UI to a token-protected WebSocket on `127.0.0.1`. The wrapper relays JSON-RPC to a dedicated `codex app-server --stdio` process. The active model writes the summary. No separate summarization service is required.

The controller estimates context usage from `last.totalTokens / modelContextWindow`. It skips alerts when the window size is unknown.

| Default usage | Controller action |
| --- | --- |
| 50% | Ask the agent to choose a stopping point. |
| 65% | Ask the agent to finish the current operation and save progress. |
| 75% | Back up the latest verified checkpoint if available and request an urgent save. |

The wrapper enables five local MCP tools without prompting for each call. It matches each invocation to an active App Server tool event and rejects ambiguous matches.

| Tool | Purpose |
| --- | --- |
| `context_status` | Inspect usage, the current phase, and the checkpoint ID. |
| `save_handoff` | Save the objective, next step, completion flag, and optional supporting details. See the [schema](codex_checkpoint/memory.py). |
| `request_compaction` | Queue compaction after the current turn succeeds. |
| `read_handoff` | Read the latest checkpoint or a specific saved version. |
| `search_history` | Search the current thread's retained history. |

The controller requires a verified checkpoint from the current turn with unfinished work. It waits for the turn to succeed, sends `thread/compact/start`, then checks the response, the `contextCompaction` event, and the compaction turn's final status. It records the delivery attempt before sending `turn/start` to avoid duplicate continuations after a crash.

A user interruption, new command, or chat switch cancels a pending continuation. If the connection drops and the outcome is uncertain, reopen the same chat with `codex-checkpoint resume` and ask Codex to read the latest handoff, check it against the working tree, and continue.

## Configuration and storage

The default data directory is `~/.codex/codex-checkpoint`. Set `CODEX_CHECKPOINT_HOME` to override it. The optional `config.toml` in that directory can override individual [defaults](codex_checkpoint/defaults.toml).

For example, to keep checkpointing enabled but start the next turn yourself, use this configuration.

```toml
[codex-checkpoint]
auto_resume = false

[context]
prepare_threshold = 0.50
save_threshold = 0.65
emergency_threshold = 0.75
```

Set `enabled = false` under `[codex-checkpoint]` to bypass the wrapper. The supported settings use Markdown, agent-requested compaction, atomic writes, checkpoint verification, and no automatic restart after a manual stop. The restore budget uses a conservative UTF-8 byte limit, so the summary can be shorter than the configured token budget.

Each `sessions/<thread-id>/` directory contains human-readable notes in `HANDOFF.md`, `DECISIONS.md`, `PROGRESS.md`, and `CONSTRAINTS.md`. The controller records its phase in `state.json`. Recovery uses `memory.json` and the verified archive in `checkpoints/`. Markdown views can lag behind if a write stops after the archive is committed.

By default, the archive retains ten checkpoints. Accumulated decisions and progress are stored separately. Files are plain text, so keep credentials out of handoffs. The controller log is in `logs/controller.log`.

## Development and testing

From the repository root, create a development environment and run the unit tests.

```sh
uv venv .venv
uv pip install -e .
source .venv/bin/activate
python -m unittest discover -s tests
```

The optional integration test starts the real Codex terminal UI in a pseudoterminal with a temporary profile and a local model fixture. It checks that the saved next step reaches the resumed session exactly once.

```sh
uv pip install pexpect
python tests/smoke_cli.py
```

## Uninstall

Remove the shell function from `~/.zshrc` and run `unfunction codex` if it is active. Remove the hooks before uninstalling the tool.

```sh
codex-checkpoint-hooks uninstall
uv tool uninstall codex-checkpoint
```

Saved checkpoints remain in the data directory.

## Credits

The launcher, hook installation, and MCP message handling adapt code from Brandon Stonebridge's [conPACT](https://github.com/st0nebridge/conPACT/tree/ca4d1d6e5f61d6abfa917dc826941f96e65b3e67). See the [upstream MIT license](LICENSE.conPACT). The [original design document](catnap-codex-cli-macos.md) is in Russian.
