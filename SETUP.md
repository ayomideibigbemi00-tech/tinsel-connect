# Setup

Everything here is free. Total download is about 3 GB (mostly the AI model).

## 1. Laptop (ETA-01, Windows 11)

Prerequisites: Python 3.11 or newer (3.12 recommended; 3.14 works), Git.

```powershell
git clone https://github.com/ayomideibigbemi00-tech/tinsel-connect
cd tinsel-connect
powershell -ExecutionPolicy Bypass -File scripts\windows\setup.ps1 -InstallOllama -Voice
```

- `-InstallOllama` installs Ollama with winget and downloads the default model (`qwen3:4b`).
  Leave it out to run with built-in commands only.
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
{"ollama_model": "qwen3:4b"}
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
| Replies are slow | Use a smaller model (`qwen3:1.7b`) or `model_provider: rules`; check `nvidia-smi` shows the model on the GPU |
| Microphone button does nothing | The page must be opened over `https://` (Tailscale address), not `http://` |
| Logs | `%LOCALAPPDATA%\TinselConnect\hub.log` and `…\agent\agent.log` |
