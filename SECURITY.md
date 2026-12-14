# Security

## Threat model

The assistant can touch personal files and apps, so the main risks are: someone else
reaching the hub; a stolen phone; a web page or document that tries to instruct the
assistant (prompt injection); a confused model doing something destructive; and secrets
leaking into memory or logs.

## Access modes

The agent's `access` setting in `agent-config.json` decides how far it reaches. The owner
chose **full** (the default since 0.2.0):

| | `full` | `limited` |
|---|---|---|
| Folders | Anywhere in your user profile (`Home/...` or absolute paths), plus the named roots | Only the named roots |
| Apps | Any installed app, found by its Start Menu name or on PATH | Only the apps listed |
| Commands | Named commands, plus `run_shell` (any PowerShell command, as you, not admin) | Only named commands |
| Always blocked | AppData (browser logins, this agent's own settings), `.ssh`, `.aws`, `.gnupg`, keys, `.env`, credentials | same |
| Always asks on your phone | Every PowerShell command (can't be trusted away), deletes, overwrites | same |

Trade-off: with full access, someone holding your unlocked, paired phone can run any
command on the laptop **once they approve it in the app**, so the phone's lock screen and
the ability to revoke it (Devices page, or `tinsel-hub revoke`) matter more. Anything that
needs admin rights still shows the Windows UAC prompt on the laptop itself. To go back,
set `"access": "limited"` in the agent config and restart the agent.

## Controls (implemented)

| Risk | Control | Where |
|---|---|---|
| Hub reachable by strangers | Binds to `127.0.0.1`; phone reaches it only through Tailscale Serve inside your tailnet (WireGuard-encrypted, HTTPS) | `hub/config.py`, `scripts/windows/tailscale-serve.ps1` |
| Unauthenticated use | Every API call and WebSocket needs a device token; only `/api/health` and `/api/pair` are public | `hub/api.py` |
| Pairing brute force | 8-character one-time codes (31⁸ combinations), 10-minute expiry, single use, global lockout after 10 failures in 10 minutes | `hub/auth.py` |
| Token theft from the database | Only SHA-256 hashes stored; tokens revocable per device in Devices | `hub/auth.py` |
| Agent token at rest | Windows DPAPI encryption (only your Windows account can decrypt); 0600 file elsewhere | `agent/secrets_store.py` |
| Arbitrary code execution | Limited mode: no shell, commands are named argv lists, apps an allow-list. Full mode: `run_shell` exists but always needs approval on the phone and can never be pre-trusted; its output is treated as untrusted; unknown actions refused in both | `agent/actions.py`, `hub/tools.py` |
| Files outside approved folders | Paths resolved through symlinks/junctions and must sit inside an approved root (in full mode, your profile); `..`, absolute paths elsewhere and other drives are refused | `agent/sandbox.py` |
| Secrets in approved folders | Deny list (`.env`, keys, `id_rsa`, `.kdbx`, credentials, AppData, `.ssh`, cloud CLI folders, …) for reading, writing, sending and searching; defaults are re-added if a config file drops them | `agent/config.py` |
| Destructive actions | Delete, overwrite, move, close app, run command need approval; delete and overwrite can never be pre-trusted; deletes go to a recoverable trash; overwrites back up first; organise writes an undo log | `hub/tools.py`, `agent/actions.py` |
| Prompt injection from web/files | Untrusted content is wrapped and labelled for the model; **and** once such content is in a turn, every state-changing action needs approval; once private file content (or command output) is in a turn, web requests need approval | `hub/engine.py` |
| SSRF via scraping | Only http/https; private, loopback, link-local, CGNAT/Tailscale and `.ts.net`/`.local` hosts refused; DNS resolved and checked; every redirect re-checked; size and time limits | `hub/web.py` |
| Secrets stored as memories | Memory refuses text that looks like passwords, keys or card numbers | `hub/memory.py` |
| XSS in the web app | All text inserted with `textContent`; strict CSP (`script-src 'self'`), `X-Frame-Options: DENY`, `nosniff` | `hub/static/app.js`, `hub/api.py` |
| File links leaking the token | Screenshots and files use HMAC-signed links that expire after an hour | `hub/api.py` |
| Admin privileges | Hub and agent run as your normal user; the startup tasks use `RunLevel Limited` | `scripts/windows/install-startup.ps1` |
| Accountability | Audit log of pairing, approvals, rejections, deletions, settings changes, task outcomes | `audit_log` table, Tasks → Activity log |

## Known limitations

- **DNS rebinding**: the scraper checks resolved addresses before connecting, but the HTTP
  client resolves again; a host that changes its answer in between could reach a private
  address. Low risk on a personal machine; fix is pinning the resolved IP.
- **Phone token in `localStorage`**: anyone with your unlocked phone can use the app. Use
  Face ID on the phone; revoke a lost phone from another device or with
  `tinsel-hub revoke <device-id>`.
- **Prompt injection that only produces text** (e.g. a page that makes the model say
  something misleading) is not blocked; actions are.
- **The approval itself** relies on you reading the summary; summaries are generated from
  the validated parameters, not from model text.
- **Pairing lockout is global**, so a flood of bad codes can delay a legitimate pairing for
  ten minutes.

## Reporting

This is a private project; raise issues in the repo.
