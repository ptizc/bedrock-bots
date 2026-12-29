# Bedrock Bots

Headless Minecraft Bedrock (1.20.x / RakNet v11) bot manager with a dark Windows GUI and CLI mode for load-testing your own Bedrock server.

## Features
- Pure-Python async RakNet v11 + Bedrock protocol (`ECDH SECP384R1`, `ES384 JWT`, `AES-256-CTR` FakeGCM, `zlib` batching).
- Dark Tkinter GUI (`gui.py` / `BedrockBots.bat`) with flicker-free table updates, live event log, and one-click log copy.
- Even multi-port balancing (`19128, 19129, 19130, 19131` or ranges `19128-19131`).
- Optional per-bot SOCKS5 UDP routing via `sing-box` (1 node = 1 bot) with automatic failover and health caching.
- Custom PNG skins from `skins/` (plus built-in random skin downloader) and unique mobile device profiles per account.
- Automatic `ModalForm` auth handling, `/stats` playtime sync, leader follow/chat commands, and background repeat loops.

## Setup
1. Install Python 3.10+ and dependencies:
   ```bash
   pip install -r requirements.txt
   ```
2. Copy `config.example.json` to `config.json` and adjust `PROTOCOL`, `GAME_VERSION`, and `PASSWORD` for your server.
3. (Optional) For per-bot isolated routing, place `sing-box.exe` from [SagerNet/sing-box](https://github.com/SagerNet/sing-box/releases) in the project directory.

## Usage
- **GUI:** double-click `BedrockBots.bat` or run `python gui.py`
- **CLI:** `python main.py --count 10 --host 127.0.0.1 --port 19132,19133`
- **Self-test (no network):** `python main.py --selftest`

## Contributors
Built by:
- **Gemini 4 Neon** — Dark GUI, SOCKS5 UDP routing & failover, skin loader, unique mobile profiles
- **Gemini 4 Carbon** — CLI runner, interactive menu, multi-port balancing, configuration
- **Gemini 4 Helium** — RakNet v11 client, Bedrock protocol core, bot session engine

