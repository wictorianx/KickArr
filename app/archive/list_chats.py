"""List chats visible to the configured MTProto bot, including private chat IDs.

Usage: python -m app.archive.list_chats
"""
import argparse
import asyncio
import os
import sys

import yaml
from telethon import TelegramClient, utils

from app.archive.telegram_mtproto import _close_client


async def _list_chats(config):
    settings = config.get("telegram", {})
    token = os.environ.get(settings.get("token_env", "TELEGRAM_BOT_TOKEN"))
    api_id_value = os.environ.get(settings.get("api_id_env", "TELEGRAM_API_ID"), "")
    api_hash = os.environ.get(settings.get("api_hash_env", "TELEGRAM_API_HASH"))
    try:
        api_id = int(api_id_value)
    except ValueError:
        api_id = 0
    if not token or api_id <= 0 or not api_hash:
        raise ValueError("Set the configured bot token, API ID, and API hash environment variables first")

    session_path = os.path.abspath(os.path.expanduser(
        settings.get("session_path", "data/telegram_mtproto")
    ))
    os.makedirs(os.path.dirname(session_path), exist_ok=True)
    client = TelegramClient(session_path, api_id, api_hash)
    try:
        await client.start(bot_token=token)
        print("Chats visible to @%s:" % ((await client.get_me()).username or "bot"))
        async for dialog in client.iter_dialogs():
            entity = dialog.entity
            title = getattr(entity, "title", None) or getattr(entity, "first_name", None) or dialog.name
            username = getattr(entity, "username", None)
            print("%s\t%s\t%s" % (
                utils.get_peer_id(entity),
                title,
                "@" + username if username else "private/no username",
            ))
    finally:
        await _close_client(client)


def main() -> int:
    parser = argparse.ArgumentParser(description="List chats visible to the configured MTProto bot")
    parser.parse_args()
    config_path = os.environ.get("KICKARR_CONFIG", "config/config.yaml")
    try:
        with open(config_path, "r", encoding="utf-8") as config_file:
            config = yaml.safe_load(config_file) or {}
        asyncio.run(_list_chats(config))
        return 0
    except Exception as exc:
        print("Could not list Telegram chats: %s" % exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
