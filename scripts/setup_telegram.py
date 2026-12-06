# scripts/setup_telegram.py
"""
One-command Telegram Bot setup for AEGIS single-operator alerts.

Usage:
  1) Message @BotFather on Telegram -> /newbot -> copy your BOT TOKEN.
  2) Open your new bot in Telegram and tap Start (or send "hi").
  3) Run:
     .\.venv\Scripts\python.exe scripts\setup_telegram.py --token "YOUR_BOT_TOKEN"
"""
from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
import sys
import aiohttp

ENV_PATH = Path(__file__).resolve().parents[1] / ".env"


def _upsert_env_key(lines: list[str], key: str, value: str) -> list[str]:
    out: list[str] = []
    replaced = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith(f"{key}=") or stripped.startswith(f"# {key}="):
            if not replaced:
                out.append(f"{key}={value}")
                replaced = True
        else:
            out.append(line)
    if not replaced:
        out.append(f"{key}={value}")
    return out


async def main(token: str, chat_id: str | None) -> int:
    base = f"https://api.telegram.org/bot{token}"
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
        async with session.get(f"{base}/getMe") as resp:
            me = await resp.json()
        if not me.get("ok"):
            print(f"ERROR: Invalid Telegram bot token: {me.get('description')}")
            return 1
        username = me["result"].get("username")
        print(f"Verified Telegram bot: @{username}")

        resolved_chat_id = chat_id
        if not resolved_chat_id:
            async with session.get(f"{base}/getUpdates") as resp:
                updates = await resp.json()
            for item in reversed(updates.get("result", [])):
                msg = item.get("message") or item.get("channel_post") or {}
                chat = msg.get("chat") or {}
                if chat.get("id") is not None:
                    resolved_chat_id = str(chat["id"])
                    break

        if not resolved_chat_id:
            print(
                f"Bot @{username} verified, but no chat found yet.\n"
                f"Open https://t.me/{username} in Telegram, tap START (or send 'hi'), then re-run this command."
            )
            return 2

        print(f"Detected Telegram chat_id: {resolved_chat_id}")

        # Save to .env
        existing = ENV_PATH.read_text(encoding="utf-8").splitlines() if ENV_PATH.is_file() else []
        updated = _upsert_env_key(existing, "AEGIS_TELEGRAM_BOT_TOKEN", token)
        updated = _upsert_env_key(updated, "AEGIS_TELEGRAM_CHAT_ID", resolved_chat_id)
        ENV_PATH.write_text("\n".join(updated) + "\n", encoding="utf-8")
        print(f"Saved credentials to {ENV_PATH}")

        # Send live confirmation alert
        test_text = (
            "AEGIS TELEGRAM CONNECTED\n"
            "Autonomous monitoring is armed for BTCUSDT, ETHUSDT, SOLUSDT, XRPUSDT, DOGEUSDT.\n"
            "Primary signals: 1d Donchian+EMA trend breakouts & 4h->1d MTF setups.\n"
            "Exit rule: 2.5x ATR stop | Trail 3.5x ATR or 10-bar opposite channel close."
        )
        async with session.post(
            f"{base}/sendMessage",
            json={"chat_id": resolved_chat_id, "text": test_text},
        ) as resp:
            send_res = await resp.json()
        if not send_res.get("ok"):
            print(f"ERROR sending test message: {send_res.get('description')}")
            return 1

        print("SUCCESS: Test message delivered to your Telegram!")
        return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Configure Telegram push alerts for AEGIS.")
    parser.add_argument("--token", required=True, help="Bot token from @BotFather")
    parser.add_argument("--chat-id", default=None, help="Optional chat ID (auto-detected if omitted)")
    args = parser.parse_args()
    sys.exit(asyncio.run(main(args.token.strip(), args.chat_id)))
