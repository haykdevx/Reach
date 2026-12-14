# Security

Reach lets software act on real computers, so security reports matter more here than in most projects.

## Reporting a problem

Please do **not** open a public issue for a security problem. Use GitHub's private reporting instead:
**Security → Report a vulnerability** on https://github.com/haykdevx/Reach. You'll get an answer within a few days.
If you're sure it's a real problem, a fix comes first and then credit (if you want it) in the release notes.

Especially wanted:

- an AI app token that can approve its own requests, change policy, add PCs, or read the owner token or a PC's secret;
- any way around a PC's own limits (`--read-only`, `--no-commands`, `--only`), or into Reach's own files through the file tools;
- undo, delete or move losing data for good;
- anything that lets someone without a token do anything at all.

## How Reach protects you

| Who | Can | Cannot |
|---|---|---|
| **Owner** (token printed by `reach up`) | everything: approve, set policy, add and remove PCs and apps | – |
| **AI app** (token from `reach connect`) | request actions, read the record, request undo (which goes through policy too) | approve anything, change policy, add PCs or apps |
| **PC** (secret from its setup code) | take jobs for itself, send results | see other PCs or the record, act on its own |
| **Nobody** | join with a valid one-time setup code, check `/api/health` | anything else |

- Tokens and PC secrets are 256-bit random values, stored only as SHA-256 hashes. Setup codes work once and expire (default: one hour).
- The hub listens on `127.0.0.1` by default. Over a network, use HTTPS: see "Use it across the internet" in the README.
- The API uses bearer tokens, never cookies, so other websites can't make your browser act on the hub. The page sends a strict Content-Security-Policy and puts everything from the hub on screen as text, never as HTML.
- Each PC enforces its own limits, whatever the hub says, and refuses to touch Reach's own data folders through the file tools. These checks compare the actual folders on disk, not path spellings, so other capitalisations, `..` and links don't get around them.
- Saved copies for undo are readable only by you, and every change's undo record is written *before* the change.
- AI apps can only send the arguments each tool takes, and you approve the full request, never a shortened copy.
- Notifications carry only who wants what, on which PC, unless you turn on `--notify-details`.

## Known limits

- **Commands can do anything your user account can.** Undo covers files in the folder a command runs in, nothing else. That's why running commands defaults to *ask*, and why a PC that should never run them should join with `--no-commands`.
- **On the hub's own PC, a command could read the owner token**, which `reach` keeps there for its own commands. So commands on that PC can be set to *Ask me* or *Block*, never *Allow*, and the page shows you the full command before you approve. If you think the token got out, run `reach rotate-owner`.
- **The hub is trusted by the PCs.** Someone who takes over the hub machine can send jobs within each PC's own limits. Use those limits on PCs that matter.
- **The owner page keeps your token in the browser's local storage.** Sign in only on browsers you trust.
