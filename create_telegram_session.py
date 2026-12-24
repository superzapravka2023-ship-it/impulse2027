"""Run LOCALLY on your Mac. Never upload the result to GitHub or send it in chat."""
import asyncio,getpass
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.types import Channel
from strategy import SOURCE
async def main():
    api_id=int(input('Telegram api_id (my.telegram.org): ').strip())
    api_hash=getpass.getpass('Telegram api_hash: ').strip()
    client=TelegramClient(StringSession(),api_id,api_hash)
    await client.start(phone=lambda:input('Your Telegram phone (international): ').strip(),
                       code_callback=lambda:getpass.getpass('Telegram login code: '),
                       password=lambda:getpass.getpass('Telegram 2FA password: '))
    try:
        me=await client.get_me()
        if me.bot:raise RuntimeError('Use a personal user account')
        ch=await client.get_entity(SOURCE)
        if not isinstance(ch,Channel) or not ch.broadcast or ch.username.lower()!=SOURCE.lower():
            raise RuntimeError('Source channel cannot be resolved')
        if getattr(ch,'left',False):
            raise RuntimeError('Join @Impulse_ITradingBot in Telegram first, then run script again.')
        print('\nTELEGRAM_ADMIN_ID (your personal user ID):',me.id)
        print('\nTG_STRING_SESSION (secret; copy directly to Railway Variables):\n'+client.session.save())
        print('\nDo not send this string to anyone. Revoke under Telegram Settings > Devices if leaked.')
    finally:await client.disconnect()
if __name__=='__main__':asyncio.run(main())
