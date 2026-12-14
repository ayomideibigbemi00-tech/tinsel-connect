# Setup

Everything here is free. Total download is about 3 GB (mostly the AI model).

## 1. Laptop (ETA-01, Windows 11)

Prerequisites: Python 3.11 or newer (3.12 recommended; 3.14 works), Git.

```powershell
git clone https://github.com/ayomideibigbemi00-tech/tinsel-connect
cd tinsel-connect
powershell -ExecutionPolicy Bypass -File scripts\windows\setup.ps1 -InstallOllama -Voice
```

- `-InstallOllama` installs Ollama with winget and downloads the default model
  (`gemma4:e4b`, 6.6 GB; chosen by benchmark, see DECISIONS.md).
  Leave it out to run with built-in commands only.
- `-Dev` adds pytest and Ruff so you can run the test suite on the laptop.
- `-Voice` installs faster-whisper for private speech-to-text on the laptop (about 140 MB
  model on first use). Leave it out and the phone's own recognition is used.

### Start the hub

```powershell
scripts\windows\start-hub.ps1
```

On first start it prints a pairing code for your phone. Leave it running.

### Pair and start the agent (second PowerShell window)

```powershell
.venv\Scripts\tinsel-hub pair --kind agent --name ETA-01
.venv\Scripts\tinsel-agent pair --code XXXX-XXXX --name ETA-01
scripts\windows\start-agent.ps1
```

Pairing auto-discovers git projects in your home, Documents, Desktop, `Projects` and
`source\repos` folders. Check or edit what the assistant may touch:

```powershell
.venv\Scripts\tinsel-agent show-config        # prints the file path and contents
.venv\Scripts\tinsel-agent add-project tinsel "C:\Users\you\Documents\GitHub\TinselFL"
```

The config file (`%LOCALAPPDATA%\TinselConnect\agent\agent-config.json`) lists:
`roots` (approved folders), `projects`, `apps` (allow-listed programs), `commands`
(named argv lists, e.g. `"tests": ["python", "-m", "pytest", "-q"]`) and `deny_patterns`.
Restart the agent after editing.

### Start automatically at logon (optional)

```powershell
powershell -ExecutionPolicy Bypass -File scripts\windows\install-startup.ps1
```

Stop everything with `scripts\windows\stop.ps1`; remove autostart with
`install-startup.ps1 -Remove`.

## 2. Secure access from the iPhone (Tailscale)

1. Install Tailscale on the laptop (https://tailscale.com/download/windows) and the iPhone
   (App Store), and sign in to the **same** free account on both.
2. In the Tailscale admin console, DNS page, enable **MagicDNS** and **HTTPS certificates**.
3. On the laptop: `scripts\windows\tailscale-serve.ps1`. It prints an address like
   `https://eta-01.your-tailnet.ts.net`.

## 3. Install the app on the iPhone

1. With Tailscale on, open that `https://…ts.net` address in **Safari**.
2. Enter the pairing code from the hub window (or create one: `tinsel-hub pair`).
3. Share → **Add to Home Screen**. Open Lumen from the Home Screen from now on.
4. Allow the microphone when you first tap the mic.
5. Test from mobile data (Wi-Fi off): "Open VS Code on my laptop and open the Tinsel project."

## 4. Choose the model (recommended once)

With Ollama running:

```powershell
.venv\Scripts\python scripts\benchmark_models.py --pull
```

It tests tool-calling accuracy, speed and VRAM for several small models and writes
`benchmarks\results-*.md`. Set the winner in `%LOCALAPPDATA%\TinselConnect\hub-config.json`:

```json
{"ollama_model": "gemma4:e4b"}
```

Other settings there: `model_provider` (`ollama` or `rules`), `ollama_keep_alive` (how long
the model stays loaded after use; default 5 minutes), `ollama_num_ctx`, `port`,
`whisper_model`, `offline_queue_s`.

## Troubleshooting

| Symptom | Fix |
|---|---|
| Phone says "Can't reach the hub" | Laptop on? Hub running? Tailscale connected on both? `tailscale serve status` shows the mapping? |
| "No laptop or computer is paired yet" | Pair the agent (step 1) and start it |
| Laptop shows offline in Devices | Agent not running, or its token was revoked: pair it again |
| Screenshot fails | The agent must run in your logged-in desktop session (not as a service) and the laptop must be unlocked |
| "'tests' is not an approved command" | Add it to `commands` in the agent config |
| Replies are slow | Check `ollama ps` shows "100% GPU"; the first reply after 5 idle minutes reloads the model (about 45 s for gemma4:e4b). `model_provider: rules` answers core commands instantly with no model |
| Microphone button does nothing | The page must be opened over `https://` (Tailscale address), not `http://` |
| Agent shows offline right after pairing, log says the token was rejected | The pairing went into a different hub database. Run `tinsel-hub` and `tinsel-agent` commands from a normal PowerShell window as your own user (tools that sandbox `%LOCALAPPDATA%` write elsewhere), then pair again |
| Laptop keeps dropping offline | Set Windows "sleep when plugged in" to Never; Lumen can't act while the laptop sleeps |
| Logs | `%LOCALAPPDATA%\TinselConnect\hub.log` and `…\agent\agent.log` |

## Spotify (optional, needs Premium)

1. Sign in at developer.spotify.com, open the Dashboard and create an app. Tick
   **Web API**. As the redirect URI, add the one shown in Lumen's Settings → Spotify
   (for ETA-01: `https://eta-01.tail48612b.ts.net/api/spotify/callback`).
2. Copy the app's **Client ID** (not the secret) into Settings → Spotify and tap
   **Connect Spotify**, then approve on Spotify's page.
3. If Spotify says your account isn't registered for the app, add your Spotify email
   under the app's **User Management**.

Without Premium, media keys (`pause`, `next song`, volume) and opening Spotify still work.
