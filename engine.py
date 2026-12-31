"""Single-owner execution engine: persisted reservations, exchange reconciliation, DEMO only."""
import time,logging
from decimal import InvalidOperation
from datetime import datetime,timezone,timedelta
from zoneinfo import ZoneInfo,ZoneInfoNotFoundError
from strategy import *
from bybit import ApiError, TransportError
from fast_ladder import Watch
from stall import STALL_ENABLED,stall_exit_due

LOG=logging.getLogger('impulse')
TERMINAL={'Filled','Cancelled','Rejected','Deactivated','PartiallyFilledCanceled','PartiallyFilledCancelled','PartillyFilledCancelled'}
ZERO_FILL_TERMINAL={'Cancelled','Rejected','Deactivated','PartiallyFilledCanceled','PartiallyFilledCancelled','PartillyFilledCancelled'}
try:MINSK=ZoneInfo('Europe/Minsk')
except ZoneInfoNotFoundError:MINSK=timezone(timedelta(hours=3))
LIQUIDATION={'BustTrade','AdlTrade','Delivery','Settle'}
class StatusNotice(str):
    """Durable pause/resume notice; ack only after Telegram confirms delivery."""
    def __new__(cls,text,notice_id):
        obj=super().__new__(cls,text);obj.notice_id=notice_id;return obj

RECOVERY_INTERVAL=10
TIME_STOP_SECONDS=8*3600 # legacy V10.9
NEGATIVE_STOP_SECONDS=120 # V11/V11.1
HYBRID_TIMER_SECONDS=55 # persisted V11.2 cohort
V113_TIMER_SECONDS=120 # new V11.3 cohort
HYBRID_MAX_SAMPLE_GAP=15 # unobserved gaps break continuity
MAX_NEGATIVE_SAMPLE_GAP=30
class Engine:
    def __init__(self,api,store,notify,max_age=12,new_time_stop=True,negative_timer=True,hybrid=True,hybrid_revision=115,impulse_feed=None,auto_retry_all=False,quick_zero_mode=False):
        self.api=api;self.store=store;self.s=store.data;self.notify=notify
        self.max_age=max_age;self.ready=False;self.last_error='';self.live_ok=False
        self.new_time_stop=new_time_stop
        self.negative_timer=negative_timer
        self.hybrid=hybrid
        if hybrid_revision not in (112,113,114,115,116,117,118,119,120,121,122,123,124):raise ValueError("Unknown hybrid revision")
        self.hybrid_revision=hybrid_revision
        self.last_positive_amend=-1e9
        self.impulse_feed=impulse_feed
        self.signal_source='telegram';self.source_ready=None;self.source_status=None
        self.auto_retry_all=bool(auto_retry_all)
        self.quick_zero_mode=bool(quick_zero_mode)
        self.equity_last_ok=0.;self.equity_last_check=-1e9
        if self.quick_zero_mode and self.s.get("equity_stop"):
            self.s["run_requested"]=False;self.s["enabled"]=False;self.s["recovery"]=None
        if hybrid_revision in (116,117,118,119,120,121,122,123,124) and not (hybrid and new_time_stop and negative_timer):raise ValueError('V11.6/11.7 requires fixed-stop execution mode')
        # A restart cannot prove uninterrupted negative PnL while offline.
        for t in self.s['trade'].values():
            if self.is_negative_timer(t):self.clear_negative_clock(t)
        self.timer_boot_pending=any(t.get('timer_only') or self.is_v115(t) for t in self.s['trade'].values())
        self.funding_at=0;self.last_sync=0;self.last_positions=[];self.last_orders=[]
        self.last_warn={}
        self.s.setdefault('recovery',None)
        self.s.setdefault('status_outbox',[])
        self.s.setdefault('notice_seq',0)
        if self.auto_retry_all:
            # Preserve explicit operator intent across every fault and restart.
            # A legacy disabled state with no recovery marker is ambiguous and
            # must never silently start. A known prior recovery is authorized.
            self.s.setdefault('run_requested',bool(self.s.get('enabled') or self.s.get('recovery')))
            if self.s['run_requested'] is not True:
                self.s['enabled']=False;self.s['recovery']=None
            elif self.s.get('recovery'):
                self.s['recovery']['auto']=True
            self.s['btc_guard_ok_at']=0
            self.s['btc_guard_checked_at']=0
        # A pre-V10.3 disabled state is intentionally NOT auto-enabled.
        self.recovery_good=0;self.recovery_next=0;self.fault_serial=0
        if self.s['recovery']:
            self.s['enabled']=False
            self.last_error=self.s['recovery']['reason']
        if 'skip_reasons' not in self.s:
            self.s['skip_reasons']={'До обновления v3':self.s['skipped']} if self.s['skipped'] else {}
        self.s.setdefault('recent_skips',[])
        self.s.setdefault('unreconciled_closed',[])
        self.s.setdefault('technical_events',[])
        self.s.setdefault('retry_counts',{'available':0,'attempts':0,'zero_fill':0,'filled':0})
        # No pending retry can cross a process restart or channel reconnection.
        self.s['retry_pending']={}
        if self.s.get('engine_version')!=10:
            # Keep the existing pause/start preference; block new entries until
            # all existing owned cycles have been reconciled and protected.
            self.s['engine_version']=10
            self.s['v9_migration_pending']=bool(self.s['trade'])
            for t in self.s['trade'].values():
                t.setdefault('risk_version',9);t['risk_ready']=False;t['v9_migrated_at']=time.time()
                t.setdefault('stop_links',[]);t.setdefault('stop_seq',0);t.setdefault('stop_link',None)
                t.setdefault('floor_goal','0');t.setdefault('confirmed_floor','0');t.setdefault('stop_state','none')
                t.setdefault('taker','.00055')
        # V10.7: explicitly migrate the risk floor of every owned saved cycle.
        # Keep the existing exchange link (and any positive protection).
        # Persist intent before API calls. Never claim confirmation until a
        # subsequent exchange snapshot confirms the actual trigger and size.
        for t in self.s['trade'].values():
            if t.get('timer_only') or self.is_v115(t):continue # Persist the risk policy for new fixed-stop cycles too.
            old=cycle_loss_floor(t)
            if old!=NEW_LOSS_FLOOR or 'loss_floor' not in t:
                t['loss_migration_from']=fmt(old)
                t['loss_migration_pending']=True
                t['loss_floor']=fmt(NEW_LOSS_FLOOR)
                LOG.info('V10.7 LOSS MIGRATION %s: %s → %s',t['symbol'],old,NEW_LOSS_FLOOR)
            if t.get('loss_migration_pending'):
                t['risk_ready']=False
                self.s['v9_migration_pending']=True
        self.save()
        for notice in self.s['status_outbox']:
            self.dispatch_notice(notice)
    @staticmethod
    def grid122_text():
        return (str(GRID122_CAPACITY)+' слота')+' · $'+'/'.join(fmt(x) for x in GRID122_SIZES)+' · доборы '+fmt(GRID122_MOVES[0]*100)+'% от входа и ещё '+fmt(GRID122_MOVES[1]*100)+'% от второго лимита · стоп '+fmt(GRID122_LOSS_FLOOR)+' после третьего уровня · лестница 0,3% чистыми'
    @staticmethod
    def grid123_text():
        return str(GRID123_CAPACITY)+' слота · $'+'/'.join(fmt(x) for x in GRID123_SIZES)+' · доборы '+fmt(GRID123_MOVES[0]*100)+'% от входа и ещё '+fmt(GRID123_MOVES[1]*100)+'% от второго лимита · стоп '+fmt(GRID123_LOSS_FLOOR)+' после третьего уровня · лестница 0,3% чистыми'
    def fixed124_text(self):
        if self.quick_zero_mode:return 'SCALP · 3 слота · $100 · быстрый Market выход при PnL ≤0 · equity STOP $50 · импульс ≥0,5%/60с · без Innovation · лестница +0,10'
        return 'FADE EARLY · 7 слотов · $100 · ×10 · стоп −5 · ≥0,35%/25с · long→short · orderbook под вход · |24h|<45% · лестница +0,10 · BE'
    def capacity(self):return V124_CAPACITY if self.hybrid_revision==124 else GRID123_CAPACITY if self.hybrid_revision==123 else GRID122_CAPACITY if self.hybrid_revision==122 else 4 if self.hybrid_revision==121 else MAX_POSITIONS
    def entry_side(self,signal_side):
        """FADE: invert impulse — signal Buy → Sell, signal Sell → Buy."""
        if signal_side=='Buy':
            return 'Sell'
        if signal_side=='Sell':
            return 'Buy'
        return signal_side
    def mode_label(self):
        return getattr(self,'trading_mode',None) or getattr(self.api,'mode','DEMO')
    def save(self):self.store.save()
    def push(self,msg,kind=None):
        # Only confirmed trade events are unsolicited Telegram messages.
        # All operational events remain visible in the Railway log.
        LOG.info('%s',msg)
        if kind not in ('entry','take','stop','time_exit'):
            self.s['technical_events'].append(dict(time=time.time(),message=str(msg)[:350]))
            self.s['technical_events']=self.s['technical_events'][-20:]
            self.save()
            return
        try:self.notify(msg)
        except Exception:LOG.warning('Notification queue failed')
    def warn(self,key,msg,interval=120,silent=False):
        if time.time()-self.last_warn.get(key,0)>=interval:
            self.last_warn[key]=time.time()
            if silent:LOG.info('%s',msg)
            else:self.push('⚠️ '+msg)
    def skip(self,reason,sig,detail=None):
        self.s['skipped']+=1
        reasons=self.s['skip_reasons'];reasons[reason]=reasons.get(reason,0)+1
        stamp=time.time()
        self.s['recent_skips'].append(dict(symbol=sig.symbol,reason=reason,detail=(detail or '')[:180],time=stamp,message_id=sig.message_id))
        self.s['recent_skips']=self.s['recent_skips'][-30:]
        LOG.info('SIGNAL SKIP %s: %s %s (msg %s)',sig.symbol,reason,detail or '',sig.message_id)
        self.save()
    def dispatch_notice(self,notice):
        try:self.notify(StatusNotice(notice['text'],notice['id']))
        except Exception:LOG.warning('Status notice queue failed; persisted for restart')
    def status_notice(self,text):
        LOG.info('%s',text)
        self.s['notice_seq']+=1
        notice=dict(id=self.s['notice_seq'],text=str(text))
        self.s['status_outbox'].append(notice)
        self.save();self.dispatch_notice(notice)
    def ack_notice(self,notice_id):
        self.s['status_outbox']=[n for n in self.s['status_outbox'] if n['id']!=notice_id]
        self.save()
    @staticmethod
    def transient(error):
        return (isinstance(error,TransportError) and error.retryable
                or isinstance(error,ApiError) and error.code in (10000,10006,10016)
                or isinstance(error,RuntimeError) and str(error).startswith('Bybit transport/response error: URLError'))
    def fault(self,reason,recoverable=False):
        # Only an already-running bot may arm auto-resume. Explicit manual
        # holds and unknown saved states never acquire permission to restart.
        if self.auto_retry_all:
            self.fault_serial+=1;self.recovery_good=0
            self.s['enabled']=False;self.ready=False;self.last_error=reason
            self.s['retry_pending'].clear()
            if self.s.get('run_requested') is True:
                episode=self.s.get('recovery')
                if not episode:
                    self.s['recovery']=dict(reason=reason,initial_reason=reason,auto=True,hard=not recoverable,started=time.time())
                    self.status_notice('⏸ АВАРИЙНАЯ ПАУЗА · '+self.mode_label()+'\n━━━━━━━━━━━━━━\nПричина: '+reason+'\n🔄 Повторяю сверку и автоматически возобновлю входы только после двух успешных проверок.')
                else:
                    episode.update(reason=reason,auto=True,hard=not recoverable)
            self.save()
            return
        self.fault_serial+=1;self.recovery_good=0
        running=self.s['enabled'];episode=self.s.get('recovery')
        self.s['enabled']=False;self.ready=False;self.last_error=reason
        self.s['retry_pending'].clear()
        if running and not episode:
            episode=dict(reason=reason,initial_reason=reason,auto=bool(recoverable),started=time.time())
            self.s['recovery']=episode
            self.status_notice('⏸ АВАРИЙНАЯ ПАУЗА · '+self.mode_label()+'\n━━━━━━━━━━━━━━\nПричина: '+reason+
                ('\n🔄 Автоматическая сверка и восстановление связи.' if recoverable else '\n⚠️ Требуется ручная проверка; автозапуск заблокирован.'))
        elif episode and episode['auto'] and not recoverable:
            episode['auto']=False;episode['reason']=reason
            self.status_notice('⚠️ ВОССТАНОВЛЕНИЕ ОСТАНОВЛЕНО · '+self.mode_label()+'\n'+reason+'\nТребуется ручная проверка.')
        elif episode and episode['auto']:
            episode['reason']=reason
        self.save()
    def account_equity(self):
        w=self.api.wallet()
        raw=w.get('account_equity',w.get('equity'))
        if w.get('equity_verified',True) is not True or raw in (None,''):raise ValueError('Нет подтверждённого equity счёта')
        equity=D(str(raw))
        if not equity.is_finite():raise ValueError('Некорректный equity счёта')
        return equity

    def equity_guard_check(self,force=False):
        if not self.quick_zero_mode:return True
        if self.s.get('equity_stop'):return False
        now=time.monotonic()
        if not force and now-self.equity_last_check<2:
            return 0<=now-self.equity_last_ok<=5
        self.equity_last_check=now
        try:equity=self.account_equity()
        except Exception as e:
            self.equity_last_ok=-1e9
            self.fault('Общий стоп: equity не подтверждён; '+type(e).__name__,True)
            return False
        self.equity_last_ok=time.monotonic()
        if equity>ACCOUNT_EQUITY_FLOOR:return True
        self.s['equity_stop']=dict(equity=fmt(equity),threshold=fmt(ACCOUNT_EQUITY_FLOOR),time=time.time())
        self.s['run_requested']=False;self.s['enabled']=False;self.s['recovery']=None
        self.ready=False;self.recovery_good=0;self.last_error='Общий STOP equity $50'
        self.s['retry_pending'].clear();self.save()
        self.status_notice(f'🔴 ОБЩИЙ СТОП · {self.mode_label()}\nEquity: {equity:.2f} USDT (порог ≤50).\nВходы заблокированы, закрываю позиции бота по Market Reduce Only. Автовосстановление НЕ снимет блок.')
        return False

    def unlock_equity_stop(self):
        if not self.quick_zero_mode or not self.s.get('equity_stop'):return 'Общий стоп не активен.'
        try:
            if self.account_equity()<=ACCOUNT_EQUITY_FLOOR:return '⚠️ Equity должен быть выше 50 USDT.'
            if self.s['trade'] or self.api.positions() or self.api.orders():return '⚠️ Сначала дождитесь полной сверки/закрытия позиций и ордеров.'
        except Exception:return '⚠️ Нет подтверждения состояния Bybit; блок оставлен.'
        self.s['equity_stop']=None;self.s['run_requested']=False;self.s['enabled']=False;self.s['recovery']=None;self.last_error='';self.save()
        return '✅ Общий стоп снят вручную. Торговля остаётся на паузе до «Старт».'

    def ensure_recovery_requested(self):
        """Watch for any lost entry permission while the operator wants RUN."""
        if not self.auto_retry_all or self.s.get('run_requested') is not True or self.s.get('equity_stop'):return
        if not self.s.get('recovery') and (not self.s.get('enabled') or not self.ready or not self.live_ok or not self.btc_recovery_safe()):
            self.fault(self.last_error or 'Автоконтроль: входы остановлены; повторная сверка',True)

    def stop(self,reason,recoverable=False):
        self.fault(reason,recoverable)
        self.warn('stop:'+reason,reason)
    def trade_stop(self,t,reason,recoverable=True):
        self.fault(reason,recoverable)
        warned=t.setdefault('reconcile_warnings',[])
        first=reason not in warned
        if first:warned.append(reason)
        self.save()
        if first:self.push('⚠️ '+reason)
        else:self.warn('recheck:'+reason,reason,120,silent=True)
    def recovery_verified(self):
        """Read-only proof after a fresh manage pass. Never reset a slot/stop."""
        if not self.live_ok or self.s.get('v9_migration_pending') or self.s.get('equity_stop'):return False
        if self.quick_zero_mode and not self.equity_guard_check():return False
        if self.auto_retry_all and (self.s.get('run_requested') is not True or not self.btc_recovery_safe()):return False
        if self.api.account().get('marginMode')!='REGULAR_MARGIN':
            self.stop('В Bybit DEMO включите Cross Margin (не Portfolio или Isolated)')
            return False
        if not self.refresh():return False
        def snapshot():
            # The final snapshot must still describe the exact same exposure
            # and resting orders. No reliance on a lone cached risk flag.
            return (sorted((p['symbol'],p.get('side'),str(p.get('size')),str(p.get('positionIdx')),str(p.get('leverage'))) for p in self.last_positions),
                    sorted((o['symbol'],o['orderLinkId'],str(o.get('side')),str(o.get('orderStatus')),str(o.get('leavesQty')),str(o.get('qty')),str(o.get('triggerPrice')),str(o.get('reduceOnly')),str(o.get('closeOnTrigger')),str(o.get('orderType')),str(o.get('triggerBy')),str(o.get('triggerDirection')),str(o.get('positionIdx'))) for o in self.last_orders))
        first=snapshot()
        positions={p['symbol']:p for p in self.last_positions}
        if set(positions)!=set(self.s['trade']):return False
        if len(positions)>MAX_POSITIONS or (self.hybrid_revision not in (117,118,119,120,121,122,123,124) and self.double_slots()>MAX_DOUBLE_POSITIONS):return False
        for sym,t in self.s['trade'].items():
            pos=positions[sym];q=dec(pos.get('size'))
            if (q<=0 or pos.get('side')!=t['side'] or int(pos.get('positionIdx',0))!=0
                or pos.get('leverage') not in ('5','5.0',5,'10','10.0',10) or not t.get('open_notified')
                or not t.get('risk_ready') or t.get('stop_exit_pending') or t.get('timer_exit_pending') or (self.is_v114(t) and t.get('avg_cancel_pending')) or t.get('entry_state')!='filled'):
                return False
            # Independent fresh execution/funding data, not just cached booleans.
            serial=self.fault_serial
            self.sync_exec(t,force=True)
            if serial!=self.fault_serial:return False
            expected=q if t['side']=='Buy' else -q
            if ledger(t['executions'].values())[0]!=expected or t.get('unmapped_exec'):
                self.recover_orders(t,flat=False,force=True)
            if serial!=self.fault_serial or t.get('unmapped_exec'):return False
            actual,cash,_,_=ledger(self.flat_executions(t),t['funding'].values())
            if actual!=expected:return False
            orders={o['orderLinkId']:o for o in self.last_orders if o.get('symbol')==sym}
            if t.get('ladder_unbounded') and t.get('tp_links'):return False
            if self.is_v115(t) and (t.get('avg_link') or t.get('timer_only') or t.get('timer_exit_links')):return False
            if t.get('grid_v121'):
                if not self.grid_snapshot_ok(t,list(orders.values()),bool(t.get('grid_frozen'))):return False
                if not t.get('grid_hard') and dec(t.get('floor_goal'))<=ZERO:
                    if t.get('stop_link') or t.get('stop_links') or any(lid not in t.get('grid_orders',{}) for lid in orders):return False
                    continue
            if t['entry'] in orders:return False
            for link in (t.get('avg_link'),):
                if not link:continue
                if link in orders:
                    if not self.s['enabled']:return False
                    if orders[link].get('side')!=t['side'] or str(orders[link].get('reduceOnly')).lower()!='false':return False
                    continue
                if self.is_v114(t):
                    if not self.average_settled(t,list(orders.values())):return False
                else:
                    order=self.api.order(sym,link)
                    if not order or order.get('symbol')!=sym or order.get('orderLinkId')!=link or order.get('orderStatus') not in TERMINAL:return False
            link=t.get('stop_link');o=orders.get(link)
            if self.is_hybrid(t):
                if t.get('timer_exit_pending') or self.timer_due(t) or not t.get('v9_stop_confirmed'):return False
                if (t.get('avg_link') and not self.is_v114(t)) or t.get('tp_links'):return False
                if not self.timer_protected(t) and not self.negative_observed(t):return False
                floor=max(HYBRID_LOSS_FLOOR,dec(t.get('confirmed_floor')))
            elif t.get('timer_only'):
                if self.timer_due(t) or (not self.is_negative_timer(t) and self.timer_deadline(t) is None):return False
                if self.is_negative_timer(t) and dec(t.get('floor_goal'))<=ZERO and not self.negative_observed(t):return False
                if dec(t.get('floor_goal'))<=ZERO and dec(t.get('confirmed_floor'))<=ZERO:
                    if link or t.get('stop_links') or t.get('stop_state')!='timer':return False
                    if any(lid!=t.get('avg_link') for lid in orders):return False
                    continue
                # Positive ladder is a real exchange stop, even in timer cohort.
                floor=dec(t.get('confirmed_floor'))
                if floor<=ZERO:return False
            else:
                hard_floor=cycle_loss_floor(t)
                floor=max(hard_floor,dec(t.get('confirmed_floor')) if t.get('v9_stop_confirmed') else hard_floor)
                if floor==ZERO:floor=hard_floor
            price=protection_price(q,t['side'],cash,dec(t.get('taker','.00055')),dec(t['tick']),floor)
            if price<=0 and t['side']=='Buy' and cash>=floor:continue
            if not (o and o.get('orderStatus')=='Untriggered'
                    and o.get('side')!=t['side'] and str(o.get('reduceOnly')).lower()=='true'
                    and str(o.get('closeOnTrigger')).lower()=='true'
                    and dec(o.get('leavesQty') or o.get('qty'))==q):return False
            if self.is_v115(t) and not self.v115_order_matches(o,t['side']):return False
            trigger=dec(o.get('triggerPrice'))
            if trigger<=0 or (trigger<price if t['side']=='Buy' else trigger>price):return False
            # No other pending entry/average/unknown stop is allowed; only
            # the currently confirmed stop and owned reduce-only take-profit.
            for lid,row in orders.items():
                if lid==link or (self.s['enabled'] and lid==t.get('avg_link')):continue
                if t.get('ladder_unbounded') or lid not in t['tp_links'] or str(row.get('reduceOnly')).lower()!='true':return False
            if t.get('tp_state') in ('intent','submitted','live') and t.get('tp_links') and t['tp_links'][-1] not in orders:
                old=self.api.order(sym,t['tp_links'][-1])
                if not old or old.get('symbol')!=sym or old.get('orderLinkId')!=t['tp_links'][-1] or old.get('orderStatus') not in TERMINAL:return False
        return self.refresh() and first==snapshot() and self.live_ok
    def try_recovery(self):
        rec=self.s.get('recovery')
        if not rec or not rec['auto'] or not self.live_ok or self.s.get('equity_stop'):return
        if self.auto_retry_all and (self.s.get('run_requested') is not True or not self.btc_recovery_safe()):
            self.recovery_good=0;return
        now=time.monotonic()
        if now<getattr(self.api,'blocked_until',0):return
        if now<self.recovery_next:return
        self.recovery_next=now+(30 if self.auto_retry_all and rec.get('hard') else RECOVERY_INTERVAL)
        try:
            serial=self.fault_serial
            self.sync_funding(force=True)
            good=self.recovery_verified() and serial==self.fault_serial
        except Exception as e:
            self.fault('Ошибка повторной сверки Bybit: '+str(e),self.transient(e))
            self.warn('auto-recovery','Автовосстановление: '+str(e),60,silent=True)
            return
        if not good:self.recovery_good=0;return
        self.recovery_good+=1
        LOG.info('AUTO_RECOVERY verified %s/2',self.recovery_good)
        if self.recovery_good<2:return
        # Two independent verified passes at least ten seconds apart.
        if not self.s.get('recovery') or not self.s['recovery']['auto']:return
        self.resume('Автоматическое восстановление')
    def resume(self,how):
        if self.s.get('equity_stop'):return False
        if self.auto_retry_all and (self.s.get('run_requested') is not True or not self.btc_recovery_safe() or not self.live_ok):
            self.recovery_good=0;return False
        old=self.s.get('recovery')
        self.s['recovery']=None;self.s['enabled']=True;self.ready=True;self.last_error=''
        self.recovery_good=0;self.s['retry_pending'].clear()
        if old:
            self.status_notice('▶️ ТОРГОВЛЯ ВОЗОБНОВЛЕНА · '+self.mode_label()+'\n━━━━━━━━━━━━━━\n✅ Входы разрешены. '+how+'.\nПозиции, ордера и защита сверены.\nПричина паузы: '+old.get('initial_reason',old['reason']))
        else:self.save()
        return True
    def boot(self):
        a=self.api.account()
        if a.get('marginMode')!='REGULAR_MARGIN':
            raise RuntimeError('В Bybit DEMO включите Cross Margin (не Portfolio или Isolated)')
        self.margin_mode='CROSS'
        # Must use a dedicated demo UTA, one-way mode, no manual positions/orders.
        if not self.refresh():
            raise RuntimeError(self.last_error or 'Не удалось сверить аккаунт')
        self.ready=not bool(self.s.get('recovery')) and not self.timer_boot_pending
        if self.ready:self.last_error=''
        self.save()
    def refresh(self):
        p=self.api.positions();o=self.api.orders()
        self.last_positions=p;self.last_orders=o
        self.last_sync=time.time()
        known=set(self.s['trade'])
        if any(x['symbol'] not in known or int(x.get('positionIdx',0))!=0 for x in p):
            self.stop('Обнаружена сторонняя или hedge-позиция. Бот не будет ею управлять.')
            return False
        for row in o:
            t=self.s['trade'].get(row.get('symbol'))
            if t and not row.get('orderLinkId') and row.get('orderId'):
                lid=t.get('order_ids',{}).get(row['orderId'])
                if lid in t['links']:row['orderLinkId']=lid
        if any(not self.owned_order(x) for x in o):
            self.stop('Обнаружен сторонний ордер. Используйте выделенный DEMO-аккаунт.')
            return False
        return True
    def owned_order(self,o):
        t=self.s['trade'].get(o.get('symbol'))
        return t is not None and (o.get('orderLinkId') or '') in t['links']
    def double_slots(self):
        # Includes reservations not yet confirmed by the exchange; old v6 cycles were all one-circle.
        return sum(t.get('circles',1)==2 for t in self.s['trade'].values())
    def set_live(self,value):
        was=self.live_ok;self.live_ok=value
        if was and not value:self.fault('Потеря связи со сканером Bybit' if self.signal_source=='bybit' else 'Потеря связи с каналом Telegram',True)
        if not value and self.s['retry_pending']:
            self.s['retry_pending'].clear();self.save()
    @staticmethod
    def confirmed_zero(order,symbol,link):
        # Never accept an ambiguous/inconsistent status or absent quantity.
        return bool(order and order.get('symbol')==symbol and order.get('orderLinkId')==link
                    and order.get('orderStatus') in ZERO_FILL_TERMINAL
                    and order.get('cumExecQty') not in ('',None) and dec(order['cumExecQty'])==ZERO)
    def release_zero_fill(self,t,order):
        sym=t['symbol'];link=t['entry']
        if not self.confirmed_zero(order,sym,link):return False
        # Require a fresh complete snapshot in addition to terminal order history.
        if any(x.get('symbol')==sym for x in self.api.positions()) or any(x.get('symbol')==sym for x in self.api.orders()):
            return False
        now=time.time();retry=bool(t.get('is_retry'))
        if retry:self.s['retry_counts']['zero_fill']+=1
        elif t.get('strategy_version',7)>=10 and self.s['enabled'] and self.live_ok and 0<=now-t.get('signal_epoch',0)<=RETRY_WINDOW_SECONDS:
            self.s['retry_pending'][sym]=dict(side=t['side'],epoch=t['signal_epoch'],message_id=t['signal_id'],entry=link,source=t.get('signal_source','telegram'))
            self.s['retry_counts']['available']+=1
        self.s['trade'].pop(sym,None)
        self.s['entry_unfilled']=self.s.get('entry_unfilled',0)+1
        self.save()
        self.push(f"ℹ️ {sym}: вход не исполнен. status={order.get('orderStatus')} cancelType={str(order.get('cancelType') or '-')[:100]} rejectReason={str(order.get('rejectReason') or '-')[:100]} executed=0; retry={'да' if retry else 'нет'} (msg {t['signal_id']})")
        return True
    def handle_message(self,message_id,epoch,text,warm=False):
        # Never advance the Telegram cursor for locally generated Bybit signals.
        if self.signal_source!='telegram':return
        if message_id<=self.s['last_message']:return
        self.s['last_message']=message_id
        self._handle_signals(parse(text,epoch,message_id),warm)
    def handle_bybit_signal(self,sig):
        if self.signal_source!='bybit' or sig.source!='bybit':return
        if not self.source_ready or not self.source_ready(sig):return
        if sig.message_id<=self.s.get('last_bybit_message',0):return
        if (not sig.percent.is_finite() or sig.percent<BYBIT_IMPULSE_THRESHOLD_PCT or
            not 0<=sig.window_seconds<=BYBIT_IMPULSE_WINDOW_SECONDS or sig.side not in ('Buy','Sell')):return
        self.s['last_bybit_message']=sig.message_id
        self._handle_signals((sig,),False)
    def _handle_signals(self,signals,warm=False):
        for sig in signals:
            epoch=sig.epoch
            self.s['signals']+=0 if warm else 1
            prev=self.s['cooldown'].get(sig.symbol)
            # Every alert (including red/green repeated dots and rejected trades) updates cooldown.
            self.s['cooldown'][sig.symbol]=max(epoch,prev or 0)
            self.save() # reserve message before any side effect
            if warm:continue
            if self.hybrid_revision in (117,118,119,120,121,122,123,124):
                if sig.circles not in V117_CIRCLES:
                    self.skip('Не 1–3 кружка',sig);continue
                if not sig.percent.is_finite() or sig.percent<=ZERO:
                    self.skip('Некорректный процент сигнала',sig);continue
                # Same-ticker repeat <=3s is blocked for BOTH directions,
                # including a confirmed zero-fill retry. No minimum impulse
                # percentage or double/triple reserved slots otherwise.
                if prev is not None and sig.epoch-prev<=V117_DUPLICATE_SECONDS:
                    self.skip('Повтор тикера ≤3 сек',sig,f'{max(0,sig.epoch-prev):.1f} сек');continue
            else:
                if sig.circles not in IMPULSE_RANGES:
                    self.skip('Не один или два кружка',sig);continue
                if not impulse_valid(sig):
                    self.skip('Импульс вне диапазона 3–5%' if sig.circles==1 else 'Импульс вне диапазона 5–7%',sig);continue
            # Only the next fresh eligible same-direction signal after an
            # explicitly confirmed zero-fill is allowed to bypass cooldown.
            pending=self.s['retry_pending'].get(sig.symbol)
            fresh=-2<=time.time()-sig.epoch<=self.max_age
            retry=None
            if pending:
                elapsed=sig.epoch-pending['epoch']
                if pending.get('source','telegram')!=sig.source or elapsed>RETRY_WINDOW_SECONDS or time.time()-pending['epoch']>RETRY_WINDOW_SECONDS+2:
                    self.s['retry_pending'].pop(sig.symbol,None);self.save()
                elif fresh and 0<=elapsed<=RETRY_WINDOW_SECONDS and sig.message_id>pending['message_id'] and self.entry_side(sig.side)==pending['side']:
                    retry=pending
                    # Consume before any check or external operation. No third try.
                    self.s['retry_pending'].pop(sig.symbol,None);self.save()
            if self.hybrid_revision not in (117,118,119,120,121,122,123,124) and prev is not None and sig.epoch-prev<COOLDOWN_SECONDS and retry is None:
                self.skip(f'Пауза по тикеру <{COOLDOWN_MINUTES} мин',sig,f'{max(0,sig.epoch-prev)/60:.1f} мин');continue
            if not fresh:
                self.skip('Устаревший сигнал',sig);continue
            if not self.s['enabled']:
                self.skip('Торговля на паузе',sig);continue
            if self.s.get('v9_migration_pending'):
                self.skip('V10: сверка стопов открытых позиций',sig);continue
            if not self.live_ok or not self.ready:
                self.skip('Нет связи или сверки',sig);continue
            try:self.enter(sig,retry)
            except ValueError as e:
                self.skip(str(e),sig)
            except ApiError as e:
                self.skip('Bybit отклонил вход',sig,f'код {e.code}: {e}')
                if self.transient(e):self.stop(f'{sig.symbol}: временная ошибка API {e}',True)
                elif e.code in (10003,10004,10005,10007,10008,10009,10010,10024,10027,10028):
                    self.stop(f'{sig.symbol}: ошибка доступа Bybit {e}',False)
                else:self.warn('entry:'+sig.symbol,f'{sig.symbol}: {e}',120,silent=True)
            except Exception as e:
                self.skip('Ошибка подготовки входа',sig,type(e).__name__)
                if self.transient(e):self.stop(f'{sig.symbol}: ошибка подготовки входа {e}',True)
                elif isinstance(e,TransportError):self.stop(f'{sig.symbol}: ошибка доступа Bybit {e}',False)
                else:self.warn('entry:'+sig.symbol,f'{sig.symbol}: ошибка подготовки входа ({type(e).__name__}).',120)
        if self.hybrid_revision in (121,122,123,124):self.s['entry_quarantine']={k:v for k,v in self.s.get('entry_quarantine',{}).items() if v>time.time()}
        cutoff=time.time()-7*86400
        self.s['cooldown']={k:v for k,v in self.s['cooldown'].items() if v>cutoff}
        self.s['retry_pending']={k:v for k,v in self.s['retry_pending'].items() if time.time()-v['epoch']<=RETRY_WINDOW_SECONDS+2}
        self.save()
    def check_impulse_entry(self,sig,bid=None,ask=None,phase='preflight'):
        if self.hybrid_revision!=116:return True,{}
        start=time.monotonic()
        try:
            ok,reason,metrics=self.impulse_feed.evaluate(sig.symbol,sig.side,200.,bid,ask) if self.impulse_feed else (False,'WS фильтр недоступен',{})
        except Exception as e:
            ok,reason,metrics=False,'WS ошибка проверки '+type(e).__name__,{}
        LOG.info('IMPULSE_CHECK %s msg=%s side=%s phase=%s pass=%s reason=%s check_ms=%.3f metrics=%s',sig.symbol,sig.message_id,sig.side,phase,ok,reason,(time.monotonic()-start)*1000,metrics)
        if not ok:self.skip('Фильтр импульса: '+reason,sig)
        return bool(ok),metrics
    def enter(self,sig,retry=None):
        if self.s.get('equity_stop'):
            self.skip('Общий STOP equity $50',sig);return
        if self.hybrid_revision in (121,122,123,124) and time.time()<self.s.get("entry_quarantine",{}).get(sig.symbol,0):
            self.skip("Временная сверка тикера после неопределённого входа",sig);return
        # V12.4 MOMENTUM: trade in signal direction.
        trade_side=self.entry_side(sig.side)
        blocked,why=self.is_blacklisted(sig.symbol)
        if blocked:
            self.skip('Blacklist',sig,why);return
        # Skip stale impulse before any API work (MAX_SIGNAL_AGE_SECONDS, default 8).
        age=time.time()-sig.epoch
        if age>self.max_age or age<-2:
            self.skip('Устаревший сигнал',sig,f'age={age:.1f}s max={self.max_age:.0f}s');return
        # V12.4 wave control: at most 2 new entries per 60 seconds.
        if self.hybrid_revision==124 and retry is None:
            now=time.time()
            stamps=[x for x in self.s.get('entry_times',[]) if now-x<V124_ENTRY_BURST_WINDOW]
            if len(stamps)>=V124_ENTRY_BURST_MAX:
                self.skip(f'Лимит входов: не больше {V124_ENTRY_BURST_MAX} за {V124_ENTRY_BURST_WINDOW} с',sig,f'{len(stamps)} за окно');return
        if sig.symbol in self.s['trade']:
            self.skip('Позиция по тикеру уже существует',sig);return
        if len(self.s['trade'])>=self.capacity():
            self.skip(f'Заняты все {self.capacity()} слотов',sig);return
        if self.hybrid_revision not in (117,118,119,120,121,122,123,124) and sig.circles==2 and self.double_slots()>=MAX_DOUBLE_POSITIONS:
            self.skip('Занят лимит двойных сигналов (2 слота)',sig);return
        if not self.check_impulse_entry(sig)[0]:return
        if not self.refresh():
            self.skip('Сверка аккаунта не пройдена',sig);return
        if len(self.last_positions)>=self.capacity():
            self.skip(f'Заняты все {self.capacity()} слотов',sig);return
        # A hybrid exposure is not considered protected merely because
        # the bot sent a request; require a fresh full-size conditional on
        # every already visible hybrid position before adding more exposure.
        for position in self.last_positions:
            previous=self.s['trade'].get(position.get('symbol'),{})
            if previous.get('grid_v121') and not previous.get('grid_hard') and dec(previous.get('floor_goal'))<=ZERO:
                if not previous.get('risk_ready') or dec(previous.get('last_q'))!=dec(position.get('size')) or not self.grid_snapshot_ok(previous,self.last_orders,False):
                    self.skip('Ожидание сверки сетки',sig);return
                continue
            if not (self.is_hybrid(previous) or self.is_v115(previous)):continue
            link=previous.get('stop_link')
            stop=next((o for o in self.last_orders if o.get('symbol')==position['symbol'] and o.get('orderLinkId')==link),None)
            try:
                q=dec(position.get('size'));actual_side=position.get('side')
                hard=cycle_loss_floor(previous)
                floor=max(hard,dec(previous.get('confirmed_floor')) if previous.get('v9_stop_confirmed') else hard)
                price=protection_price(q,actual_side,dec(previous.get('cash')),dec(previous.get('taker','.00055')),dec(previous['tick']),floor)
                trigger=dec(stop.get('triggerPrice')) if stop else ZERO
                adequate=dec(previous.get('last_q'))==q and trigger>ZERO and price>ZERO and (trigger>=price if actual_side=='Buy' else trigger<=price)
            except (ValueError,TypeError,KeyError,InvalidOperation):adequate=False
            if not (adequate and previous.get('risk_ready') and previous.get('v9_stop_confirmed') and not previous.get('timer_exit_pending') and not previous.get('stop_exit_pending') and not previous.get('avg_cancel_pending') and stop
                    and stop.get('orderStatus')=='Untriggered' and stop.get('side')!=position.get('side')
                    and (not self.is_v115(previous) or self.v115_order_matches(stop,actual_side))
                    and str(stop.get('reduceOnly')).lower()=='true' and str(stop.get('closeOnTrigger')).lower()=='true'
                    and dec(stop.get('leavesQty') or stop.get('qty'))==dec(position.get('size'))):
                self.skip('Ожидание подтверждения биржевой защиты/закрытия',sig);return
        if not self.s['enabled'] or not self.live_ok or (self.auto_retry_all and (self.s.get('run_requested') is not True or not self.btc_recovery_safe())):
            self.skip('Пауза/нет связи/BTC Guard',sig);return
        if retry is not None:
            if (not self.confirmed_zero(self.api.order(sig.symbol,retry['entry']),sig.symbol,retry['entry'])
                or any(x.get('symbol')==sig.symbol for x in self.last_positions)
                or any(x.get('symbol')==sig.symbol for x in self.last_orders)):
                self.skip('Повтор: первый нулевой вход не подтверждён',sig);return
        ins=self.api.instrument(sig.symbol)
        if not ins or ins.get('status')!='Trading' or ins.get('contractType')!='LinearPerpetual' or ins.get('settleCoin')!='USDT':
            raise ValueError('Не USDT perpetual в Trading')
        if not allowed_crypto_perpetual(ins):
            self.skip('Innovation / Pre-market / не крипто или не подтверждён symbolType',sig);return
        # Fee and spread filters intentionally off for SCALP frequency.
        # Soft band: impulse already > MAX (default 1%) → late entry, skip.
        try:
            from strategy import BYBIT_IMPULSE_MAX_PCT
            if sig.percent is not None and dec(sig.percent)>BYBIT_IMPULSE_MAX_PCT:
                self.skip('Импульс уже >'+fmt(BYBIT_IMPULSE_MAX_PCT)+'% (хвост)',sig,f'{sig.percent}%');return
        except Exception:
            pass
        # REST orderbook gate: near-mid depth must lean with the impulse (~50–200ms).
        try:
            from strategy import ORDERBOOK_LIMIT, orderbook_supports
            book=self.api.orderbook(sig.symbol, ORDERBOOK_LIMIT)
            bids=book.get('b') or book.get('bids') or []
            asks=book.get('a') or book.get('asks') or []
            # Book must support the *entry* side (already faded), not the signal.
            ok_book, detail, bid_sz, ask_sz = orderbook_supports(trade_side, bids, asks)
            if not ok_book:
                self.skip('Стакан против входа (fade)', sig, f'{detail} bid={bid_sz} ask={ask_sz}');return
        except Exception as e:
            # Fail-open on transport: do not block all entries if public OB is down.
            LOG.warning('ORDERBOOK skip-check failed %s: %s', sig.symbol, type(e).__name__)
        maker,taker,verified=self.api.fee(sig.symbol)
        if maker<ZERO:maker=ZERO
        qdata=ins['lotSizeFilter'];tick=dec(ins['priceFilter']['tickSize'])
        step=dec(qdata['qtyStep'])
        quote=self.api.ticker(sig.symbol)
        # Use the existing market snapshot: no extra REST call or sleep.
        # This gate is only for new entries and the permitted retry, never
        # for managing/averaging/exiting existing positions.
        raw_turnover=quote.get('turnover24h')
        try:
            turnover=D(str(raw_turnover))
        except (InvalidOperation, ValueError, TypeError):
            self.skip('Нет корректного оборота 24ч',sig);return
        if not turnover.is_finite() or turnover<ZERO:
            self.skip('Нет корректного оборота 24ч',sig);return
        if turnover<MIN_TURNOVER_24H:
            self.skip('Оборот 24ч <750 тыс. USDT',sig,f'{str(turnover)[:60]} USDT');return
        # Daily pump/dump: |price24hPcnt| ≥ MAX → skip (Bybit: 0.45 = 45%).
        try:
            from strategy import MAX_24H_MOVE_PCT
            raw_pc=quote.get('price24hPcnt')
            if raw_pc not in ('',None):
                frac=abs(dec(raw_pc))
                # Accept both fraction (0.45) and already-percent (45).
                pc=frac*D('100') if frac<=D('2') else frac
                if pc>=MAX_24H_MOVE_PCT:
                    self.skip('Суточный разгон, не скальп',sig,f'{pc:.2f}% за 24ч');return
        except (InvalidOperation, ValueError, TypeError, ArithmeticError):
            pass
        # Mild 1m micro-trend: same direction as signal over ~3 minutes (flat allowed).
        try:
            from strategy import TREND_ALIGN_MINUTES, micro_trend_aligned
            rows=self.api.klines(sig.symbol,'1',max(TREND_ALIGN_MINUTES+2,6))
            ok_tr, detail=micro_trend_aligned(sig.side, rows, TREND_ALIGN_MINUTES)
            if not ok_tr:
                self.skip('Минутный тренд против сигнала',sig,detail);return
        except Exception as e:
            LOG.warning('TREND_ALIGN check failed %s: %s',sig.symbol,type(e).__name__)
        bid=dec(quote.get('bid1Price'));ask=dec(quote.get('ask1Price'))
        if bid<=0 or ask<=0 or ask<bid:raise ValueError('Нет корректного стакана')
        p=ask if trade_side=='Buy' else bid
        new_hybrid=self.hybrid and self.new_time_stop and self.negative_timer
        qty=qty_for(NOTIONAL if self.hybrid_revision==124 else GRID123_SIZES[0] if self.hybrid_revision==123 else GRID122_SIZES[0] if self.hybrid_revision==122 else HYBRID_NOTIONAL if new_hybrid and self.hybrid_revision!=121 else NOTIONAL,p,step,qdata['minOrderQty'],qdata.get('minNotionalValue','0'),qdata.get('maxMktOrderQty','0'))
        if self.hybrid_revision in (121,122,123):
            sizes,moves=grid_policy({"grid_v122":self.hybrid_revision==122,"grid_v123":self.hybrid_revision==123})
            available=self.api.wallet().get("available")
            if available not in ("",None) and dec(available)<sum(sizes)/D(5)+D(".50"):
                self.skip("Недостаточная маржа для полной сетки",sig);return
            # Validate worst-case combined quantity before initial entry.
            p2=average_price(p,trade_side,tick,moves[0]);p3=average_price(p2,trade_side,tick,moves[1]);maxmarket=dec(qdata.get("maxMktOrderQty","0"))
            q2=qty_for(sizes[1],p2,step,qdata["minOrderQty"],qdata.get("minNotionalValue","0"),qdata.get("maxOrderQty","0"));q3=qty_for(sizes[2],p3,step,qdata["minOrderQty"],qdata.get("minNotionalValue","0"),qdata.get("maxOrderQty","0"))
            if maxmarket<=ZERO or qty+q2+q3>maxmarket:raise ValueError("Суммарный объём сетки превышает Market limit")
        self.api.leverage(sig.symbol)
        if sig.source=='bybit' and (not self.source_ready or not self.source_ready(sig)):
            self.skip('Потеря связи со сканером Bybit',sig);return
        if time.time()-sig.epoch>self.max_age:
            raise ValueError('Сигнал устарел при подготовке')
        ok,quality=self.check_impulse_entry(sig,bid,ask,'after_prepare')
        if not ok:return
        if self.auto_retry_all and (not self.s.get('run_requested') or not self.s.get('enabled') or not self.btc_recovery_safe()):
            self.skip('Автовосстановление/BTC Guard: вход заблокирован перед заявкой',sig);return
        if self.quick_zero_mode and not self.equity_guard_check(force=True):
            self.skip('Equity STOP / счёт не подтверждён',sig);return
        if self.quick_zero_mode and (self.s.get('equity_stop') or not self.s.get('enabled') or (sig.source=='bybit' and not self.source_ready(sig))):
            self.skip('Вход остановлен после equity проверки',sig);return
        if time.time()-sig.epoch>self.max_age:
            self.skip('Сигнал устарел после проверки equity',sig);return
        # Persist reservation prior to sending, with deterministic exchange id.
        base=link_id(sig);link=base+'e'
        t=dict(symbol=sig.symbol,side=trade_side,signal_side=sig.side,fade_v124=True,direct_momentum_v124=False,circles=sig.circles,base=base,entry=link,links=[link],entered_ms=int(time.time()*1000)-1000,
             entry_sent_ms=int(time.time()*1000),entry_state='intent',qty_step=str(step),tick=str(tick),
             minqty=str(qdata['minOrderQty']),minnotional=str(qdata.get('minNotionalValue','0')),
             maxlimit=str(qdata.get('maxOrderQty','0')),maxmarket=str(qdata.get('maxMktOrderQty','0')),maker=str(maker),fee_verified=verified,
             executions={},funding={},exec_until=0,avg_link=None,avg_state='none',avg_notified=False,
             tp_links=[],tp_seq=0,tp_state='none',open_notified=False,settle_since=0,initial=None,signal_id=sig.message_id,
             target=None,manual_warning=False,strategy_version=10,risk_version=10,ladder_unbounded=NEW_UNCAPPED,loss_floor=fmt(NEW_LOSS_FLOOR),risk_ready=False,signal_epoch=sig.epoch,is_retry=retry is not None,taker=str(max(taker,D('.00055'))),
             stop_links=[],stop_seq=0,stop_link=None,floor_goal='0',confirmed_floor='0',stop_state='none')
        if sig.source=='bybit':t.update(signal_source='bybit',signal_percent=str(sig.percent),signal_window_seconds=sig.window_seconds,signal_start_price=sig.start_price,signal_end_price=sig.end_price)
        if new_hybrid and self.hybrid_revision in (115,116,117,118,119,120,121,122,123,124):
            # Cohort marker; deliberately no software time exit or averaging.
            t.update(fixed_v115=True,timer_only=False,loss_floor=fmt(V115_LOSS_FLOOR),
                     avg_state='disabled',ladder_unbounded=True)
            if self.hybrid_revision==116:t.update(fixed_v116=True,loss_floor=fmt(V116_LOSS_FLOOR),impulse_quality=quality)
            if self.hybrid_revision==117:t.update(fixed_v117=True,loss_floor=fmt(V117_LOSS_FLOOR))
            if self.hybrid_revision==118:t.update(fixed_v118=True,loss_floor=fmt(V118_LOSS_FLOOR))
            if self.hybrid_revision==119:t.update(fixed_v119=True,loss_floor=fmt(V119_LOSS_FLOOR))
            if self.hybrid_revision==120:t.update(fixed_v120=True,loss_floor=fmt(V120_LOSS_FLOOR))
            if self.hybrid_revision==121:t.update(grid_v121=True,grid_orders={},grid_hard=False,grid_frozen=False,loss_floor=fmt(GRID_LOSS_FLOOR))
            if self.hybrid_revision==122:t.update(grid_v121=True,grid_v122=True,grid_orders={},grid_hard=False,grid_frozen=False,loss_floor=fmt(GRID122_LOSS_FLOOR))
            if self.hybrid_revision==124:
                t.update(fixed_v124=True,loss_floor=fmt(ZERO if self.quick_zero_mode else V124_LOSS_FLOOR))
                if self.quick_zero_mode:t['quick_zero_v124']=True
            if self.hybrid_revision==123:t.update(grid_v121=True,grid_v123=True,grid_fix_v1231=True,grid_orders={},grid_hard=False,grid_frozen=False,loss_floor=fmt(GRID123_LOSS_FLOOR))
        elif self.new_time_stop:
            t['timer_only']=True;t['timer_exit_links']=[];t['timer_seconds']=TIME_STOP_SECONDS
            if self.negative_timer:
                t['timer_mode']='negative_continuous';t['timer_seconds']=NEGATIVE_STOP_SECONDS
            if new_hybrid:
                t.update(hybrid_v112=True,hybrid_v113=self.hybrid_revision>=113,hybrid_v114=self.hybrid_revision==114,
                         timer_seconds=V113_TIMER_SECONDS if self.hybrid_revision>=113 else HYBRID_TIMER_SECONDS,
                         loss_floor=fmt(HYBRID_LOSS_FLOOR),avg_state='none' if self.hybrid_revision==114 else 'disabled',ladder_unbounded=True,
                         timer_market_link=None,timer_market_attempts=0)
        if retry is not None:
            t['retry_of']=retry['message_id'];self.s['retry_counts']['attempts']+=1
            LOG.info('ENTRY RETRY %s (msg %s, previous %s)',sig.symbol,sig.message_id,retry['message_id'])
        self.s['trade'][sig.symbol]=t;self.save()
        if self.hybrid_revision==116:
            # No API request has been transmitted yet. Drop only this unsent
            # local reservation if the flow has changed during persistence.
            ok,metrics=self.check_impulse_entry(sig,bid,ask,'before_send')
            if not ok or time.time()-sig.epoch>self.max_age:
                self.s['trade'].pop(sig.symbol,None)
                if retry is not None:self.s['retry_counts']['attempts']-=1
                if ok:self.skip('Сигнал устарел перед отправкой',sig)
                self.save();return
            t['impulse_quality']=metrics
        if sig.source=='bybit' and (not self.source_ready or not self.source_ready(sig) or time.time()-sig.epoch>self.max_age):
            # Reservation exists, but no exchange order has been submitted.
            self.s['trade'].pop(sig.symbol,None)
            if retry is not None:self.s['retry_counts']['attempts']-=1
            self.skip('Сигнал Bybit устарел / WS отключён перед отправкой',sig)
            self.save();return
        try:
            start_req=time.monotonic()
            LOG.info('ENTRY_REQUEST %s signal_age_ms=%s',sig.symbol,int(1000*(time.time()-sig.epoch)))
            response=self.api.create(sig.symbol,trade_side,fmt(qty),link)
            LOG.info('ENTRY_ACK %s request_ms=%s signal_age_ms=%s',sig.symbol,int(1000*(time.monotonic()-start_req)),int(1000*(time.time()-sig.epoch)))
            if response.get('orderId'):t['order_ids']={response['orderId']:link}
            t['entry_state']='submitted'
            if self.hybrid_revision==124 and retry is None:
                now=time.time()
                stamps=[x for x in self.s.get('entry_times',[]) if now-x<V124_ENTRY_BURST_WINDOW]
                stamps.append(now);self.s['entry_times']=stamps[-20:]
            self.save()
        except ApiError as e:
            if e.code in (10001,110007,110012,110017,110021,110032,110044,110045,110051,110052,110053,110054,110055,110056,110057,110058,110059,110060,110089,110090):
                # Explicit definitive rejection; there was no order creation.
                self.s['trade'].pop(sig.symbol,None);self.save();raise
            LOG.warning('ENTRY_UNKNOWN %s code=%s link=%s',sig.symbol,e.code,link)
            self.stop(f'{sig.symbol}: ответ на вход неопределён; сверка по orderLinkId',e.code not in (10003,10004,10005,10007,10008,10009,10010,10024,10027,10028))
        except Exception:
            self.stop(f'{sig.symbol}: связь потеряна при входе; сверка по orderLinkId',True)
    def sync_funding(self,force=False):
        if not self.s['trade']:return
        now=int(time.time()*1000)
        if not force and now-self.funding_at<5000:return
        low=min(max(t['entered_ms'],t.get('fund_until',0)-120000) for t in self.s['trade'].values())
        rows=self.api.funding(low,now)
        for t in self.s['trade'].values():
            for r in rows:
                if r.get('symbol')==t['symbol'] and int(r.get('transactionTime',0))>=t['entered_ms'] and r.get('id'):
                    t['funding'][r['id']]=r
            t['fund_until']=now
        self.funding_at=now;self.save()
    def collect_exec(self,t,rows,flat=False):
        # The exchange may omit orderLinkId from an execution. Only bind an
        # omitted link by an exact orderId previously verified via our own link.
        ids=t.get('order_ids',{})
        for raw in rows:
            if raw.get('symbol')!=t['symbol'] or not raw.get('execId') or int(raw.get('execTime',0))<t['entered_ms']:continue
            if raw.get('execType') in ('Funding','MovePosition',''):continue
            if dec(raw.get('execQty'))<=0:continue
            e=dict(raw);link=e.get('orderLinkId')
            if not link and e.get('orderId') in ids:
                link=ids[e['orderId']];e['orderLinkId']=link
            if link in t['links'] or e.get('execType') in LIQUIDATION:
                t.get('unmapped_exec',{}).pop(e['execId'],None)
                t['executions'][e['execId']]=e
            elif not link and e.get('orderId') and not flat:
                # DEMO can deliver executions without orderLinkId. Preserve
                # the record, freeze entries, and recover by exact exchange
                # ID before deciding whether it was owned. Never count it
                # as an owned fill or proceed with stop math while unresolved.
                pending=t.setdefault('unmapped_exec',{})
                if e['execId'] not in pending:
                    pending[e['execId']]=e
                    self.trade_stop(t,f"{t['symbol']}: исполнение без orderLinkId; сверка по ID биржи.",True)
            else:
                # A manually closed flat position is normal. Never treat an
                # unrelated same-side entry as ours; keep the safety stop.
                if not flat or e.get('side')==t['side']:
                    self.trade_stop(t,f"{t['symbol']}: обнаружено ручное исполнение; проверьте позицию.",False)
                t.get('unmapped_exec',{}).pop(e['execId'],None)
                t['executions'][e['execId']]=e
    def sync_exec(self,t,force=False,flat=False,backfill=False):
        now=int(time.time()*1000)
        if not backfill and not force and now-t['exec_until']<4500:return
        since=t['entered_ms'] if backfill else max(t['entered_ms'],t['exec_until']-120000)
        self.collect_exec(t,self.api.executions(t['symbol'],since,now),flat)
        t['exec_until']=now;self.save()
    def recover_orders(self,t,flat=True,force=False):
        # V10.8: recover active cycles too, including those created after V9.
        # A delayed/missing execution otherwise falls outside the rolling
        # two-minute window and can leave an open position unprotected forever.
        if not force and time.time()-t.get('recovery_at',0)<10:return False
        t['recovery_at']=time.time();self.save()
        ids=t.setdefault('order_ids',{})
        snapshots=t.setdefault('order_snapshots',{})
        for link in t['links']:
            order=self.api.order(t['symbol'],link)
            if not order:
                # The exchange can omit orderLinkId from history as well.
                # Only an ID already bound to this exact owned intent may
                # be queried and normalized; never guess from symbol/price.
                for saved_id,saved_link in list(ids.items()):
                    if saved_link!=link:continue
                    row=self.api.order_by_id(t['symbol'],saved_id)
                    if (row and row.get('symbol')==t['symbol'] and row.get('orderId')==saved_id
                            and row.get('orderLinkId') in ('',None,link)):
                        order={**row,'orderLinkId':link};break
            if not order or order.get('orderLinkId')!=link or order.get('symbol')!=t['symbol']:continue
            oid=order.get('orderId')
            if oid:
                if oid in ids and ids[oid]!=link:
                    self.trade_stop(t,f"{t['symbol']}: конфликт ID ордера в истории.",False);return False
                ids[oid]=link
            snapshots[link]=order
        # Rebind previously saved executions if the exchange omitted the link.
        for e in t['executions'].values():
            if not e.get('orderLinkId') and e.get('orderId') in ids:
                e['orderLinkId']=ids[e['orderId']]
        self.collect_exec(t,list(t.get('unmapped_exec',{}).values()),flat=flat)
        self.sync_exec(t,force=True,flat=flat,backfill=True)
        for oid,link in list(ids.items()):
            if link not in t['links']:continue
            rows=self.api.executions_for_order(t['symbol'],oid,t['entered_ms'],int(time.time()*1000))
            self.collect_exec(t,rows,flat=flat)
        self.save()
        return True
    def flat_executions(self,t):
        # Exact terminal cumulative quantities/value/fees can fill a gap in
        # the execution endpoint, including partial sets of executions. These
        # rows are ephemeral; later individual fills replace the aggregate.
        ex=list(t['executions'].values())
        for link in t['links']:
            o=t.get('order_snapshots',{}).get(link,{})
            if (o.get('symbol')!=t['symbol'] or o.get('orderLinkId')!=link
                or o.get('orderStatus') not in TERMINAL):continue
            expected_side=t['side'] if link in (t['entry'],t.get('avg_link')) or link in t.get('grid_orders',{}) else ('Sell' if t['side']=='Buy' else 'Buy')
            if o.get('side')!=expected_side:continue
            q=dec(o.get('cumExecQty'));value=dec(o.get('cumExecValue'))
            detail=o.get('cumFeeDetail')
            fee=detail.get('USDT') if isinstance(detail,dict) and set(detail)=={'USDT'} else (o.get('cumExecFee') if not detail else None)
            if q<=0 or value<=0 or fee in ('',None):continue
            seen=[e for e in ex if e.get('orderLinkId')==link]
            if any(e.get('side')!=expected_side for e in seen):continue
            seenq=sum((dec(e.get('execQty')) for e in seen),ZERO)
            if seenq>=q:continue
            if sum((dec(e.get('execQty'))*dec(e.get('execPrice')) for e in seen),ZERO)>value:continue
            # Preserve actual execution time when available; never invent
            # volume or fee from market quotes or position unrealised PnL.
            stamps=[int(e['execTime']) for e in seen if e.get('execTime')]
            if o.get('updatedTime'):stamps.append(int(o['updatedTime']))
            row=dict(symbol=t['symbol'],side=expected_side,execQty=fmt(q),execPrice=fmt(value/q),
                     execFee=fmt(fee),orderLinkId=link,execType='Trade')
            if stamps:row['execTime']=str(max(stamps))
            ex=[e for e in ex if e.get('orderLinkId')!=link]+[row]
        return ex
    def release_confirmed_flat(self,t):
        # Fallback only for a fully flat symbol with every submitted intent
        # explicitly terminal. Missing PnL is quarantined, not invented.
        # The operator must press Start again; never silently resume.
        now=time.time()
        since=t.setdefault('unresolved_flat_since',now)
        self.save()
        if now-since<60 or now-t.get('flat_check_at',0)<10:return False
        t['flat_check_at']=now;self.save()
        sym=t['symbol']
        for link in t['links']:
            o=self.api.order(sym,link)
            if not o or o.get('symbol')!=sym or o.get('orderLinkId')!=link or o.get('orderStatus') not in TERMINAL:
                return False
        if any(p.get('symbol')==sym for p in self.api.positions()) or any(o.get('symbol')==sym for o in self.api.orders()):
            t.pop('unresolved_flat_since',None);self.save();return False
        self.fault(f'{sym}: позиция закрыта, но PnL не сверен; требуется ручная проверка.',False)
        self.s['unreconciled_closed'].append(dict(symbol=sym,closed_at=now,trade=t))
        self.s['trade'].pop(sym,None);self.save()
        self.push(f'ℹ️ {sym}: биржа подтвердила отсутствие позиции и активных ордеров; слот освобождён. История PnL неполная, запись сохранена отдельно. Для новых входов нажмите «Старт».')
        return True
    def confirm_flat_missing_reduce(self,t,links):
        # Recovery for a stale reduce-only intent (for example an order
        # rejected with 110017 after TP closed the position). Never infer an
        # entry/average cancellation or skip an acknowledged protective order.
        sym=t['symbol'];now=time.time();links=sorted(set(links))
        known=set(t.get('order_ids',{}).values())
        snapshots=t.get('order_snapshots',{})
        executions=list(t['executions'].values())
        is_timer_intent=self.is_hybrid(t) and len(links)==1 and links[0]==t.get('timer_market_link') and links[0] in t.get('timer_exit_links',[])
        eligible=(len(links)==1 and (is_timer_intent or (links[0]==t.get('stop_link') and t.get('stop_state') in ('intent','market')))
                  and links[0] in t.get('stop_links',[])
                  and links[0] not in known and links[0] not in snapshots
                  and not any(e.get('orderLinkId')==links[0] for e in executions)
                  and now-t.get('timer_market_at' if is_timer_intent else 'stop_intent_at',now)>=60)
        if not eligible:
            t.pop('flat_reduce_proof',None);self.save();return False
        proof=t.get('flat_reduce_proof')
        if proof and proof.get('links')==links and now-proof['last']<15:return False
        try:
            if any(p.get('symbol')==sym for p in self.api.positions()) or any(o.get('symbol')==sym for o in self.api.orders()):
                t.pop('flat_reduce_proof',None);self.save();return False
            # Verify fresh complete execution history; a positive entry and
            # opposite fills must balance exactly to zero. No unknown same-side
            # execution can be treated as part of the owned position.
            self.sync_exec(t,force=True,flat=True,backfill=True)
            ex=self.flat_executions(t);actual,*_=ledger(ex,t['funding'].values())
            if (actual!=ZERO or not any(e.get('orderLinkId')==t['entry'] and dec(e.get('execQty'))>ZERO for e in ex)
                or not any(e.get('side')!=t['side'] and dec(e.get('execQty'))>ZERO for e in ex)
                or any(e.get('side')==t['side'] and e.get('orderLinkId') not in t['links'] and e.get('execType') not in LIQUIDATION for e in ex)
                or any(e.get('orderLinkId') in links for e in ex)):
                t.pop('flat_reduce_proof',None);self.save();return False
            # Exact link, not cancel-all. A successful no-op (not found)
            # plus repeated absence provides additional evidence. No risk of
            # opening exposure: this intent was always reduce-only.
            if not proof or proof.get('links')!=links:
                for link in links:self.cancel(t,link)
                proof=dict(links=links,first=now,last=now,checks=0)
            for link in links:
                if self.api.order(sym,link) is not None:
                    t.pop('flat_reduce_proof',None);self.save();return False
            if any(p.get('symbol')==sym for p in self.api.positions()) or any(o.get('symbol')==sym for o in self.api.orders()):
                t.pop('flat_reduce_proof',None);self.save();return False
        except Exception:
            t.pop('flat_reduce_proof',None);self.save();raise
        proof['checks']+=1;proof['last']=now;t['flat_reduce_proof']=proof;self.save()
        LOG.info('FLAT_REDUCE_CHECK %s link=%s checks=%s/3',sym,links[0],proof['checks'])
        if proof['checks']<3 or now-proof['first']<30:return False
        # Do not allow a new cycle for this symbol immediately after release.
        # The existing normal six-minute cooldown remains enforced.
        self.s['cooldown'][sym]=max(now,self.s['cooldown'].get(sym,0));self.save()
        return True
    def cancel(self,t,link):
        if link:self.api.cancel(t['symbol'],link)
    def place_tp(self,t,q,p):
        if t.get('ladder_unbounded'):raise RuntimeError('Финальный тейк запрещён для V10.5')
        t['tp_seq']+=1;link=t['base']+'t'+str(t['tp_seq'])
        t['links'].append(link);t['tp_links'].append(link)
        t['tp_state']='intent';t['tp_intent_at']=time.time();t['target']=fmt(p)
        self.save()
        try:
            response=self.api.create(t['symbol'],'Sell' if t['side']=='Buy' else 'Buy',fmt(q),link,fmt(p),True)
            if response.get('orderId'):t.setdefault('order_ids',{})[response['orderId']]=link
            t['tp_state']='submitted';self.save()
        except Exception:
            # On uncertain result, don't create a second order until known terminal.
            self.warn('tp:'+t['symbol'],f"{t['symbol']}: тейк не подтверждён, выполняется сверка.")
    def average_settled(self,t,orders,cancel=False):
        """Proof that the single V11.4 increasing intent cannot fill again.
        A cancellation acknowledgement is never terminal proof. No resend.
        """
        if not self.is_v114(t) or not t.get('avg_link'):return True
        sym=t['symbol'];lid=t['avg_link']
        live=next((o for o in orders if o.get('orderLinkId')==lid),None)
        if live:
            if live.get('symbol')!=sym or live.get('side')!=t['side'] or str(live.get('reduceOnly')).lower()!='false':
                self.trade_stop(t,f'{sym}: неверные параметры собственного добора.',False);return False
            if live.get('qty') not in (None,'') and dec(live['qty'])!=dec(t.get('avg_requested_qty')):
                self.trade_stop(t,f'{sym}: объём добора не соответствует намерению.',False);return False
            if not cancel and not t.get('avg_cancel_pending') and t.get('avg_state')!='live':
                t['avg_state']='live';self.save()
            if cancel:
                t['avg_cancel_pending']=True
                if time.time()-t.get('avg_cancel_at',0)>=2:
                    t['avg_cancel_at']=time.time();self.save()
                    try:self.cancel(t,lid)
                    except Exception:self.warn('avg-cancel:'+sym,f'{sym}: отмена добора ожидает подтверждения.')
                self.save()
            return False
        # Cached terminal proof is immutable; re-check open-order absence on
        # every call. A late fill is still compared with the current ledger.
        if t.get('avg_terminal'):
            t.pop('avg_cancel_pending',None)
            return dec(t.get('avg_seen_qty'))==dec(t.get('avg_terminal_qty'))
        row=self.timer_order(t,lid)
        if row and (row.get('symbol')!=sym or row.get('orderLinkId')!=lid or row.get('side') not in (None,'',t['side']) or (row.get('reduceOnly') not in (None,'') and str(row.get('reduceOnly')).lower()!='false')):
            self.trade_stop(t,f'{sym}: конфликт ID добора.',False);return False
        if row and row.get('orderStatus') in TERMINAL and row.get('cumExecQty') not in ('',None):
            filled=dec(row['cumExecQty'])
            if filled<ZERO or filled>dec(t.get('avg_requested_qty')):
                self.trade_stop(t,f'{sym}: неверный конечный объём добора.',False);return False
            t.setdefault('order_snapshots',{})[lid]=row
            t['avg_terminal']=True;t['avg_terminal_qty']=fmt(filled);t['avg_state']='filled' if filled>ZERO else 'terminal'
            t.pop('avg_cancel_pending',None);self.save()
            return dec(t.get('avg_seen_qty'))==filled
        # Only an explicit definitive create rejection with no accepted ID,
        # no order and no fill may be retired; a transport timeout never is.
        if not row and t.get('avg_definitive_reject') and lid not in t.get('order_ids',{}).values() and dec(t.get('avg_seen_qty'))==ZERO:
            t['avg_terminal']=True;t['avg_terminal_qty']='0';t['avg_state']='rejected'
            t.pop('avg_cancel_pending',None);self.save();return True
        if cancel:
            t['avg_cancel_pending']=True;self.save()
            if row and row.get('orderStatus') not in TERMINAL and time.time()-t.get('avg_cancel_at',0)>=2:
                t['avg_cancel_at']=time.time();self.save()
                try:self.cancel(t,lid)
                except Exception:self.warn('avg-cancel:'+sym,f'{sym}: отмена добора ожидает подтверждения.')
        if time.time()-t.get('avg_intent_at',time.time())>12 and not row:
            self.trade_stop(t,f'{sym}: статус добора неизвестен; сверка по ID.',True)
        return False

    def place_average(self,t,bid,ask):
        new=self.is_v114(t)
        if self.is_v115(t) or (self.is_hybrid(t) and not new) or t['avg_state']!='none' or not t['initial'] or t.get('avg_link'):return
        sym=t['symbol'];side=t['side']
        p=average_price(t['initial'],side,t['tick'],V114_ADD_MOVE if new else AVERAGE_MOVE)
        if p<=0 or (side=='Buy' and p>=ask) or (side=='Sell' and p<=bid):
            t['avg_state']='skipped';self.save();return
        try:q=qty_for(V114_ADD_NOTIONAL if new else NOTIONAL,p,t['qty_step'],t['minqty'],t['minnotional'],t['maxlimit'])
        except ValueError:
            t['avg_state']='skipped';self.save();return
        if new:
            # Re-read full-size emergency insurance, exact initial entry and
            # actual available position before introducing another live intent.
            if not self.s['enabled'] or not self.live_ok or t.get('stop_exit_pending') or t.get('timer_exit_pending') or self.timer_due(t):return
            entry=self.timer_order(t,t['entry'])
            if not entry or entry.get('orderStatus') not in TERMINAL:return
            if not self.refresh():return
            pos=next((r for r in self.last_positions if r.get('symbol')==sym),None)
            orders=[r for r in self.last_orders if r.get('symbol')==sym]
            lid=t.get('stop_link');stop=next((r for r in orders if r.get('orderLinkId')==lid),None)
            if not pos or pos.get('side')!=side or dec(pos.get('size'))!=dec(t.get('last_q')) or len(orders)!=1 or not stop:return
            q0=dec(pos['size']);trigger=dec(stop.get('triggerPrice'))
            if dec(t.get('maxmarket'))<=ZERO or q0+q>dec(t.get('maxmarket')):
                t['avg_state']='skipped';self.save();self.push(f'{sym}: полный объём после добора превышает или не позволяет подтвердить лимит Market; добор пропущен.');return
            need=protection_price(q0,side,dec(t['cash']),dec(t['taker']),dec(t['tick']),HYBRID_LOSS_FLOOR)
            if (not t.get('v9_stop_confirmed') or stop.get('orderStatus')!='Untriggered'
                or stop.get('side')==side or str(stop.get('reduceOnly')).lower()!='true' or str(stop.get('closeOnTrigger')).lower()!='true'
                or dec(stop.get('leavesQty') or stop.get('qty'))!=q0 or trigger<=ZERO
                or (trigger<need if side=='Buy' else trigger>need)):return
            # Optional available balance is supplied on some DEMO accounts;
            # the exchange independently enforces margin if absent.
            w=self.api.wallet();available=w.get('available')
            if available not in ('',None) and dec(available)<V114_ADD_NOTIONAL/D(5)+D('.50'):
                t['avg_state']='skipped';self.save();self.push(f'{sym}: недостаточно свободной маржи для одного добора.');return
            if self.timer_due(t):return
            # Reconfirm quote; never chase a crossed limit with a market buy.
            quote=self.api.ticker(sym);b=dec(quote.get('bid1Price'));a=dec(quote.get('ask1Price'))
            if not (0<b<=a) or (side=='Buy' and p>=a) or (side=='Sell' and p<=b):
                t['avg_state']='skipped';self.save();return
            if not self.refresh():return
            exact=next((r for r in self.last_positions if r.get('symbol')==sym),None)
            current=[r for r in self.last_orders if r.get('symbol')==sym]
            if not exact or exact.get('side')!=side or dec(exact.get('size'))!=q0 or len(current)!=1:return
            proof=current[0]
            if (proof.get('orderLinkId')!=lid or proof.get('orderStatus')!='Untriggered'
                or proof.get('side')==side or str(proof.get('reduceOnly')).lower()!='true' or str(proof.get('closeOnTrigger')).lower()!='true'
                or dec(proof.get('leavesQty') or proof.get('qty'))!=q0 or dec(proof.get('triggerPrice'))!=trigger):return
            if self.timer_due(t) or not self.s['enabled'] or not self.live_ok:return
        link=t['base']+'a'
        t['avg_link']=link;t['links'].append(link);t['avg_state']='intent'
        if new:t.update(avg_requested_qty=fmt(q),avg_requested_price=fmt(p),avg_intent_at=time.time(),avg_seen_qty='0')
        self.save()
        try:
            response=self.api.create(sym,side,fmt(q),link,fmt(p),False)
            if response.get('orderId'):t.setdefault('order_ids',{})[response['orderId']]=link
            t['avg_state']='submitted';self.save()
        except ApiError as e:
            if new and e.code in (10001,110003,110007,110012,110094):
                t['avg_definitive_reject']=e.code;self.save()
                self.push(f'{sym}: единственный добор отклонён биржей. Без повторной подачи.')
            elif new:self.trade_stop(t,f'{sym}: статус добора не подтверждён ({e.code}); сверка по ID.',True)
            else:self.warn('avg:'+sym,f'{sym}: усреднение не подтверждено; повторный ордер запрещён.')
        except Exception as e:
            if new:self.trade_stop(t,f'{sym}: статус добора не подтверждён; сверка по ID. {type(e).__name__}',self.transient(e))
            else:self.warn('avg:'+sym,f'{sym}: усреднение не подтверждено; повторный ордер запрещён.')
    @staticmethod
    def is_v115(t):
        return t.get('fixed_v115') is True
    @staticmethod
    def v115_order_matches(o,side):
        return bool(o and o.get('orderType')=='Market' and o.get('triggerBy')=='LastPrice'
                    and str(o.get('triggerDirection'))==('2' if side=='Buy' else '1')
                    and str(o.get('positionIdx'))=='0')
    @staticmethod
    def is_hybrid(t):
        return bool(t.get('hybrid_v112') and t.get('timer_only') and t.get('timer_mode')=='negative_continuous')
    @staticmethod
    def is_v113(t):
        # V11.2 is the shared hybrid order protocol; V11.3 adds a cycle
        # policy marker. Existing V11.2 positions retain their exact policy.
        return Engine.is_hybrid(t) and t.get('hybrid_v113') is True
    @staticmethod
    def is_v114(t):
        return Engine.is_v113(t) and t.get('hybrid_v114') is True
    @staticmethod
    def negative_seconds(t):
        if Engine.is_v113(t):return V113_TIMER_SECONDS
        return HYBRID_TIMER_SECONDS if Engine.is_hybrid(t) else NEGATIVE_STOP_SECONDS
    @staticmethod
    def display_version(t):
        if t.get('fixed_v124') is True:return '12.4'
        if t.get('grid_fix_v1231') is True:return '12.3.1'
        if t.get('grid_v123') is True:return '12.3'
        if t.get('grid_v122') is True:return '12.2'
        if t.get('grid_v121') is True:return '12.1'
        if t.get('fixed_v120') is True:return '12.0'
        if t.get('fixed_v119') is True:return '11.9'
        if t.get('fixed_v118') is True:return '11.8'
        if t.get('fixed_v117') is True:return '11.7'
        if t.get('fixed_v116') is True:return '11.6'
        if Engine.is_v115(t):return '11.5'
        if Engine.is_v114(t):return '11.4'
        if Engine.is_v113(t):return '11.3'
        if Engine.is_hybrid(t):return '11.2'
        return ('11.1' if Engine.is_negative_timer(t) else '10.9' if t.get('timer_only')
                else '10.8' if cycle_loss_floor(t)==NEW_LOSS_FLOOR
                else '10.5' if t.get('ladder_unbounded') else '10.4' if cycle_loss_floor(t)==PREVIOUS_LOSS_FLOOR
                else str(t.get('strategy_version',7)))
    @staticmethod
    def timer_protected(t):
        # Hybrid cycles stop their deadline only after real, confirmed positive protection.
        # An unconfirmed desired amendment cannot turn off the safety timer.
        if Engine.is_v114(t):
            return bool(t.get('v9_stop_confirmed') and dec(t.get('confirmed_floor'))>ZERO and dec(t.get('protected_floor'))>=dec(t.get('confirmed_floor')) and dec(t.get('protected_qty'))==dec(t.get('last_q')) and dec(t.get('last_q'))>ZERO)
        return dec(t.get('confirmed_floor'))>ZERO or (not Engine.is_hybrid(t) and dec(t.get('floor_goal'))>ZERO)
    @staticmethod
    def is_negative_timer(t):
        return not Engine.is_v115(t) and t.get('timer_only') and t.get('timer_mode')=='negative_continuous'
    @staticmethod
    def clear_negative_clock(t):
        for key in ('negative_since','negative_last_seen','negative_net'):
            t.pop(key,None)
        # A market submission, even if uncertain/partial, must finish reconciliation.
        # Only a pre-submission decision is reversible.
        if t.get('timer_exit_pending') and not t.get('timer_exit_links') and not t.get('hybrid_force_exit'):
            t.pop('timer_exit_pending',None)
            if not Engine.is_hybrid(t):t.pop('stop_exit_pending',None)
            t.pop('timer_requested_at',None)
    def negative_observed(self,t):
        last=t.get('negative_last_seen')
        return last is not None and 0<=time.monotonic()-last<=(HYBRID_MAX_SAMPLE_GAP if self.is_hybrid(t) else MAX_NEGATIVE_SAMPLE_GAP)
    def stall_observe(self,t,q,cash,quote):
        # Primary V12.4 exit: no impulse → market close (not the catastrophe -5 stop).
        if t.get('direct_momentum_v124') or not STALL_ENABLED or t.get('stall_due') or t.get('timer_exit_links'):return
        conf=dec(t.get('confirmed_floor'))
        if conf>ZERO:return  # impulse active, ladder owns it
        try:
            b,a=dec(quote.get('bid1Price')),dec(quote.get('ask1Price'))
            if not (b>0 and a>=b and q>0):return
            side=t['side'];touch=b if side=='Buy' else a
            net=exit_net(q,side,cash,touch,dec(t.get('taker','.00055')))
            if not net.is_finite():return
        except (InvalidOperation,ValueError,TypeError):return
        start=t.get('entered_ms')
        if start is None:return
        if stall_exit_due(start/1000,time.time(),conf,net):
            t['stall_due']=True;t['stall_net']=fmt(net);self.save()
            held=time.time()-start/1000
            LOG.info('STALL_DUE no_impulse %s net=%s held_s=%.1f',t['symbol'],fmt(net),held)
    def observe_negative(self,t,q,cash,quote):
        # Continuous observed net loss. No timer across an unobserved gap.
        if not self.is_negative_timer(t) or t.get('timer_exit_links'):return
        if self.timer_protected(t):
            self.clear_negative_clock(t);return
        try:
            b,a,l=(dec(quote.get(k)) for k in ('bid1Price','ask1Price','lastPrice'))
            if not all(x.is_finite() for x in (b,a,l)) or not (0<b<=a and l>0 and q>0):
                self.clear_negative_clock(t);return
            side=t['side'];touch=b if side=='Buy' else a
            est=exit_net(q,side,cash,touch*(1-STOP_SLIP if side=='Buy' else 1+STOP_SLIP),dec(t.get('taker','.00055')))
            if not est.is_finite():self.clear_negative_clock(t);return
        except (InvalidOperation,ValueError,TypeError):
            self.clear_negative_clock(t);return
        now=time.monotonic()
        if not self.negative_observed(t):self.clear_negative_clock(t)
        if est>=ZERO:self.clear_negative_clock(t)
        elif 'negative_since' not in t:t['negative_since']=now
        t['negative_last_seen']=now;t['negative_net']=fmt(est)
        # The state is persisted at the end of the manage pass and before any side effect.
        # Restart always discards continuity for unsubmitted exits.
    def timer_deadline(self,t,entry_fills=None):
        # Use actual first fill time when complete individual execution
        # timestamps exist; otherwise the persisted IOC submission time is
        # a conservative bound. Never extend on average, restart or replay.
        if self.is_v115(t) or not t.get('timer_only'):return None
        if self.is_negative_timer(t):
            start=t.get('negative_since')
            return time.time()+start+self.negative_seconds(t)-time.monotonic() if start is not None and self.negative_observed(t) else None
        if entry_fills is not None and entry_fills:
            now=int(time.time()*1000)
            raw=[e for e in t['executions'].values() if e.get('orderLinkId')==t['entry']]
            raw_qty=sum((dec(e.get('execQty')) for e in raw),ZERO)
            known_qty=sum((dec(e.get('execQty')) for e in entry_fills),ZERO)
            stamps=[int(e['execTime']) for e in raw if e.get('execTime') and t['entered_ms']<=int(e['execTime'])<=now+2000]
            start=min(stamps) if stamps and len(stamps)==len(raw) and raw_qty==known_qty else t.get('entry_sent_ms',t['entered_ms'])
            old=t.get('timer_started_ms')
            if old is None or start<old:
                t['timer_started_ms']=start;self.save()
        start=t.get('timer_started_ms')
        return (start/1000+int(t.get('timer_seconds',TIME_STOP_SECONDS))) if start is not None else None
    def timer_due(self,t):
        if self.is_v115(t):return False
        if self.is_negative_timer(t):
            return bool(t.get('timer_exit_pending') or
                (self.negative_observed(t) and t.get('negative_since') is not None
                 and time.monotonic()-t['negative_since']>=self.negative_seconds(t)
                 and not self.timer_protected(t)))
        deadline=self.timer_deadline(t)
        return bool(t.get('timer_exit_pending') or
                    (deadline is not None and time.time()>=deadline and dec(t.get('floor_goal'))<=ZERO
                     and dec(t.get('confirmed_floor'))<=ZERO))
    def timer_order(self,t,lid):
        # Exact identity lookup; terminal snapshots previously obtained
        # from Bybit are immutable. Open-order absence is separately checked.
        sym=t['symbol']
        row=self.api.order(sym,lid)
        if row and row.get('symbol')==sym and row.get('orderLinkId')==lid:return row
        for oid,link in t.get('order_ids',{}).items():
            if link!=lid:continue
            row=self.api.order_by_id(sym,oid)
            if row and row.get('symbol')==sym and row.get('orderId')==oid and row.get('orderLinkId') in ('',None,lid):
                return {**row,'orderLinkId':lid}
        row=t.get('order_snapshots',{}).get(lid)
        if row and row.get('symbol')==sym and row.get('orderLinkId')==lid and row.get('orderStatus') in TERMINAL:return row
        return None
    def hybrid_timer_exit(self,t,q):
        """Separate reduce-only IOC; the exchange emergency stop stays live.

        A timer and conditional stop may race. Never cancel the insurance
        before submitting the market exit, never reuse its order link, never
        resubmit an uncertain market request. Reconcile the exact remainder.
        """
        sym=t['symbol'];side=t['side'];opp='Sell' if side=='Buy' else 'Buy'
        t['risk_ready']=False
        if not t.get('timer_exit_pending'):
            t['timer_exit_pending']=True;t['timer_requested_at']=time.time();self.save()
            LOG.info('%s %s qty=%s deadline=%s V%s','PROTECTION_EXIT_DUE' if t.get('hybrid_force_exit') else 'TIME_STOP_DUE',sym,q,self.timer_deadline(t),self.display_version(t))
        def fresh():
            positions=self.api.positions();orders=[o for o in self.api.orders() if o.get('symbol')==sym]
            for o in orders:
                if not o.get('orderLinkId') and o.get('orderId'):
                    lid=t.get('order_ids',{}).get(o['orderId'])
                    if lid in t['links']:o['orderLinkId']=lid
            if any(not self.owned_order(o) for o in orders):
                self.trade_stop(t,f'{sym}: сторонний ордер при гибридном Time Stop.',False);return None
            pos=next((p for p in positions if p.get('symbol')==sym),None)
            if not pos or pos.get('side')!=side or int(pos.get('positionIdx',0))!=0 or dec(pos.get('size'))!=q:return None
            return {o['orderLinkId']:o for o in orders}
        opens=fresh()
        if opens is None:return
        # Never allow a delayed entry fill or an unexpected averaging order
        # to reopen exposure after the time exit.
        if (t.get('avg_link') and not self.is_v114(t)) or t.get('tp_links'):
            self.trade_stop(t,f'{sym}: Гибридный цикл обнаружил запрещённый ордер усреднения/тейка.',False);return
        if self.is_v114(t) and not self.average_settled(t,list(opens.values()),cancel=True):return
        entry=t['entry']
        if entry in opens:
            if time.time()-t.get('timer_cancel_at',0)>=2:
                t['timer_cancel_at']=time.time();self.save();self.cancel(t,entry)
            return
        row=self.timer_order(t,entry)
        if not row or row.get('orderStatus') not in TERMINAL:return
        active=t.get('stop_link')
        timer=t.get('timer_market_link')
        if any(lid not in (active,timer) for lid in opens):
            self.trade_stop(t,f'{sym}: неизвестная активная заявка гибридного цикла.',False);return
        if active:
            row=opens.get(active) or self.timer_order(t,active)
            if not row:return   # unknown insurance order: no blind competing submission
            status=row.get('orderStatus')
            if status not in TERMINAL:
                if status!='Untriggered':return # triggered protection is already executing
                # During a partial timer close, prior stop may cover more than
                # remainder: reduce-only + close-on-trigger prevents reversal.
                if (row.get('symbol')!=sym or row.get('orderLinkId')!=active
                    or row.get('side')!=opp or str(row.get('reduceOnly')).lower()!='true'
                    or str(row.get('closeOnTrigger')).lower()!='true'
                    or dec(row.get('triggerPrice'))<=ZERO or dec(row.get('leavesQty') or row.get('qty'))<=ZERO or (not self.is_v114(t) and dec(row.get('leavesQty') or row.get('qty'))<q)):
                    self.trade_stop(t,f'{sym}: аварийная защита при Time Stop не подтверждена.',False);return
            elif not t.get('timer_exit_links') and not t.get('hybrid_force_exit') and (status=='Filled' or dec(row.get('cumExecQty'))>ZERO):
                # Catastrophic stop won the race before timer submission.
                t.pop('timer_exit_pending',None);t['stop_exit_pending']=True;self.save();return
        if timer:
            row=opens.get(timer) or self.timer_order(t,timer)
            if row:
                if row.get('symbol')!=sym or row.get('orderLinkId')!=timer:
                    self.trade_stop(t,f'{sym}: неверный ID гибридного Time Stop.',False);return
                if row.get('orderStatus') not in TERMINAL:return
            else:
                reject=t.get('explicit_reduce_rejects',{}).get(timer)
                if not reject or reject.get('code')!=110017 or time.time()-reject['time']<2:return
            # Previous IOC is known terminal/definitively rejected, not merely
            # absent from the open-order response. Fresh ledger still required.
            t['timer_market_link']=None;self.save()
        actual,cash,_,_=ledger(self.flat_executions(t),t['funding'].values())
        if actual!=(q if side=='Buy' else -q):return
        if not t.get('timer_exit_links') and not t.get('hybrid_force_exit'):
            self.observe_negative(t,q,cash,self.api.ticker(sym))
            if not self.timer_due(t):self.save();return
        # Re-read quantity and orders after final quote. The still-live
        # conditional is allowed; any trigger/foreign/entry order aborts.
        confirm=fresh()
        if confirm is None:return
        if any(lid!=active for lid in confirm):return
        if active in confirm:
            current=confirm[active]
            if (current.get('orderStatus')!='Untriggered' or current.get('side')!=opp
                or str(current.get('reduceOnly')).lower()!='true'
                or str(current.get('closeOnTrigger')).lower()!='true'
                or dec(current.get('leavesQty') or current.get('qty'))<=ZERO or (not self.is_v114(t) and dec(current.get('leavesQty') or current.get('qty'))<q)):return
        elif active:
            # Require exact terminal proof if the conditional disappeared
            # between the two snapshots. A triggered order may still fill.
            absent=self.timer_order(t,active)
            if not absent or absent.get('orderStatus') not in TERMINAL:return
            if not t.get('timer_exit_links') and not t.get('hybrid_force_exit') and (absent.get('orderStatus')=='Filled' or dec(absent.get('cumExecQty'))>ZERO):return
        if time.time()-t.get('timer_market_at',0)<2:return
        if t.get('timer_market_attempts',0)>=3:
            self.trade_stop(t,f'{sym}: остаток гибридного Time Stop после трёх попыток; требуется сверка.',False);return
        t['stop_seq']=t.get('stop_seq',0)+1;link=t['base']+'s'+str(t['stop_seq'])
        t.setdefault('stop_links',[]).append(link);t.setdefault('timer_exit_links',[]).append(link);t['links'].append(link)
        t['timer_market_link']=link;t['timer_market_at']=time.time()
        t['timer_market_attempts']=t.get('timer_market_attempts',0)+1;self.save()
        try:
            stamp=time.monotonic()
            LOG.info('%s %s qty=%s due_to_request_ms=%s insurance=%s','PROTECTION_MARKET_REQUEST' if t.get('hybrid_force_exit') else 'TIME_STOP_MARKET_REQUEST',sym,fmt(q),int(1000*(time.time()-t.get('timer_requested_at',time.time()))),active or 'terminal/none')
            res=self.api.market_exit(sym,opp,fmt(q),link)
            LOG.info('%s %s request_ms=%s','PROTECTION_MARKET_ACK' if t.get('hybrid_force_exit') else 'TIME_STOP_MARKET_ACK',sym,int(1000*(time.monotonic()-stamp)))
            if res.get('orderId'):t.setdefault('order_ids',{})[res['orderId']]=link
            self.save()
        except ApiError as e:
            if e.code==110017:
                t.setdefault('explicit_reduce_rejects',{})[link]=dict(code=e.code,time=time.time());self.save()
            self.trade_stop(t,f'{sym}: гибридный Time Stop не подтверждён ({e.code}); сверка по ID.',e.code not in (10003,10004,10005,10007,10008,10009,10010,10024,10027,10028))
        except Exception as e:
            self.trade_stop(t,f'{sym}: гибридный Time Stop не подтверждён; сверка по ID. {type(e).__name__}',not isinstance(e,TransportError) or e.retryable)

    def force_hybrid_exit(self,t,q):
        if not t.get('timer_exit_links'):
            t['hybrid_force_exit']=True;t['stop_exit_pending']=True;self.save()
        self.hybrid_timer_exit(t,q)

    def timer_exit(self,t,q):
        if self.is_hybrid(t):return self.hybrid_timer_exit(t,q)
        # This is a software timer, not an exchange-hosted stop. The
        # persisted intent survives process restarts. Never open exposure.
        sym=t['symbol'];side=t['side'];opp='Sell' if side=='Buy' else 'Buy'
        t['risk_ready']=False
        if not t.get('timer_exit_pending'):
            t['timer_exit_pending']=True;t['stop_exit_pending']=True
            t['timer_requested_at']=time.time();self.save()
            LOG.info('TIME_STOP_DUE %s qty=%s deadline=%s',sym,q,self.timer_deadline(t))
        positions=self.api.positions();orders=[o for o in self.api.orders() if o.get('symbol')==sym]
        # Missing link is recognized only via its exact saved exchange ID.
        for o in orders:
            if not o.get('orderLinkId') and o.get('orderId'):
                lid=t.get('order_ids',{}).get(o['orderId'])
                if lid in t['links']:o['orderLinkId']=lid
        if any(not self.owned_order(o) for o in orders):
            self.trade_stop(t,f'{sym}: сторонний ордер при Time Stop; ручная сверка.',False);return
        pos=next((p for p in positions if p.get('symbol')==sym),None)
        if not pos or pos.get('side')!=side or int(pos.get('positionIdx',0))!=0 or dec(pos.get('size'))!=q:return
        open_ids={o['orderLinkId']:o for o in orders}
        # Cancel only our own exposure-increasing orders, then obtain
        # explicit terminal evidence. A late average fill can change size.
        for lid in (t['entry'],t.get('avg_link')):
            if not lid:continue
            if lid in open_ids:
                if time.time()-t.get('timer_cancel_at',0)>=2:
                    t['timer_cancel_at']=time.time();self.save()
                    self.cancel(t,lid)
                return
            row=self.timer_order(t,lid)
            if not row or row.get('symbol')!=sym or row.get('orderLinkId')!=lid or row.get('orderStatus') not in TERMINAL:
                return
        active=t.get('stop_link')
        if active:
            if active not in t.get('timer_exit_links',[]):
                self.trade_stop(t,f'{sym}: защитная заявка не относится к Time Stop; нужна сверка.',False);return
            row=open_ids.get(active) or self.timer_order(t,active)
            if row:
                if row.get('symbol')!=sym or row.get('orderLinkId')!=active:
                    self.trade_stop(t,f'{sym}: неверный ID Time Stop.',False);return
                if row.get('orderStatus') not in TERMINAL:return
            else:
                # A definitive reduce-only rejection is not an accepted order;
                # uncertain transport failures are never blindly retried.
                reject=t.get('explicit_reduce_rejects',{}).get(active)
                if not reject or reject.get('code')!=110017 or time.time()-reject['time']<2:return
            t['stop_link']=None;t['stop_state']='terminal';self.save()
        if any(lid!=active for lid in open_ids):return
        # Fresh quantity after terminal checks. Never submit against old
        # position snapshot or while a new exposure-increasing order exists.
        positions=self.api.positions();orders=self.api.orders()
        pos=next((p for p in positions if p.get('symbol')==sym),None)
        if not pos or pos.get('side')!=side or int(pos.get('positionIdx',0))!=0 or dec(pos.get('size'))!=q or any(o.get('symbol')==sym for o in orders):return
        if self.is_negative_timer(t) and not t.get('timer_exit_links'):
            # Re-check executable net PnL immediately before committing the
            # first exit, after cancelling the add and verifying fresh size.
            actual,cash,_,_=ledger(self.flat_executions(t),t['funding'].values())
            if actual!=(q if side=='Buy' else -q):return
            self.observe_negative(t,q,cash,self.api.ticker(sym))
            if not self.timer_due(t):
                self.save();return
        if time.time()-t.get('stop_market_at',0)<2:return
        if t.get('stop_market_attempts',0)>=3:
            self.trade_stop(t,f'{sym}: остаток Time Stop после трёх подтверждённых попыток; ручная сверка.',False);return
        t['stop_seq']=t.get('stop_seq',0)+1;link=t['base']+'s'+str(t['stop_seq'])
        t.setdefault('stop_links',[]).append(link);t.setdefault('timer_exit_links',[]).append(link);t['links'].append(link)
        t['stop_link']=link;t['stop_state']='market';t['stop_intent_at']=time.time()
        t['stop_market_at']=time.time();t['stop_market_attempts']=t.get('stop_market_attempts',0)+1
        self.save()
        try:
            res=self.api.market_exit(sym,opp,fmt(q),link)
            if res.get('orderId'):t.setdefault('order_ids',{})[res['orderId']]=link
            self.save()
        except ApiError as e:
            if e.code==110017:
                t.setdefault('explicit_reduce_rejects',{})[link]=dict(code=e.code,time=time.time());self.save()
            self.trade_stop(t,f'{sym}: Time Stop не подтверждён ({e.code}); сверка по ID.',e.code not in (10003,10004,10005,10007,10008,10009,10010,10024,10027,10028))
        except Exception as e:
            self.trade_stop(t,f'{sym}: Time Stop не подтверждён; сверка по ID. {type(e).__name__}',not isinstance(e,TransportError) or e.retryable)
    def activation_goal(self,t,q,cash,quote):
        bid,ask,last=map(dec,(quote.get('bid1Price'),quote.get('ask1Price'),quote.get('lastPrice')))
        if not all(v.is_finite() for v in (bid,ask,last)) or not (0<bid<=ask and last>0):return ZERO
        if t.get('strategy_version',7)<8:return ZERO
        side=t['side'];taker=dec(t.get('taker','.00055'));tick=dec(t['tick'])
        if t.get('fixed_v124'):return grid_lock(q,side,cash,taker,tick,bid,ask,last,D(1),V124_LEVELS,V124_STEP)
        if t.get('grid_v121'):return grid_lock(q,side,cash,taker,tick,bid,ask,last,t.get('grid_scale','0'))
        if self.is_v115(t):return hybrid_lock(q,side,cash,taker,tick,bid,ask,last,V113_LEVELS)
        if self.is_hybrid(t):return hybrid_lock(q,side,cash,taker,tick,bid,ask,last,V113_LEVELS if self.is_v113(t) else HYBRID_LEVELS)
        gap=ACTIVATION_GAP if self.is_negative_timer(t) else LEGACY_ACTIVATION_GAP
        if t.get('ladder_unbounded'):
            return uncapped_lock(q,side,cash,taker,tick,bid,ask,last,gap)
        return eligible_lock(q,side,cash,taker,tick,bid,ask,last,V10_LOCK_LEVELS if t.get('strategy_version',7)>=10 else LOCK_LEVELS,gap)
    def ladder_watch(self):
        if not self.ready or self.s.get('recovery') or self.timer_boot_pending or self.s.get('v9_migration_pending') or time.monotonic()<getattr(self.api,'blocked_until',0):return ()
        out=[]
        for sym,t in self.s['trade'].items():
            quick=bool(t.get('quick_zero_v124') and not t.get('v9_stop_confirmed'))
            if not self.is_v115(t) or not t.get('risk_ready') or not t.get('open_notified') or (not quick and not t.get('grid_v121') and (not t.get('v9_stop_confirmed') or t.get('stop_state')!='live')) or t.get('stop_exit_pending') or t.get('timer_exit_pending') or t.get('cash') is None:continue
            if dec(t.get('last_q'))<=ZERO:continue
            out.append(Watch(sym,t['base'],t['side'],t['last_q'],t['cash'],t.get('taker','.00055'),t['tick'],t.get('floor_goal','0'),t.get('confirmed_floor','0'),bool(t.get('v118_amend_pending') and time.time()-t['v118_amend_pending'].get('sent_at',0)<12),'1' if t.get('fixed_v124') else t.get('grid_scale','') if t.get('grid_v121') else '',bool(t.get('fixed_v124')),quick))
        return tuple(out)
    def fast_priority(self,feed):
        # Read-only wake hints, never submit anything here. The owner thread
        # runs full REST position/order/ledger reconciliation before any action.
        # Ordinary polling remains active even if the WS stream is absent.
        candidates=[]
        if not self.ready or self.s.get('recovery'):return candidates
        if time.monotonic()<getattr(self.api,'blocked_until',0):return candidates
        for sym,t in self.s['trade'].items():
            if not t.get('risk_ready') or not t.get('open_notified') or t.get('stop_exit_pending') or t.get('timer_exit_pending'):continue
            quote=feed.get(sym)
            if not quote or t.get('cash') is None:continue
            try:
                q=dec(t.get('last_q'));cash=dec(t['cash'])
                if q<=ZERO:continue
                previous=max(dec(t.get('floor_goal')),dec(t.get('confirmed_floor')))
                goal=self.activation_goal(t,q,cash,quote)
                if goal>previous:
                    candidates.append((0,sym));continue
                if self.is_negative_timer(t) and not self.timer_protected(t):
                    side=t['side'];touch=dec(quote['bid1Price' if side=='Buy' else 'ask1Price'])
                    net=exit_net(q,side,cash,touch*(1-STOP_SLIP if side=='Buy' else 1+STOP_SLIP),dec(t.get('taker','.00055')))
                    old=t.get('negative_net')
                    # An observed sign change can reset/start the negative
                    # clock sooner, but errors or stale values never trigger exit.
                    if old is not None and (net>=ZERO)!=(dec(old)>=ZERO):candidates.append((1,sym))
                    elif self.timer_due(t):candidates.append((1,sym))
            except (ValueError,TypeError,InvalidOperation,KeyError):continue
        return [sym for _,sym in sorted(candidates)]
    def profit_protection(self,t,q,cash,quote,orders):
        # One persisted conditional order per cycle. Never cancel a working stop
        # just to replace it: amend it in place. A market fallback is permitted
        # only when the preceding stop is known terminal or never submitted.
        # V9 adds a loss stop to EVERY owned cycle, including V8 and legacy
        # entries from the same volume. The original TP regime is retained.
        sym=t['symbol'];side=t['side'];opposite='Sell' if side=='Buy' else 'Buy'
        t.setdefault('risk_version',9);t['risk_ready']=False
        bid=dec(quote.get('bid1Price'));ask=dec(quote.get('ask1Price'));last=dec(quote.get('lastPrice'))
        if not (bid>0 and ask>=bid and last>0):
            return bool(t.get('stop_exit_pending'))
        # Fresh DEMO fills can reject ReduceOnly for ~1s; wait before first stop.
        if not t.get('stop_link') and not t.get('v9_stop_confirmed') and not t.get('stop_exit_pending'):
            confirmed_at=t.get('entry_confirmed_at')
            if confirmed_at and time.time()-confirmed_at<1.0 and not t.get('quick_zero_v124'):
                return True
            rejects=t.get('explicit_reduce_rejects') or {}
            if rejects:
                latest=max((float(r.get('time',0)) for r in rejects.values()),default=0)
                if time.time()-latest<2.0:
                    return True
        tick=dec(t['tick']);taker=dec(t.get('taker','.00055'))
        # Positive goal is separate from initial loss protection so the
        # original averaging logic remains enabled until a profit lock.
        goal=dec(t.get('floor_goal'))
        if t.get('fixed_v124') and not t.get('v9_stop_confirmed') and not t.get('quick_zero_v124'):
            goal=ZERO
        elif t.get('strategy_version',7)>=8:
            goal=max(goal,self.activation_goal(t,q,cash,quote))
        # Never downgrade a positive stage already confirmed by a previous V8.
        goal=max(goal,dec(t.get('confirmed_floor')),ZERO)
        if self.grid_first_unconfirmed(t) and goal>ZERO and not t.get('grid_frozen'):
            # Increasing orders must be cancelled and independently settled.
            return True
        if goal>dec(t.get('floor_goal')):
            t['floor_goal']=fmt(goal);t['goal_observed_at']=time.time()
            LOG.info('LADDER_OBSERVED %s floor=%s quote=%s quote_age_ms=%s source_age_ms=%s',sym,fmt(goal),quote.get('_source','REST'),quote.get('_quote_age_ms','n/a'),quote.get('_source_age_ms','n/a'))
            if self.is_negative_timer(t) and not self.is_hybrid(t):self.clear_negative_clock(t)
            self.save()
        if t.get('quick_zero_v124') and not t.get('v9_stop_confirmed') and goal<=ZERO and not t.get('stop_link') and not t.get('stop_exit_pending'):
            t['risk_ready']=True;t['stop_state']='quick_watch';self.save();return False
        if t.get('timer_only') and not self.is_hybrid(t) and goal<=ZERO:
            if t.get('stop_link') or t.get('stop_links') or t.get('stop_exit_pending'):
                self.trade_stop(t,f'{sym}: неожиданный защитный ордер до первой ступени Time Stop.',False);return True
            # Intentionally no negative exchange stop. Readiness means the
            # timer and owned exposure are reconciled, NOT loss protection.
            if self.is_negative_timer(t):
                if not self.negative_observed(t):return True
            elif self.timer_deadline(t) is None:return True
            t['risk_ready']=True;t['stop_state']='timer';self.save();return False
        if t.get('grid_v121') and not t.get('grid_hard') and goal<=ZERO:
            t['risk_ready']=True;t['stop_state']='grid_wait';self.save();return False
        hard_floor=(dec(t.get('confirmed_floor')) if dec(t.get('confirmed_floor'))>ZERO else goal) if t.get('timer_only') and not self.is_hybrid(t) else cycle_loss_floor(t)
        # V12.4: after first ladder rung (+0.10) is confirmed, never risk full loss floor again —
        # hard floor rises at least to break-even (0 net after modeled fees/slip in protection_price).
        if t.get('fixed_v124'):
            conf=dec(t.get('confirmed_floor'))
            if conf>=V124_LEVELS[0] or t.get('v124_be_armed'):
                if not t.get('v124_be_armed'):
                    t['v124_be_armed']=True
                    LOG.info('V124_BE_ARMED %s confirmed_floor=%s → hard_floor>=%s',sym,fmt(conf),fmt(V124_BE_FLOOR))
                hard_floor=max(hard_floor,V124_BE_FLOOR)
        floor=goal if goal>ZERO else hard_floor
        migrating=bool(t.get('loss_migration_pending')) and not t.get('timer_only')
        # Only the deliberate hard-floor migration may loosen a negative stop.
        # Positive confirmed/requested steps and exits already in flight are
        # never weakened or reversed.
        widen=migrating and goal<=ZERO and not t.get('stop_exit_pending')
        def cancel_add():
            if self.is_v114(t):return self.average_settled(t,orders,cancel=True)
            if t.get('avg_link') and (any(o.get('orderLinkId')==t['avg_link'] for o in orders)
                       or t.get('avg_state') in ('intent','submitted')):
                try:self.cancel(t,t['avg_link']);t['avg_state']='protected';self.save()
                except Exception:self.warn('protect-add:'+sym,f'{sym}: не подтверждена отмена усреднения при защитном выходе.')
            return True
        avg_wait=False
        if goal>ZERO or t.get('stop_exit_pending'):
            avg_wait=not cancel_add()
            if self.is_v114(t) and t.get('stop_exit_pending'):
                self.force_hybrid_exit(t,q);return True
            if self.is_v114(t) and avg_wait:floor=hard_floor
            # A cancel or private lookup may consume the life of the public
            # quote. Get a fresh public snapshot or authenticated REST before
            # checking whether a new/amended trigger is still on the safe side.
            if quote.get('_source')=='WS':
                quote=getattr(self.api,'management_ticker',self.api.ticker)(sym)
                bid,ask,last=map(dec,(quote.get('bid1Price'),quote.get('ask1Price'),quote.get('lastPrice')))
                if not all(v.is_finite() for v in (bid,ask,last)) or not (0<bid<=ask and last>0):return True
        target=protection_price(q,side,cash,taker,tick,floor)
        hard_target=protection_price(q,side,cash,taker,tick,hard_floor)
        if target<=0:
            # If a long has already realized enough cash that even a price
            # of zero cannot breach its floor, no new conditional is needed.
            if side=='Buy' and cash>=floor:
                t['risk_ready']=True
                t.pop('loss_migration_pending',None);self.save();return False
            self.trade_stop(t,f'{sym}: защитная цена некорректна; проверьте позицию.',False);return True
        active=t.get('stop_link')
        live=next((o for o in orders if o.get('orderLinkId')==active),None) if active else None
        if active and not live:
            live=self.api.order(sym,active)
            if not live:
                rejected=t.get('explicit_reduce_rejects',{}).get(active)
                if rejected and rejected.get('code')==110017 and time.time()-rejected['time']>2 and t.get('reduce_reject_count',0)<3:
                    positions=self.api.positions();active_orders=self.api.orders()
                    actual=next((p for p in positions if p.get('symbol')==sym and p.get('side')==side and int(p.get('positionIdx',0))==0),None)
                    if actual and dec(actual.get('size'))==q and not any(o.get('orderLinkId')==active for o in active_orders):
                        # A new attempt is possible next tick only. Never
                        # forget the previous link; flat cleanup still checks it.
                        t['stop_link']=None;t['stop_state']='terminal';self.save()
                        return True
                if time.time()-t.get('stop_intent_at',0)>12:
                    self.trade_stop(t,f'{sym}: защитный ордер не найден; новые входы остановлены, проверьте Bybit.')
                return bool(t.get('stop_exit_pending'))
        if live:
            if live.get('symbol')!=sym or live.get('orderLinkId')!=active:
                self.trade_stop(t,f'{sym}: ответ защитного ордера не соответствует позиции.',False);return True
            oid=live.get('orderId')
            if oid:t.setdefault('order_ids',{})[oid]=active
            status=live.get('orderStatus')
            if status not in TERMINAL:
                # Triggered / New / partial market: let Bybit complete it;
                # never submit a competing fallback before terminal history.
                if status!='Untriggered':
                    t['stop_exit_pending']=True;t['stop_state']='triggered';self.save();cancel_add();return True
                old=dec(live.get('triggerPrice'));leaves=dec(live.get('leavesQty') or live.get('qty'))
                if old<=0 or live.get('side')!=opposite or str(live.get('reduceOnly')).lower()!='true' or str(live.get('closeOnTrigger')).lower()!='true' or (self.is_v115(t) and not self.v115_order_matches(live,side)):
                    self.trade_stop(t,f'{sym}: параметры защитного ордера не подтверждены.',False);return True
                # A hard stop must cover the actual position size, and
                # remain at least as protective as the cycle's hard floor after fees/funding.
                hard_meets=(old>=hard_target if side=='Buy' else old<=hard_target) and leaves==q
                t['risk_ready']=hard_meets and not migrating and not avg_wait
                pending=t.get('v118_amend_pending')
                if pending:
                    # Proof of the preceding amendment is the fresh exchange
                    # order showing its exact owned link, full quantity and
                    # at least the requested trigger. ACK alone never counts.
                    expected=dec(pending['trigger']);requested=dec(pending['floor'])
                    proven=(pending.get('link')==active and dec(pending['qty'])==q and leaves==q and (old>=expected if side=='Buy' else old<=expected))
                    if proven:
                        t.pop('v118_amend_pending',None);t.pop('stop_amend_at',None)
                        if requested>dec(t.get('confirmed_floor')):
                            t['confirmed_floor']=fmt(requested);t['v9_stop_confirmed']=True;t['stop_price']=fmt(old)
                        LOG.info('FAST_LADDER_CONFIRMED %s floor=%s ack_to_proof_ms=%s',sym,fmt(requested),int(1000*(time.time()-pending['sent_at'])))
                        self.save();pending=None
                    elif time.time()-pending.get('sent_at',0)>=12:
                        # Existing confirmed exchange stop remains live. Do not
                        # resend an ambiguous amendment or raise the floor as confirmed.
                        self.warn('fast-amend-wait:'+sym,f'{sym}: перенос стопа ещё не подтверждён; действующий стоп остаётся на бирже.',120,silent=True)
                if t.get('stop_exit_pending'):
                    if self.is_v114(t):self.force_hybrid_exit(t,q);return True
                    cancel_add()
                    # Previous stop cancellation was requested after a
                    # breached new risk floor. Wait for explicit terminal
                    # before the reduce-only market fallback.
                    if time.time()-t.get('stop_cancel_at',0)>=2:
                        t['stop_cancel_at']=time.time();self.save()
                        try:self.cancel(t,active)
                        except Exception:self.warn('risk-cancel:'+sym,f'{sym}: отмена старого защитного ордера не подтверждена.')
                    t['risk_ready']=False;return True
                meets=(old==target if widen else (old>=target if side=='Buy' else old<=target)) and leaves==q
                if meets:
                    t['stop_state']='live';t['stop_price']=fmt(old)
                    t.pop('stop_amend_at',None)
                    if self.is_v114(t):
                        prior_qty=dec(t.get('protected_qty'))
                        t['protected_qty']=fmt(q);t['protected_floor']=fmt(floor)
                        if prior_qty!=q and t.get('avg_link'):
                            LOG.info('AVG_STOP_RESIZED %s qty=%s floor=%s trigger=%s',sym,fmt(q),fmt(floor),fmt(old))
                    previous=dec(t.get('confirmed_floor'))
                    # First negative stop also needs a confirmation notification;
                    # V8 used zero as the initial placeholder, not a real stop.
                    if migrating or not t.get('v9_stop_confirmed') or floor>previous:
                        t['v9_stop_confirmed']=True;t['confirmed_floor']=fmt(floor)
                        if self.is_hybrid(t) and floor>ZERO:self.clear_negative_clock(t)
                        self.save()
                        LOG.info('LADDER_CONFIRMED %s floor=%s since_observed_ms=%s since_request_ms=%s',sym,fmt(floor),int(1000*(time.time()-t['goal_observed_at'])) if t.get('goal_observed_at') else 'n/a',int(1000*(time.time()-t['protection_request_at'])) if t.get('protection_request_at') else 'n/a')
                        self.push(f'🛡 DEMO | {sym}: стоп {floor:+.2f} USDT подтверждён биржей. Триггер {fmt(old)}. Исполнение по рынку, сумма не гарантирована.')
                    if migrating:
                        t.pop('loss_migration_pending',None)
                        LOG.info('V10.7 LOSS MIGRATION CONFIRMED %s: floor=%s trigger=%s qty=%s',sym,floor,old,q)
                    t['risk_ready']=hard_meets and not avg_wait
                    if self.is_v114(t) and self.timer_protected(t):self.clear_negative_clock(t)
                    if self.is_v114(t) and t.get('avg_terminal') and dec(t.get('avg_terminal_qty'))!=dec(t.get('avg_seen_qty')):t['risk_ready']=False
                    self.save();return False
                # Preserve the more protective existing price, even if fees
                # or partial exits would justify loosening it.
                if not widen:target=max(old,target) if side=='Buy' else min(old,target)
                safe=(target+tick<=last and target+tick<=bid) if side=='Buy' else (target-tick>=last and target-tick>=ask)
                if not safe:
                    # The old stop can be too small or too distant after a
                    # racing average. If the hard limit is breached, close
                    # safely after canceling and reconciling the old stop.
                    hard_safe=(hard_target+tick<=last and hard_target+tick<=bid) if side=='Buy' else (hard_target-tick>=last and hard_target-tick>=ask)
                    if not hard_safe and not hard_meets:
                        if self.is_v114(t):self.force_hybrid_exit(t,q);return True
                        t['stop_exit_pending']=True;t['risk_ready']=False;t['stop_cancel_at']=time.time();self.save()
                        cancel_add()
                        try:self.cancel(t,active)
                        except Exception:self.warn('risk-cancel:'+sym,f'{sym}: не подтверждена отмена старого стопа перед защитным выходом.')
                        return True
                    self.warn('protect-touch:'+sym,f'{sym}: рынок уже близко к защитному триггеру; действующий стоп оставлен без отмены.',30,silent=True)
                    return False
                if pending:return False # no second amend until proof; emergency hard-exit path above remains available
                if time.time()-t.get('stop_amend_at',0)<2:return False
                strict=self.hybrid_revision in (118,119,120,121,122,123,124) and self.is_v115(t) and floor>ZERO and hard_meets
                if strict and time.monotonic()-self.last_positive_amend<.25:return False
                if strict:self.last_positive_amend=time.monotonic()
                t['stop_amend_at']=time.time();t['protection_request_at']=time.time()
                if strict:t['v118_amend_pending']=dict(link=active,qty=fmt(q),trigger=fmt(target),floor=fmt(floor),sent_at=time.time())
                self.save()
                try:
                    self.api.amend_stop(sym,active,fmt(q),fmt(target))
                    if strict:LOG.info('FAST_LADDER_AMEND_ACK %s floor=%s request_ms=%s; awaits exchange proof',sym,fmt(floor),int(1000*(time.time()-t['protection_request_at'])))
                except ApiError as e:
                    # Only explicit definitive rejections release the intent.
                    # Backoff / reconciliation still apply; timeouts keep it.
                    if strict and e.code in (10001,10006,110001,110008,110010,110017,110092,110093):t.pop('v118_amend_pending',None);self.save()
                    self.warn('protect-amend:'+sym,f'{sym}: перенос защиты не подтверждён, прежний стоп не отменён.',30)
                except Exception:self.warn('protect-amend:'+sym,f'{sym}: перенос защиты не подтверждён, прежний стоп не отменён.',30)
                return False
            # A terminal order may have partially filled. Never wait for the
            # price to recover after a protective exit started.
            if status=='Filled' or dec(live.get('cumExecQty'))>0 or t.get('stop_state') in ('triggered','market'):
                t['stop_exit_pending']=True
            t.pop('v118_amend_pending',None)
            t['stop_link']=None;t['stop_state']='terminal';self.save()
        safe=(target+tick<=last and target+tick<=bid) if side=='Buy' else (target-tick>=last and target-tick>=ask)
        # After a requested activation, if price reversed before placement,
        # a reduce-only market exit honors protection intent as closely as possible.
        market=bool(t.get('stop_exit_pending')) or not safe
        if market and goal>ZERO and self.grid_first_unconfirmed(t):
            t['floor_goal']='0';t['grid_positive_pending']=True;t['grid_frozen']=True;self.save()
            LOG.info('GRID_FIRST_STEP_NOT_PLACEABLE %s; no market exit',sym);return True
        if market:
            if self.is_v114(t):self.force_hybrid_exit(t,q);return True
            cancel_add()
            if time.time()-t.get('stop_market_at',0)<2:return True
            if t.get('stop_market_attempts',0)>=3:
                self.trade_stop(t,f'{sym}: остаток защитного выхода не закрыт после трёх попыток; проверьте позицию.',False)
                return True
            t['stop_market_at']=time.time();t['stop_market_attempts']=t.get('stop_market_attempts',0)+1
        if t.get('reduce_reject_count',0)>=3:
            self.trade_stop(t,f'{sym}: три отказа ReduceOnly 110017; требуется проверка позиции на Bybit.',False)
            return True
        t['stop_seq']=t.get('stop_seq',0)+1;link=t['base']+'s'+str(t['stop_seq'])
        t.setdefault('stop_links',[]).append(link);t['links'].append(link)
        t['stop_link']=link;t['stop_state']='market' if market else 'intent'
        t['stop_intent_at']=time.time();t['stop_exit_pending']=market
        t['protection_request_at']=time.time();self.save()
        try:
            res=self.api.market_exit(sym,opposite,fmt(q),link) if market else self.api.protective_stop(sym,opposite,fmt(q),link,fmt(target))
            if res.get('orderId'):t.setdefault('order_ids',{})[res['orderId']]=link
            if not market:t['stop_state']='submitted'
            self.save()
        except ApiError as e:
            if e.code==110017:
                # Common race on DEMO right after fill: position not yet
                # reducible or size briefly mismatches. Do NOT emergency-pause
                # the whole bot on the first rejects — resync size and retry.
                t.setdefault('explicit_reduce_rejects',{})[link]=dict(code=e.code,time=time.time())
                t['reduce_reject_count']=t.get('reduce_reject_count',0)+1
                t['stop_link']=None;t['stop_state']='terminal'
                t['size_resync_needed']=True
                self.save()
                LOG.warning('REDUCE_REJECT 110017 %s count=%s market=%s qty=%s',sym,t['reduce_reject_count'],market,fmt(q))
                if t['reduce_reject_count']>=3:
                    self.trade_stop(t,f'{sym}: три отказа ReduceOnly 110017; требуется проверка позиции на Bybit.',False)
                else:
                    self.warn('reduce-reject:'+sym,f'{sym}: ReduceOnly 110017 (попытка {t["reduce_reject_count"]}/3); сверка объёма, повтор без паузы.',15)
            elif not market and e.code in (110092,110093):
                # Definitive invalid trigger direction: no exchange order created.
                t['links'].remove(link);t['stop_links'].remove(link);t['stop_link']=None
                t['stop_state']='terminal';self.save()
            else:self.trade_stop(t,f'{sym}: защитный ордер не подтверждён ({e.code}); сверка по ID.',e.code not in (10003,10004,10005,10007,10008,10009,10010,10024,10027,10028))
        except Exception as e:self.trade_stop(t,f'{sym}: защитный ордер не подтверждён; сверка по ID. {type(e).__name__}',not isinstance(e,TransportError) or e.retryable)
        return market
    def absent_intent_proof(self,t,link,key):
        """An unacknowledged request may be retired only after exact-ID
        cancel and three fresh flat/no-fill snapshots spaced >=15 seconds.
        Never classify it as terminal zero-fill or grant an immediate retry."""
        now=time.time();sym=t['symbol']
        if link in t.get('order_ids',{}).values() or link in t.get('order_snapshots',{}) or any(e.get('orderLinkId')==link for e in t['executions'].values()):
            t.pop(key,None);self.save();return False
        proof=t.get(key)
        if proof and now-proof['last']<15:return False
        try:
            if self.api.order(sym,link) is not None or any(o.get('symbol')==sym and o.get('orderLinkId')==link for o in self.api.orders()):
                t.pop(key,None);self.save();return False
            if not proof:
                # Deterministic exact link; never cancel another position.
                self.cancel(t,link);proof=dict(first=now,last=now,checks=0)
            rows=self.api.executions(sym,t['entered_ms'],int(now*1000))
            if any(e.get('orderLinkId')==link or (not e.get('orderLinkId') and e.get('side')==t['side'] and dec(e.get('execQty'))>ZERO and e.get('orderId') not in t.get('order_ids',{})) for e in rows):
                t.pop(key,None);self.save();return False
            if self.api.order(sym,link) is not None or any(o.get('symbol')==sym and o.get('orderLinkId')==link for o in self.api.orders()):
                t.pop(key,None);self.save();return False
            if key=='entry_absence_proof' and any(p.get('symbol')==sym for p in self.api.positions()):
                t.pop(key,None);self.save();return False
        except Exception:
            t.pop(key,None);self.save();raise
        proof['last']=now;proof['checks']+=1;t[key]=proof;self.save()
        LOG.info('ABSENT_INTENT_CHECK %s %s %s/3',sym,link,proof['checks'])
        return proof['checks']>=3 and now-proof['first']>=30

    def resolve_absent_entry(self,t,order,ex):
        if (order or ex or t.get('open_notified') or t.get('entry_state')!='intent' or len(t['links'])!=1 or
            time.time()*1000-t['entry_sent_ms']<60000):return False
        if not self.absent_intent_proof(t,t['entry'],'entry_absence_proof'):return False
        sym=t['symbol']
        # Last full proof; no unknown position/order permitted on this ticker.
        if any(p.get('symbol')==sym for p in self.api.positions()) or any(o.get('symbol')==sym for o in self.api.orders()):return False
        self.sync_exec(t,force=True,flat=True,backfill=True)
        if t['executions'] or t.get('unmapped_exec') or self.api.order(sym,t['entry']):return False
        self.s.setdefault('unconfirmed_entry_archive',[]).append(dict(symbol=sym,time=time.time(),trade=t,reason='exact cancel + three absent snapshots; no executions'))
        self.s.setdefault('entry_quarantine',{})[sym]=time.time()+300
        self.s['trade'].pop(sym,None);self.save()
        LOG.warning('ABSENT_ENTRY_RETIRED %s link=%s; no PnL or retry credited, ticker quarantined 5min',sym,t['entry'])
        return True

    def grid_snapshot_ok(self,t,orders,frozen=False):
        """Validate known increasing orders and cached terminal evidence."""
        grid=t.get('grid_orders',{})
        live={o['orderLinkId']:o for o in orders if o.get('symbol')==t['symbol']}
        for lid,g in grid.items():
            if lid in live:
                o=live[lid]
                if frozen or g.get('terminal') or not self.grid_order_matches(t,g,o):return False
            elif not g.get('terminal'):return False
        return all(lid in grid or lid==t.get('stop_link') for lid in live)

    @staticmethod
    def grid_order_matches(t,g,o):
        return (o.get('symbol')==t['symbol'] and o.get('side')==t['side']
            and str(o.get('reduceOnly')).lower()=='false'
            and o.get('orderType','Limit')=='Limit' and int(o.get('positionIdx',0))==0
            and dec(o.get('qty'))==dec(g['qty']) and dec(o.get('price'))==dec(g['price'])
            and o.get('orderStatus') in ('New','PartiallyFilled','Created'))

    def grid_settle(self,t,orders,ex,cancel=False):
        """Reconcile each increasing intent before protection or slot release."""
        ready=True;sym=t['symbol'];now=time.time()
        live={o.get('orderLinkId'):o for o in orders if o.get('symbol')==sym}
        for lid,g in t.get('grid_orders',{}).items():
            seen=sum((dec(e.get('execQty')) for e in ex if e.get('orderLinkId')==lid and e.get('side')==t['side']),ZERO)
            if seen>dec(g['qty']):
                self.trade_stop(t,f'{sym}: объём добора больше намерения.',False);return False
            row=live.get(lid)
            if row:
                if not self.grid_order_matches(t,g,row) or g.get('terminal'):
                    self.trade_stop(t,f'{sym}: параметры/ID лимита сетки не совпадают.',False);return False
                if cancel:
                    ready=False
                    if now-g.get('cancel_at',0)>=2:
                        g['cancel_at']=now
                        if t.get('grid_positive_pending') and not t.get('grid_hard') and not t.get('grid_manual_frozen'):g['cancel_for_candidate']=True
                        self.save();self.cancel(t,lid)
                elif dec(row.get('cumExecQty'))!=seen:ready=False
                continue
            if g.get('terminal'):
                if dec(g.get('terminal_qty'))!=seen:ready=False
                continue
            row=self.timer_order(t,lid)
            if row and (row.get('symbol')!=sym or row.get('orderLinkId')!=lid or row.get('side') not in ('',None,t['side'])):
                self.trade_stop(t,f'{sym}: конфликт ID сетки.',False);return False
            if row and row.get('orderStatus') in TERMINAL and row.get('cumExecQty') not in ('',None):
                executed=dec(row['cumExecQty'])
                if not ZERO<=executed<=dec(g['qty']):
                    self.trade_stop(t,f'{sym}: некорректное исполнение сетки.',False);return False
                t.setdefault('order_snapshots',{})[lid]=row
                g.update(terminal=True,terminal_qty=fmt(executed));self.save()
                if executed!=seen:ready=False
                continue
            if row:
                ready=False
                if cancel and now-g.get('cancel_at',0)>=2:
                    g['cancel_at']=now
                    if t.get('grid_positive_pending') and not t.get('grid_hard') and not t.get('grid_manual_frozen'):g['cancel_for_candidate']=True
                    self.save();self.cancel(t,lid)
                continue
            if g.get('rejected') and not seen and lid not in t.get('order_ids',{}).values():
                g.update(terminal=True,terminal_qty='0');self.save();continue
            if now-g['sent_at']>=60 and not seen and self.absent_intent_proof(t,lid,'grid_absent_'+lid):
                # No accepted ID, no fill, exact cancellation, repeated proof.
                g.update(terminal=True,terminal_qty='0',absent=True);self.save();continue
            if now-g['sent_at']>=20:self.trade_stop(t,f'{sym}: статус лимита сетки неизвестен; сверяю по ID.',True)
            ready=False
        return ready

    def grid_first_unconfirmed(self,t):
        return (self.hybrid_revision in (123,124) and t.get('grid_v123') and not t.get('grid_hard')
                and not t.get('stop_exit_pending') and not t.get('stop_link') and not t.get('stop_links')
                and not t.get('v9_stop_confirmed') and dec(t.get('confirmed_floor'))<=ZERO)

    def grid_prepare(self,t,pos,orders,ex,quote):
        """Single-owner grid management. No new increasing order once frozen."""
        q=dec(pos['size']);sym=t['symbol'];side=t['side']
        # Actual cumulative entry value, excluding reducing fills and fees.
        adds=t.get('grid_orders',{});entry_ids={t['entry'],*adds}
        value=sum((dec(e.get('execQty'))*dec(e.get('execPrice')) for e in ex if e.get('orderLinkId') in entry_ids and e.get('side')==side),ZERO)
        t['grid_scale']=fmt(value/100)
        if self.hybrid_revision in (123,124) and t.get('grid_v123'):
            rates=[dec(e.get('execFee'))/(dec(e.get('execQty'))*dec(e.get('execPrice'))) for e in ex if e.get('orderLinkId') in entry_ids and e.get('isMaker') in (False,'false') and dec(e.get('execQty'))>ZERO and dec(e.get('execPrice'))>ZERO and e.get('feeCurrency') in (None,'','USDT')]
            observed=max([dec(t.get('taker','.00055'))]+[x for x in rates if ZERO<x<D('.01')])
            if observed>dec(t.get('taker','.00055')):t['taker']=fmt(observed);LOG.info('GRID_TAKER_OBSERVED %s rate=%s',sym,fmt(observed));self.save()
        if value<=ZERO or not t.get('initial'):return False
        # Third limit partially filled: freeze and protect current actual size.
        if any(g['level']==3 and any(e.get('orderLinkId')==lid and dec(e.get('execQty'))>ZERO for e in ex) for lid,g in adds.items()):
            t['grid_hard']=True;t['grid_frozen']=True
        proposed=self.activation_goal(t,q,dec(t['cash']),quote)
        if self.grid_first_unconfirmed(t):
            # Observation is tentative until ALL increasing orders settled.
            # Never turn the transient quote into a market close request.
            if proposed>ZERO or dec(t.get('floor_goal'))>ZERO or t.get('grid_positive_pending'):
                if not t.get('grid_positive_pending'):LOG.info('GRID_FIRST_STEP_OBSERVED %s candidate=%s',sym,fmt(proposed))
                t['grid_positive_pending']=True;t['grid_frozen']=True;t['floor_goal']='0'
        elif proposed>dec(t.get('floor_goal')):
            t['floor_goal']=fmt(proposed);t['goal_observed_at']=time.time();t['grid_frozen']=True
        if dec(t.get('floor_goal'))>ZERO or t.get('stop_exit_pending') or t.get('grid_hard'):
            t['grid_frozen']=True
        if t.get('grid_hard'):t.pop('grid_positive_pending',None)
        # Manual pause cancels unfilled adds, never reopens a frozen grid.
        if not self.s['enabled'] and not self.s.get('recovery'):
            t['grid_frozen']=True;t['grid_manual_frozen']=True
        self.save()
        had_pending=any(not g.get('terminal') for g in adds.values())
        if not self.grid_settle(t,orders,ex,cancel=bool(t.get('grid_frozen'))):return False
        if t.get('grid_frozen'):
            # Cancellation proof and exact ledger may race a fill; verify current
            # quantity and that no adding intent is still live before exit.
            if had_pending or t.get('grid_proof_qty')!=fmt(q):
                if any(o.get('symbol')==sym and o.get('orderLinkId') in adds for o in self.api.orders()):return False
                actual=next((p for p in self.api.positions() if p['symbol']==sym),None)
                if not actual or actual.get('side')!=side or dec(actual['size'])!=q:return False
                t['grid_proof_qty']=fmt(q);self.save()
                quote.update(getattr(self.api,'management_ticker',self.api.ticker)(sym))
            if t.get('grid_positive_pending') and self.grid_first_unconfirmed(t):
                # Even if snapshot was already flat, use current executable
                # quote after cancellation before committing a positive floor.
                fresh=getattr(self.api,'management_ticker',self.api.ticker)(sym)
                quote.update(fresh)
                verified=self.activation_goal(t,q,dec(t['cash']),quote)
                if verified>ZERO:
                    t['floor_goal']=fmt(verified);t['goal_observed_at']=time.time()
                    t.pop('grid_positive_pending',None);self.save()
                    LOG.info('GRID_FIRST_STEP_READY %s floor=%s',sym,fmt(verified))
                    return True
                # Missed impulse: no market close on unconfirmed profit.
                # Only rearm original residuals proven terminal due to our
                # tentative cancellation, no extra filled notional.
                if self.s['enabled'] and self.live_ok and not t.get('grid_manual_frozen'):
                    t['grid_frozen']=False;t.pop('grid_positive_pending',None);t.pop('grid_proof_qty',None);self.save()
                    LOG.info('GRID_FIRST_STEP_MISSED %s; restoring only confirmed cancelled residuals',sym)
                else:return True
            else:return True
        if not self.s['enabled'] or not self.live_ok:return True
        # First market IOC must be terminal before grid placement. Actual
        # entry execution history and current position were verified by manage.
        row=self.timer_order(t,t['entry'])
        if not row or row.get('orderStatus') not in TERMINAL:return False
        sizes,moves=grid_policy(t)
        p2=average_price(t['initial'],side,t['tick'],moves[0])
        p3=average_price(p2,side,t['tick'],moves[1])
        for level,nominal,price in ((2,sizes[1],p2),(3,sizes[2],p3)):
            lid=t['base']+'g'+str(level)
            previous=[(gl,g) for gl,g in adds.items() if g['level']==level]
            if previous:
                if not self.grid_first_unconfirmed(t) or any(not g.get('terminal') for _,g in previous):continue
                # Original quantity (rounded) is the invariant. Restore only
                # if the latest known terminal order was cancelled for a
                # tentative first rung; never retry rejects/missing statuses.
                original_id=t['base']+'g'+str(level)
                if original_id not in adds:raise RuntimeError('Original grid level missing')
                # Sequence is encoded in persisted IDs, independent of JSON key order.
                old_id,last_order=max(previous,key=lambda row:0 if row[0]==original_id else int(row[0].rsplit('r',1)[1]))
                terminal_status=t.get('order_snapshots',{}).get(old_id,{}).get('orderStatus')
                if not last_order.get('cancel_for_candidate') or last_order.get('rejected') or last_order.get('absent') or terminal_status not in ('Cancelled','PartiallyFilledCanceled','PartiallyFilledCancelled','PartillyFilledCancelled'):continue
                original=adds[original_id];price=dec(original['price'])
                filled=sum((dec(g.get('terminal_qty')) for _,g in previous),ZERO)
                amount=floor_step(max(ZERO,dec(original['qty'])-filled),dec(t['qty_step']))
                if amount<dec(t['minqty']) or amount*price<dec(t['minnotional']):continue
                if amount>dec(t['maxlimit']) and dec(t['maxlimit'])>ZERO:continue
                lid=t['base']+'g'+str(level)+'r'+str(len(previous))
                if lid in adds:raise RuntimeError('Grid residual link collision')
                if time.time()-t.get('grid_restore_at',0)<2:return False
                t['grid_restore_at']=time.time()
            try:
                if not previous:amount=qty_for(nominal,price,t['qty_step'],t['minqty'],t['minnotional'],t['maxlimit'])
            except ValueError:
                t['grid_frozen']=True;self.warn('grid-qty:'+sym,f'{sym}: расчёт объёма добора не соответствует лимитам биржи.',silent=True);self.save();return False
            # Ensure full eventual position can be closed in one market order.
            planned=q+sum((max(ZERO,dec(g['qty'])-sum((dec(e['execQty']) for e in ex if e.get('orderLinkId')==gl),ZERO)) for gl,g in adds.items() if not g.get('terminal')),ZERO)+amount
            if planned>dec(t.get('maxmarket')) or dec(t.get('maxmarket'))<=ZERO:
                t['grid_frozen']=True;self.warn('grid-max:'+sym,f'{sym}: размер сетки превышает лимит Market.',silent=True);self.save();return False
            adds[lid]=dict(level=level,qty=fmt(amount),price=fmt(price),sent_at=time.time());t['links'].append(lid);self.save()
            try:
                # Increasing GTC limit, never market; may execute as taker if
                # price crosses before submission. No blind resend on timeout.
                res=self.api.grid_limit(sym,side,fmt(amount),lid,fmt(price))
                if res.get('orderId'):t.setdefault('order_ids',{})[res['orderId']]=lid
                self.save()
            except ApiError as e:
                if e.code in (10001,110003,110007,110012,110094):
                    adds[lid]['rejected']=e.code;t['grid_frozen']=True;self.warn('grid-reject:'+sym,f'{sym}: лимит сетки отклонён ({e.code}); новые доборы не выставляются.',silent=True);self.save()
                else:self.trade_stop(t,f'{sym}: неопределённый ответ на лимит сетки; сверяю.',True)
                return False
            except Exception as e:
                self.trade_stop(t,f'{sym}: неопределённый ответ на лимит сетки; сверяю.',self.transient(e) or not isinstance(e,TransportError));return False
            # Reconcile each increasing order before submitting the next. No
            # stale snapshot used for two possible fills at once.
            return False
        return True

    def forced_market_exit(self,t,q,reason):
        """Persist one exact reduce-only exit, reconcile before any retry.
        A known exchange conditional stays live until flat; it cannot reverse
        exposure. Foreign orders or unknown intent are never adopted.
        """
        sym=t['symbol'];side=t['side'];opp='Sell' if side=='Buy' else 'Buy'
        t['forced_exit_reason']=reason;t['stop_exit_pending']=True;t['risk_ready']=False;self.save()
        def snapshot():
            pp=self.api.positions();oo=[o for o in self.api.orders() if o.get('symbol')==sym]
            for o in oo:
                if not o.get('orderLinkId') and o.get('orderId'):
                    lid=t.get('order_ids',{}).get(o['orderId'])
                    if lid in t['links']:o['orderLinkId']=lid
            if any(not self.owned_order(o) for o in oo):
                self.trade_stop(t,f'{sym}: сторонний ордер при принудительном выходе; не трогаю чужие заявки.',False);return None
            pos=next((p for p in pp if p.get('symbol')==sym and p.get('side')==side and int(p.get('positionIdx',0))==0),None)
            if not pos or dec(pos.get('size'))!=q:return None
            return {o['orderLinkId']:o for o in oo}
        opens=snapshot()
        if opens is None:return
        active=t.get('stop_link');market=t.get('forced_exit_link')
        # No increasing order may still execute. Cancel only owned exact IDs.
        for lid in (t['entry'],t.get('avg_link'),*t.get('grid_orders',{}),*t.get('tp_links',[])):
            if not lid:continue
            if lid in opens:
                if time.time()-t.get('forced_cancel_at',0)>=2:
                    t['forced_cancel_at']=time.time();self.save();self.cancel(t,lid)
                return
            row=self.timer_order(t,lid)
            if not row or row.get('orderStatus') not in TERMINAL:return
        if active:
            row=opens.get(active) or self.timer_order(t,active)
            if not row:
                if time.time()-t.get('stop_intent_at',0)<60 or not self.absent_intent_proof(t,active,'forced_stop_absence_proof'):return
                # Never retire an acknowledged stop solely because it is absent.
                t['stop_link']=None;t['stop_state']='terminal';self.save();active=None
            elif row.get('orderStatus') not in TERMINAL:
                if row.get('orderStatus')!='Untriggered' or row.get('side')!=opp or str(row.get('reduceOnly')).lower()!='true' or str(row.get('closeOnTrigger')).lower()!='true':return
        if market:
            row=opens.get(market) or self.timer_order(t,market)
            if row:
                if row.get('orderStatus') not in TERMINAL:return
            else:
                reject=t.get('explicit_reduce_rejects',{}).get(market)
                if not (reject and reject.get('code')==110017 and time.time()-reject['time']>=2):
                    # An unacknowledged order can only be retired by existing
                    # exact-ID cancellation and spaced absence proof, never by timeout alone.
                    if time.time()-t.get('forced_market_at',0)<60 or not self.absent_intent_proof(t,market,'forced_absence_proof'):return
                    self.sync_exec(t,force=True)
                    if t.get('unmapped_exec') or ledger(self.flat_executions(t),t['funding'].values())[0]!=(q if side=='Buy' else -q):return
            t['forced_exit_link']=None;t.pop('forced_absence_proof',None);self.save()
        if set(opens)-{active,market}:return
        if ledger(self.flat_executions(t),t['funding'].values())[0]!=(q if side=='Buy' else -q):return
        confirm=snapshot()
        if confirm is None or set(confirm)-{active}:return
        if active in confirm:
            r=confirm[active]
            if r.get('orderStatus')!='Untriggered' or r.get('side')!=opp or str(r.get('reduceOnly')).lower()!='true' or str(r.get('closeOnTrigger')).lower()!='true':return
        elif active:
            r=self.timer_order(t,active)
            if not r or r.get('orderStatus') not in TERMINAL:return
        attempts=int(t.get('forced_market_attempts',0))
        if time.time()-t.get('forced_market_at',0)<(10 if attempts>=3 else 2):return
        t['stop_seq']=t.get('stop_seq',0)+1;link=t['base']+'s'+str(t['stop_seq'])
        t.setdefault('stop_links',[]).append(link);t['links'].append(link)
        t['forced_exit_link']=link;t['forced_market_at']=time.time();t['forced_market_attempts']=attempts+1;self.save()
        try:
            LOG.info('FORCED_MARKET_EXIT %s reason=%s qty=%s attempt=%s',sym,reason,fmt(q),attempts+1)
            res=self.api.market_exit(sym,opp,fmt(q),link)
            if res.get('orderId'):t.setdefault('order_ids',{})[res['orderId']]=link
            self.save()
        except ApiError as e:
            if e.code==110017:
                t.setdefault('explicit_reduce_rejects',{})[link]=dict(code=e.code,time=time.time());self.save()
            self.trade_stop(t,f'{sym}: рыночный выход ожидает подтверждения ({e.code})',True)
        except Exception as e:self.trade_stop(t,f'{sym}: ответ рыночного выхода неопределён; сверка ID',True)

    def manage(self,t,pos,orders):
        sym=t['symbol'];q=dec(pos.get('size')) if pos else ZERO
        if q>0 or orders:
            if t.pop('flat_reduce_proof',None):self.save()
        if q==0:
            exits=[o for o in orders if self.s.get('equity_stop') or o.get('orderLinkId')!=t['entry']]
            if exits:
                for o in exits:self.cancel(t,o['orderLinkId'])
                t['settle_since']=0;t.pop('unresolved_flat_since',None);self.save();return
        # Refresh fills when position changes or a pending order exists.
        current_q=dec(t.get('last_q','0'))
        if q==0 and not any(e.get('orderLinkId')==t['entry'] for e in t['executions'].values()):
            self.recover_orders(t)
        self.sync_exec(t,force=(q!=current_q or not t['open_notified']),flat=(q==0))
        if q==0 and ledger(t['executions'].values())[0]!=0:
            self.recover_orders(t)
        expected=q if t['side']=='Buy' else -q
        if q>0 and (ledger(t['executions'].values())[0]!=expected or t.get('unmapped_exec')):
            # The original recovery was gated on v9_migrated_at, so NEW
            # V10 cycles could never replay their missing entry/average.
            recovered=self.recover_orders(t,flat=False)
            if recovered:
                # Fresh position/order proof BEFORE taking action using
                # reconstructed data; a fill may have raced the replay.
                if not self.refresh():return
                nowpos=next((p for p in self.last_positions if p.get('symbol')==sym),None)
                if not nowpos or nowpos.get('side')!=t['side'] or dec(nowpos.get('size'))!=q:return
                orders=[o for o in self.last_orders if o.get('symbol')==sym and self.owned_order(o)]
                LOG.info('ACTIVE_LEDGER_REPLAY %s qty=%s reconstructed=%s',sym,q,ledger(self.flat_executions(t))[0])
        ex=self.flat_executions(t)
        actual,cash,fees,funding=ledger(ex,t['funding'].values())
        t['last_q']=fmt(q);t['cash']=fmt(cash);t['fees']=fmt(fees);t['funding_net']=fmt(funding)
        entry_fills=[x for x in ex if x.get('orderLinkId')==t['entry']]
        avg_fills=[x for x in ex if x.get('orderLinkId') in t.get('grid_orders',{}) or (t['avg_link'] and x.get('orderLinkId')==t['avg_link'])]
        if self.is_v114(t) and t.get('avg_link'):
            t['avg_seen_qty']=fmt(sum((dec(x['execQty']) for x in avg_fills),ZERO))
            if dec(t['avg_seen_qty'])>dec(t.get('avg_requested_qty')):
                self.trade_stop(t,f'{sym}: объём исполнения добора превышает запрос.',False);return
            self.average_settled(t,orders,cancel=bool(avg_fills or not self.s['enabled'] or t.get('avg_cancel_pending')))
        if avg_fills and not t['avg_notified']:
            t['avg_notified']=True;self.save()
            self.push(f"➕ DEMO | {sym}: усреднение исполнено (частично или полностью). Пересчитываю защиту и параметры выхода.")
        entry_live=next((x for x in orders if x.get('orderLinkId')==t['entry']),None)
        if not t['initial'] and entry_fills and not entry_live:
            eq=sum((dec(x['execQty']) for x in entry_fills),ZERO)
            if eq>0:t['initial']=fmt(sum((dec(x['execQty'])*dec(x['execPrice']) for x in entry_fills),ZERO)/eq)
        if not self.s['enabled'] and t.get('avg_link') and not self.is_v114(t):
            for o in orders:
                if o.get('orderLinkId')==t['avg_link']:
                    self.cancel(t,t['avg_link']);t['avg_state']='paused';self.save()
        if q==0:
            if entry_live:
                if self.s.get('equity_stop') and time.time()-t.get('forced_cancel_at',0)>=2:
                    t['forced_cancel_at']=time.time();self.save();self.cancel(t,t['entry'])
                return
            if t.get('grid_v121') and not self.grid_settle(t,orders,ex,cancel=True):return
            if not entry_fills:
                order=self.api.order(sym,t['entry'])
                if not ex and not t.get('open_notified') and len(t['links'])==1 and self.release_zero_fill(t,order):return
                if time.time()*1000-t['entry_sent_ms']>20000:
                    if self.hybrid_revision in (121,122,123,124) and self.resolve_absent_entry(t,order,ex):return
                    self.trade_stop(t,f'{sym}: вход не подтверждён; слот сохранён, выполняется повторная сверка истории Bybit.')
                    self.release_confirmed_flat(t)
                return
            # Wait until fill history reflects flat position. Late average race is reconciled next tick.
            if t.get('unmapped_exec') or actual!=0 or any(e.get('side')==t['side'] and e.get('orderLinkId') not in t['links'] and e.get('execType') not in LIQUIDATION for e in ex):
                t.pop('flat_reduce_proof',None)
                if time.time()-t.setdefault('unresolved_flat_since',time.time())>20:
                    self.trade_stop(t,f'{sym}: закрытие пока не подтверждено историей; слот сохранён.')
                    self.release_confirmed_flat(t)
                return
            t.pop('unresolved_flat_since',None)
            if not t['settle_since']:
                t['settle_since']=time.time();self.save();return
            if time.time()-t['settle_since']<8:return
            # Verify every intent, including an average which may have been accepted asynchronously.
            missing_reduce=[];explicit_missing=[]
            for link in t['links']:
                if link==t['entry']:continue
                if link in t.get('grid_orders',{}):continue # grid_settle already proved terminal and full ledger
                if self.is_v114(t) and link==t.get('avg_link'):
                    if not self.average_settled(t,orders,cancel=True):return
                    continue
                order=self.api.order(sym,link)
                if order and (order.get('symbol')!=sym or order.get('orderLinkId')!=link):
                    t.pop('flat_reduce_proof',None);self.trade_stop(t,f'{sym}: ответ истории ордера не соответствует ID.',False);return
                if order and order.get('orderStatus') not in TERMINAL:
                    self.cancel(t,link);t['settle_since']=0;t.pop('flat_reduce_proof',None);self.save();return
                if not order and (link==t.get('avg_link') or link in t.get('stop_links',[])):
                    rejected=t.get('explicit_reduce_rejects',{}).get(link)
                    if rejected and rejected.get('code')==110017 and link in t.get('stop_links',[]) and link not in set(t.get('order_ids',{}).values()) and not any(e.get('orderLinkId')==link for e in ex):
                        explicit_missing.append(link);continue
                    if link in t.get('stop_links',[]):
                        missing_reduce.append(link);continue
                    t.pop('flat_reduce_proof',None)
                    self.trade_stop(t,f'{sym}: статус усреднения неизвестен; слот сохранён.')
                    return
            recovered=False
            if missing_reduce:
                self.trade_stop(t,f'{sym}: статус защитного ордера неизвестен; проверяю закрытие и отсутствие reduce-only заявки.')
                if not self.confirm_flat_missing_reduce(t,missing_reduce):return
                # Re-read the ledger after full-history verification.
                ex=self.flat_executions(t)
                actual,*_=ledger(ex,t['funding'].values())
                if actual!=ZERO:return
                entry_fills=[x for x in ex if x.get('orderLinkId')==t['entry']]
                avg_fills=[x for x in ex if x.get('orderLinkId') in t.get('grid_orders',{}) or (t['avg_link'] and x.get('orderLinkId')==t['avg_link'])]
                recovered=True
            if explicit_missing:
                # These exact requests received a definitive API rejection,
                # not transport timeout. Require a fresh execution snapshot.
                self.sync_exec(t,force=True,flat=True,backfill=True);ex=self.flat_executions(t)
                actual,*_=ledger(ex,t['funding'].values())
                if actual!=ZERO or any(e.get('orderLinkId') in explicit_missing for e in ex):return
                if any(e.get('side')==t['side'] and e.get('orderLinkId') not in t['links'] and e.get('execType') not in LIQUIDATION for e in ex):return
                entry_fills=[x for x in ex if x.get('orderLinkId')==t['entry']]
                avg_fills=[x for x in ex if x.get('orderLinkId') in t.get('grid_orders',{}) or (t['avg_link'] and x.get('orderLinkId')==t['avg_link'])]
                recovered=True
            # Fresh position and open-order snapshot before retiring the slot.
            # A late fill of the add may have reopened it during cancellation.
            if any(p.get('symbol')==sym for p in self.api.positions()) or any(o.get('symbol')==sym for o in self.api.orders()):
                t['settle_since']=0;t.pop('flat_reduce_proof',None);self.save();return
            self.sync_funding(force=True)
            _,cash,fees,funding=ledger(ex,t['funding'].values())
            exit_exec=[e for e in ex if e.get('side')!=t['side']]
            exit_times=[int(e['execTime']) for e in exit_exec if e.get('execTime')]
            entry_times=[int(e['execTime']) for e in entry_fills if e.get('execTime')]
            closed_at=max(exit_times)/1000 if exit_times else time.time()
            entered_at=min(entry_times)/1000 if entry_times else t.get('entry_sent_ms',t['entered_ms'])/1000
            result=dict(symbol=sym,side=t['side'],pnl=fmt(cash),fees=fmt(fees),funding=fmt(funding),
                        averaged=bool(avg_fills),closed_at=closed_at,duration=max(0,closed_at-entered_at),signal_id=t['signal_id'],circles=t.get('circles',1),
                        strategy_version=t.get('strategy_version',7),risk_version=t.get('risk_version',9),floor_goal=t.get('floor_goal','0'),
                        loss_floor=None if t.get('quick_zero_v124') or (t.get('timer_only') and not self.is_hybrid(t)) else fmt(cycle_loss_floor(t)),timer_only=bool(t.get('timer_only')),timer_mode=t.get('timer_mode'),hybrid_v112=self.is_hybrid(t),hybrid_v113=self.is_v113(t),hybrid_v114=self.is_v114(t),fixed_v115=self.is_v115(t),fixed_v116=t.get('fixed_v116') is True,fixed_v117=t.get('fixed_v117') is True,fixed_v118=t.get('fixed_v118') is True,fixed_v119=t.get('fixed_v119') is True,fixed_v120=t.get('fixed_v120') is True,fixed_v124=t.get('fixed_v124') is True,grid_v121=t.get('grid_v121') is True,grid_v122=t.get('grid_v122') is True,grid_v123=t.get('grid_v123') is True,grid_fix_v1231=t.get('grid_fix_v1231') is True,grid_hard=t.get('grid_hard',False),impulse_quality=t.get('impulse_quality'),timer_seconds=self.negative_seconds(t) if self.is_negative_timer(t) else t.get('timer_seconds'),time_exit=not bool(t.get('hybrid_force_exit')) and any(e.get('orderLinkId') in t.get('timer_exit_links',[]) for e in ex),loss_migration_unconfirmed=bool(t.get('loss_migration_pending')),ladder_unbounded=bool(t.get('ladder_unbounded')),protective_exit=any(e.get('orderLinkId') in t.get('stop_links',[]) for e in ex))
            manual=any(e.get('orderLinkId') not in t['links'] and e.get('execType') not in LIQUIDATION and e.get('side')!=t['side'] for e in t['executions'].values())
            result['manual_close']=manual
            hard_stop=(not t.get('timer_only') or self.is_hybrid(t)) and result['protective_exit'] and not result['time_exit'] and (dec(t.get('confirmed_floor'))<=ZERO if self.is_hybrid(t) or self.is_v115(t) else dec(t.get('floor_goal'))<=ZERO) and cash<ZERO
            result['forced_exit_reason']=t.get('forced_exit_reason')
            if t.get('forced_exit_reason'):hard_stop=False
            result['hard_stop_exit']=hard_stop
            self.s['closed'].append(result)
            self.s['trade'].pop(sym,None);self.save()
            if recovered:
                self.s['cooldown'][sym]=max(time.time(),self.s['cooldown'].get(sym,0))
                # Full proof releases the slot, but only a separate account
                # verification can lift the episode (or explicit Start).
                self.fault(f'{sym}: закрытие подтверждено, проверяю остальные позиции.',True)
                self.push(f'✅ {sym}: закрытие подтверждено полным журналом исполнений и отсутствием позиции/ордера. Слот освобождён.')
            direction='LONG' if t['side']=='Buy' else 'SHORT'
            dur=self.duration_text(result['duration'])
            v=t.get('strategy_version',7)
            display_v=self.display_version(t)
            if t.get('forced_exit_reason'):
                label='ОБЩИЙ СТОП' if t['forced_exit_reason']=='equity_stop' else 'QUICK EXIT'
                mark='✅' if cash>=ZERO else '🔻'
                self.push(f"🔴 {label} · {sym}\n{mark} Чистый PnL: {cash:+.4f} USDT\n{direction} · V{display_v} · {self.mode_label()}\n🎯 Market Reduce Only\n⏱ {dur}\n💳 Комиссии {fees:.4f} · Funding {funding:+.4f}",kind='stop')
            elif result['time_exit']:
                self.push(f"⏱ TIME STOP · {sym}\n━━━━━━━━━━━━━━\nЗакрыта позиция по таймеру {str(self.negative_seconds(t))+' сек непрерывного минуса' if self.is_negative_timer(t) else '8 ч'}\n💵 Чистый PnL: {cash:+.4f} USDT\n{direction} · V{display_v} · {self.mode_label()}\n⏱ {dur}\n💳 Комиссии {fees:.4f} · Funding {funding:+.4f}",kind='time_exit')
            elif hard_stop:
                migration_note=' · перенос не подтверждён до закрытия' if t.get('loss_migration_pending') else ''
                bl_note=''
                if not self.quick_zero_mode and (t.get('fixed_v124') or self.hybrid_revision==124):
                    until=self.blacklist_add(sym)
                    hrs=max(1,int((until-time.time())/3600+0.5))
                    bl_note=f'\n🚫 Blacklist {hrs}ч — новые входы по тикеру закрыты'
                self.push(f"🔴 STOP-LOSS · {sym}\n🔻 Чистый PnL: {cash:+.4f} USDT\n{direction} · V{display_v} · {self.mode_label()}\n🎯 Расчётный стоп: {fmt(cycle_loss_floor(t))} USDT{migration_note} (факт может отличаться)\n⏱ {dur}\n💳 Комиссии {fees:.4f} · Funding {funding:+.4f}"+bl_note,kind='stop')
            elif cash>=ZERO:
                stage=dec(t.get('confirmed_floor'))
                final=V10_FINAL_TARGET if v>=10 else (FINAL_TARGET if v>=8 else TARGET)
                tp_fill=any(e.get('orderLinkId') in t.get('tp_links',[]) for e in exit_exec)
                how='Ручное закрытие' if manual else (f'Финальный тейк {final:.2f}' if tp_fill and not result['protective_exit'] else (f'Защищённая ступень {stage:+.2f}' if result['protective_exit'] and stage>ZERO else ('Защитный выход: ступень не подтверждена' if result['protective_exit'] else 'Закрытие позиции')))
                self.push(f"💰 TAKE · {sym} 🍾💵\nЗакрыта позиция\n✅ Чистый PnL: {cash:+.4f} USDT\n{direction} · V{display_v} · {self.mode_label()}\n🎯 {how}\n⏱ {dur}\n💳 Комиссии {fees:.4f} · Funding {funding:+.4f}"+self.take_pnl_footer(),kind='take')
            else:
                self.push(f"ℹ️ Закрыта {sym} {direction}: PnL {cash:+.4f} USDT; не классический стоп {fmt(cycle_loss_floor(t))}; manual={manual} protective={result['protective_exit']} floor={t.get('floor_goal')}")
            return
        t['settle_since']=0
        t.pop('unresolved_flat_since',None)
        if pos.get('side')!=t['side'] or int(pos.get('positionIdx',0))!=0:
            self.stop(f'{sym}: направление/режим не совпадает с сохранённой сделкой.');return
        if pos.get('leverage') not in ('','5','5.0',5,'10','10.0',10,None):
            self.stop(f'{sym}: плечо отличается от ×5, проверьте вручную.')
        if actual != (q if t['side']=='Buy' else -q) or t.get('unmapped_exec'):
            if not t.get('ledger_since'):t['ledger_since']=time.time();self.save()
            if time.time()-t['ledger_since']>=30:
                self.warn('ledger-critical:'+sym,f'{sym}: расхождение исполнения и фактической позиции более 30 секунд. Повторная сверка всей истории и ордеров по ID.',120)
            else:self.warn('ledger:'+sym,f'{sym}: обычная сверка исполнения и позиции.',60,silent=True)
            return
        t.pop('ledger_since',None)
        if self.s.get('equity_stop') or t.get('forced_exit_reason'):
            self.forced_market_exit(t,q,'equity_stop' if self.s.get('equity_stop') else t['forced_exit_reason']);return
        if t.get('fixed_v124'):
            rates=[dec(e.get('execFee'))/(dec(e.get('execQty'))*dec(e.get('execPrice'))) for e in entry_fills if e.get('isMaker') in (False,'false') and dec(e.get('execQty'))>ZERO and dec(e.get('execPrice'))>ZERO and e.get('feeCurrency') in (None,'','USDT')]
            observed=max([dec(t.get('taker','.00055'))]+[x for x in rates if ZERO<x<D('.01')])
            if observed>dec(t.get('taker','.00055')):
                t['taker']=fmt(observed);self.save();LOG.info('FIXED_TAKER_OBSERVED %s rate=%s',sym,fmt(observed))
        if not t['open_notified']:
            if not t['fee_verified']:self.warn('fee:'+sym,f'{sym}: тариф maker не подтверждён API DEMO, расчёт по 0,02%; фактические комиссии будут в статистике.',silent=True)
            t['open_notified']=True;t['entry_state']='filled';t['entry_confirmed_at']=time.time()
            stamps=[int(x['execTime']) for x in entry_fills if x.get('execTime')]
            LOG.info('ENTRY_CONFIRMED %s from_signal_ms=%s fill_to_observed_ms=%s',sym,int(1000*(time.time()-t.get('signal_epoch',time.time()))),int(time.time()*1000)-min(stamps) if stamps else 'n/a')
            if t.get('is_retry'):self.s['retry_counts']['filled']+=1
            self.save()
            direction='LONG' if t['side']=='Buy' else 'SHORT'
            mark='➡️'
            v=t.get('strategy_version',7)
            display_v=self.display_version(t)
            retry_label=' · повторный вход' if t.get('is_retry') else ''
            timer_label=f' · условный Market стоп {fmt(cycle_loss_floor(t))} (ожидает подтверждения)' if self.is_v115(t) else f' · Time Stop {self.negative_seconds(t)} сек · аварийный −20 (ожидает подтверждения)' if self.is_hybrid(t) else ' · Time Stop 2 мин минуса' if self.is_negative_timer(t) else ' · Time Stop 8 ч' if t.get('timer_only') else ''
            if t.get('fade_v124'):
                sig_dir='LONG' if t.get('signal_side')=='Buy' else 'SHORT'
                timer_label=f' · FADE против {sig_dir} · стоп {fmt(cycle_loss_floor(t))} (ожидает подтверждения)'
            elif t.get('quick_zero_v124'):
                timer_label=' · MOMENTUM · быстрый выход Market при PnL ≤0 до первой ступени'
            elif t.get('fixed_v124'):
                timer_label=f' · MOMENTUM по импульсу · стоп {fmt(cycle_loss_floor(t))} (ожидает подтверждения)'
            if t.get('grid_v121'):
                sizes,_=grid_policy(t);timer_label=' · сетка $'+'/'.join(fmt(v) for v in sizes)+' · стоп '+fmt(cycle_loss_floor(t))+' после третьего уровня'
            source_line=(f"Bybit WS · {dec(t.get('signal_percent')):.2f}% за {t.get('signal_window_seconds',0):.1f} сек" if t.get('signal_source')=='bybit' else f"{t.get('circles',1)} круж. · https://t.me/{SOURCE}/{t['signal_id']}")
            self.push(f"{mark} ВХОД · {sym} {direction}\nОткрыта позиция · {self.mode_label()} V{display_v}{retry_label}{timer_label}\n💵 Цена: {pos.get('avgPrice','—')}\n📦 Факт. объём: {q*dec(pos.get('avgPrice')):.2f} USDT · ×5 CROSS\n📍 Сигнал: {source_line}",kind='entry')
        if avg_fills:
            maker_rate=[dec(e['feeRate']) for e in avg_fills if e.get('isMaker') in (True,'true') and e.get('feeRate') not in ('',None)]
            if maker_rate:t['maker']=fmt(max(ZERO,max(maker_rate)))
        if t.get('timer_only'):
            self.timer_deadline(t,entry_fills)
            if (not self.is_negative_timer(t) or t.get('timer_exit_links')) and self.timer_due(t):
                self.timer_exit(t,q);return
        cycle_target=V10_FINAL_TARGET if t.get('strategy_version',7)>=10 else (FINAL_TARGET if t.get('strategy_version',7)>=8 else TARGET)
        quick_unprotected=bool(t.get('quick_zero_v124') and not t.get('v9_stop_confirmed'))
        try:
            quote=getattr(self.api,'management_ticker',self.api.ticker)(sym)
            if quick_unprotected and quote.get('_source')=='WS':
                newest=max([int(e['execTime']) for e in entry_fills if e.get('execTime')]+[int(t['entered_ms'])])
                if int(quote.get('_ws_ts',0))<newest:quote=self.api.ticker(sym)
            bid=dec(quote.get('bid1Price'));ask=dec(quote.get('ask1Price'))
        except Exception:
            if quick_unprotected:self.forced_market_exit(t,q,'quote_unavailable');return
            raise
        if quick_unprotected:
            if not all(v.is_finite() for v in (bid,ask)) or not 0<bid<=ask:
                self.forced_market_exit(t,q,'quote_unavailable');return
            touch=bid if t['side']=='Buy' else ask
            net=exit_net(q,t['side'],cash,touch,dec(t.get('taker','.00055')))
            if net<=QUICK_EXIT_NET_FLOOR:
                t['quick_exit_net']=fmt(net)
                self.forced_market_exit(t,q,'quick_zero');return
        if t.get('fixed_v124') and not t.get('timer_exit_links') and not t.get('hybrid_force_exit'):
            self.stall_observe(t,q,cash,quote)
            if t.get('stall_due') and dec(t.get('confirmed_floor'))<=ZERO:
                LOG.info('STALL_EXIT no_impulse %s net=%s',sym,t.get('stall_net'))
                self.force_hybrid_exit(t,q);return
        if self.is_v114(t) and any(e.get('orderLinkId') in t.get('stop_links',[]) and e.get('side')!=t['side'] for e in ex) and not t.get('timer_exit_links'):
            self.force_hybrid_exit(t,q);return
        if self.is_negative_timer(t):
            self.observe_negative(t,q,cash,quote)
            if self.timer_due(t) and not self.is_hybrid(t):
                self.timer_exit(t,q);return
        if bid<=0 or ask<=0:return
        if t.get('grid_v121') and not self.grid_prepare(t,pos,orders,ex,quote):return
        if self.profit_protection(t,q,cash,quote,orders):return
        if self.is_hybrid(t) and self.timer_due(t) and not t.get('stop_exit_pending'):
            self.timer_exit(t,q);return
        if t.get('ladder_unbounded'):
            # New reservations have no final limit TP. The only exit is the
            # independently confirmed reduce-only protection, or manual close.
            # A stored TP intent would contradict this cohort: never silently
            # cancel a live order or let automatic recovery bypass it.
            if t.get('tp_links'):
                self.trade_stop(t,f'{sym}: неожиданный тейк в цикле V10.5; нужна сверка.',False);return
            if not self.is_v115(t) and t['avg_state']=='none' and t['initial'] and not entry_live and self.s['enabled'] and not dec(t.get('floor_goal')) and t.get('risk_ready'):
                self.place_average(t,bid,ask)
            self.save();return
        target=exit_price(q,t['side'],cash,t['maker'],t['tick'],cycle_target)
        # If target is already marketable, keep PostOnly and quote at / beyond touch.
        target=ceil_step(max(target,ask,bid+dec(t['tick'])),t['tick']) if t['side']=='Buy' else floor_step(min(target,bid,ask-dec(t['tick'])),t['tick'])
        if target<=0:return
        live_tp=[x for x in orders if x.get('orderLinkId') in t['tp_links']]
        if len(live_tp)>1:
            for x in live_tp[1:]:self.cancel(t,x['orderLinkId'])
            return
        if live_tp:
            order=live_tp[0];t['tp_state']='live'
            # Amend only if remaining size or theoretical TP has materially changed.
            # Avoid chasing the top-of-book each time if the existing limit is already
            # at the theoretical target and unchanged position size.
            needed=exit_price(q,t['side'],cash,t['maker'],t['tick'],cycle_target)
            old=dec(order['price'])
            target_bad=(old<needed if t['side']=='Buy' else old>needed)
            unchanged_position=dec(order.get('leavesQty'))==q
            set_changed=(t.get('theoretical')!=fmt(needed))
            if not unchanged_position or target_bad or set_changed:
                total=q+dec(order.get('cumExecQty'))
                try:self.api.amend(sym,order['orderLinkId'],fmt(total),fmt(target));t['target']=fmt(target);t['theoretical']=fmt(needed)
                except Exception:self.warn('amend:'+sym,f'{sym}: тейк не изменён, повторная сверка.')
            if t['avg_state']=='none' and t['initial'] and self.s['enabled'] and not dec(t.get('floor_goal')) and t.get('risk_ready'):
                self.place_average(t,bid,ask)
        else:
            # Confirm preceding order terminal before new TP. Unknown => wait/pause.
            if t['tp_links'] and t['tp_state'] in ('intent','submitted','live'):
                prev=self.api.order(sym,t['tp_links'][-1])
                if not prev:
                    if time.time()-t.get('tp_intent_at',0)>20:
                        self.stop(f'{sym}: предыдущий тейк не найден, сверка по ID.',True)
                    return
                if prev.get('orderStatus') not in TERMINAL:return
            t['theoretical']=fmt(exit_price(q,t['side'],cash,t['maker'],t['tick'],cycle_target))
            self.place_tp(t,q,target)
        self.save()
    def tick(self,priority=(),fast_only=False):
        if not fast_only:
            self.btc_guard_check()
            self.equity_guard_check()
        if fast_only and (not priority or not self.ready or self.s.get('recovery') or self.timer_boot_pending or self.s.get('v9_migration_pending') or time.monotonic()<getattr(self.api,'blocked_until',0)):return
        serial=self.fault_serial
        try:ok=self.refresh()
        except Exception as e:
            for t in self.s['trade'].values():
                if self.is_negative_timer(t):self.clear_negative_clock(t)
            self.save()
            self.stop('Ошибка API/сверки: '+str(e),self.transient(e));return
        if fast_only and (not ok or serial!=self.fault_serial):return
        # Even on unrelated account positions, manage only own persisted positions,
        # no new trades; never touch foreign orders.
        try:self.sync_funding()
        except Exception as e:self.warn('funding',f'Funding временно недоступен: {e}; расчёт тейка предварительный.',60)
        bysym={p['symbol']:p for p in self.last_positions if int(p.get('positionIdx',0))==0}
        preference={sym:i for i,sym in enumerate(priority)}
        cycles=list(self.s['trade'].items())
        if fast_only:cycles=[(sym,t) for sym,t in cycles if sym in preference and t.get('risk_ready') and not t.get('stop_exit_pending') and not t.get('timer_exit_pending')]
        if preference:cycles.sort(key=lambda st:preference.get(st[0],len(preference)))
        for sym,t in cycles:
            orders=[o for o in self.last_orders if o.get('symbol')==sym and self.owned_order(o)]
            t['risk_ready']=False
            observed=t.get('negative_last_seen')
            try:self.manage(t,bysym.get(sym),orders)
            except Exception as e:
                if self.is_negative_timer(t):self.clear_negative_clock(t)
                self.stop(f'{sym}: ошибка сверки {e}',self.transient(e))
            if self.is_negative_timer(t) and observed==t.get('negative_last_seen') and not t.get('timer_exit_links'):
                self.clear_negative_clock(t)
            if bysym.get(sym) and sym in self.s['trade'] and not t.get('risk_ready'):
                since=t.setdefault('risk_unconfirmed_since',time.time())
                if time.time()-since>30:
                    reason=(f'{sym}: Time Stop/сверка не подтверждены более 30 секунд. Проверьте Bybit.' if t.get('timer_only') and dec(t.get('floor_goal'))<=ZERO else f'{sym}: защитный стоп не подтверждён для всего текущего объёма более 30 секунд. Проверьте Bybit.')
                    self.trade_stop(t,reason)
            else:t.pop('risk_unconfirmed_since',None)
        if fast_only:self.save();return
        latch=self.s.get('equity_stop')
        if latch and not self.s['trade'] and not latch.get('closed_confirmed'):
            # Refresh completed above; no owned slots remain. Do not claim
            # that unrelated exposure on this account was liquidated.
            latch['closed_confirmed']=True;self.save()
            if self.last_positions or self.last_orders:
                self.status_notice('🔴 ОБЩИЙ СТОП: собственные циклы завершены. Остались сторонние позиции/ордера — бот их не трогает. Входы заблокированы.')
            else:self.status_notice('✅ ОБЩИЙ СТОП: позиции и ордера закрыты и сверены. Входы заблокированы до ручной разблокировки.')
        if self.s.get('v9_migration_pending') and all(t.get('risk_ready') for t in self.s['trade'].values()):
            self.s['v9_migration_pending']=False;self.save()
            self.push('🛡 V10: все сохранённые позиции сверены; стопы подтверждены или позиции закрыты.')
        if self.timer_boot_pending and ok and all(t.get('risk_ready') for t in self.s['trade'].values()):
            self.timer_boot_pending=False
        if ok and not self.last_error and not self.s.get('recovery') and not self.timer_boot_pending:
            self.ready=True
        self.save()
        if ok and serial==self.fault_serial:self.try_recovery()
    @staticmethod
    def duration_text(seconds):
        seconds=max(0,int(seconds))
        if seconds<60:return f'{seconds} сек'
        minutes=seconds//60
        if minutes<60:return f'{minutes} мин {seconds%60:02d} сек'
        hours,minutes=divmod(minutes,60);days,hours=divmod(hours,24)
        return f'{days} д {hours} ч {minutes:02d} мин' if days else f'{hours} ч {minutes:02d} мин'
    def status_lines(self):
        status='разрешены' if self.s['enabled'] and self.ready and self.live_ok and not self.s.get('equity_stop') and not self.s.get('v9_migration_pending') and (not self.auto_retry_all or self.btc_recovery_safe()) else 'остановлены'
        unprotected=[t['symbol'] for t in self.s['trade'].values() if not t.get('risk_ready')]
        lines=[f'Входы: {status} · связь: {"есть" if self.live_ok else "нет"}']
        feed=getattr(self.api,'quote_feed',None)
        if feed is not None:lines.append('Котировки: '+feed.status())
        if self.s.get('v9_migration_pending'):lines.append('Сверка сохранённых позиций: ожидается подтверждение.')
        if unprotected:lines.append('Стоп/сверка не подтверждены: '+', '.join(unprotected))
        if self.s.get('equity_stop'):lines.append('🔴 Общий STOP equity ≤50: заблокировано до ручной разблокировки.')
        if self.s.get('recovery'):
            lines.append('Автовосстановление: '+('ожидает безопасной сверки' if self.auto_retry_all else 'ожидает сверки' if self.s['recovery']['auto'] else 'заблокировано; нужна ручная проверка'))
        if self.last_error:lines.append('⚠️ '+str(self.last_error)[:250])
        if self.s['technical_events']:
            # Prefer the newest warning over routine protection confirmations.
            ev=self.s['technical_events'][-1]
            if self.last_error:
                ev=next((ev for ev in reversed(self.s['technical_events']) if ev['message'].startswith('⚠️')),ev)
            lines.append('Последнее предупреждение/событие '+datetime.fromtimestamp(ev['time'],MINSK).strftime('%H:%M:%S')+': '+ev['message'])
        return '\n'.join(lines)
    def period_stats(self,closed,now=None):
        now=time.time() if now is None else now
        midnight=datetime.fromtimestamp(now,MINSK).replace(hour=0,minute=0,second=0,microsecond=0).timestamp()
        lines=[]
        for label,start in [('Сегодня · Минск',midnight),('Последние 7 дней',now-7*86400),('Последние 30 дней',now-30*86400),('Всё время',None)]:
            rows=closed if start is None else [x for x in closed if x.get('closed_at') is not None and start<=float(x['closed_at'])<=now]
            n=len(rows);values=[dec(x['pnl']) for x in rows];wins=sum(v>ZERO for v in values);losses=sum(v<ZERO for v in values);flat=n-wins-losses
            lines.append(f'{label}: {sum(values,ZERO):+.2f} USDT\n  Сделок {n} · 🟢 {wins} · 🔴 {losses}'+(f' · ⚪ {flat}' if flat else ''))
        return '\n\n'.join(lines)

    def period_pnl_since(self,start_ts,now=None,rows=None):
        # Only count the provided rows (session by default via take_pnl_footer).
        now=time.time() if now is None else now
        total=ZERO
        for x in (rows if rows is not None else self.s.get('closed') or []):
            try:
                if x.get('closed_at') is None:continue
                ts=float(x['closed_at'])
                if start_ts is not None and ts<start_ts:continue
                if ts>now:continue
                total+=dec(x['pnl'])
            except (TypeError,ValueError,InvalidOperation,KeyError):continue
        return total

    def take_pnl_footer(self):
        # Same cohort as «Статистика»: only the current experiment session,
        # not the pre-FADE archive. Matches stats numbers, not old archive.
        now=time.time()
        rows=self.session_closed()
        ss=self.s.get('stats_session') or {}
        session_start=float(ss['started_at']) if ss.get('started_at') not in ('',None) else None
        midnight=datetime.fromtimestamp(now,MINSK).replace(hour=0,minute=0,second=0,microsecond=0).timestamp()
        day_start=midnight if session_start is None else max(midnight,session_start)
        week_start=(now-7*86400) if session_start is None else max(now-7*86400,session_start)
        day=self.period_pnl_since(day_start,now,rows)
        week=self.period_pnl_since(week_start,now,rows)
        session=self.period_pnl_since(session_start,now,rows) if session_start is not None else week
        dcol='🟢' if day>0 else '🔴' if day<0 else '⚪'
        wcol='🟢' if week>0 else '🔴' if week<0 else '⚪'
        scol='🟢' if session>0 else '🔴' if session<0 else '⚪'
        stamp=''
        if session_start is not None:
            stamp=datetime.fromtimestamp(session_start,MINSK).strftime('%H:%M')
        head=f"📊 P&L СЕССИИ · с {stamp}" if stamp else "📊 P&L СЕССИИ"
        return (f"\n━━━━━━━━━━━━━━\n"
                f"{head}\n"
                f"{dcol} Сутки:   {day:+.2f} USDT\n"
                f"{wcol} 7 дней:  {week:+.2f} USDT\n"
                f"{scol} Сессия:  {session:+.2f} USDT")

    def blacklist_until(self,symbol):
        if self.quick_zero_mode:return 0.
        bl=self.s.get('blacklist') or {}
        until=bl.get(symbol)
        try:return float(until) if until is not None else 0.
        except (TypeError,ValueError):return 0.

    def blacklist_add(self,symbol,seconds=None):
        if self.quick_zero_mode:return 0.
        seconds=V124_BLACKLIST_SECONDS if seconds is None else seconds
        until=time.time()+float(seconds)
        self.s.setdefault('blacklist',{})[symbol]=until
        self.save()
        LOG.info('BLACKLIST %s hours=%.1f',symbol,float(seconds)/3600)
        return until

    def normalize_symbol(self,raw):
        s=''.join(ch for ch in (raw or '').upper() if ch.isalnum())
        if not s:return ''
        if not s.endswith('USDT'):s+='USDT'
        return s

    def permanent_blacklist_add(self,symbol):
        sym=self.normalize_symbol(symbol)
        if not sym:return None
        bl=self.s.setdefault('permanent_blacklist',[])
        if sym not in bl:
            bl.append(sym);self.save()
        # also clear temporary entry
        self.s.setdefault('blacklist',{}).pop(sym,None)
        self.save()
        LOG.info('PERMANENT_BLACKLIST %s',sym)
        return sym

    def permanent_blacklist_remove(self,symbol):
        sym=self.normalize_symbol(symbol)
        if not sym:return None
        bl=self.s.setdefault('permanent_blacklist',[])
        if sym in bl:
            bl.remove(sym);self.save()
        self.s.setdefault('blacklist',{}).pop(sym,None)
        self.save()
        LOG.info('PERMANENT_UNBLACKLIST %s',sym)
        return sym

    def is_blacklisted(self,symbol):
        sym=self.normalize_symbol(symbol) or symbol
        if sym in (self.s.get('permanent_blacklist') or []):
            return True,'навсегда'
        until=self.blacklist_until(sym)
        if until>time.time():
            left=max(0,until-time.time())
            return True,f'ещё {left/3600:.1f}ч'
        return False,''

    def btc_move_pct_15m(self):
        rows=self.api.klines(BTC_GUARD_SYMBOL,'1',20)
        need=int(BTC_GUARD_WINDOW_MIN)
        if not isinstance(rows,list) or len(rows)<need:return None
        try:
            latest_close=dec(rows[0][4])
            open_15=dec(rows[need-1][1])
            if open_15<=0 or latest_close<=0:return None
            return (latest_close-open_15)/open_15*D(100)
        except (IndexError,TypeError,InvalidOperation,ValueError):return None

    def btc_recovery_safe(self):
        if not self.auto_retry_all:return True
        age=time.time()-float(self.s.get('btc_guard_ok_at') or 0)
        return 0<=age<=90 and not (self.s.get('btc_guard') or {}).get('active')

    def btc_guard_check(self):
        if self.hybrid_revision!=124:return
        now=time.time()
        last=float(self.s.get('btc_guard_checked_at') or 0)
        if now-last<float(BTC_GUARD_CHECK_SECONDS):return
        self.s['btc_guard_checked_at']=now
        try:move=self.btc_move_pct_15m()
        except Exception as e:
            LOG.warning('BTC_GUARD check failed: %s',type(e).__name__);self.save();return
        if move is None:self.save();return
        if self.auto_retry_all:self.s['btc_guard_ok_at']=now
        guard=self.s.get('btc_guard') or {}
        abs_move=abs(move)
        direction='LONG' if move>0 else 'SHORT'
        if abs_move>=BTC_GUARD_MOVE_PCT and not guard.get('active'):
            if self.auto_retry_all:
                auto=self.s.get('run_requested') is True
                self.s['btc_guard']=dict(active=True,since=now,move=fmt(move),direction=direction,auto_paused=auto)
                if auto:self.fault(f'BTC GUARD: BTCUSDT {move:+.2f}% за 15 минут; ждём успокоения',True)
                self.save();return
            auto=bool(self.s.get('enabled'))
            self.s['btc_guard']=dict(active=True,since=now,move=fmt(move),direction=direction,auto_paused=auto)
            if auto:
                self.s['enabled']=False
                self.push(
                    f"⏸ BTC GUARD · пауза торговли\n━━━━━━━━━━━━━━\n"
                    f"BTCUSDT за {BTC_GUARD_WINDOW_MIN} мин: {move:+.2f}% ({direction})\n"
                    f"Порог: ±{BTC_GUARD_MOVE_PCT}%\n"
                    f"Новые входы остановлены. Открытые позиции обслуживаются.\n"
                    f"Авто-старт, когда движение успокоится (< ±{BTC_GUARD_CALM_PCT}%)."
                )
            else:
                self.push(f"⚠️ BTC GUARD · аномалия (торговля уже на паузе)\nBTCUSDT {move:+.2f}% за {BTC_GUARD_WINDOW_MIN} мин")
            LOG.info('BTC_GUARD ON move=%s auto_paused=%s',fmt(move),auto)
        elif guard.get('active') and abs_move<=BTC_GUARD_CALM_PCT:
            auto=bool(guard.get('auto_paused'))
            self.s['btc_guard']=dict(active=False,since=0,move=fmt(move),direction='',auto_paused=False)
            if self.auto_retry_all:
                self.ensure_recovery_requested()
                self.save();return
            if auto and not self.s.get('recovery'):
                self.s['enabled']=True
                self.push(
                    f"▶️ BTC GUARD · торговля возобновлена\n━━━━━━━━━━━━━━\n"
                    f"BTCUSDT успокоился: {move:+.2f}% за {BTC_GUARD_WINDOW_MIN} мин\n"
                    f"Новые входы снова разрешены."
                )
            LOG.info('BTC_GUARD OFF move=%s resumed=%s',fmt(move),auto)
        self.save()

    def position_protection_text(self,t):
        if not t:return 'Стоп: сторонняя позиция'
        if t.get('quick_zero_v124') and not t.get('v9_stop_confirmed'):return '🛡 Быстрый Market выход по чистому PnL ≤0; биржевой стоп ещё не установлен.'
        if t.get('grid_v121') and not t.get('grid_hard') and dec(t.get('floor_goal'))<=ZERO:return 'Сетка: без отрицательного стопа до третьего уровня · объём '+fmt(dec(t.get('grid_scale'))*100)+' USDT'
        if self.is_v115(t):
            ready=t.get('risk_ready') and t.get('v9_stop_confirmed')
            confirmed=t.get('confirmed_floor') if ready else 'не подтверждён'
            target=dec(t.get('floor_goal')) if dec(t.get('floor_goal'))>ZERO else cycle_loss_floor(t)
            return f'🛡 Market Reduce Only: {confirmed} USDT · запрос {fmt(target)} · {t.get("stop_state","нет")} · без таймера' if t.get('grid_v121') else f'🛡 Market Reduce Only: {confirmed} USDT · запрос {fmt(target)} · {t.get("stop_state","нет")} · без таймера и добора'
        if self.is_hybrid(t):
            ready=t.get('risk_ready') and t.get('v9_stop_confirmed')
            confirmed=t.get('confirmed_floor') if ready else 'не подтверждён'
            target=max(HYBRID_LOSS_FLOOR,dec(t.get('floor_goal')) if dec(t.get('floor_goal'))>ZERO else HYBRID_LOSS_FLOOR)
            detail=f'🛡 Биржевой стоп: {confirmed} USDT · запрос {fmt(target)} · {t.get("stop_state","нет")}'
            if self.is_v114(t):detail+=f'\n➕ Добор: {t.get("avg_state","нет")} · исполнено {t.get("avg_seen_qty","0")} / {t.get("avg_requested_qty","—")}'
            if t.get('timer_exit_pending'):return detail+'\n⏱ Time Stop: закрытие ожидает подтверждения'
            if dec(t.get('confirmed_floor'))>ZERO:return detail+' · лестница'
            deadline=self.timer_deadline(t)
            remaining=self.duration_text(deadline-time.time()) if deadline is not None else 'сброшен/ожидает свежей сверки'
            return detail+f'\n⏱ Time Stop {self.negative_seconds(t)} сек: {remaining}'
        if t.get('timer_only'):
            if t.get('timer_exit_pending'):return '⏱ Time Stop: закрытие ожидает подтверждения'
            if dec(t.get('floor_goal'))<=ZERO:
                deadline=self.timer_deadline(t)
                if self.is_negative_timer(t) and deadline is None:
                    return '⏱ Time Stop: таймер сброшен (PnL ≥ 0)' if self.negative_observed(t) else '⏱ Time Stop: ожидание свежей сверки PnL'
                remaining=self.duration_text(deadline-time.time()) if deadline is not None else 'сверка входа'
                return f'⏱ Time Stop: {remaining} осталось · денежного стопа нет'
            return f"Стоп: {t.get('confirmed_floor') if t.get('risk_ready') else 'не подтверждён'} USDT · запрос {t.get('floor_goal')} · {t.get('stop_state','нет')} · лестница"
        return f"Стоп: {t.get('confirmed_floor') if t.get('risk_ready') else 'перенос: ожидаю подтверждения' if t.get('loss_migration_pending') else 'не подтверждён'} USDT · запрос {fmt(max(dec(t.get('floor_goal')),ZERO)) if dec(t.get('floor_goal'))>ZERO else fmt(cycle_loss_floor(t))} · {t.get('stop_state','нет')}"
    def session_closed(self):
        return self.s['closed'][int(self.s.get('stats_session',{}).get('closed_index',0)):]
    def session_unreconciled(self):
        return self.s['unreconciled_closed'][int(self.s.get('stats_session',{}).get('unreconciled_index',0)):]
    def reset_statistics(self):
        if self.s['enabled'] or self.s.get('recovery') or (self.auto_retry_all and self.s.get('run_requested')):
            return '⚠️ Сначала нажмите «Пауза»; дождитесь остановки новых входов.'
        # No state deletion. Require all owned intent/ledger processing to
        # finish and a fresh exchange-flat proof before advancing the report boundary.
        if self.s['trade']:
            return '⚠️ Сброс невозможен: есть сохранённые позиции/ордера на сверке. Дождитесь освобождения всех слотов.'
        try:
            if not self.refresh() or self.last_positions or self.last_orders:
                return '⚠️ Сброс невозможен: на Bybit ещё есть позиции или ордера.'
            w=self.api.wallet();equity=dec(w.get('equity'))
            if not equity.is_finite() or equity<ZERO:return '⚠️ Не удалось подтвердить стартовый equity.'
            if not self.refresh() or self.last_positions or self.last_orders:
                return '⚠️ Сброс невозможен: состояние счёта изменилось.'
        except Exception:
            return '⚠️ Сброс не выполнен: нет подтверждённой связи с Bybit.'
        old=self.s.get('stats_session')
        if old:self.s.setdefault('stats_session_history',[]).append(old)
        self.s['stats_session']=dict(closed_index=len(self.s['closed']),unreconciled_index=len(self.s['unreconciled_closed']),
            started_at=time.time(),equity=fmt(equity),signals=self.s['signals'],skipped=self.s['skipped'],
            skip_reasons=dict(self.s['skip_reasons']),retry_counts=dict(self.s['retry_counts']),
            entry_unfilled=self.s.get('entry_unfilled',0))
        self.save()
        return f'✅ НОВЫЙ ЭКСПЕРИМЕНТ · {self.mode_label()}\nPnL и график: 0, сделок: 0, сигналы: 0.\nСтартовый equity: {equity:.2f} USDT.\nСтарая история: /stats_archive. Входы на паузе до «Старт».'
    def command(self,text):
        text=(text or '').strip()
        pending=self.s.get('await_blacklist')
        menu_set=('▶️ Старт','⏸ Пауза','💰 Баланс','📂 Позиции','📊 Статистика','📡 Сигналы',
                  '🚫 Blacklist','✅ Unblock','/trade','/pause','/balance','/positions','/stats','/signals','/unlock_equity')
        if pending in ('add','remove') and text and text not in menu_set:
            self.s['await_blacklist']=None;self.save()
            if pending=='add':
                sym=self.permanent_blacklist_add(text)
                if not sym:return '⚠️ Не понял тикер. Пример: MAGMA или MAGMAUSDT'
                return f'🚫 {sym} в permanent blacklist навсегда.\nСнять: ✅ Unblock → тикер'
            sym=self.permanent_blacklist_remove(text)
            if not sym:return '⚠️ Не понял тикер.'
            return f'✅ {sym} снят с permanent blacklist'
        if text in ('🚫 Blacklist','/blacklist'):
            self.s['await_blacklist']='add';self.save()
            bl=self.s.get('permanent_blacklist') or []
            lines='\n'.join('· '+x for x in bl[:40]) if bl else '· (пусто)'
            return (f'🚫 PERMANENT BLACKLIST\nСейчас:\n{lines}\n\n'
                    f'Пришлите тикер сообщением (MAGMA или MAGMAUSDT).\n'
                    + ('Временный бан после стопа отключён.' if self.quick_zero_mode else 'Временный бан после стопа (6ч) работает отдельно.'))
        if text in ('✅ Unblock','/unblacklist'):
            self.s['await_blacklist']='remove';self.save()
            bl=self.s.get('permanent_blacklist') or []
            lines='\n'.join('· '+x for x in bl[:40]) if bl else '· (пусто)'
            return f'✅ Снять с blacklist\nСейчас:\n{lines}\n\nПришлите тикер сообщением.'
        if text=='/reset_stats':return self.reset_statistics()
        if text=='/stats_archive':
            n=int(self.s.get('stats_session',{}).get('closed_index',0))
            rows=self.s['closed'][:n]
            return f'📚 АРХИВ ПРЕЖНИХ ЭКСПЕРИМЕНТОВ · {self.mode_label()}\nЗакрытых сделок: {n}\nЧистый PnL: {sum((dec(x["pnl"]) for x in rows),ZERO):+.4f} USDT\nВ текущий эксперимент не включены.'
        if text=='/unlock_equity':return self.unlock_equity_stop()
        if text in ('▶️ Старт','/trade'):
            if self.s.get('equity_stop'):return '🔴 Общий STOP equity $50 активен. После пополнения и полной сверки: /unlock_equity, затем Старт.'
            if self.quick_zero_mode and not self.equity_guard_check(force=True):return '⚠️ Старт заблокирован: equity ≤50 или не подтверждён.'
            if self.auto_retry_all:
                self.s['run_requested']=True
                if self.s.get('enabled') and self.ready and self.live_ok and self.btc_recovery_safe():
                    self.save();return '▶️ Торговля уже активна. '+self.fixed124_text()
                self.fault('Запрошен Старт: проверка Bybit, BTC Guard и защиты',True)
                self.recovery_next=0
                return '🔄 Старт сохранён. После двух успешных сверок и при спокойном BTC Guard торговля возобновится автоматически.'
            if not self.live_ok:return '⏳ Сканер Bybit пока не подключён.' if self.signal_source=='bybit' else '⏳ Канал пока не подключён. Дождитесь уведомления.'
            serial=self.fault_serial
            try:
                self.boot();self.tick();self.sync_funding(force=True)
                if serial!=self.fault_serial or self.s.get('v9_migration_pending') or not self.recovery_verified():
                    return '⚠️ Есть несверенная позиция или неподтверждённый стоп. Дождитесь сверки и проверьте Bybit.'
            except Exception as e:
                return f'⚠️ Нельзя запустить: {e}'
            self.resume('Ручной старт')
            if self.hybrid_revision==124:return '▶️ '+self.mode_label()+'/Cross V12.4: новые входы разрешены. ×5 · '+self.fixed124_text()+(' · Bybit WS ≥0,7% / ≤70с · confirm 2с · 7 слотов · ×10 · оборот ≥750 тыс.' if self.signal_source=='bybit' else ' · 1–3 кружка · повтор ≤3 сек · оборот ≥750 тыс. · WS 100 мс.')
            if self.hybrid_revision==123:return '▶️ DEMO/Cross V12.3.1: новые входы разрешены. ×5 · '+self.grid123_text()+' · 1–3 кружка · повтор ≤3 сек · оборот ≥750 тыс. · WS 100 мс.'
            if self.hybrid_revision==122:return '▶️ DEMO/Cross V12.2: новые входы разрешены. ×5 · '+self.grid122_text()+' · 1–3 кружка · повтор ≤3 сек · оборот ≥750 тыс. · WS 100 мс.'
            if self.hybrid_revision==121:return '▶️ DEMO/Cross V12.1: новые входы разрешены. Cross ×5 · 4 слота · 1–3 кружка · повтор ≤3 сек пропускается · оборот ≥750 тыс. · $100/$200/$400 · 3% от входа + ещё 5% от второго лимита · стоп −50 после третьего уровня · лестница 0,3% · наблюдение WS 100 мс, REST по необходимости.'
            if self.hybrid_revision==120:return '▶️ DEMO/Cross V12.0: новые входы разрешены. Cross ×5 · 7 слотов · 1–3 кружка · повтор ≤3 сек пропускается · оборот ≥750 тыс. · $200 · Market Reduce Only −2,50 без таймера/добора · лестница +0,35 · наблюдение WS 100 мс, REST по необходимости.'
            if self.hybrid_revision==119:return '▶️ DEMO/Cross V11.9: новые входы разрешены. Cross ×5 · 7 слотов · 1–3 кружка · повтор ≤3 сек пропускается · оборот ≥750 тыс. · $200 · Market Reduce Only −1,30 без таймера/добора · лестница +0,35 · наблюдение WS 100 мс, REST по необходимости.'
            if self.hybrid_revision==118:return '▶️ DEMO/Cross V11.8: новые входы разрешены. Cross ×5 · 7 слотов · 1–3 кружка · повтор ≤3 сек пропускается · оборот ≥750 тыс. · $200 · Market Reduce Only −6,00 без таймера/добора · лестница +0,35 · наблюдение WS 100 мс, REST по необходимости.'
            if self.hybrid_revision==117:return '▶️ DEMO/Cross V11.7: новые входы разрешены. ×5 · 7 общих слотов · 1–3 кружка без ограничения по % · повтор того же тикера ≤3 сек пропускается · оборот ≥750 тыс. · $200 без добора · Market Reduce Only −1,20 без таймстопа · лестница +0,35 без потолка · WS-фильтр входа выключен · старые циклы сохранены.'
            if self.hybrid_revision==116:return f'▶️ DEMO/Cross V11.6.1 (поток ≥60%): новые входы разрешены при свежем WS-фильтре. ×5 · 7 слотов (двойных до 2) · {COOLDOWN_MINUTES} мин · оборот ≥750 тыс. · $200 без добора · Market Reduce Only −1,00 без таймстопа · лестница +0,35 без потолка · старые циклы сохранены · один подтверждённый повтор.'
            return f'▶️ DEMO/Cross V11.5: новые входы разрешены. ×5 · 7 общих слотов (двойных до 2) · {COOLDOWN_MINUTES} минут · оборот 24ч ≥750 тыс. USDT · фильтр спреда выключен · $200 без добора · условный Market Reduce Only −2,40 без таймстопа (новые); старые циклы сохранены · ранняя защита +0,35 · лестница без потолка, запас +0,10 · один подтверждённый повтор.'
        if text in ('⏸ Пауза','/pause'):
            if self.auto_retry_all:
                self.s['run_requested']=False
                if self.s.get('btc_guard'):self.s['btc_guard']['auto_paused']=False
            self.s['enabled']=False;self.s['recovery']=None;self.last_error=''
            self.recovery_good=0;self.s['retry_pending'].clear();self.save()
            # Cancel unfilled averages while paused; don't cancel take-profits.
            for t in self.s['trade'].values():
                if self.is_v114(t) and t.get('avg_link'):
                    try:self.average_settled(t,[o for o in self.api.orders() if o.get('symbol')==t['symbol']],cancel=True)
                    except Exception:self.warn('avg-pause:'+t['symbol'],'Отмена добора на паузе ожидает сверки.')
                    continue
                if t['avg_link'] and t['avg_state'] in ('intent','submitted'):
                    try:self.cancel(t,t['avg_link']);t['avg_state']='paused'
                    except Exception:pass
            self.save();return '⏸ Новые входы остановлены вручную. Автовосстановление отключено до «Старт». Тейки и защита открытых позиций продолжают обслуживаться.'
        if text in ('💰 Баланс','/balance'):
            w=self.api.wallet()
            if self.quick_zero_mode:return f"💰 {self.mode_label()} BYBIT · CROSS\nUSDT кошелёк: {dec(w['wallet']):.2f}\nEquity: {dec(w.get('account_equity') or w['equity']):.2f} USDT\nСвободно: {w['available'] or 'Bybit не предоставил значение'}\nНотионал $100 · до 7 слотов · быстрый выход Market · общий STOP equity ≤$50.\nФактический остаток не гарантирован.\n{self.status_lines()}"
            return (f"💰 {self.mode_label()} BYBIT · CROSS\nUSDT кошелёк: {dec(w['wallet']):.2f}\nUSDT equity: {dec(w['equity']):.2f}\nСвободно: {w['available'] or 'Bybit не предоставил значение'}\nНотионал $100 · ×10 · стоп −5 · до 7 слотов (риск ≈ −15 USDT).\nCross: общая маржа; стоп не зависит от размера счёта.")
        if text in ('📂 Позиции','/positions'):
            pos=self.api.positions()
            if not pos:return '📂 Открытых позиций нет.\n'+self.status_lines()
            lines=[]
            for p in pos:
                sym=p['symbol'];t=self.s['trade'].get(sym)
                lines.append(f"{sym} {'LONG' if p['side']=='Buy' else 'SHORT'} | размер {p['size']}\nВход: {p.get('avgPrice')} · PnL биржи {p.get('unrealisedPnl','?')} USDT\nТейк: {('без лимитки (лестница)' if t.get('ladder_unbounded') else t.get('target')) if t else 'сторонняя позиция'}\n{self.position_protection_text(t)}")
            return '📂 '+self.mode_label()+' позиции\n\n'+'\n\n'.join(lines)+'\n\n'+self.status_lines()
        if text in ('📊 Статистика','/stats'):
            cl=self.session_closed();n=len(cl);pnl=sum((dec(x['pnl']) for x in cl),ZERO)
            wins=sum(dec(x['pnl'])>0 for x in cl)
            floating=ZERO;complete=True
            for p in self.api.positions():
                t=self.s['trade'].get(p['symbol']);mark=dec(p.get('markPrice'));q=dec(p.get('size'))
                if not t or not mark or t.get('cash') is None or dec(t.get('last_q'))!=q:
                    complete=False;continue
                floating+=dec(t['cash'])+(q*mark if t['side']=='Buy' else -q*mark)-q*mark*dec(t.get('taker','.00055'))
            by_signal=''
            for circle in (1,2,3):
                group=[x for x in cl if x.get('circles',1)==circle]
                by_signal+=f'\n{circle} круж. (закрыто): {len(group)} · PnL {sum((dec(x["pnl"]) for x in group),ZERO):+.4f} USDT'
            # Keep legacy Telegram wording for existing tests/users.
            by_signal=by_signal.replace('1 круж. (','1 кружок (').replace('2 круж. (','2 кружка (').replace('3 круж. (','3 кружка (')
            v8=[x for x in cl if x.get('strategy_version')==8]
            v8pnl=sum((dec(x['pnl']) for x in v8),ZERO)
            by_signal+=f'\nV8 (закрыто): {len(v8)} · PnL {v8pnl:+.4f} USDT · защитных выходов {sum(bool(x.get("protective_exit")) for x in v8)}'
            v9=[x for x in cl if x.get('risk_version')==9]
            v9pnl=sum((dec(x['pnl']) for x in v9),ZERO)
            by_signal+=f'\nV9 (закрыто с новой защитой): {len(v9)} · PnL {v9pnl:+.4f} USDT · отрицательные защитные выходы {sum(bool(x.get("protective_exit")) and dec(x["pnl"])<ZERO for x in v9)}'
            v10=[x for x in cl if x.get('strategy_version')==10 and not x.get('timer_only') and not x.get('fixed_v115')]
            by_signal+=f'\nV10 (закрыто): {len(v10)} · PnL {sum((dec(x["pnl"]) for x in v10),ZERO):+.4f} USDT · стоп-лоссов {sum(bool(x.get("hard_stop_exit")) for x in v10)}'
            v104=[x for x in cl if x.get('loss_floor')==fmt(PREVIOUS_LOSS_FLOOR) and not x.get('ladder_unbounded')]
            by_signal+=f'\nV10.4 (стоп −8, закрыто): {len(v104)} · PnL {sum((dec(x["pnl"]) for x in v104),ZERO):+.4f} USDT · стопов {sum(bool(x.get("hard_stop_exit")) for x in v104)}'
            v105=[x for x in cl if x.get('ladder_unbounded') and not x.get('timer_only') and not x.get('fixed_v115')]
            by_signal+=f'\nV10.5 (без потолка, закрыто): {len(v105)} · PnL {sum((dec(x["pnl"]) for x in v105),ZERO):+.4f} USDT · стопов {sum(bool(x.get("hard_stop_exit")) for x in v105)}'
            v107=[x for x in cl if x.get('loss_floor')==fmt(NEW_LOSS_FLOOR)]
            by_signal+=f'\nV10.7 (запрос −50, закрыто): {len(v107)} · PnL {sum((dec(x["pnl"]) for x in v107),ZERO):+.4f} USDT · стопов {sum(bool(x.get("hard_stop_exit")) for x in v107)}'
            timers=[x for x in cl if x.get('timer_only') and x.get('timer_mode')!='negative_continuous']
            v11=[x for x in cl if x.get('timer_mode')=='negative_continuous' and not x.get('hybrid_v112')]
            v112=[x for x in cl if x.get('hybrid_v112') and not x.get('hybrid_v113')]
            v113=[x for x in cl if x.get('hybrid_v112') and x.get('hybrid_v113') and not x.get('hybrid_v114')]
            v114=[x for x in cl if x.get('hybrid_v112') and x.get('hybrid_v114')]
            by_signal+=f'\nV10.9 (Time Stop, закрыто): {len(timers)} · PnL {sum((dec(x["pnl"]) for x in timers),ZERO):+.4f} USDT · по таймеру {sum(bool(x.get("time_exit")) for x in timers)}'
            by_signal+=f'\nV11 (2 мин минуса, закрыто): {len(v11)} · PnL {sum((dec(x["pnl"]) for x in v11),ZERO):+.4f} USDT · по таймеру {sum(bool(x.get("time_exit")) for x in v11)}'
            by_signal+=f'\nV11.2 (55 сек + −20, закрыто): {len(v112)} · PnL {sum((dec(x["pnl"]) for x in v112),ZERO):+.4f} USDT · TIME STOP {sum(bool(x.get("time_exit")) for x in v112)} · аварийных стопов {sum(bool(x.get("hard_stop_exit")) for x in v112)}'
            by_signal+=f'\nV11.3 (120 сек + защита 0,35 + −20, закрыто): {len(v113)} · PnL {sum((dec(x["pnl"]) for x in v113),ZERO):+.4f} USDT · TIME STOP {sum(bool(x.get("time_exit")) for x in v113)} · аварийных стопов {sum(bool(x.get("hard_stop_exit")) for x in v113)}'
            by_signal+=f'\nV11.4 (120 сек + добор 1,5% + −20, закрыто): {len(v114)} · PnL {sum((dec(x["pnl"]) for x in v114),ZERO):+.4f} USDT · TIME STOP {sum(bool(x.get("time_exit")) for x in v114)} · аварийных стопов {sum(bool(x.get("hard_stop_exit")) for x in v114)}'+f' · доборов {sum(bool(x.get("averaged")) for x in v114)}'
            v115=[x for x in cl if x.get('fixed_v115') and not x.get('fixed_v116') and not x.get('fixed_v117') and not x.get('fixed_v118') and not x.get('fixed_v119') and not x.get('fixed_v120') and not x.get('grid_v121') and not x.get('fixed_v124')]
            by_signal+=f'\nV11.5 (Market −2,40, без таймера и добора): {len(v115)} · PnL {sum((dec(x["pnl"]) for x in v115),ZERO):+.4f} USDT · стопов {sum(bool(x.get("hard_stop_exit")) for x in v115)}'
            v116=[x for x in cl if x.get('fixed_v116')]
            by_signal+=f'\nV11.6 (Market −1,00; WS импульс): {len(v116)} · PnL {sum((dec(x["pnl"]) for x in v116),ZERO):+.4f} USDT · стопов {sum(bool(x.get("hard_stop_exit")) for x in v116)}' 
            v117=[x for x in cl if x.get('fixed_v117')]
            by_signal+=f'\nV11.7 (Market −1,20; 1–3 кружка): {len(v117)} · PnL {sum((dec(x["pnl"]) for x in v117),ZERO):+.4f} USDT · стопов {sum(bool(x.get("hard_stop_exit")) for x in v117)}'
            v118=[x for x in cl if x.get('fixed_v118')]
            by_signal+=f'\nV11.8 (Market −6,00; WS 100мс): {len(v118)} · PnL {sum((dec(x["pnl"]) for x in v118),ZERO):+.4f} USDT · стопов {sum(bool(x.get("hard_stop_exit")) for x in v118)}'
            v119=[x for x in cl if x.get('fixed_v119')]
            by_signal+=f'\nV11.9 (Market −1,30; WS 100мс): {len(v119)} · PnL {sum((dec(x["pnl"]) for x in v119),ZERO):+.4f} USDT · стопов {sum(bool(x.get("hard_stop_exit")) for x in v119)}'
            v120=[x for x in cl if x.get('fixed_v120')]
            by_signal+=f'\nV12.0 (Market −2,50; WS 100мс): {len(v120)} · PnL {sum((dec(x["pnl"]) for x in v120),ZERO):+.4f} USDT · стопов {sum(bool(x.get("hard_stop_exit")) for x in v120)}'
            v121=[x for x in cl if x.get('grid_v121') and not x.get('grid_v122') and not x.get('grid_v123')]
            by_signal+=f'\nV12.1 (сетка 100/200/400): {len(v121)} · PnL {sum((dec(x["pnl"]) for x in v121),ZERO):+.4f} USDT · стопов {sum(bool(x.get("hard_stop_exit")) for x in v121)}'
            v122=[x for x in cl if x.get('grid_v122')]
            by_signal+=f'\nV12.2 (оптимизация сетки): {len(v122)} · PnL {sum((dec(x["pnl"]) for x in v122),ZERO):+.4f} USDT · стопов {sum(bool(x.get("hard_stop_exit")) for x in v122)}'
            v123=[x for x in cl if x.get('grid_v123') and not x.get('grid_fix_v1231')]
            by_signal+=f'\nV12.3 (сетка $100): {len(v123)} · PnL {sum((dec(x["pnl"]) for x in v123),ZERO):+.4f} USDT · стопов {sum(bool(x.get("hard_stop_exit")) for x in v123)}'
            v124=[x for x in cl if x.get('fixed_v124')]
            by_signal+=f'\nV12.4 (фиксированный стоп): {len(v124)} · PnL {sum((dec(x["pnl"]) for x in v124),ZERO):+.4f} USDT · стопов {sum(bool(x.get("hard_stop_exit")) for x in v124)}'
            v1231=[x for x in cl if x.get('grid_fix_v1231')]
            by_signal+=f'\nV12.3.1 (сетка $100): {len(v1231)} · PnL {sum((dec(x["pnl"]) for x in v1231),ZERO):+.4f} USDT · стопов {sum(bool(x.get("hard_stop_exit")) for x in v1231)}'
            note=f'\nОткрытый PnL (оценка с комиссиями): {floating:+.4f} USDT\nИтог с открытыми: {pnl+floating:+.4f} USDT' if complete else '\nОткрытый PnL пока не сверен полностью; проверьте equity.'
            if self.session_unreconciled():note+=f"\nЗакрыто на бирже, PnL не сверен: {len(self.session_unreconciled())} (не включены в итог)."
            if self.s.get('stats_session'):
                ss=self.s['stats_session'];stamp=datetime.fromtimestamp(ss['started_at'],MINSK).strftime('%d.%m.%Y %H:%M')
                note+=f"\nЭксперимент с {stamp} (Минск). Стартовый equity {dec(ss['equity']):.2f} USDT. Старая история в архиве."
            return f"📊 СТАТИСТИКА · {self.mode_label()} CROSS\n━━━━━━━━━━━━━━\n{self.period_stats(cl)}\n\nОбщий винрейт закрытых: {wins/n*100 if n else 0:.1f}%\nЗанятые слоты: {len(self.s['trade'])}/{self.capacity()} · двойных {self.double_slots()}{'' if self.hybrid_revision in (117,118,119,120,121,122,123,124) else '/2'}"+by_signal+note
        if text in ('📡 Сигналы','/signals'):
            baseline=self.s.get('stats_session',{})
            counts={k:v-baseline.get('skip_reasons',{}).get(k,0) for k,v in self.s['skip_reasons'].items()}
            reasons='\n'.join(f'• {k}: {v}' for k,v in sorted(counts.items(),key=lambda kv:-kv[1]) if v>0)
            recent='\n'.join(f"• {x['symbol']}: {x['reason']}" + (f" ({x['detail']})" if x['detail'] else '') for x in [row for row in self.s['recent_skips'] if row['time']>=baseline.get('started_at',0)][-5:][::-1])
            msg=f"📡 @{SOURCE}\nСвязь: {'есть' if self.live_ok else 'нет'}\nПолучено сигналов: {self.s['signals']-baseline.get('signals',0)}\nПропущено: {self.s['skipped']-baseline.get('skipped',0)}\nЗанято слотов: {len(self.s['trade'])}/{self.capacity()} · двойных {self.double_slots()}/2\nВход: 🟢/🔴 1 кружок (3–5%), 🟢🟢/🔴🔴 2 кружка (5–7%). Общая пауза ≥{COOLDOWN_MINUTES} мин после любого сигнала тикера. Двойных максимум 2, без резервирования.\nОборот 24ч ≥750 тыс. USDT (только новые входы и повтор). Фильтр спреда выключен. Рыночный вход IOC: дополнительный лимит проскальзывания не задан. Условный Market Reduce Only −2,40, новые циклы $200 без таймстопа и добора; ранняя защита +0,35; старые циклы сохранены. Положительная защита сохраняется. Фактический итог может отличаться."
            if self.hybrid_revision in (117,118,119,120,121,122,123,124):
                msg=f"📡 @{SOURCE} · V11.7\nСвязь: {'есть' if self.live_ok else 'нет'}\nПолучено сигналов: {self.s['signals']-baseline.get('signals',0)}\nПропущено: {self.s['skipped']-baseline.get('skipped',0)}\nЗанято слотов: {len(self.s['trade'])}/{self.capacity()} · 2 кружка: {self.double_slots()} · 3 кружка: {sum(t.get('circles')==3 for t in self.s['trade'].values())}\nВход: 1–3 кружка без ограничения процента импульса или отдельных квот. Повтор тикера ≤3 сек пропускается. Оборот ≥750 тыс. USDT. WS-фильтр входа выключен, фильтр спреда выключен. Рыночный IOC без заданного дополнительного лимита проскальзывания входа. $200, Market Reduce Only −1,20, без таймстопа/добора; лестница +0,35 без потолка; старые циклы сохранены. Фактический итог может отличаться."
                if self.hybrid_revision==118:msg=msg.replace('V11.7','V11.8').replace('−1,20','−6,00')+'\nЛестница: наблюдение WS 100 мс, дополнительная сверка ≤2/сек, только при новой ступени/подтверждении.'
                if self.hybrid_revision==119:msg=msg.replace('V11.7','V11.9').replace('−1,20','−1,30')+'\nЛестница: наблюдение WS 100 мс, дополнительная сверка ≤2/сек, только при новой ступени/подтверждении.'
                if self.hybrid_revision==120:msg=msg.replace('V11.7','V12.0').replace('−1,20','−2,50')+'\nЛестница: наблюдение WS 100 мс, дополнительная сверка ≤2/сек, только при новой ступени/подтверждении.'
                if self.hybrid_revision==121:msg=msg.replace('V11.7','V12.1').replace('$200, Market Reduce Only −1,20, без таймстопа/добора; лестница +0,35','$100/$200/$400, доборы: 3% от входа и ещё 5% от второго лимита; стоп −50 после третьего уровня; лестница 0,3% чистыми')+'\nНаблюдение WS 100 мс; обычная и адресная сверка.'
                if self.hybrid_revision==122:msg=msg.replace('V11.7','V12.2').replace('$200, Market Reduce Only −1,20, без таймстопа/добора; лестница +0,35',self.grid122_text())+'\nНаблюдение WS 100 мс; обычная и адресная сверка.'
                if self.hybrid_revision==124:msg=msg.replace('V11.7','V12.4').replace('$200, Market Reduce Only −1,20, без таймстопа/добора; лестница +0,35',self.fixed124_text())+'\nНаблюдение WS 100 мс; обычная и адресная сверка.'
                if self.hybrid_revision==123:msg=msg.replace('V11.7','V12.3.1').replace('$200, Market Reduce Only −1,20, без таймстопа/добора; лестница +0,35',self.grid123_text())+'\nНаблюдение WS 100 мс; обычная и адресная сверка.'
            elif self.hybrid_revision==116:
                msg=msg.replace('Фильтр спреда выключен.','WS: поток ≥60%, направление, глубина, откат и спред ≤0,10%.').replace('Market Reduce Only −2,40','Market Reduce Only −1,00')
                msg+='\n'+(self.impulse_feed.status() if self.impulse_feed else 'WS импульс: недоступен')
            if self.signal_source=='bybit':
                msg=msg.replace('@'+SOURCE+' · V12.4','Bybit WS · MOMENTUM V12.4').replace('Вход: 1–3 кружка без ограничения процента импульса или отдельных квот.','Вход: ≥0,7% за ≤70с + confirm 2с + объём≥среднего; 7 слотов · ×10; без Innovation; fee/spread выкл.').replace('WS-фильтр входа выключен, фильтр спреда выключен.','Telegram-канал не используется; фильтр спреда выключен.')
                if self.source_status:msg+='\n'+self.source_status()
            msg+='\n'+self.status_lines()
            rc={k:v-baseline.get('retry_counts',{}).get(k,0) for k,v in self.s['retry_counts'].items()}
            msg+=f"\nНе исполнено входов (с V10): {self.s.get('entry_unfilled',0)-baseline.get('entry_unfilled',0)} · повторов {rc['attempts']} · исполнено повторов {rc['filled']}"
            msg+='\nЛестница новых сделок без потолка; один подтверждённый повтор в пределах 60 сек, только если сигнал свежий и нет позиции/ордера. Для V11.7 повтор ≤3 сек запрещён, более поздний самостоятельный сигнал может быть новым входом.' if self.hybrid_revision in (117,118,119,120,121,122,123,124) else '\nV10.5: лестница новых сделок без потолка; 1 повтор на новом сигнале того же направления после подтверждённого нулевого входа (≤60 сек).'
            if reasons:msg+='\n\nПричины пропусков за текущий период:\n'+reasons
            if recent:msg+='\n\nПоследние пропуски:\n'+recent
            return msg
        if self.hybrid_revision==124:return f'🤖 Impulse {self.mode_label()} V12.4 · CROSS\n{self.status_lines()}\n×5 · '+self.fixed124_text()+(' · Bybit WS ≥0,7% / ≤70с · 7 слотов · ×10 · оборот ≥750 тыс.' if self.signal_source=='bybit' else ' · 1–3 кружка · оборот ≥750 тыс. · WS 100 мс.')
        if self.hybrid_revision==123:return f'🤖 Impulse DEMO V12.3.1 · CROSS\n{self.status_lines()}\n×5 · '+self.grid123_text()+' · 1–3 кружка · оборот ≥750 тыс. · WS 100 мс.'
        if self.hybrid_revision==122:return f'🤖 Impulse DEMO V12.2 · CROSS\n{self.status_lines()}\n×5 · '+self.grid122_text()+' · 1–3 кружка · оборот ≥750 тыс. · WS 100 мс.'
        if self.hybrid_revision==121:return f"🤖 Impulse DEMO V12.1 · CROSS\n{self.status_lines()}\n×5 · 4 общих слота · 1–3 кружка · повтор ≤3 сек пропускается · $100/$200/$400 · оборот ≥750 тыс. · стоп −50 после третьего уровня · лестница 0,3% без потолка · WS наблюдение 100 мс · старые циклы сохранены"
        if self.hybrid_revision==120:return f"🤖 Impulse DEMO V12.0 · CROSS\n{self.status_lines()}\n×5 · 7 общих слотов · 1–3 кружка · повтор ≤3 сек пропускается · $200 · оборот ≥750 тыс. · Market Reduce Only −2,50 · лестница +0,35 без потолка · WS наблюдение 100 мс · старые циклы сохранены"
        if self.hybrid_revision==119:return f"🤖 Impulse DEMO V11.9 · CROSS\n{self.status_lines()}\n×5 · 7 общих слотов · 1–3 кружка · повтор ≤3 сек пропускается · $200 · оборот ≥750 тыс. · Market Reduce Only −1,30 · лестница +0,35 без потолка · WS наблюдение 100 мс · старые циклы сохранены"
        if self.hybrid_revision==118:return f"🤖 Impulse DEMO V11.8 · CROSS\n{self.status_lines()}\n×5 · 7 общих слотов · 1–3 кружка · повтор ≤3 сек пропускается · $200 · оборот ≥750 тыс. · Market Reduce Only −6,00 · лестница +0,35 без потолка · WS наблюдение 100 мс · старые циклы сохранены"
        if self.hybrid_revision==117:return f"🤖 Impulse DEMO V11.7 · CROSS\n{self.status_lines()}\n×5 · 7 общих слотов · 1–3 кружка · повторы ≤3 сек пропускаются · $200 · оборот ≥750 тыс. · WS-фильтр входа выключен · Market Reduce Only −1,20 · лестница +0,35 без потолка · старые циклы сохранены"
        if self.hybrid_revision==116:return f"🤖 Impulse DEMO V11.6.1 · CROSS\n{self.status_lines()}\n{self.impulse_feed.status() if self.impulse_feed else 'WS фильтр недоступен'}\n×5 · до 7 позиций (двойных до 2) · $200 без добора\nMarket Reduce Only −1,00 без таймстопа · WS поток ≥60% + движение + глубина + откат/спред · лестница +0,35 без потолка · старые циклы сохранены"
        return f"🤖 Impulse DEMO V11.5 · CROSS\n{self.status_lines()}\n×5 · до 7 позиций (двойных до 2) · $200 без добора\nУсловный Market Reduce Only −2,40, без таймстопа (новые); старые циклы сохранены · ранняя защита +0,35 · лестница без потолка · {COOLDOWN_MINUTES} мин · оборот ≥750 тыс. USDT/24ч · спред без фильтра\nУправление кнопками ниже."
