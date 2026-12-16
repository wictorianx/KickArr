"""Verify Telegram credentials, destination visibility, and bot membership.

Usage: python -m app.archive.check
"""
import asyncio
import os
import sys

import yaml
from telethon import utils

from app.archive.telegram_mtproto import TelegramMTProtoUploader, _close_client


def _telegram_entries(config):
    entries = config.get("archive", {}).get("backends", [{"type": "telegram_mtproto", "enabled": True}])
    for entry in entries:
        if isinstance(entry, str):
            entry = {"type": entry}
        if entry.get("type") in ("telegram", "telegram_bot_api", "telegram_mtproto") and entry.get("enabled", True):
            yield entry


async def _check_mtproto_target(uploader):
    client = uploader._create_client()
    try:
        await client.start(bot_token=uploader.token)
        me = await client.get_me()
        chat = await uploader._resolve_chat(client)
        await uploader._verify_send_rights(client, chat)
        print("MTProto bot auth valid: @%s" % (me.username or me.id))
        print("Destination resolved: %s (%s)" % (
            getattr(chat, "title", None) or getattr(chat, "username", None) or utils.get_peer_id(chat),
            chat.__class__.__name__,
        ))
        print("Preflight passed. No test file was sent; size limits and a real upload are not verified.")
    finally:
        await _close_client(client)


async def _check_target(uploader):
    from aiogram.enums import ChatMemberStatus

    bot = uploader._create_bot()
    try:
        me = await bot.get_me()
        chat = await bot.get_chat(uploader.chat_id)
        membership = await bot.get_chat_member(chat.id, me.id)
        print("Bot token valid: @%s" % (me.username or me.id))
        print("Destination found: %s (%s)" % (getattr(chat, "title", None) or getattr(chat, "username", None) or chat.id, chat.type))
        print("Bot membership: %s" % membership.status)
        if membership.status in (ChatMemberStatus.LEFT, ChatMemberStatus.KICKED):
            raise RuntimeError("The bot is not a member of the configured destination")
        if chat.type == "channel":
            if membership.status not in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR):
                raise RuntimeError("The bot must be an administrator to post in this channel")
            if membership.status == ChatMemberStatus.ADMINISTRATOR and not getattr(membership, "can_post_messages", False):
                raise RuntimeError("The bot administrator role does not allow posting messages")
        if membership.status == ChatMemberStatus.RESTRICTED and not getattr(membership, "can_send_documents", False):
            raise RuntimeError("The bot is restricted from sending documents in this chat")
        print("Preflight passed. This does not send a test file or verify upload-size limits.")
    finally:
        await bot.session.close()


def main() -> int:
    config_path = os.environ.get("KICKARR_CONFIG", "config/config.yaml")
    try:
        with open(config_path, "r", encoding="utf-8") as config_file:
            config = yaml.safe_load(config_file) or {}
        entries = list(_telegram_entries(config))
        if not entries:
            raise ValueError("No enabled Telegram backend is configured")
        for entry in entries:
            if entry.get("type") == "telegram_mtproto":
                uploader = TelegramMTProtoUploader(config, entry)
                print("Checking Telegram MTProto destination %s..." % uploader.name)
                asyncio.run(_check_mtproto_target(uploader))
            else:
                from app.archive.telegram import TelegramUploader
                uploader = TelegramUploader(config, entry)
                print("Checking Telegram Bot API destination %s..." % uploader.name)
                asyncio.run(_check_target(uploader))
        return 0
    except Exception as exc:
        print("Telegram preflight failed: %s" % exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
