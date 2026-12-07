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


async def main(token: str | None, chat_id: str | None, append_chat: bool = False) -> int:
    existing = ENV_PATH.read_text(encoding="utf-8").splitlines() if ENV_PATH.is_file() else []

    def _read_existing(key: str) -> str:
        for line in existing:
            s = line.strip()
            if s.startswith(f"{key}="):
                return s.split("=", 1)[1].strip()
        return ""

    resolved_token = (token or _read_existing("AEGIS_TELEGRAM_BOT_TOKEN")).strip()
    if not resolved_token:
        print("ERROR: Pass --token YOUR_BOT_TOKEN (or set AEGIS_TELEGRAM_BOT_TOKEN in .env).")
        return 1

    base = f"https://api.telegram.org/bot{resolved_token}"
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
        async with session.get(f"{base}/getMe") as resp:
            me = await resp.json()
        if not me.get("ok"):
            print(f"ERROR: Invalid Telegram bot token: {me.get('description')}")
            return 1
        username = me["result"].get("username")
        print(f"Verified Telegram bot: @{username}")

        detected_ids: list[str] = []
        if chat_id:
            detected_ids = [c.strip() for c in chat_id.split(",") if c.strip()]
        else:
            async with session.get(f"{base}/getUpdates") as resp:
                updates = await resp.json()
            for item in updates.get("result", []):
                msg = (
                    item.get("message")
                    or item.get("channel_post")
                    or item.get("my_chat_member")
                    or {}
                )
                chat = msg.get("chat") or {}
                if chat.get("id") is not None:
                    cid = str(chat["id"])
                    if cid not in detected_ids:
                        detected_ids.append(cid)

        if not detected_ids:
            print(
                f"Bot @{username} verified, but no chat found yet.\n"
                f"Have the new user/group open https://t.me/{username} and tap START (or add the bot to the group/channel), then re-run."
            )
            return 2

        current_ids = [c.strip() for c in _read_existing("AEGIS_TELEGRAM_CHAT_ID").split(",") if c.strip()]
        final_ids = list(dict.fromkeys([*current_ids, *detected_ids])) if append_chat else list(dict.fromkeys(detected_ids))
        joined_ids = ",".join(final_ids)
        print(f"Configured Telegram chat IDs ({len(final_ids)}): {joined_ids}")

        updated = _upsert_env_key(existing, "AEGIS_TELEGRAM_BOT_TOKEN", resolved_token)
        updated = _upsert_env_key(updated, "AEGIS_TELEGRAM_CHAT_ID", joined_ids)
        ENV_PATH.write_text("\n".join(updated) + "\n", encoding="utf-8")
        print(f"Saved credentials to {ENV_PATH}")

        # Send live confirmation to newly added chat(s)
        targets = [c for c in detected_ids]
        test_text = (
            "🛡 <b>AEGIS TELEGRAM CONNECTED</b>\n"
            "This chat is now subscribed to 24/7 A-Grade Dual-Engine signals "
            "(1D Trend Breakouts + 4H Reclaim Snapbacks) and 4H Market Radar updates."
        )
        for cid in targets:
            async with session.post(
                f"{base}/sendMessage",
                json={"chat_id": cid, "text": test_text, "parse_mode": "HTML"},
            ) as resp:
                send_res = await resp.json()
            if not send_res.get("ok"):
                print(f"ERROR sending test message to {cid}: {send_res.get('description')}")
            else:
                print(f"SUCCESS: Test message delivered to chat_id={cid}!")

        print(f"\nRemember to also update GitHub Secret AEGIS_TELEGRAM_CHAT_ID to:\n  {joined_ids}")
        return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Configure Telegram push alerts for AEGIS (supports multiple chat IDs).")
    parser.add_argument("--token", default=None, help="Bot token from @BotFather (reads from .env if omitted)")
    parser.add_argument("--chat-id", default=None, help="Chat ID or comma-separated IDs (auto-detected if omitted)")
    parser.add_argument("--add", action="store_true", help="Append new chat ID(s) to existing AEGIS_TELEGRAM_CHAT_ID in .env")
    args = parser.parse_args()
    sys.exit(asyncio.run(main(args.token, args.chat_id, append_chat=args.add)))
