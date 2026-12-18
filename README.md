# codex-checkpoint

Keep working in the same Codex CLI chat after context compaction. Before the context window fills up, the agent saves a local checkpoint with the task, decisions, verification results, and next step. Once Codex confirms compaction, the wrapper can start the next turn with that checkpoint.

Designed for interactive Codex CLI sessions on macOS. The integration test uses Codex CLI 0.178.0 with a local Responses API fixture. A live model's choice of when to save and compact remains unverified.

## Install

You need Python 3.11 or later with `venv` and `pip`, plus a working Codex CLI installation with `--remote` support. Run these commands from the repository root in Bash or Zsh.

```sh
python3 -m venv "$HOME/.local/share/codex-checkpoint/venv"
"$HOME/.local/share/codex-checkpoint/venv/bin/python" -m pip install .
```

This installs a standalone copy in a dedicated environment. You can launch it from any directory without activating the environment or editing a shell startup file.

```sh
"$HOME/.local/share/codex-checkpoint/venv/bin/codex-checkpoint"
```

To update, pull the latest source and repeat the install command with `--force-reinstall` before the final `.`.

### Make the commands available in every project

If `~/.local/bin` is on your `PATH`, create these shortcuts once. They leave the original `codex` executable in place. If a shortcut already exists, inspect it before replacing it.

```sh
mkdir -p "$HOME/.local/bin"
ln -s "$HOME/.local/share/codex-checkpoint/venv/bin/codex-checkpoint" "$HOME/.local/bin/codex-checkpoint"
ln -s "$HOME/.local/share/codex-checkpoint/venv/bin/codex-checkpoint-hooks" "$HOME/.local/bin/codex-checkpoint-hooks"
```

If you prefer to skip the shortcuts, put the environment's commands on the current shell's `PATH` with `export PATH="$HOME/.local/share/codex-checkpoint/venv/bin:$PATH"`. The examples below use the short command names.

```sh
codex-checkpoint "Investigate the failing tests and fix the regression"
codex-checkpoint resume
codex-checkpoint resume --last
```

`resume --last` selects the most recently updated session in the current directory. Use `-C DIR` to select another directory or `resume --last --all` to search across directories.

### Keep typing codex (optional)

The same alias works in Bash and Zsh. Run it in the current shell to try it.

```sh
alias codex='codex-checkpoint'
```

To keep the alias across terminals, add it to the startup file your interactive shell reads. Bash typically uses `~/.bashrc`. For a Bash login shell, use `~/.bash_profile` if it does not already load `~/.bashrc`. Zsh typically uses `~/.zshrc`. If you used the temporary PATH setting above, include it before the alias.

Use `command codex` to bypass the alias or `unalias codex` to remove it from the current shell. The wrapper finds the original executable on `PATH`. Set `CODEX_CHECKPOINT_CODEX` to its absolute path to select a specific installation.

The alias applies to new interactive sessions. Exit a running session and reopen it with `codex resume`. The wrapper cannot attach to a running CLI or Codex Desktop. Noninteractive commands such as `codex exec` pass through to the original CLI.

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
python3 -m venv .venv
.venv/bin/python -m pip install -e .
.venv/bin/python -m unittest discover -s tests
```

The optional integration test starts the real Codex terminal UI in a pseudoterminal with a temporary profile and a local model fixture. It checks that the saved next step reaches the resumed session exactly once.

```sh
.venv/bin/python -m pip install pexpect
.venv/bin/python tests/smoke_cli.py
```

## Uninstall

Remove the optional alias and PATH entry from your shell startup file if you added them. Uninstall the hooks before removing their Python environment.

```sh
"$HOME/.local/share/codex-checkpoint/venv/bin/codex-checkpoint-hooks" uninstall
```

If you created the shortcuts above, remove only links that still point to this environment. Then delete the dedicated environment.

```sh
venv_dir="$HOME/.local/share/codex-checkpoint/venv"
for name in codex-checkpoint codex-checkpoint-hooks; do
    link="$HOME/.local/bin/$name"
    if [ "$(readlink "$link")" = "$venv_dir/bin/$name" ]; then
        rm "$link"
    fi
done
rm -rf "$venv_dir"
```

Saved checkpoints remain in the data directory.

## Credits

The launcher, hook installation, and MCP message handling adapt code from Brandon Stonebridge's [conPACT](https://github.com/st0nebridge/conPACT/tree/ca4d1d6e5f61d6abfa917dc826941f96e65b3e67). See the [upstream MIT license](LICENSE.conPACT). The [original design document](catnap-codex-cli-macos.md) is in Russian.
