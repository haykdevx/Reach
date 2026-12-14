# Changelog

## 0.1.0 (unreleased)

First release.

- Hub, agent and MCP connector: any MCP app (Claude Code, Claude Desktop, Cursor, …) can work on all your PCs.
- Per-PC policy for looking, changing files and running commands: allow, ask me, or block.
- Approvals on the web page, in the terminal, and as phone notifications (`--notify`, works with ntfy).
- The record: every request, who made it, why, who decided and what came back.
- Undo for writes, moves, deletes and new folders, and for commands run in a folder. Dependency folders such as `node_modules` are left alone, and unchanged files are not saved twice.
- PC-side limits the hub cannot override: `--read-only`, `--no-commands`, `--only DIR`.
- One-time setup codes; PCs connect out, so no ports need opening on them.
- `reach service install` starts the hub or agent at sign-in on Linux, macOS and Windows, without admin rights.
- Owner page with light and dark themes.
- Safety, from an independent review before release: path checks by real folder identity (case-insensitive disks,
  links, Windows path forms); folders holding Reach's own files can't be moved or deleted; undo records are written
  before each change and failed changes roll back; private permissions on saved copies; strict tool arguments;
  full requests shown for approval; commands can't be set to Allow on the hub's own PC; `reach rotate-owner`;
  late results are kept; per-hub undo history.
