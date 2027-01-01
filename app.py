"""Telegram reader + control bot + Bybit DEMO/LIVE engine."""
import os,sys,time,signal,logging,threading,queue,asyncio,json,urllib.request,urllib.parse,html
from pathlib import Path
from bybit import Bybit
from market_ws import QuoteFeed
from fast_ladder import FastLadder,SweepClock
from engine import Engine, StatusNotice, MINSK
from dataclasses import dataclass
from pnl_chart import summarize, render, caption
from uuid import uuid4
from state import Store
from strategy import SOURCE,COOLDOWN_SECONDS

LOG=logging.getLogger('impulse')
logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s')
logging.getLogger('telethon').setLevel(logging.WARNING)
MENU={'keyboard':[['▶️ Старт','⏸ Пауза'],['💰 Баланс','📂 Позиции'],['📊 Статистика','📡 Сигналы'],['🚫 Blacklist','✅ Unblock']],'resize_keyboard':True,'is_persistent':True}
stop=threading.Event()
class Config:
    def __init__(self):
        names=['BYBIT_API_KEY','BYBIT_API_SECRET','TELEGRAM_BOT_TOKEN','TELEGRAM_ADMIN_ID','TG_API_ID','TG_API_HASH','TG_STRING_SESSION']
        for n in names:
            v=os.getenv(n,'').strip()
            if not v or v.startswith('YOUR_'):raise RuntimeError('Не задана переменная '+n)
            setattr(self,n,v)
        self.admin=int(self.TELEGRAM_ADMIN_ID)
        self.api_id=int(self.TG_API_ID)
        if self.admin<=0 or self.api_id<=0:raise RuntimeError('Нужны числовые положительные ID пользователя и приложения')
        self.directory=os.getenv('DATA_DIR','/data')
        if os.getenv('RAILWAY_PROJECT_ID') and os.getenv('RAILWAY_VOLUME_MOUNT_PATH')!=self.directory:
            raise RuntimeError('Подключите Railway Volume к /data (DATA_DIR)')
        mode=(os.getenv('BYBIT_MODE','DEMO') or 'DEMO').strip().upper()
        if mode not in ('DEMO','LIVE','MAINNET','REAL','PROD','PRODUCTION'):
            raise RuntimeError('BYBIT_MODE must be DEMO or LIVE')
        self.bybit_mode='DEMO' if mode=='DEMO' else 'LIVE'
        self.max_age=float(os.getenv('MAX_SIGNAL_AGE_SECONDS','8'))
        if not 2<=self.max_age<=60:raise RuntimeError('MAX_SIGNAL_AGE_SECONDS: 2–60')

@dataclass(frozen=True)
class StatisticsReply:
    text: str
    series: object

def command_reply(engine, text):
    # Existing text is unchanged and still returned if chart preparation fails.
    result=engine.command(text)
    if text not in ('📊 Статистика','/stats'):return result
    try:
        series=summarize(engine.session_closed(),MINSK,unreconciled=len(engine.session_unreconciled()))
        return StatisticsReply(result,series)
    except Exception:
        LOG.warning('Statistics chart unavailable: history aggregation failed')
        return result

class TG:
    def __init__(self,token,admin,outgoing,incoming):
        self.token=token;self.admin=admin;self.outgoing=outgoing;self.incoming=incoming
    def api(self,method,body,timeout=15):
        req=urllib.request.Request('https://api.telegram.org/bot'+self.token+'/'+method,
                data=json.dumps(body).encode(),headers={'Content-Type':'application/json'})
        try:
            with urllib.request.urlopen(req,timeout=timeout) as f:r=json.load(f)
        except Exception as e:raise RuntimeError('Telegram transport: '+type(e).__name__) from None
        if not r.get('ok'):raise RuntimeError('Telegram Bot API error '+str(r.get('error_code','?')))
        return r['result']
    def send(self,text):
        # Bold alert/menu headline; escape all dynamic data, never interpret symbols as markup.
        head,sep,body=str(text)[:4000].partition('\n')
        rendered='<b>'+html.escape(head)+'</b>'+(sep+html.escape(body) if sep else '')
        self.api('sendMessage',{'chat_id':self.admin,'text':rendered,'parse_mode':'HTML','reply_markup':MENU,'link_preview_options':{'is_disabled':True}})
    def send_photo(self, image, description):
        # Telegram direct upload; no public URLs or third-party chart services.
        boundary='Impulse'+uuid4().hex
        parts=[]
        for key,value in [('chat_id',str(self.admin)),('caption',description[:1024])]:
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n'.encode()+value.encode('utf-8')+b'\r\n')
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; filename="pnl-30-days.png"\r\nContent-Type: image/png\r\n\r\n'.encode()+image+b'\r\n')
        payload=b''.join(parts)+f'--{boundary}--\r\n'.encode()
        req=urllib.request.Request('https://api.telegram.org/bot'+self.token+'/sendPhoto',
                data=payload,headers={'Content-Type':'multipart/form-data; boundary='+boundary})
        try:
            with urllib.request.urlopen(req,timeout=15) as f:r=json.load(f)
        except Exception as e:raise RuntimeError('Telegram photo transport: '+type(e).__name__) from None
        if not r.get('ok'):raise RuntimeError('Telegram photo error '+str(r.get('error_code','?')))
        return r.get('result')
    def send_statistics(self, reply):
        self.send(reply.text)
        # Render and upload in the notifier thread, never inside trading loop.
        try:self.send_photo(render(reply.series),caption(reply.series))
        except Exception:
            LOG.warning('Statistics chart was not delivered; text statistics were sent')
    def notify_loop(self):
        # Status transitions are persisted by Engine. Keep their relative
        # order and retry delivery without blocking the execution engine.
        from collections import deque
        pending=deque();next_send=0
        while not stop.is_set() or not self.outgoing.empty():
            if pending and time.monotonic()>=next_send:
                text=pending[0]
                try:
                    self.send(text)
                    self.incoming.put(('notice_ack',text.notice_id))
                    pending.popleft();next_send=0
                except Exception as e:
                    LOG.warning('Status notification not delivered, retry after 15s: %s',e)
                    next_send=time.monotonic()+15
            try:text=self.outgoing.get(timeout=.5)
            except queue.Empty:continue
            if isinstance(text,StatusNotice):
                pending.append(text)
                continue
            try:
                if isinstance(text,StatisticsReply):self.send_statistics(text)
                else:self.send(text)
            except Exception as e:LOG.warning('Notification not delivered: %s',str(e))
    def command_loop(self):
        # Secure control bot: only the owner's own private DM, not channel or bot ID.
        offset=None
        try:
            result=self.api('getUpdates',{'offset':-1,'timeout':0,'allowed_updates':['message']})
            if result:offset=result[-1]['update_id']+1
        except Exception as e:LOG.warning('Bot startup: %s',e)
        start_at=time.time()
        while not stop.is_set():
            try:
                req={'timeout':15,'allowed_updates':['message']}
                if offset is not None:req['offset']=offset
                for upd in self.api('getUpdates',req,timeout=23):
                    offset=upd['update_id']+1;m=upd.get('message') or {}
                    sender=m.get('from',{});chat=m.get('chat',{})
                    if sender.get('id')!=self.admin or chat.get('type')!='private' or chat.get('id')!=self.admin:continue
                    if int(m.get('date',0))<start_at-2:continue
                    text=m.get('text','')
                    if text:self.incoming.put(('command',text))
            except Exception as e:
                LOG.warning('Bot polling: %s',e);stop.wait(3)

async def channel_listener(config,incoming):
    from telethon import TelegramClient,events
    from telethon.sessions import StringSession
    from telethon.tl.types import Channel
    while not stop.is_set():
        client=None
        try:
            client=TelegramClient(StringSession(config.TG_STRING_SESSION),config.api_id,config.TG_API_HASH,
                                  auto_reconnect=True,connection_retries=3,request_retries=2,catch_up=False,sequential_updates=True)
            await client.connect()
            if not await client.is_user_authorized():raise RuntimeError('TG_STRING_SESSION недействительна; создайте заново')
            me=await client.get_me()
            if me.bot:raise RuntimeError('Нужна личная Telegram-сессия, не bot token')
            entity=await client.get_entity(SOURCE)
            if not isinstance(entity,Channel) or entity.username.lower()!=SOURCE.lower() or not entity.broadcast:
                raise RuntimeError('Источник не является ожидаемым публичным каналом')
            if getattr(entity,'left',False):raise RuntimeError('Подпишитесь на канал @'+SOURCE+' в личном Telegram')
            # Seed cooldown-window history without allowing trades; buffer any new events during warm-up.
            buffer=[];initializing=True
            async def handler(event):
                value=(event.id,event.date.timestamp(),event.raw_text)
                if initializing:buffer.append(value)
                else:incoming.put(('message',*value,False))
            client.add_event_handler(handler,events.NewMessage(chats=entity))
            recent=[];now=time.time()
            async for msg in client.iter_messages(entity,limit=2000):
                if msg.date.timestamp()<now-COOLDOWN_SECONDS-60:break
                recent.append((msg.id,msg.date.timestamp(),msg.raw_text))
            # Don't trade historic messages, including anything arriving before ready.
            for val in sorted(recent+buffer,key=lambda x:x[0]):
                incoming.put(('message',*val,True))
            initializing=False
            incoming.put(('live',True));LOG.info('Subscribed to @%s (read-only)',SOURCE)
            while client.is_connected() and not stop.is_set():
                await asyncio.sleep(.5)
            if not stop.is_set():raise RuntimeError('Telegram reader disconnected')
        except Exception as e:
            # Never print session, token, phone or raw exception strings from Telethon.
            LOG.warning('Telegram reader unavailable (%s). Check the session and subscription.',type(e).__name__)
            incoming.put(('live',False))
            for _ in range(10):
                if stop.is_set():break
                await asyncio.sleep(.5)
        finally:
            incoming.put(('live',False))
            if client is not None:
                try:await client.disconnect()
                except Exception:pass

def reader_thread(c,q):
    try:asyncio.run(channel_listener(c,q))
    except Exception as e:LOG.error('Reader ended: %s',type(e).__name__);q.put(('live',False))

def run():
    c=Config();store=Store(c.directory,c.BYBIT_API_KEY);feed=QuoteFeed();api=Bybit(c.BYBIT_API_KEY,c.BYBIT_API_SECRET,feed, mode=c.bybit_mode)
    incoming=queue.Queue();outgoing=queue.Queue()
    tg=TG(c.TELEGRAM_BOT_TOKEN,c.admin,outgoing,incoming);engine=Engine(api,store,outgoing.put,c.max_age,hybrid_revision=124,momentum_no_stop=True,one_circle_only=True);engine.trading_mode=c.bybit_mode;observer=FastLadder(feed);clock=SweepClock()
    feed.set_symbols(engine.s['trade']);feed.start();observer.start()
    for f,args in [(tg.command_loop,()),(tg.notify_loop,()),(reader_thread,(c,incoming))]:
        threading.Thread(target=f,args=args,daemon=True).start()
    # A running persisted state must pass reconciliation after restart
    # as well. An old/manual disabled state remains disabled.
    if store.data['enabled']:
        engine.fault('Перезапуск сервиса Railway: сверка сохранённого состояния',True)
    try:
        engine.boot()
        LOG.info('%s Cross account verified; stored enabled=%s', c.bybit_mode, store.data['enabled'])
        LOG.info('Impulse %s V12.4 Cross: %s; ожидаю канал и сверку сохранённых позиций.', engine.mode_label(), engine.fixed124_text())
    except Exception as e:
        engine.stop('Настройка Bybit: '+str(e),engine.transient(e))
    try:
        while not stop.is_set():
            try:evt=incoming.get(timeout=.10)
            except queue.Empty:evt=None
            try:
                if evt:
                    if evt[0]=='message':
                        before=set(engine.s['trade'])
                        engine.handle_message(*evt[1:4],warm=evt[4])
                        if set(engine.s['trade'])-before:
                            feed.set_symbols(engine.s['trade'])
                            # A new reservation gets prompt account proof,
                            # rather than waiting out the previous idle interval.
                            clock.urgent(time.monotonic())
                    elif evt[0]=='live':
                        old=engine.live_ok
                        engine.set_live(evt[1])
                        if old!=evt[1]:
                            LOG.info('%s %s',('Канал подключён.' if evt[1] else 'Связь с каналом потеряна; входы блокируются.'),
                                     ('Новые входы разрешены.' if evt[1] and store.data['enabled'] and engine.ready else 'Текущие тейки и защита обслуживаются.'))
                    elif evt[0]=='command':
                        outgoing.put(command_reply(engine,evt[1]))
                    elif evt[0]=='notice_ack':
                        engine.ack_notice(evt[1])
                # Observer uses only a copied immutable watchlist and public
                # WS cache. Main thread alone reconciles and submits orders.
                observer.set_watch(engine.ladder_watch())
                now=time.monotonic();hints=observer.get()
                priority=[]
                if now>=clock.fast_due:
                    priority=[sym for sym,(cycle,goal) in hints.items() if engine.s['trade'].get(sym,{}).get('base')==cycle]
                    # Older timer/legacy trades retain the previous wake logic.
                    if store.data['trade']:
                        priority+= [sym for sym in engine.fast_priority(feed) if not engine.is_v115(engine.s['trade'].get(sym,{})) and sym not in priority]
                kind=clock.due(now,priority)
                if kind:
                    if engine.ready or store.data['trade'] or store.data.get('recovery'):
                        start=time.monotonic();engine.tick(priority=priority,fast_only=(kind=='fast'))
                        if priority:LOG.info('MARKET_WS_WAKE mode=%s symbols=%s reconcile_ms=%s',kind,','.join(priority),int((time.monotonic()-start)*1000))
                    feed.set_symbols(engine.s['trade']);observer.set_watch(engine.ladder_watch())
                    clock.finished(kind,time.monotonic(),bool(priority))
            except Exception as e:
                # Preserve all exchange orders and reservations; the
                # recovery state machine is the only automatic re-enable.
                engine.stop('Ошибка API/сверки: '+str(e),engine.transient(e))
                observer.set_watch(());clock.failed(time.monotonic())
    finally:
        observer.close();feed.close();engine.save();store.close();LOG.info('Graceful stop: exchange orders remain active.')

if __name__=='__main__':
    signal.signal(signal.SIGTERM,lambda *_:stop.set())
    signal.signal(signal.SIGINT,lambda *_:stop.set())
    try:run()
    except Exception as e:
        LOG.error('Startup failed: %s',str(e));sys.exit(1)
