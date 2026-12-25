"""Single-owner execution engine: persisted reservations, exchange reconciliation, DEMO only."""
import time,logging
from strategy import *
from bybit import ApiError

LOG=logging.getLogger('impulse')
TERMINAL={'Filled','Cancelled','Rejected','Deactivated','PartiallyFilledCanceled'}
LIQUIDATION={'BustTrade','AdlTrade','Delivery','Settle'}
class Engine:
    def __init__(self,api,store,notify,max_age=12):
        self.api=api;self.store=store;self.s=store.data;self.notify=notify
        self.max_age=max_age;self.ready=False;self.last_error='';self.live_ok=False
        self.funding_at=0;self.last_sync=0;self.last_positions=[];self.last_orders=[]
        self.last_warn={}
        if 'skip_reasons' not in self.s:
            self.s['skip_reasons']={'До обновления v3':self.s['skipped']} if self.s['skipped'] else {}
        self.s.setdefault('recent_skips',[])
        self.s.setdefault('unreconciled_closed',[])
        self.save()
    def save(self):self.store.save()
    def push(self,msg):
        LOG.info('%s',msg)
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
    def stop(self,reason):
        self.s['enabled']=False;self.ready=False;self.last_error=reason;self.save()
        self.warn('stop:'+reason,reason)
    def trade_stop(self,t,reason):
        # Persist the warning across restarts; keep the actual safety pause in effect.
        self.s['enabled']=False;self.ready=False;self.last_error=reason
        warned=t.setdefault('reconcile_warnings',[])
        first=reason not in warned
        if first:warned.append(reason)
        self.save()
        if first:self.push('⚠️ '+reason)
        else:self.warn('recheck:'+reason,reason,120,silent=True)
    def boot(self):
        a=self.api.account()
        if a.get('marginMode')!='REGULAR_MARGIN':
            raise RuntimeError('В Bybit DEMO включите Cross Margin (не Portfolio или Isolated)')
        self.margin_mode='CROSS'
        # Must use a dedicated demo UTA, one-way mode, no manual positions/orders.
        if not self.refresh():
            raise RuntimeError(self.last_error or 'Не удалось сверить аккаунт')
        self.ready=True;self.last_error=''
        self.save()
    def refresh(self):
        p=self.api.positions();o=self.api.orders()
        self.last_positions=p;self.last_orders=o
        self.last_sync=time.time()
        known=set(self.s['trade'])
        if any(x['symbol'] not in known or int(x.get('positionIdx',0))!=0 for x in p):
            self.stop('Обнаружена сторонняя или hedge-позиция. Бот не будет ею управлять.')
            return False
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
        self.live_ok=value
    def handle_message(self,message_id,epoch,text,warm=False):
        # Telegram message IDs in the configured channel are monotonically increasing.
        if message_id<=self.s['last_message']:return
        self.s['last_message']=message_id
        for sig in parse(text,epoch,message_id):
            self.s['signals']+=0 if warm else 1
            prev=self.s['cooldown'].get(sig.symbol)
            # Every alert (including red/green repeated dots and rejected trades) updates cooldown.
            self.s['cooldown'][sig.symbol]=max(epoch,prev or 0)
            self.save() # reserve message before any side effect
            if warm:continue
            if sig.circles not in IMPULSE_RANGES:
                self.skip('Не один или два кружка',sig);continue
            if not impulse_valid(sig):
                self.skip('Импульс вне диапазона 3–5%' if sig.circles==1 else 'Импульс вне диапазона 5–7%',sig);continue
            if prev is not None and sig.epoch-prev<COOLDOWN_SECONDS:
                self.skip(f'Пауза по тикеру <{COOLDOWN_MINUTES} мин',sig,f'{max(0,sig.epoch-prev)/60:.1f} мин');continue
            if not (-2<=time.time()-sig.epoch<=self.max_age):
                self.skip('Устаревший сигнал',sig);continue
            if not self.s['enabled']:
                self.skip('Торговля на паузе',sig);continue
            if not self.live_ok or not self.ready:
                self.skip('Нет связи или сверки',sig);continue
            try:self.enter(sig)
            except ValueError as e:
                self.skip(str(e),sig)
            except ApiError as e:
                self.skip('Bybit отклонил вход',sig,f'код {e.code}: {e}')
                self.warn('entry:'+sig.symbol,f'{sig.symbol}: {e}',120,silent=True)
            except Exception as e:
                self.skip('Ошибка подготовки входа',sig,type(e).__name__)
                self.warn('entry:'+sig.symbol,f'{sig.symbol}: ошибка подготовки входа ({type(e).__name__}).',120)
        cutoff=time.time()-7*86400
        self.s['cooldown']={k:v for k,v in self.s['cooldown'].items() if v>cutoff}
        self.save()
    def enter(self,sig):
        if sig.symbol in self.s['trade']:
            self.skip('Позиция по тикеру уже существует',sig);return
        if len(self.s['trade'])>=MAX_POSITIONS:
            self.skip('Заняты все 7 слотов',sig);return
        if sig.circles==2 and self.double_slots()>=MAX_DOUBLE_POSITIONS:
            self.skip('Занят лимит двойных сигналов (1 слот)',sig);return
        if not self.refresh():
            self.skip('Сверка аккаунта не пройдена',sig);return
        if len(self.last_positions)>=MAX_POSITIONS:
            self.skip('Заняты все 7 слотов',sig);return
        if not self.s['enabled'] or not self.live_ok:
            self.skip('Пауза/нет связи',sig);return
        ins=self.api.instrument(sig.symbol)
        if not ins or ins.get('status')!='Trading' or ins.get('contractType')!='LinearPerpetual' or ins.get('settleCoin')!='USDT':
            raise ValueError('Не USDT perpetual в Trading')
        if ins.get('isPreListing') or str(ins.get('innovation','0'))=='1':
            raise ValueError('Pre-market / Innovation исключены')
        maker,taker,verified=self.api.fee(sig.symbol)
        if verified and (maker>D('.0002') or taker>D('.00055')):
            raise ValueError('Комиссия выше стандартной, исключён')
        if maker<ZERO:maker=ZERO
        qdata=ins['lotSizeFilter'];tick=dec(ins['priceFilter']['tickSize'])
        step=dec(qdata['qtyStep'])
        quote=self.api.ticker(sig.symbol)
        bid=dec(quote.get('bid1Price'));ask=dec(quote.get('ask1Price'))
        if bid<=0 or ask<=0 or ask<bid:raise ValueError('Нет корректного стакана')
        if (ask-bid)/((ask+bid)/2)>MAX_SPREAD:
            raise ValueError(f'Спред >{MAX_SPREAD_LABEL}')
        p=ask if sig.side=='Buy' else bid
        qty=qty_for(NOTIONAL,p,step,qdata['minOrderQty'],qdata.get('minNotionalValue','0'),qdata.get('maxMktOrderQty','0'))
        self.api.leverage(sig.symbol)
        if time.time()-sig.epoch>self.max_age:
            raise ValueError('Сигнал устарел при подготовке')
        # Persist reservation prior to sending, with deterministic exchange id.
        base=link_id(sig);link=base+'e'
        t=dict(symbol=sig.symbol,side=sig.side,circles=sig.circles,base=base,entry=link,links=[link],entered_ms=int(time.time()*1000)-1000,
             entry_sent_ms=int(time.time()*1000),entry_state='intent',qty_step=str(step),tick=str(tick),
             minqty=str(qdata['minOrderQty']),minnotional=str(qdata.get('minNotionalValue','0')),
             maxlimit=str(qdata.get('maxOrderQty','0')),maker=str(maker),fee_verified=verified,
             executions={},funding={},exec_until=0,avg_link=None,avg_state='none',avg_notified=False,
             tp_links=[],tp_seq=0,tp_state='none',open_notified=False,settle_since=0,initial=None,signal_id=sig.message_id,
             target=None,manual_warning=False)
        self.s['trade'][sig.symbol]=t;self.save()
        try:
            response=self.api.create(sig.symbol,sig.side,fmt(qty),link)
            if response.get('orderId'):t['order_ids']={response['orderId']:link}
            t['entry_state']='submitted';self.save()
        except ApiError as e:
            if e.code in (10001,110007,110012,110017,110021,110032,110044,110045,110051,110052,110053,110054,110055,110056,110057,110058,110059,110060,110089,110090):
                # Explicit definitive rejection; there was no order creation.
                self.s['trade'].pop(sig.symbol,None);self.save();raise
            self.stop(f'{sig.symbol}: ответ на вход неопределён; сверка по orderLinkId')
        except Exception:
            self.stop(f'{sig.symbol}: связь потеряна при входе; сверка по orderLinkId')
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
                t['executions'][e['execId']]=e
            else:
                # A manually closed flat position is normal. Never treat an
                # unrelated same-side entry as ours; keep the safety stop.
                if not flat or e.get('side')==t['side']:
                    self.trade_stop(t,f"{t['symbol']}: обнаружено ручное исполнение; проверьте позицию.")
                t['executions'][e['execId']]=e
    def sync_exec(self,t,force=False,flat=False,backfill=False):
        now=int(time.time()*1000)
        if not backfill and not force and now-t['exec_until']<4500:return
        since=t['entered_ms'] if backfill else max(t['entered_ms'],t['exec_until']-120000)
        self.collect_exec(t,self.api.executions(t['symbol'],since,now),flat)
        t['exec_until']=now;self.save()
    def recover_orders(self,t):
        # Recover all known order IDs and replay the whole cycle, not merely
        # the last two minutes; late history otherwise leaves a slot forever.
        if time.time()-t.get('recovery_at',0)<10:return
        t['recovery_at']=time.time()
        ids=t.setdefault('order_ids',{})
        for link in t['links']:
            order=self.api.order(t['symbol'],link)
            if not order or order.get('orderLinkId')!=link or order.get('symbol')!=t['symbol']:continue
            oid=order.get('orderId')
            if oid:ids[oid]=link
            t.setdefault('order_snapshots',{})[link]=order
        self.sync_exec(t,force=True,flat=True,backfill=True)
        for oid,link in ids.items():
            if link not in t['links']:continue
            rows=self.api.executions_for_order(t['symbol'],oid,t['entered_ms'],int(time.time()*1000))
            self.collect_exec(t,rows,flat=True)
        self.save()
    def flat_executions(self,t):
        ex=list(t['executions'].values())
        # A terminal order can prove the complete cumulative execution even
        # when the execution endpoint has not supplied individual fills.
        # Use only exchange-provided quantity, value and fee, never estimates.
        # Keep these aggregate rows ephemeral so delayed fills cannot double count.
        for link in (t['entry'],t.get('avg_link')):
            if not link or any(e.get('orderLinkId')==link for e in ex):continue
            o=t.get('order_snapshots',{}).get(link,{})
            if o.get('orderStatus') not in TERMINAL or o.get('side')!=t['side']:continue
            q=dec(o.get('cumExecQty'));value=dec(o.get('cumExecValue'))
            detail=o.get('cumFeeDetail')
            fee=detail.get('USDT') if isinstance(detail,dict) and set(detail)=={'USDT'} else (o.get('cumExecFee') if not detail else None)
            if q<=0 or value<=0 or fee in ('',None):continue
            ex.append(dict(symbol=t['symbol'],side=t['side'],execQty=fmt(q),execPrice=fmt(value/q),execFee=fmt(fee),orderLinkId=link,execType='Trade'))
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
        self.s['enabled']=False;self.ready=False
        self.s['unreconciled_closed'].append(dict(symbol=sym,closed_at=now,trade=t))
        self.s['trade'].pop(sym,None);self.save()
        self.push(f'ℹ️ {sym}: биржа подтвердила отсутствие позиции и активных ордеров; слот освобождён. История PnL неполная, запись сохранена отдельно. Для новых входов нажмите «Старт».')
        return True
    def cancel(self,t,link):
        if link:self.api.cancel(t['symbol'],link)
    def place_tp(self,t,q,p):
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
    def place_average(self,t,bid,ask):
        if t['avg_state']!='none' or not t['initial']:return
        p=average_price(t['initial'],t['side'],t['tick'])
        if p<=0 or (t['side']=='Buy' and p>=ask) or (t['side']=='Sell' and p<=bid):
            t['avg_state']='skipped';self.save();return
        try:q=qty_for(NOTIONAL,p,t['qty_step'],t['minqty'],t['minnotional'],t['maxlimit'])
        except ValueError:
            t['avg_state']='skipped';self.save();return
        link=t['base']+'a'
        t['avg_link']=link;t['links'].append(link);t['avg_state']='intent';self.save()
        try:
            response=self.api.create(t['symbol'],t['side'],fmt(q),link,fmt(p),False)
            if response.get('orderId'):t.setdefault('order_ids',{})[response['orderId']]=link
            t['avg_state']='submitted';self.save()
        except Exception:
            # Never re-submit an average; a timed-out acceptance could already exist.
            self.warn('avg:'+t['symbol'],f"{t['symbol']}: усреднение не подтверждено; повторный ордер запрещён.")
    def manage(self,t,pos,orders):
        sym=t['symbol'];q=dec(pos.get('size')) if pos else ZERO
        if q==0:
            exits=[o for o in orders if o.get('orderLinkId')!=t['entry']]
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
        ex=self.flat_executions(t) if q==0 else list(t['executions'].values())
        actual,cash,fees,funding=ledger(ex,t['funding'].values())
        t['last_q']=fmt(q);t['cash']=fmt(cash);t['fees']=fmt(fees);t['funding_net']=fmt(funding)
        entry_fills=[x for x in ex if x.get('orderLinkId')==t['entry']]
        avg_fills=[x for x in ex if t['avg_link'] and x.get('orderLinkId')==t['avg_link']]
        if avg_fills and not t['avg_notified']:
            t['avg_notified']=True;self.save()
            self.push(f"➕ DEMO | {sym}: усреднение исполнено (частично или полностью). Пересчитываю тейк.")
        entry_live=next((x for x in orders if x.get('orderLinkId')==t['entry']),None)
        if not t['initial'] and entry_fills and not entry_live:
            eq=sum((dec(x['execQty']) for x in entry_fills),ZERO)
            if eq>0:t['initial']=fmt(sum((dec(x['execQty'])*dec(x['execPrice']) for x in entry_fills),ZERO)/eq)
        if not self.s['enabled'] and t.get('avg_link'):
            for o in orders:
                if o.get('orderLinkId')==t['avg_link']:
                    self.cancel(t,t['avg_link']);t['avg_state']='paused';self.save()
        if q==0:
            if entry_live:return
            if not entry_fills:
                order=self.api.order(sym,t['entry'])
                if order and order.get('orderStatus') in TERMINAL and order.get('cumExecQty') not in ('',None) and dec(order['cumExecQty'])==0 and not ex and len(t['links'])==1:
                    self.s['trade'].pop(sym,None);self.save();self.push(f'ℹ️ {sym}: вход не исполнен.');return
                if time.time()*1000-t['entry_sent_ms']>20000:
                    self.trade_stop(t,f'{sym}: вход не подтверждён; слот сохранён, выполняется повторная сверка истории Bybit.')
                    self.release_confirmed_flat(t)
                return
            # Wait until fill history reflects flat position. Late average race is reconciled next tick.
            if actual!=0 or any(e.get('side')==t['side'] and e.get('orderLinkId') not in t['links'] and e.get('execType') not in LIQUIDATION for e in ex):
                if time.time()-t.setdefault('unresolved_flat_since',time.time())>20:
                    self.trade_stop(t,f'{sym}: закрытие пока не подтверждено историей; слот сохранён.')
                    self.release_confirmed_flat(t)
                return
            t.pop('unresolved_flat_since',None)
            if not t['settle_since']:
                t['settle_since']=time.time();self.save();return
            if time.time()-t['settle_since']<8:return
            # Verify every intent, including an average which may have been accepted asynchronously.
            for link in t['links']:
                if link==t['entry']:continue
                order=self.api.order(sym,link)
                if order and order.get('orderStatus') not in TERMINAL:
                    self.cancel(t,link);t['settle_since']=0;self.save();return
                if not order and link==t.get('avg_link'):
                    self.trade_stop(t,f'{sym}: статус усреднения неизвестен; слот сохранён.')
                    return
            # Fresh position and open-order snapshot before retiring the slot.
            # A late fill of the add may have reopened it during cancellation.
            if any(p.get('symbol')==sym for p in self.api.positions()) or any(o.get('symbol')==sym for o in self.api.orders()):
                t['settle_since']=0;self.save();return
            self.sync_funding(force=True)
            _,cash,fees,funding=ledger(ex,t['funding'].values())
            result=dict(symbol=sym,side=t['side'],pnl=fmt(cash),fees=fmt(fees),funding=fmt(funding),
                        averaged=bool(avg_fills),closed_at=time.time(),signal_id=t['signal_id'],circles=t.get('circles',1))
            manual=any(e.get('orderLinkId') not in t['links'] and e.get('execType') not in LIQUIDATION and e.get('side')!=t['side'] for e in t['executions'].values())
            result['manual_close']=manual
            self.s['closed'].append(result)
            self.s['trade'].pop(sym,None);self.save()
            icon='✅' if cash>0 else '🔻'
            self.push(f"{icon} DEMO | Закрыта {sym} {'LONG' if t['side']=='Buy' else 'SHORT'}\n{'Закрытие вручную · ' if manual else ''}Чистый PnL: {cash:+.4f} USDT\nКружков: {t.get('circles',1)}\nКомиссии: {fees:.4f} | Funding: {funding:+.4f}")
            return
        t['settle_since']=0
        t.pop('unresolved_flat_since',None)
        if pos.get('side')!=t['side'] or int(pos.get('positionIdx',0))!=0:
            self.stop(f'{sym}: направление/режим не совпадает с сохранённой сделкой.');return
        if pos.get('leverage') not in ('','5','5.0',5,None):
            self.stop(f'{sym}: плечо отличается от ×5, проверьте вручную.')
        if actual != (q if t['side']=='Buy' else -q):
            if not t.get('ledger_since'):t['ledger_since']=time.time();self.save()
            if time.time()-t['ledger_since']>=30:
                self.warn('ledger-critical:'+sym,f'{sym}: расхождение исполнения и фактической позиции более 30 секунд. Проверьте тейк в Bybit.',120)
            else:self.warn('ledger:'+sym,f'{sym}: обычная сверка исполнения и позиции.',60,silent=True)
            return
        t.pop('ledger_since',None)
        if not t['open_notified']:
            if not t['fee_verified']:self.warn('fee:'+sym,f'{sym}: тариф maker не подтверждён API DEMO, расчёт по 0,02%; фактические комиссии будут в статистике.',silent=True)
            t['open_notified']=True;t['entry_state']='filled';self.save()
            self.push(f"{chr(0x1f7e2) if t['side']=='Buy' else chr(0x1f534)} DEMO | Открыта {sym} {'LONG' if t['side']=='Buy' else 'SHORT'}\nФакт. объём: {q*dec(pos.get('avgPrice')):.2f} USDT | ×5\nКружков: {t.get('circles',1)}\nСигнал: https://t.me/{SOURCE}/{t['signal_id']}")
        if avg_fills:
            maker_rate=[dec(e['feeRate']) for e in avg_fills if e.get('isMaker') in (True,'true') and e.get('feeRate') not in ('',None)]
            if maker_rate:t['maker']=fmt(max(ZERO,max(maker_rate)))
        target=exit_price(q,t['side'],cash,t['maker'],t['tick'])
        quote=self.api.ticker(sym);bid=dec(quote.get('bid1Price'));ask=dec(quote.get('ask1Price'))
        if bid<=0 or ask<=0:return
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
            needed=exit_price(q,t['side'],cash,t['maker'],t['tick'])
            old=dec(order['price'])
            target_bad=(old<needed if t['side']=='Buy' else old>needed)
            unchanged_position=dec(order.get('leavesQty'))==q
            set_changed=(t.get('theoretical')!=fmt(needed))
            if not unchanged_position or target_bad or set_changed:
                total=q+dec(order.get('cumExecQty'))
                try:self.api.amend(sym,order['orderLinkId'],fmt(total),fmt(target));t['target']=fmt(target);t['theoretical']=fmt(needed)
                except Exception:self.warn('amend:'+sym,f'{sym}: тейк не изменён, повторная сверка.')
            if t['avg_state']=='none' and t['initial'] and self.s['enabled']:
                self.place_average(t,bid,ask)
        else:
            # Confirm preceding order terminal before new TP. Unknown => wait/pause.
            if t['tp_links'] and t['tp_state'] in ('intent','submitted','live'):
                prev=self.api.order(sym,t['tp_links'][-1])
                if not prev:
                    if time.time()-t.get('tp_intent_at',0)>20:
                        self.stop(f'{sym}: предыдущий тейк не найден, проверьте вручную.')
                    return
                if prev.get('orderStatus') not in TERMINAL:return
            t['theoretical']=fmt(exit_price(q,t['side'],cash,t['maker'],t['tick']))
            self.place_tp(t,q,target)
        self.save()
    def tick(self):
        ok=self.refresh()
        # Even on unrelated account positions, manage only own persisted positions,
        # no new trades; never touch foreign orders.
        try:self.sync_funding()
        except Exception as e:self.warn('funding',f'Funding временно недоступен: {e}; расчёт тейка предварительный.',60)
        bysym={p['symbol']:p for p in self.last_positions if int(p.get('positionIdx',0))==0}
        for sym,t in list(self.s['trade'].items()):
            orders=[o for o in self.last_orders if o.get('symbol')==sym and self.owned_order(o)]
            try:self.manage(t,bysym.get(sym),orders)
            except Exception as e:self.warn('manage:'+sym,f'{sym}: ошибка сверки {e}',60)
        if ok and not self.last_error:
            self.ready=True
        self.save()
    def command(self,text):
        if text in ('▶️ Старт','/trade'):
            if not self.live_ok:return '⏳ Канал пока не подключён. Дождитесь уведомления.'
            try:self.boot();self.tick()
            except Exception as e:return f'⚠️ Нельзя запустить: {e}'
            if not self.ready or any(not t['open_notified'] for t in self.s['trade'].values()):
                return '⚠️ Есть несверенная сделка. Проверьте Bybit.'
            self.s['enabled']=True;self.save();return f'▶️ DEMO/Cross: новые входы разрешены. ×5 · 7 общих слотов (двойных до 1) · {COOLDOWN_MINUTES} минут · спред ≤{MAX_SPREAD_LABEL} · $0,30.'
        if text in ('⏸ Пауза','/pause'):
            self.s['enabled']=False;self.save()
            # Cancel unfilled averages while paused; don't cancel take-profits.
            for t in self.s['trade'].values():
                if t['avg_link'] and t['avg_state'] in ('intent','submitted'):
                    try:self.cancel(t,t['avg_link']);t['avg_state']='paused'
                    except Exception:pass
            self.save();return '⏸ Новые входы остановлены. Тейки открытых позиций продолжают обслуживаться. Отменяю ожидающие усреднения.'
        if text in ('💰 Баланс','/balance'):
            w=self.api.wallet()
            return f"💰 DEMO BYBIT · CROSS\nUSDT кошелёк: {dec(w['wallet']):.2f}\nUSDT equity: {dec(w['equity']):.2f}\nСвободно: {w['available'] or 'Bybit не предоставил значение'}\nНачальная маржа при 7 двойных входах ≈ $280 без комиссий. Cross использует общий баланс; это не предел потерь."
        if text in ('📂 Позиции','/positions'):
            pos=self.api.positions()
            if not pos:return '📂 Открытых позиций нет.'
            lines=[]
            for p in pos:
                sym=p['symbol'];t=self.s['trade'].get(sym)
                lines.append(f"{sym} {'LONG' if p['side']=='Buy' else 'SHORT'} | размер {p['size']}\nВход: {p.get('avgPrice')} · PnL биржи {p.get('unrealisedPnl','?')} USDT\nТейк: {t.get('target') if t else 'сторонняя позиция'}")
            return '📂 DEMO позиции\n\n'+'\n\n'.join(lines)
        if text in ('📊 Статистика','/stats'):
            cl=self.s['closed'];n=len(cl);pnl=sum((dec(x['pnl']) for x in cl),ZERO)
            wins=sum(dec(x['pnl'])>0 for x in cl)
            floating=ZERO;complete=True
            for p in self.api.positions():
                t=self.s['trade'].get(p['symbol']);mark=dec(p.get('markPrice'));q=dec(p.get('size'))
                if not t or not mark or t.get('cash') is None or dec(t.get('last_q'))!=q:
                    complete=False;continue
                floating+=dec(t['cash'])+(q*mark if t['side']=='Buy' else -q*mark)-q*mark*D('.00055')
            doubles=[x for x in cl if x.get('circles',1)==2]
            double_pnl=sum((dec(x['pnl']) for x in doubles),ZERO)
            by_signal=f'\n1 кружок (закрыто): {n-len(doubles)} · PnL {pnl-double_pnl:+.4f} USDT\n2 кружка (закрыто): {len(doubles)} · PnL {double_pnl:+.4f} USDT'
            note=f'\nОткрытый PnL (оценка с комиссиями): {floating:+.4f} USDT\nИтог с открытыми: {pnl+floating:+.4f} USDT' if complete else '\nОткрытый PnL пока не сверен полностью; проверьте equity.'
            if self.s['unreconciled_closed']:note+=f"\nЗакрыто на бирже, PnL не сверен: {len(self.s['unreconciled_closed'])} (не включены в итог)."
            return f"📊 DEMO статистика с момента запуска\nЗакрыто: {n} · в плюс: {wins}\nВинрейт закрытых: {wins/n*100 if n else 0:.1f}%\nЧистый закрытый PnL: {pnl:+.4f} USDT\nЗанятые слоты: {len(self.s['trade'])}/7 · двойных {self.double_slots()}/1"+by_signal+note
        if text in ('📡 Сигналы','/signals'):
            reasons='\n'.join(f'• {k}: {v}' for k,v in sorted(self.s['skip_reasons'].items(),key=lambda kv:-kv[1]) if v)
            recent='\n'.join(f"• {x['symbol']}: {x['reason']}" + (f" ({x['detail']})" if x['detail'] else '') for x in self.s['recent_skips'][-5:][::-1])
            msg=f"📡 @{SOURCE}\nСвязь: {'есть' if self.live_ok else 'нет'}\nПолучено сигналов: {self.s['signals']}\nПропущено: {self.s['skipped']}\nЗанято слотов: {len(self.s['trade'])}/7 · двойных {self.double_slots()}/1\nВход: 🟢/🔴 1 кружок (3–5%), 🟢🟢/🔴🔴 2 кружка (5–7%). Общая пауза ≥{COOLDOWN_MINUTES} мин после любого сигнала тикера. Двойных максимум 1, без резервирования.\nДействующий лимит спреда: ≤{MAX_SPREAD_LABEL}."
            if reasons:msg+='\n\nПричины пропусков за всё время (включая старые версии):\n'+reasons
            if recent:msg+='\n\nПоследние пропуски:\n'+recent
            return msg
        return f"🤖 Impulse DEMO v7 · CROSS\nНовые входы: {'включены' if self.s['enabled'] and self.ready and self.live_ok else 'остановлены'}\n×5 · до 7 позиций (двойных до 1) · $100 + $100\nЦель +$0,30 net · {COOLDOWN_MINUTES} мин · спред ≤{MAX_SPREAD_LABEL}\nУправление кнопками ниже."
