"""Bybit public impulse scanner + Telegram control bot + execution engine."""
import os,sys,time,signal,logging,threading,queue,asyncio,json,urllib.request,urllib.parse,html,subprocess
from pathlib import Path
from bybit import Bybit
from market_ws import QuoteFeed
from bybit_signal_ws import DirectScanner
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
        names=['BYBIT_API_KEY','BYBIT_API_SECRET','TELEGRAM_BOT_TOKEN','TELEGRAM_ADMIN_ID']
        for n in names:
            v=os.getenv(n,'').strip()
            if not v or v.startswith('YOUR_'):raise RuntimeError('Не задана переменная '+n)
            setattr(self,n,v)
        self.admin=int(self.TELEGRAM_ADMIN_ID)
        if self.admin<=0:raise RuntimeError('Нужен положительный TELEGRAM_ADMIN_ID')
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

WATCHDOG_TIMEOUT=300
class LoopWatchdog:
    """A separate thread never trades or touches SQLite. Restart on a hung loop."""
    def __init__(self,stop_event,mono=time.monotonic,exit_fn=os._exit,timeout=WATCHDOG_TIMEOUT):
        self.stop=stop_event;self.mono=mono;self.exit_fn=exit_fn;self.timeout=timeout
        self.last=self.mono()
    def beat(self):self.last=self.mono()
    def check(self):
        if not self.stop.is_set() and self.mono()-self.last>self.timeout:
            LOG.critical('WATCHDOG: execution loop stalled; restart child; exchange orders remain')
            self.exit_fn(76)
            return False
        return True
    def run(self):
        while not self.stop.wait(5):
            if not self.check():return

def supervise(spawn=subprocess.Popen,stop_event=stop,mono=time.monotonic):
    """Restart one child at a time, including after an unexpected clean exit.
    A platform SIGTERM/SIGINT shuts down both; only Railway can restart an
    intentionally stopped or killed container. Telegram Pause remains persisted.
    """
    delay=5;reason=''
    while not stop_event.is_set():
        env=os.environ.copy()
        if reason:env['IMPULSE_INTERNAL_RESTART_REASON']=reason
        else:env.pop('IMPULSE_INTERNAL_RESTART_REASON',None)
        started=mono()
        child=spawn([sys.executable,'-u',str(Path(__file__).resolve()),'--worker'],env=env)
        while child.poll() is None:
            if stop_event.wait(.5):
                child.terminate()
                try:child.wait(timeout=15)
                except subprocess.TimeoutExpired:child.kill();child.wait()
                return
        code=child.wait()
        if stop_event.is_set():return
        reason='Watchdog: основной цикл завис более 300 секунд' if code==76 else f'Перезапуск процесса бота (код {code})'
        if mono()-started>=300:delay=5
        LOG.warning('SUPERVISOR: worker exit %s; restart in %ss',code,delay)
        if stop_event.wait(delay):return
        delay=min(delay*2,120)

def run():
    c=Config();store=Store(c.directory,c.BYBIT_API_KEY);feed=QuoteFeed();api=Bybit(c.BYBIT_API_KEY,c.BYBIT_API_SECRET,feed, mode=c.bybit_mode)
    incoming=queue.Queue();outgoing=queue.Queue()
    tg=TG(c.TELEGRAM_BOT_TOKEN,c.admin,outgoing,incoming);engine=Engine(api,store,outgoing.put,c.max_age,hybrid_revision=124,auto_retry_all=True,quick_zero_mode=False);engine.trading_mode=c.bybit_mode;observer=FastLadder(feed);clock=SweepClock()
    scanner=DirectScanner(seed=store.data.get("last_bybit_message",0))
    engine.signal_source="bybit";engine.source_ready=scanner.valid;engine.source_status=scanner.status
    feed.set_symbols(engine.s['trade']);feed.start();observer.start();scanner.start()
    tg_workers=[]
    for f,args in [(tg.command_loop,()),(tg.notify_loop,())]:
        worker=threading.Thread(target=f,args=args,daemon=True);worker.start();tg_workers.append(worker)
    watchdog=LoopWatchdog(stop);threading.Thread(target=watchdog.run,daemon=True,name='execution-watchdog').start()
    # A running persisted state must pass reconciliation after restart
    # as well. An old/manual disabled state remains disabled.
    if store.data.get('run_requested') is True:
        reason=os.environ.get('IMPULSE_INTERNAL_RESTART_REASON') or 'Перезапуск сервиса Railway'
        engine.fault(reason+': сверка сохранённого состояния',True)
    try:
        engine.boot()
        LOG.info('%s Cross account verified; stored enabled=%s', c.bybit_mode, store.data['enabled'])
        LOG.info('Impulse %s V12.4 Cross: %s; ожидаю WS сканер Bybit и сверку сохранённых позиций.', engine.mode_label(), engine.fixed124_text())
    except Exception as e:
        engine.stop('Настройка Bybit: '+str(e),engine.transient(e))
    try:
        while not stop.is_set():
            watchdog.beat()
            if any(t is not None and not t.is_alive() for t in [scanner.thread,observer.thread,*tg_workers]):
                engine.fault('Остановился рабочий поток сканера/защиты/Telegram; перезапуск',True)
                raise SystemExit(75)
            try:
                connected=scanner.ready()
                if engine.live_ok!=connected:
                    engine.set_live(connected)
                    LOG.info('BYBIT_SCANNER %s',scanner.status())
                engine.ensure_recovery_requested()
                try:evt=incoming.get_nowait()
                except queue.Empty:
                    sig=scanner.pop()
                    if sig is not None:evt=('bybit_signal',sig)
                    else:
                        try:evt=incoming.get(timeout=.05)
                        except queue.Empty:evt=None
                if evt:
                    if evt[0]=='bybit_signal':
                        sig=evt[1]
                        if scanner.valid(sig):
                            before=set(engine.s['trade'])
                            engine.handle_bybit_signal(sig)
                            if set(engine.s['trade'])-before:
                                feed.set_symbols(engine.s['trade'])
                                clock.urgent(time.monotonic())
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
                    if engine.ready or store.data['trade'] or store.data.get('recovery') or (store.data.get('equity_stop') and not store.data['equity_stop'].get('closed_confirmed')):
                        start=time.monotonic();engine.tick(priority=priority,fast_only=(kind=='fast'))
                        if priority:LOG.info('MARKET_WS_WAKE mode=%s symbols=%s reconcile_ms=%s',kind,','.join(priority),int((time.monotonic()-start)*1000))
                    feed.set_symbols(engine.s['trade']);observer.set_watch(engine.ladder_watch())
                    clock.finished(kind,time.monotonic(),bool(priority))
                    if engine.s.get('recovery',{} ) and engine.s['recovery'].get('hard'):
                        clock.full_due=max(clock.full_due,time.monotonic()+10)
            except Exception as e:
                # Preserve all exchange orders and reservations; the
                # recovery state machine is the only automatic re-enable.
                engine.stop('Ошибка API/сверки: '+str(e),engine.transient(e))
                observer.set_watch(());clock.failed(time.monotonic())
    finally:
        scanner.close();observer.close();feed.close();engine.save();store.close();LOG.info('Graceful stop: exchange orders remain active.')

if __name__=='__main__':
    signal.signal(signal.SIGTERM,lambda *_:stop.set())
    signal.signal(signal.SIGINT,lambda *_:stop.set())
    try:
        if '--worker' in sys.argv[1:]:run()
        else:supervise()
    except Exception as e:
        LOG.error('Startup failed: %s',str(e));sys.exit(1)
