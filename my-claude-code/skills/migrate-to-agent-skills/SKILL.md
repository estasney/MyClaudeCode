---
name: migrate-to-agent-skills
description: Move handoff notes, the vexicon knowledge store and the vexicon options from the my-claude-code marketplace plugins to the agent-skills plugins, before an old plugin or skill is removed. Manual; invoke with /migrate-to-agent-skills.
allowed-tools: Bash(uv run:*), Bash(claude plugin list:*), Bash(pgrep:*), Bash(jq:*), Bash(ls:*), mcp__plugin_handoff_agent-skills__get_settings, mcp__plugin_handoff_agent-skills__list_handoffs, mcp__plugin_lessons_agent-skills__vexicon_list_spaces, mcp__plugin_lessons_agent-skills__vexicon_describe_space
disable-model-invocation: true
---

Move the user's data from the old plugins to the agent-skills plugins. The agent-skills `handoff` and `lessons` plugins are installed. They keep their data in a different directory.

An uninstall of a plugin from its last scope deletes its data directory and its stored options. Thus the data must move before the user removes an old plugin.

## What moves

| Data | Old location | New location |
| --- | --- | --- |
| Handoff notes | `${CLAUDE_PLUGIN_DATA}/handoffs/<project>/` | `<data_dir>/handoffs/<project>/` |
| Knowledge store | `~/.claude/plugins/data/vexicon-my-claude-code/`, which holds `chroma/` and `hybrid.db` | `<data_dir>/vexicon/` |
| Vexicon options | `pluginConfigs["vexicon@my-claude-code"].options` in `~/.claude/settings.json` | `<data_dir>/settings.yaml` |

The repo-tree and jb-db-parser skills keep no data in a plugin directory. They need no migration.

## Rules

1. Never delete or change the old data. The scripts read the source and write only to the target.
2. Run each script without `--apply` first. Show its plan to the user. Run it with `--apply` only after the user approves the plan.
3. Show each conflict to the user. Do not overwrite a target to remove a conflict. The user decides.
4. Each step is safe to run again. A step that is complete shows nothing to copy. If the session restarts, the user invokes this skill again and continues.

## 1. Check the agent-skills plugins

Run `claude plugin list`. Make sure that `handoff@estasney-skills` and `lessons@estasney-skills` are installed and enabled. If one is not, stop and tell the user.

Call the `get_settings` tool of the handoff plugin. Record `data_dir`, `settings_file` and `settings`. Every later step uses them.

Find the old vexicon data directory. It is `~/.claude/plugins/data/vexicon-my-claude-code` unless the plugin came from a marketplace with another name. If it is not there, run `ls -d ~/.claude/plugins/data/vexicon-*`. If no directory holds `chroma/`, skip steps 3 and 4.

## 2. Handoff notes

```bash
uv run --script "${CLAUDE_SKILL_DIR}/scripts/migrate_handoffs.py" "${CLAUDE_PLUGIN_DATA}/handoffs" "<data_dir>/handoffs"
```

Each line gives the outcome, the old note and the new path:

- `copy`: the script copies the note.
- `same`: the target already holds the same text. Nothing changes.
- `conflict`: the target name holds different text. The script does not copy the note.

The new tools show only notes with a name such as `20261201T093000-fix-the-build`. Thus the script changes each name to that form. It keeps the timestamp at the start of a name. A name without a timestamp gets the file's modification time. The copy keeps the modification time, so the order of the list does not change.

After the user approves, run the same command with `--apply`. Then call `list_handoffs` with `project_dir` set to the current project. Compare its count with the notes in the old project directory.

## 3. Vexicon options

Read the old options:

```bash
jq '.pluginConfigs["vexicon@my-claude-code"].options // {}' ~/.claude/settings.json
```

The keys `lessons_space`, `embedding_repo_id` and `device` have the same names in `settings.yaml`. Compare each old value with the value in `settings` from step 1. Write to `settings_file` only the keys where the values are different. If `settings_file` already sets a key to a third value, ask the user which value to keep. The server reads the file when it starts, which step 4 does.

## 4. Knowledge store

Chroma can damage a store that two processes open at the same time. Thus both stores must be closed before the script runs.

1. Run `claude plugin disable vexicon@my-claude-code` and `claude plugin disable lessons@estasney-skills`.
2. Tell the user to close all other Claude Code sessions and to run `/reload-plugins --force` in this session. You cannot run a slash command. Wait until the user confirms.
3. Run `pgrep -fl '[v]exicon'`. If it shows a process, stop and show it to the user. Continue when it shows nothing.
4. Run the plan. Use the `device` value from step 3.

   ```bash
   uv run --script "${CLAUDE_SKILL_DIR}/scripts/migrate_vexicon.py" "<old vexicon data dir>" "<data_dir>/vexicon" --device <device>
   ```

   The first run installs vexicon in the uv cache, which takes some minutes. When the target has no `chroma/` directory, the plan is one line: the script copies the store files as they are. Else the script merges space by space:

   - `create`: the target does not have the space. The script makes it with the readme, the embedding model and the metadata of the old space.
   - `merge`: the target has the space. The script adds the entries that the target does not have.
   - `already present`: the target has an entry with the same ID and text.
   - `conflict`: the target has an entry with the same ID and different text. The script does not add it.
   - `without text`: the old entry has no text. The script does not add it.

   A merge calculates the embeddings again with the model of the target space. The model must be in the local Hugging Face cache. It is there when the old plugin used it on this computer. Each entry keeps its creation time and its metadata.
5. After the user approves, run the same command with `--apply`.
6. Run `claude plugin enable lessons@estasney-skills`. Tell the user to run `/reload-plugins --force`. Wait until the user confirms.
7. Call `vexicon_list_spaces` and `vexicon_describe_space` for each space. Each space must have at least as many entries as the old space. A conflict or an entry without text is the only permitted difference.

Keep `vexicon@my-claude-code` disabled. Then the old store does not change after the migration.

## 5. Retire the old plugins

Do this step only after the checks in steps 2 and 4 pass and the user agrees.

1. Uninstall the old vexicon plugin with `claude plugin uninstall vexicon@my-claude-code --keep-data`. Without `--keep-data`, the uninstall deletes the old store. With it, the old store stays as a backup.
2. A release of my-claude-code without the handoff skills deletes no data. The plugin stays installed, so `${CLAUDE_PLUGIN_DATA}/handoffs` stays as a backup. If the user uninstalls my-claude-code, use `--keep-data` there too.
3. The user deletes the backup directories manually when the new plugins have worked for some time. Do not delete them.

## Report

Finish with one line per step: what moved, what was already present, each conflict and each step the user must still do.
