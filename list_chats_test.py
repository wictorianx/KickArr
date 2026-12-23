import asyncio
import os
from telethon import TelegramClient

# Load env vars
from dotenv import load_dotenv
load_dotenv('/home/pi/.kickarr.env')

api_id = int(os.getenv('TELEGRAM_API_ID'))
api_hash = os.getenv('TELEGRAM_API_HASH')
bot_token = os.getenv('TELEGRAM_BOT_TOKEN')

# Use the session file path from config
session_path = os.path.abspath('data/telegram_mtproto')

client = TelegramClient(session_path, api_id, api_hash)

async def list_chats():
    await client.start(bot_token=bot_token)
    print("Chats visible to bot:")
    async for dialog in client.iter_dialogs():
        entity = dialog.entity
        title = getattr(entity, "title", None) or getattr(entity, "first_name", None) or dialog.name
        username = getattr(entity, "username", None)
        print(f"{entity.id}\t{title}\t{'@'+username if username else 'private/no username'}")

asyncio.run(list_chats())
