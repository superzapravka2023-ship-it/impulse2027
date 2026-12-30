import unittest,tempfile,time
from unittest.mock import patch
from strategy import *
from engine import Engine
from state import Store
from bybit import DEMO_URL
class Fake:
    def __init__(self):
        self.ps={};self.os={};self.hist={};self.ex=[];self.counter=0;self.created=[];self.fund=[]
        self.account_mode='REGULAR_MARGIN';self.fail_create=False;self.quote=dict(turnover24h='2000000',bid1Price='10',ask1Price='10.001',lastPrice='10');self.stop_created=[];self.stop_amends=[];self.market_exits=[]
    def account(self):return {'marginMode':self.account_mode}
    def wallet(self):return {'wallet':'1300','equity':'1300','available':None}
    def positions(self):return list(self.ps.values())
    def orders(self):return list(self.os.values())
    def order(self,s,l):return self.os.get(l,self.hist.get(l))
    def order_by_id(self,s,oid):return next((o for o in list(self.os.values())+list(self.hist.values()) if o.get("symbol")==s and o.get("orderId")==oid),None)
    def instrument(self,s):return {'symbolType':'','status':'Trading','contractType':'LinearPerpetual','settleCoin':'USDT','priceFilter':{'tickSize':'.001'},'lotSizeFilter':{'qtyStep':'.001','minOrderQty':'.001','minNotionalValue':'5','maxMktOrderQty':'10000','maxOrderQty':'10000'}}
    def ticker(self,s):return self.quote
    def leverage(self,s):pass
    def fee(self,s):return D('.0002'),D('.00055'),True
    def create(self,s,side,qty,link,price=None,reduce=False):
        self.created.append((s,side,qty,link,price,reduce))
        if self.fail_create:raise RuntimeError('timeout')
        if price is None:
            self.fill(s,side,qty,'10',link,False)
        else:self.os[link]=dict(symbol=s,side=side,qty=qty,leavesQty=qty,cumExecQty='0',price=price,orderLinkId=link,orderStatus='New',reduceOnly=reduce)
        return {'orderLinkId':link}
    def fill(self,s,side,qty,price,link,maker=True):
        qty=D(qty);price=D(price)
        self.counter+=1;self.ex.append(dict(symbol=s,side=side,execQty=str(qty),execPrice=str(price),execFee=str(qty*price*(D('.0002') if maker else D('.00055'))),execId=str(self.counter),execTime=str(int(time.time()*1000)),execType='Trade',orderLinkId=link,isMaker=maker,feeRate='.0002' if maker else '.00055'))
        self.os.pop(link,None);self.hist[link]=dict(symbol=s,orderLinkId=link,orderStatus='Filled',cumExecQty=str(qty))
        old=self.ps.get(s)
        if not old:self.ps[s]=dict(symbol=s,side=side,size=str(qty),avgPrice=str(price),positionIdx=0,leverage='5')
        elif old['side']==side:
            q=D(old['size'])+qty;old['avgPrice']=str((D(old['size'])*D(old['avgPrice'])+qty*price)/q);old['size']=str(q)
        else:
            q=D(old['size'])-qty
            if q==0:self.ps.pop(s)
            else:old['size']=str(q)
    def protective_stop(self,s,side,qty,link,trigger):
        self.stop_created.append((s,side,qty,link,trigger))
        self.os[link]=dict(symbol=s,side=side,qty=qty,leavesQty=qty,cumExecQty='0',triggerPrice=trigger,
            orderLinkId=link,orderStatus='Untriggered',reduceOnly=True,closeOnTrigger=True,orderType='Market',triggerBy='LastPrice',triggerDirection=2 if side=='Sell' else 1,positionIdx=0)
        return {'orderId':'exchange-'+link}
    def amend_stop(self,s,link,qty,trigger):
        self.stop_amends.append((s,link,qty,trigger))
        self.os[link].update(qty=qty,leavesQty=qty,triggerPrice=trigger)
        return {'orderId':'exchange-'+link}
    def market_exit(self,s,side,qty,link):
        self.market_exits.append((s,side,qty,link))
        if s in self.ps:self.fill(s,side,qty,self.quote['bid1Price' if side=='Sell' else 'ask1Price'],link,False)
        return {'orderId':'exchange-'+link}
    def cancel(self,s,link):
        o=self.os.pop(link,None)
        if o:self.hist[link]={**o,'orderStatus':'Cancelled'}
    def amend(self,s,link,qty,price):
        self.os[link].update(qty=qty,leavesQty=qty,price=price)
    def executions(self,s,start,end):return [x for x in self.ex if x['symbol']==s and int(x['execTime'])>=start and int(x['execTime'])<=end]
    def executions_for_order(self,s,oid,start,end):return [x for x in self.executions(s,start,end) if x.get("orderId")==oid]
    def funding(self,start,end):return self.fund
class EngineTest(unittest.TestCase):
    def setUp(self):
        self.d=tempfile.TemporaryDirectory();self.store=Store(self.d.name,'demo-key');self.api=Fake();self.notes=[]
        self.e=Engine(self.api,self.store,self.notes.append,new_time_stop=False);self.e.boot();self.e.set_live(True)
        self.e.s['enabled']=True
    def tearDown(self):self.store.close();self.d.cleanup()
    def signal(self,n,sym='AUSDT',side='Buy',dots=1,ago=0,warm=False,pct=None):
        c='🟢' if side=='Buy' else '🔴';word='up' if side=='Buy' else 'down'
        pct=pct if pct is not None else {1:'3.5',2:'5.5',3:'7.5',4:'10.5'}.get(dots,'3.5')
        self.e.handle_message(n,time.time()-ago,' '.join([c]*dots)+f' {sym} {word} to {pct}%',warm)
    def test_demo_only(self):self.assertEqual(DEMO_URL,'https://api-demo.bybit.com')
    def test_no_historical_or_three_dot(self):
        self.signal(1,'AUSDT',warm=True);self.signal(2,'BUSDT',dots=3);self.signal(3,'CUSDT',ago=60)
        self.assertEqual(len(self.api.created),0)
    def test_repeat_prevents_trade(self):
        self.signal(1,dots=3);self.signal(2);self.assertEqual(len(self.api.created),0)
    def test_cooldown_after_6(self):
        self.signal(1,ago=181,warm=True)
        self.signal(2)
        self.assertEqual(len(self.api.created),1)
    def test_active_cap(self):
        for i in range(8):self.signal(i+1,f'A{i}USDT')
        self.assertEqual(len(self.e.s['trade']),7);self.assertEqual(len(self.api.ps),7)
    def test_duplicate(self):
        self.signal(1);self.signal(1)
        self.assertEqual(len(self.api.created),1)
    @patch('engine.NEW_UNCAPPED',False) # pre-V10.5 cohort
    def test_tp_and_average(self):
        self.signal(1);self.e.tick();self.e.tick()
        t=self.e.s['trade']['AUSDT']
        self.assertEqual(len(t['tp_links']),1);self.assertIsNotNone(t['avg_link'])
        tp=self.api.os[t['tp_links'][0]];self.assertTrue(tp['reduceOnly'])
        old=D(tp['price']);a=self.api.os[t['avg_link']]
        self.api.fill('AUSDT','Buy',a['qty'],a['price'],a['orderLinkId'])
        self.e.tick()
        self.assertTrue(t['avg_notified']);self.assertLess(D(tp['price']),old)
        self.assertEqual(D(tp['qty']),D(self.api.ps['AUSDT']['size']))
        self.assertEqual(len([o for o in self.api.created if o[3].endswith('a')]),1)
    @patch('engine.NEW_UNCAPPED',False) # pre-V10.5 cohort
    def test_exit_cancels_average(self):
        self.signal(1);self.e.tick();self.e.tick()
        t=self.e.s['trade']['AUSDT'];tp=self.api.os[t['tp_links'][0]]
        self.api.fill('AUSDT','Sell',tp['qty'],tp['price'],tp['orderLinkId'])
        self.e.tick()
        self.assertNotIn(t['avg_link'],self.api.os)
        self.e.tick();t['settle_since']=time.time()-9;self.e.tick()
        self.assertEqual(len(self.e.s['trade']),0);self.assertGreaterEqual(D(self.e.s['closed'][0]['pnl']),D('.30'))
    @patch('engine.NEW_UNCAPPED',False) # pre-V10.5 cohort
    def test_short_orders(self):
        self.signal(1,side='Sell');self.e.tick();self.e.tick()
        t=self.e.s['trade']['AUSDT'];tp=self.api.os[t['tp_links'][0]];avg=self.api.os[t['avg_link']]
        self.assertEqual(tp['side'],'Buy');self.assertEqual(avg['side'],'Sell')
        self.assertLess(D(tp['price']),D('10'));self.assertGreater(D(avg['price']),D('10'))
    def test_disconnected(self):
        self.e.set_live(False);self.signal(1);self.assertEqual(len(self.api.created),0)
    def test_foreign_position_blocks(self):
        self.api.ps['XUSDT']=dict(symbol='XUSDT',side='Buy',size='1',positionIdx=0,leverage='5')
        self.signal(1);self.assertFalse(self.e.s['enabled']);self.assertEqual(len(self.api.created),0)
    def test_uncertain_reservation(self):
        self.api.fail_create=True;self.signal(1)
        self.assertIn('AUSDT',self.e.s['trade']);self.assertFalse(self.e.s['enabled'])
        self.signal(2);self.assertEqual(len(self.api.created),1)
    @patch('engine.NEW_UNCAPPED',False) # pre-V10.5 cohort
    def test_funding_reprice(self):
        self.signal(1);self.e.tick();self.e.tick()
        t=self.e.s['trade']['AUSDT'];tp=self.api.os[t['tp_links'][0]];old=D(tp['price'])
        self.api.fund=[dict(symbol='AUSDT',transactionTime=str(int(time.time()*1000)),id='f1',funding='-.05')]
        self.e.funding_at=0;self.e.tick();self.assertGreater(D(tp['price']),old)
    @patch('engine.NEW_UNCAPPED',False) # pre-V10.5 cohort
    def test_paused_keeps_tp(self):
        self.signal(1);self.e.tick();self.e.tick();t=self.e.s['trade']['AUSDT']
        self.e.command('/pause')
        self.assertIn(t['tp_links'][0],self.api.os);self.assertNotIn(t['avg_link'],self.api.os)
    def test_volume_restart(self):
        self.signal(1);self.e.tick();self.store.close()
        self.store=Store(self.d.name,'demo-key')
        e=Engine(self.api,self.store,self.notes.append,new_time_stop=False);e.boot();e.set_live(True);e.tick()
        self.assertEqual(len(self.api.ps),1)
        self.assertEqual(len([o for o in self.api.created if o[4] is None]),1)
    def test_portfolio_rejected(self):
        self.api.account_mode='PORTFOLIO_MARGIN'
        with self.assertRaises(RuntimeError):self.e.boot()
    def test_isolated_rejected(self):
        self.api.account_mode='ISOLATED_MARGIN'
        with self.assertRaises(RuntimeError):self.e.boot()
    def test_cross_accepted(self):
        self.e.boot();self.assertTrue(self.e.ready);self.assertEqual(self.e.margin_mode,'CROSS')
    def test_skip_reason_menu(self):
        self.signal(1,dots=3);self.signal(2);self.signal(3,'BUSDT',ago=60)
        msg=self.e.command('/signals')
        self.assertIn('Не один или два кружка: 1',msg)
        self.assertIn('Пауза по тикеру <3 мин: 1',msg)
        self.assertIn('Устаревший сигнал: 1',msg)
        self.assertEqual(self.e.s['skipped'],3)
    def test_fee_warning_quiet(self):
        self.api.fee=lambda s:(D('.0002'),D('.00055'),False)
        self.signal(1);self.e.tick()
        self.assertTrue(any('Открыта' in n for n in self.notes))
        self.assertFalse(any('тариф maker' in n for n in self.notes))
    def test_ledger_warning_quiet_then_critical(self):
        self.signal(1);self.api.ex.clear();self.e.tick()
        self.assertFalse(any('сверка' in n or 'расхождение' in n for n in self.notes))
        self.e.s['trade']['AUSDT']['ledger_since']=time.time()-31
        self.e.tick()
        self.assertFalse(any('более 30 секунд' in n for n in self.notes))
        self.assertTrue(any('более 30 секунд' in n['message'] for n in self.e.s['technical_events']))
    def test_existing_volume_skip_migration(self):
        self.e.s['skipped']=4;self.e.s.pop('skip_reasons');self.e.s.pop('recent_skips')
        self.store.save()
        e=Engine(self.api,self.store,self.notes.append,new_time_stop=False)
        self.assertEqual(e.s['skip_reasons']['До обновления v3'],4)
        self.assertEqual(e.s['recent_skips'],[])
    def test_manual_flat_cancels_add_and_counts_actual_pnl(self):
        self.signal(1);self.e.tick();self.e.tick()
        t=self.e.s['trade']['AUSDT'];q=self.api.ps['AUSDT']['size']
        self.api.fill('AUSDT','Sell',q,'10.10','manual',False)
        self.e.tick()
        self.assertNotIn(t['avg_link'],self.api.os)
        self.assertFalse(self.api.os)
        self.e.tick();t['settle_since']=time.time()-9;self.e.tick()
        self.assertFalse(self.e.s['trade'])
        self.assertTrue(self.e.s['closed'][0]['manual_close'])
        expected=ledger(self.api.ex)[1]
        self.assertEqual(D(self.e.s['closed'][0]['pnl']),expected)
        self.assertTrue(self.e.s['enabled'])
        self.assertEqual(len([x for x in self.notes if 'Закрыта' in x]),1)
    def test_history_replay_recovers_old_unconfirmed_entry(self):
        self.signal(1);t=self.e.s['trade']['AUSDT']
        q=self.api.ps['AUSDT']['size'];self.api.fill('AUSDT','Sell',q,'10.10','manual',False)
        for x in self.api.ex:x['execTime']=str(int(time.time()*1000)-300000)
        t['entered_ms']=int(time.time()*1000)-301000
        t['entry_sent_ms']=t['entered_ms'];t['exec_until']=int(time.time()*1000)
        self.e.s['enabled']=False
        self.e.tick();t['settle_since']=time.time()-9;self.e.tick()
        self.assertFalse(self.e.s['trade'])
        self.assertEqual(D(self.e.s['closed'][0]['pnl']),ledger(self.api.ex)[1])
        self.assertFalse(self.e.s['enabled'])
        self.assertIn('разрешены',self.e.command('/trade'))
    def test_missing_link_recovers_by_exchange_order_id(self):
        self.signal(1);t=self.e.s['trade']['AUSDT'];q=self.api.ps['AUSDT']['size']
        self.api.hist[t['entry']]['orderId']='exchange-entry'
        self.api.ex[0]['orderId']='exchange-entry';self.api.ex[0]['orderLinkId']=''
        self.api.fill('AUSDT','Sell',q,'10.10','manual',False)
        self.api.executions_for_order=lambda s,oid,start,end:[x for x in self.api.ex if x.get('orderId')==oid]
        self.e.tick();t['settle_since']=time.time()-9;self.e.tick()
        self.assertFalse(self.e.s['trade'])
        self.assertEqual(D(self.e.s['closed'][0]['pnl']),ledger(self.api.ex)[1])
    def test_terminal_entry_aggregate_fallback_actual_fee(self):
        self.signal(1);t=self.e.s['trade']['AUSDT'];q=self.api.ps['AUSDT']['size']
        self.api.hist[t['entry']].update(side='Buy',cumExecValue=str(D(q)*10),cumFeeDetail={'USDT':self.api.ex[0]['execFee']})
        self.api.fill('AUSDT','Sell',q,'10.10','manual',False)
        expected=ledger(self.api.ex)[1];self.api.ex.pop(0)
        self.e.tick();t['settle_since']=time.time()-9;self.e.tick()
        self.assertFalse(self.e.s['trade'])
        self.assertEqual(D(self.e.s['closed'][0]['pnl']),expected)
    def test_ambiguous_entry_warning_once_persisted(self):
        self.api.fail_create=True;self.signal(1);t=self.e.s['trade']['AUSDT']
        t['entry_sent_ms']-=30000
        self.e.tick();self.e.last_warn.clear();self.e.tick()
        self.assertEqual(len([n for n in self.notes if 'вход не подтверждён' in n]),0)
        self.assertEqual(len([n for n in self.e.s['technical_events'] if 'вход не подтверждён' in n['message']]),1)
        self.store.close();self.store=Store(self.d.name,'demo-key')
        self.e=Engine(self.api,self.store,self.notes.append,new_time_stop=False);self.e.boot();self.e.tick()
        self.assertEqual(len([n for n in self.notes if 'вход не подтверждён' in n]),0)
        self.assertEqual(len([n for n in self.e.s['technical_events'] if 'вход не подтверждён' in n['message']]),1)
        self.assertIn('AUSDT',self.e.s['trade']);self.assertFalse(self.e.s['enabled'])
    def test_unknown_fee_does_not_invent_pnl(self):
        self.signal(1);t=self.e.s['trade']['AUSDT'];q=self.api.ps['AUSDT']['size']
        self.api.hist[t['entry']].update(side='Buy',cumExecValue=str(D(q)*10))
        self.api.fill('AUSDT','Sell',q,'10.10','manual',False);self.api.ex.pop(0)
        t['entry_sent_ms']-=30000
        self.e.tick();self.assertIn('AUSDT',self.e.s['trade'])
        self.assertFalse(self.e.s['closed'])
        self.assertFalse(self.e.s['enabled'])
    def test_late_average_unknown_keeps_slot(self):
        self.signal(1);self.e.tick();self.e.tick()
        t=self.e.s['trade']['AUSDT'];q=self.api.ps['AUSDT']['size']
        self.api.fill('AUSDT','Sell',q,'10.10','manual',False)
        self.e.tick();self.api.hist.pop(t['avg_link'],None)
        self.e.tick();t['settle_since']=time.time()-9;self.e.tick()
        self.assertIn('AUSDT',self.e.s['trade'])
        self.assertFalse(self.e.s['enabled'])
    def test_verified_flat_releases_without_fake_pnl(self):
        self.signal(1);t=self.e.s['trade']['AUSDT'];q=self.api.ps['AUSDT']['size']
        self.api.fill('AUSDT','Sell',q,'10.10','manual',False);self.api.ex.clear()
        t['entry_sent_ms']-=30000;t['unresolved_flat_since']=time.time()-61
        self.e.tick()
        self.assertFalse(self.e.s['trade'])
        self.assertFalse(self.e.s['closed'])
        self.assertEqual(len(self.e.s['unreconciled_closed']),1)
        self.assertIn('PnL не сверен: 1',self.e.command('/stats'))
        self.assertFalse(self.e.s['enabled'])
    def test_unverified_flat_never_releases(self):
        self.api.fail_create=True;self.signal(1);t=self.e.s['trade']['AUSDT']
        t['entry_sent_ms']-=30000;t['unresolved_flat_since']=time.time()-61
        self.e.tick()
        self.assertIn('AUSDT',self.e.s['trade'])
        self.assertFalse(self.e.s['unreconciled_closed'])
    def test_cooldown_reject_just_under_3(self):
        self.signal(1,ago=179,warm=True);self.signal(2)
        self.assertFalse(self.api.created)
    def test_cooldown_label_and_historical_counts(self):
        self.e.s['skip_reasons']['Пауза по тикеру <15 мин']=136
        self.e.s['skip_reasons']['Пауза по тикеру <7 мин']=12
        self.e.s['skip_reasons']['Спред >0,15%']=12
        self.signal(1,dots=3);self.signal(2)
        msg=self.e.command('/signals')
        self.assertIn('Пауза по тикеру <15 мин: 136',msg)
        self.assertIn('Пауза по тикеру <7 мин: 12',msg)
        self.assertIn('Спред >0,15%: 12',msg)
        self.assertIn('Фильтр спреда выключен',msg)
        self.assertIn('Пауза по тикеру <3 мин: 1',msg)
        self.assertIn('≥3 мин',msg)
        self.assertIn('3 минут',self.e.command('/trade'))
    def test_turnover_exact_minimum_allowed(self):
        self.api.quote['turnover24h']='750000'
        self.signal(1)
        self.assertEqual(len(self.api.created),1)
        self.assertIn('Оборот 24ч ≥750 тыс.',self.e.command('/signals'))
    def test_turnover_just_below_minimum_rejected(self):
        self.api.quote['turnover24h']='749999.9999'
        self.api.leverage=lambda s:self.fail('must not set leverage for rejected entry')
        with self.assertLogs('impulse',level='INFO') as logs:self.signal(1)
        self.assertEqual(len(self.api.created),0)
        self.assertFalse(self.e.s['trade']);self.assertFalse(self.e.s['retry_pending'])
        self.assertFalse(self.notes)
        self.assertIn('Оборот 24ч <750 тыс. USDT: 1',self.e.command('/signals'))
        self.assertTrue(any('Оборот 24ч <750 тыс. USDT' in l for l in logs.output))
    def test_turnover_missing_malformed_nonfinite_rejected(self):
        for i,value in enumerate((None,'','abc','NaN','Infinity','-1',True),1):
            self.api.quote['turnover24h']=value
            self.signal(i,f'T{i}USDT')
        self.api.quote.pop('turnover24h',None);self.signal(9,'MISSINGUSDT')
        self.assertEqual(len(self.api.created),0)
        self.assertFalse(self.e.s['trade']);self.assertFalse(self.notes)
        self.assertEqual(self.e.s['skip_reasons']['Нет корректного оборота 24ч'],8)
    def test_turnover_filter_uses_single_entry_quote(self):
        count=[];quote=self.api.quote.copy()
        self.api.ticker=lambda s:(count.append(s) or quote)
        self.signal(1)
        self.assertEqual(count,['AUSDT'])
        self.assertEqual(len(self.api.created),1)
    def test_ongoing_position_remains_managed_below_turnover(self):
        self.signal(1);self.e.tick();self.e.tick()
        t=self.e.s['trade']['AUSDT']
        self.assertTrue(t['risk_ready'])
        old=t['stop_link'];avg=t['avg_link']
        self.api.quote['turnover24h']='1'
        self.e.tick()
        self.assertEqual(t['stop_link'],old)
        self.assertIn(old,self.api.os)
        self.assertIn(avg,self.api.os)
        self.assertTrue(self.e.s['enabled'])
        self.assertEqual(self.e.s['skip_reasons'].get('Оборот 24ч <750 тыс. USDT',0),0)
    def test_spread_new_band_admitted(self):
        # 0.18% spread (midpoint 100), previously rejected by 0.15% threshold.
        self.api.ticker=lambda s:dict(turnover24h='2000000',bid1Price='99.91',ask1Price='100.09')
        self.signal(1)
        self.assertEqual(len(self.api.created),1)
    def test_spread_exact_limit_admitted(self):
        self.api.ticker=lambda s:dict(turnover24h='2000000',bid1Price='99.90',ask1Price='100.10')
        self.signal(1)
        self.assertEqual(len(self.api.created),1)
    def test_wide_spread_is_not_filtered(self):
        self.api.ticker=lambda s:dict(turnover24h='2000000',bid1Price='98',ask1Price='102')
        self.signal(1)
        self.assertEqual(len(self.api.created),1)
        self.assertNotIn('Спред >0,20%: 1',self.e.command('/signals'))
    def test_double_and_single_share_pool(self):
        self.signal(1,'AUSDT',dots=2);self.signal(2,'BUSDT',dots=2);self.signal(3,'CUSDT',dots=2)
        self.assertEqual(self.e.double_slots(),2)
        self.assertIn('Занят лимит двойных сигналов',self.e.command('/signals'))
        for n in range(4,10):self.signal(n,f'S{n}USDT')
        self.assertEqual(len(self.e.s['trade']),7);self.assertEqual(len(self.api.created),7)
        self.signal(10,'XUSDT');self.assertEqual(len(self.api.created),7)
    def test_no_reserved_slot(self):
        for n in range(1,8):self.signal(n,f'S{n}USDT')
        self.signal(8,'DOUBLEUSDT',dots=2)
        self.assertEqual(len(self.e.s['trade']),7);self.assertEqual(self.e.double_slots(),0)
        self.assertEqual(len(self.api.created),7)
    def test_double_short_and_range(self):
        self.signal(1,'AUSDT',side='Sell',dots=2,pct='4.99')
        self.signal(2,'BUSDT',side='Sell',dots=2,pct='7.01')
        self.assertFalse(self.api.created)
        self.signal(3,'CUSDT',side='Sell',dots=2,pct='5')
        self.assertEqual(self.e.s['trade']['CUSDT']['circles'],2)
        self.assertEqual(self.api.created[0][1],'Sell')
    def test_double_shared_pause(self):
        self.signal(1,'AUSDT',ago=179,warm=True)
        self.signal(2,'AUSDT',dots=2)
        self.assertEqual(len(self.api.created),0)
        self.signal(3,'BUSDT',dots=3,ago=179,warm=True)
        self.signal(4,'BUSDT',dots=2)
        self.assertEqual(len(self.api.created),0)
        self.signal(5,'CUSDT',dots=1,ago=181,warm=True)
        self.signal(6,'CUSDT',dots=2)
        self.assertEqual(len(self.api.created),1)
    def test_double_persist_and_release(self):
        self.signal(1,'AUSDT',dots=2);self.e.tick();self.e.tick()
        t=self.e.s['trade']['AUSDT']; self.store.close()
        self.store=Store(self.d.name,'demo-key')
        self.e=Engine(self.api,self.store,self.notes.append,new_time_stop=False);self.e.boot();self.e.set_live(True)
        t=self.e.s['trade']['AUSDT']
        self.signal(2,'BUSDT',dots=2)
        self.assertIn('BUSDT',self.e.s['trade'])
        self.signal(3,'DUSDT',dots=2)
        self.assertNotIn('DUSDT',self.e.s['trade'])
        q=self.api.ps['AUSDT']['size'];self.api.fill('AUSDT','Sell',q,'10.10','manual',False)
        self.e.tick();self.e.tick();t['settle_since']=time.time()-9;self.e.tick()
        self.assertEqual(self.e.double_slots(),1)
        self.assertEqual(self.e.s['closed'][0]['circles'],2)
        self.assertIn('2 кружка (закрыто): 1',self.e.command('/stats'))
        self.signal(4,'CUSDT',dots=2);self.assertEqual(self.e.double_slots(),2)
    def test_legacy_trade_migration(self):
        self.signal(1,'AUSDT');self.e.tick()
        self.e.s['trade']['AUSDT'].pop('circles');self.store.save()
        self.store.close();self.store=Store(self.d.name,'demo-key')
        self.e=Engine(self.api,self.store,self.notes.append,new_time_stop=False);self.e.boot();self.e.set_live(True)
        self.signal(2,'BUSDT',dots=2)
        self.assertEqual(self.e.double_slots(),1)
        self.assertIn('AUSDT',self.e.s['trade'])
    def test_pending_double_counts_as_used(self):
        self.api.fail_create=True;self.signal(1,'AUSDT',dots=2)
        self.assertIn('AUSDT',self.e.s['trade'])
        self.assertEqual(self.e.double_slots(),1)
        self.assertFalse(self.e.s['enabled'])
    def test_double_cannot_duplicate_same_symbol(self):
        self.signal(1,'AUSDT')
        self.e.s['cooldown']['AUSDT']=time.time()-361
        self.signal(2,'AUSDT',dots=2)
        self.assertEqual(len(self.api.created),1)
        self.assertEqual(self.e.double_slots(),0)

    def set_price(self,bid,ask,last=None):
        self.api.quote=dict(turnover24h='2000000',bid1Price=str(bid),ask1Price=str(ask),lastPrice=str(last if last is not None else bid))
    def opened(self,side='Buy'):
        self.signal(1,side=side);self.e.tick();self.e.tick()
        return self.e.s['trade']['AUSDT']
    @patch('engine.NEW_UNCAPPED',False) # pre-V10.5 cohort
    def test_v10_final_target_is_1000(self):
        t=self.opened();tp=self.api.os[t['tp_links'][0]]
        q=D(tp['qty']);self.assertGreaterEqual(exit_net(q,'Buy',D(t['cash']),D(tp['price']),D(t['maker'])),D('10.00'))
        self.assertEqual(len(self.api.stop_created),1);self.assertEqual(D(t['confirmed_floor']),NEW_LOSS_FLOOR)
    def test_long_ladder_and_no_duplicate(self):
        t=self.opened();self.set_price('10.054','10.055');self.e.tick()
        self.assertEqual(D(t['floor_goal']),D('.30'));self.assertEqual(D(t['confirmed_floor']),NEW_LOSS_FLOOR)
        self.assertNotIn(t['avg_link'],self.api.os)
        self.assertEqual(len(self.api.stop_created),1)
        first=t['stop_link'];self.e.tick();self.assertEqual(D(t['confirmed_floor']),D('.30'))
        old=D(self.api.os[first]['triggerPrice'])
        self.assertEqual(self.api.os[first]['side'],'Sell');self.assertTrue(self.api.os[first]['reduceOnly'])
        self.set_price('10.074','10.075');self.e.tick();self.e.tick()
        self.assertEqual(D(t['confirmed_floor']),D('.50'));self.assertGreater(D(self.api.os[first]['triggerPrice']),old)
        self.assertEqual(len(self.api.stop_created),1);self.assertEqual(t['stop_link'],first)
        self.set_price('10.065','10.066');self.e.tick();self.assertEqual(D(t['confirmed_floor']),D('.50'))
        self.assertEqual(len(self.api.stop_created),1)
    def test_short_ladder_direction(self):
        t=self.opened('Sell');self.set_price('9.944','9.945','9.945');self.e.tick();self.e.tick()
        first=t['stop_link'];old=D(self.api.os[first]['triggerPrice'])
        self.assertEqual(D(t['confirmed_floor']),D('.30'));self.assertEqual(self.api.os[first]['side'],'Buy')
        self.set_price('9.924','9.925','9.925');self.e.tick();self.e.tick()
        self.assertEqual(D(t['confirmed_floor']),D('.50'));self.assertLess(D(self.api.os[first]['triggerPrice']),old)
    def test_pause_and_restart_preserve_confirmed_stop(self):
        t=self.opened();self.set_price('10.054','10.055');self.e.tick();self.e.tick()
        link=t['stop_link'];self.e.command('/pause')
        self.assertIn(link,self.api.os)
        self.store.close();self.store=Store(self.d.name,'demo-key')
        self.e=Engine(self.api,self.store,self.notes.append,new_time_stop=False);self.e.boot();self.e.tick()
        self.assertEqual(self.e.s['trade']['AUSDT']['stop_link'],link);self.assertEqual(len(self.api.stop_created),1)
    def test_stop_fill_cancels_tp_and_records_result(self):
        t=self.opened();self.set_price('10.054','10.055');self.e.tick();self.e.tick()
        st=self.api.os[t['stop_link']]
        p=D(st['triggerPrice'])*(1-STOP_SLIP)
        self.api.fill('AUSDT','Sell',st['qty'],str(p),st['orderLinkId'],False)
        self.e.tick();self.assertFalse(self.api.os)
        self.e.tick();t['settle_since']=time.time()-10;self.e.tick()
        self.assertFalse(self.e.s['trade']);self.assertTrue(self.e.s['closed'][0]['protective_exit'])
        self.assertEqual(self.e.s['closed'][0]['strategy_version'],10)
        self.assertGreaterEqual(D(self.e.s['closed'][0]['pnl']),D('.30')-D('.00000001'))
    def test_unknown_stop_not_repeated(self):
        self.signal(1);t=self.e.s['trade']['AUSDT']
        def fail(*args):self.api.stop_created.append(args);raise RuntimeError('timeout')
        self.api.protective_stop=fail
        self.e.tick();self.e.tick()
        self.assertEqual(len(self.api.stop_created),1);self.assertFalse(self.e.s['enabled'])
        self.assertTrue(t['stop_link']);self.assertFalse(t['risk_ready'])
    def test_missed_trigger_market_fallback_only_after_terminal(self):
        t=self.opened();self.set_price('10.054','10.055');self.e.tick();self.e.tick()
        link=t['stop_link'];self.api.cancel('AUSDT',link)
        self.set_price('10.020','10.021');self.e.tick()
        self.assertEqual(len(self.api.market_exits),1);self.assertNotIn('AUSDT',self.api.ps)
        self.assertEqual(len(self.api.stop_created),1)
    def test_legacy_v7_position_no_ladder(self):
        t=self.opened();t.pop('strategy_version');self.set_price('10.074','10.075');self.e.tick()
        self.assertEqual(len(self.api.stop_created),1)
        self.assertEqual(D(t.get('floor_goal','0')),ZERO)
    def test_wide_spread_uses_executable_quote_not_mid_for_activation(self):
        t=self.opened();self.set_price('10.01','10.10','10.09');self.e.tick()
        self.assertEqual(len(self.api.stop_created),1);self.assertEqual(D(t['floor_goal']),ZERO)
    def test_protection_recalculated_after_add(self):
        t=self.opened();a=self.api.os[t['avg_link']]
        self.api.fill('AUSDT','Buy',a['qty'],a['price'],a['orderLinkId'])
        self.e.tick()
        q=D(self.api.ps['AUSDT']['size']);cash=D(t['cash'])
        px=exit_price(q,'Buy',cash,D('.00055'),D(t['tick']),D('.45'))
        self.set_price(px,px+D('.001'));self.e.tick();self.e.tick()
        stop=self.api.os[t['stop_link']]
        self.assertEqual(D(stop['qty']),q)
        self.assertGreaterEqual(exit_net(q,'Buy',cash,D(stop['triggerPrice'])*(1-STOP_SLIP),D('.00055')),D('.30'))


    def emulate_existing_v8(self,side='Buy',protected=False,price=None):
        # V8 snapshot from before V9: existing signal, resting TP/average,
        # and optionally a positive conditional stop.
        t=self.opened(side)
        if protected:
            self.set_price('10.054','10.055');self.e.tick();self.e.tick()
            self.assertEqual(D(t['confirmed_floor']),D('.30'))
        else:
            link=t['stop_link'];self.api.os.pop(link,None)
            t['links'].remove(link);t['stop_links']=[]
            t['stop_link']=None;t['stop_seq']=0;t['stop_state']='none';t['confirmed_floor']='0'
        t['strategy_version']=8
        for k in ('risk_version','risk_ready','v9_stop_confirmed','loss_floor'):t.pop(k,None)
        self.e.s['engine_version']=8
        self.e.s['enabled']=True
        self.store.save()
        if price is not None:self.set_price(price,str(D(price)+D('.001')))
        self.store.close();self.store=Store(self.d.name,'demo-key')
        self.e=Engine(self.api,self.store,self.notes.append,new_time_stop=False);self.e.boot();self.e.set_live(True)
        return self.e.s['trade']['AUSDT']
    def test_v9_legacy_open_loss_migration_no_spurious_close(self):
        t=self.emulate_existing_v8(price='8.50')
        self.assertTrue(self.e.s['v9_migration_pending'])
        old_count=len(self.api.created)
        self.signal(2,'BUSDT')
        self.assertEqual(len(self.api.created),old_count)
        self.e.tick();link=t['stop_link'];self.assertTrue(link)
        self.e.tick()
        self.assertFalse(self.e.s['v9_migration_pending'])
        self.assertTrue(t['risk_ready']);self.assertEqual(D(t['confirmed_floor']),NEW_LOSS_FLOOR)
        self.assertIn('AUSDT',self.api.ps);self.assertIn(t['avg_link'],self.api.os)
        self.assertEqual(t['strategy_version'],8);self.assertEqual(t['risk_version'],9)
        self.assertFalse(self.api.market_exits)
    def test_v9_migration_preserves_existing_profit_stop(self):
        t=self.emulate_existing_v8(protected=True)
        link=t['stop_link'];old=D(self.api.os[link]['triggerPrice']);count=len(self.api.stop_created)
        self.set_price('10.05','10.051')
        self.e.tick();self.assertFalse(self.e.s['v9_migration_pending'])
        self.assertEqual(t['stop_link'],link);self.assertEqual(D(self.api.os[link]['triggerPrice']),old)
        self.assertEqual(D(t['confirmed_floor']),D('.30'));self.assertEqual(len(self.api.stop_created),count)
        self.assertTrue(t['risk_ready'])
    def test_v9_migration_beyond_loss_limit_closes_market(self):
        t=self.emulate_existing_v8(price='4.8')
        self.e.tick()
        self.assertEqual(len(self.api.market_exits),1)
        self.assertNotIn('AUSDT',self.api.ps)
        self.assertNotIn(t['avg_link'],self.api.os)
        self.e.tick();self.e.tick();t['settle_since']=time.time()-10;self.e.tick()
        self.assertFalse(self.e.s['trade']);self.assertFalse(self.e.s['v9_migration_pending'])
        self.assertEqual(self.e.s['closed'][-1]['risk_version'],9)
        self.assertLess(D(self.e.s['closed'][-1]['pnl']),NEW_LOSS_FLOOR)
    def test_loss_stop_amended_after_average_and_matches_new_size(self):
        for side in ('Buy','Sell'):
            # Reset between subcases to avoid cross-contamination of active state.
            if side=='Sell':break
            t=self.opened(side)
            link=t['stop_link'];old=D(self.api.os[link]['triggerPrice'])
            avg=self.api.os[t['avg_link']]
            self.api.fill('AUSDT',side,avg['qty'],avg['price'],avg['orderLinkId'])
            self.e.tick();self.e.tick()
            q=D(self.api.ps['AUSDT']['size']);st=self.api.os[link]
            self.assertEqual(D(st['qty']),q);self.assertGreater(D(st['triggerPrice']),old)
            p=D(st['triggerPrice'])*(1-STOP_SLIP)
            self.assertGreaterEqual(exit_net(q,side,D(t['cash']),p,D('.00055')),NEW_LOSS_FLOOR)
            self.assertEqual(len(self.api.stop_created),1)
    def test_short_loss_stop_after_average(self):
        t=self.opened('Sell');link=t['stop_link'];old=D(self.api.os[link]['triggerPrice'])
        avg=self.api.os[t['avg_link']]
        self.api.fill('AUSDT','Sell',avg['qty'],avg['price'],avg['orderLinkId'])
        self.e.tick();self.e.tick()
        q=D(self.api.ps['AUSDT']['size']);st=self.api.os[link]
        self.assertEqual(D(st['qty']),q);self.assertLess(D(st['triggerPrice']),old)
        self.assertGreaterEqual(exit_net(q,'Sell',D(t['cash']),D(st['triggerPrice'])*(1+STOP_SLIP),D('.00055')),NEW_LOSS_FLOOR)
    def test_loss_stop_qty_race_breach_market_after_old_terminal(self):
        t=self.opened();link=t['stop_link'];avg=self.api.os[t['avg_link']]
        self.api.fill('AUSDT','Buy',avg['qty'],avg['price'],avg['orderLinkId'])
        self.set_price('7.30','7.301')
        self.e.tick()
        self.assertTrue(t['stop_exit_pending']);self.assertNotIn(link,self.api.os)
        self.assertFalse(self.api.market_exits)
        self.e.tick();self.assertEqual(len(self.api.market_exits),1)
        self.assertNotIn('AUSDT',self.api.ps)
    @patch('engine.NEW_UNCAPPED',False) # pre-V10.5 cohort
    def test_hard_stop_not_cancelled_by_pause_or_profit_take(self):
        t=self.opened();link=t['stop_link'];self.e.command('/pause')
        self.assertIn(link,self.api.os);self.assertEqual(D(t['confirmed_floor']),NEW_LOSS_FLOOR)
        tp=self.api.os[t['tp_links'][0]]
        self.api.fill('AUSDT','Sell',tp['qty'],tp['price'],tp['orderLinkId'])
        self.e.tick();self.assertNotIn(link,self.api.os)


    def test_v9_migration_already_averaged_matches_net_target(self):
        t=self.opened();avg=self.api.os[t['avg_link']]
        self.set_price('9.79','9.791')
        self.api.fill('AUSDT','Buy',avg['qty'],avg['price'],avg['orderLinkId'])
        self.e.tick();self.e.tick()
        q=D(self.api.ps['AUSDT']['size']);old=t['stop_link'];self.api.os.pop(old,None)
        t['links'].remove(old);t['stop_links']=[];t['stop_link']=None;t['stop_seq']=0;t['stop_state']='none'
        t['strategy_version']=8;t['confirmed_floor']='0';t.pop('risk_version',None);t.pop('v9_stop_confirmed',None);t.pop('loss_floor',None)
        self.e.s['engine_version']=8;self.store.save()
        self.store.close();self.store=Store(self.d.name,'demo-key')
        self.e=Engine(self.api,self.store,self.notes.append,new_time_stop=False);self.e.boot();self.e.set_live(True)
        self.set_price('9.00','9.001');self.e.tick();self.e.tick()
        t=self.e.s['trade']['AUSDT'];order=self.api.os[t['stop_link']]
        self.assertEqual(D(order['qty']),q)
        self.assertGreaterEqual(exit_net(q,'Buy',D(t['cash']),D(order['triggerPrice'])*(1-STOP_SLIP),D('.00055')),NEW_LOSS_FLOOR)
        self.assertFalse(self.e.s['v9_migration_pending'])
    def test_v9_migration_from_paused_preserves_pause_but_places_stop(self):
        t=self.emulate_existing_v8(price='9.00')
        self.e.s['enabled']=False
        self.e.tick();self.e.tick()
        self.assertFalse(self.e.s['enabled']);self.assertTrue(t['risk_ready'])
        self.assertIn(t['stop_link'],self.api.os)

if __name__=='__main__':unittest.main()
