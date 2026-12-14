<p align="center"><img src="docs/mark.svg" width="72" alt=""></p>

<h1 align="center">Reach</h1>

<p align="center"><b>Let any AI work across all your computers. It asks first, keeps a record of everything, and every change can be undone.</b></p>

<p align="center">
Works with Claude Code, Claude Desktop, Cursor and any app that speaks MCP. Linux, macOS and Windows. One dependency.
</p>

<p align="center">
<a href="https://github.com/haykdevx/Reach/actions/workflows/tests.yml"><img src="https://github.com/haykdevx/Reach/actions/workflows/tests.yml/badge.svg" alt="tests"></a>
<img src="https://img.shields.io/badge/python-3.10%2B-blue" alt="Python 3.10+">
<a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache%202.0-blue" alt="Apache 2.0"></a>
</p>

<p align="center"><img src="docs/demo.gif" width="860" alt="Claude Code asks to delete a folder, the owner approves, then undoes it and the folder comes back"></p>

---

AI agents can already click, type and run commands. Most people still don't let them near a real machine,
for good reasons: you can't see what the agent did, you can't stop the risky part, and you can't take it back.

Reach fixes those three things, for every PC you own at once:

- **It asks first.** For each PC you choose what the AI may do alone and what waits for your OK: looking at files, changing files, running commands. Approve from the web page, the terminal, or your phone.
- **It records everything.** Every request, who made it, why, who approved it, and what came back.
- **It can undo.** Files the AI wrote, moved or deleted come back with one click. Commands run in a folder can be rolled back too. Undo never destroys anything: whatever it moves out of the way is kept.

## Quick start

```bash
pipx install reach-ai          # or: uv tool install reach-ai
reach up                       # starts the hub and connects this PC
```

`reach up` prints a link. Open it: that's your control page.

**Give your AI access** (Claude Code shown; the command prints configs for other apps too):

```bash
reach connect claude-code
# → claude mcp add reach --scope user -e REACH_HUB=... -e REACH_TOKEN=... -- reach mcp
```

Now ask Claude: *"Use Reach to clean up my Downloads folder on this PC."* The request shows up on your page. Approve it. Don't like the result? Press **Undo**.

**Add more PCs.** On the hub, run `reach code`; on the other PC, run the line it prints:

```bash
reach join reach1-eyJ1Ijoi...    # one-time setup code
```

The PC connects out to the hub, so it works behind home routers and NAT without opening ports on that PC.

**Get asked on your phone.** Pick a long random topic name and start the hub with it:

```bash
reach up --notify https://ntfy.sh/reach-7f3k2q9x      # install the ntfy app and subscribe to the same topic
```

Each request that waits for you sends a short note: *"claude-code wants to run a command on laptop (#12)"*. The
command itself stays home unless you add `--notify-details`. Any URL that accepts a POST works, including your own ntfy server.

**Start it at sign-in** (no admin rights; undo with `reach service remove`):

```bash
reach service install hub          # on the PC that runs the hub
reach service install agent        # on every other PC, after `reach join`
```

## How it works

<p align="center"><img src="docs/screenshot.png" width="760" alt="The Reach page: a request waiting for approval, three PCs with their rules, and the record with Undo buttons"></p>

```
 AI app (Claude Code, Cursor, …)
        │  MCP (stdio)
        ▼
   reach mcp ──HTTP──▶  Reach hub  ◀──WebSocket──  reach agent (laptop)
                        • policy   ◀──WebSocket──  reach agent (desktop)
                        • approvals◀──WebSocket──  reach agent (home server)
                        • record
                        ▲
                        └── you: web page / `reach approve 12`
```

- **Hub**: one small server (aiohttp + SQLite). It holds the policy, waits for your approvals and keeps the record.
- **Agent**: runs on each PC under your normal user account, never as root or admin. It does the work and saves what's needed to undo it.
- **Connector**: `reach mcp` is what your AI app launches. It turns the AI's tool calls into requests to the hub.

### What the AI can do

| Tool | Class | Undo |
|---|---|---|
| `reach_machines`, `reach_history`, `reach_check` | – | – |
| `reach_list_dir`, `reach_read_file`, `reach_system_info` | look | nothing to undo |
| `reach_write_file`, `reach_make_dir`, `reach_move`, `reach_delete` | change | always |
| `reach_run` | run | when it runs in a folder (`cwd`), files in that folder are restored |
| `reach_undo` | change | – |

Default policy for a new PC: **look = allow, change = ask, run = ask**. Change it per PC on the page or with
`reach policy laptop run=deny`.

## Safety model

Reach is meant to make AI on your machines *less* scary, so its own rules are strict:

- **Apps can ask, only you decide.** AI apps get their own tokens. They can request actions but can't approve them, change policy, add PCs or make app tokens. Revoke an app at any time.
- **The PC has the last word.** `reach join --read-only`, `--no-commands` and `--only ~/projects` are enforced by the agent on that PC, whatever the hub says.
- **Reach's own files are off limits.** The AI can't read the agent's secret or the owner token, or erase undo history, through the file tools.
- **Delete is never permanent.** Deleted things go to Reach's trash and undo brings them back. Undo history is kept for 30 days.
- **Secrets are stored hashed.** Tokens and PC secrets are random 256-bit values, stored as SHA-256 hashes. Setup codes work once and expire.
- **Plain HTTP stays local.** The hub listens on `127.0.0.1` by default. To use it across the internet, put it behind HTTPS ([see below](#use-it-across-the-internet)). `reach up` warns you if you don't.

More in [SECURITY.md](SECURITY.md), including how to report a problem privately.

### What undo can't do (honestly)

Undo restores **files**. It can't un-send an email, un-call an API, roll back a database, or reverse a command
that changed things outside its folder (`apt install`, `git push`). Dependency and cache folders such as
`node_modules` and `.venv` are left as they are, since they can be reinstalled. Commands without a `cwd`, or in folders
with more than 20,000 files or 500 MB of new data, run without a snapshot, and the page tells you so *before* you
approve. That's why **run** defaults to *ask*.

Snapshots are cheap after the first: files that haven't changed since the last snapshot aren't saved again.

## Commands

```
reach up [--host 0.0.0.0 --url https://hub.example]   start hub + this PC
         [--notify URL [--notify-details]]             phone notifications for requests
reach hub                                              hub only
reach open                                             open the control page (prints the sign-in link)
reach code [--url URL]                                 one-time setup code for another PC
reach join CODE [--read-only] [--no-commands] [--only DIR …]
reach agent                                            run this PC's agent (after join)
reach connect [NAME]                                   access for an AI app, prints its config
reach pending | approve ID | deny ID
reach record [-n 30] [--machine NAME]
reach undo ID
reach machines
reach policy MACHINE read=allow write=ask run=deny
reach service install|remove agent|hub [--dry-run] [-- hub options]
reach rotate-owner                                     replace the owner token
```

## Use it across the internet

PCs in different places need to reach the hub. Two easy ways:

**Tailscale (private, nothing exposed):** install Tailscale on every PC, then on the hub:

```bash
reach up --host 0.0.0.0 --url http://<hub-name>.<tailnet>.ts.net:7420
```

Traffic between Tailscale devices is already encrypted, so plain `http` is fine here.

**A domain with HTTPS:** keep the hub on `127.0.0.1` and put [Caddy](https://caddyserver.com) in front of it.
Caddy gets the certificate by itself:

```bash
reach up --url https://reach.example.com
caddy reverse-proxy --from reach.example.com --to 127.0.0.1:7420
```

Setup codes carry the `--url`, so new PCs connect to the right address.

## Roadmap

- Approve straight from Telegram
- Screenshots, mouse and keyboard as tools, with recordings on the record
- Redo, and undo of a whole AI session in one step
- Single-file binaries, so no Python is needed on the PCs
- Hash-chained record, so tampering is detectable

## Develop

```bash
git clone https://github.com/haykdevx/Reach && cd Reach
uv venv && uv pip install -e ".[dev]"
pytest
```

## License

Apache 2.0, see [LICENSE](LICENSE).
