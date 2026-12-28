import unittest,tempfile,time
from datetime import datetime,timezone,timedelta
from unittest.mock import patch
from strategy import *
from engine import Engine,MINSK
from state import Store
from app import TG,MENU
from test_engine import Fake

class V10Tests(unittest.TestCase):
    def setUp(self):
        self.d=tempfile.TemporaryDirectory();self.store=Store(self.d.name,'demo-v10');self.api=Fake();self.notes=[]
        self.e=Engine(self.api,self.store,self.notes.append,new_time_stop=False);self.e.boot();self.e.set_live(True);self.e.s['enabled']=True
    def tearDown(self):
        self.store.close();self.d.cleanup()
    def signal(self,n,sym='AUSDT',side='Buy',dots=1,age=0):
        dot='🟢' if side=='Buy' else '🔴';act='up' if side=='Buy' else 'down';pct='3.5' if dots==1 else '5.5'
        self.e.handle_message(n,time.time()-age,dot*dots+f' {sym} {act} to {pct}%',False)
    def cancel_entry(self,s,side,qty,link,price=None,reduce=False):
        self.api.created.append((s,side,qty,link,price,reduce))
        self.api.hist[link]=dict(symbol=s,orderLinkId=link,orderStatus='Cancelled',cumExecQty='0',cancelType='CancelByTpSlTsClear',rejectReason='EC_NoImmediateQtyToFill')
        return {'orderLinkId':link}
    def zero(self):
        self.original=self.api.create;self.api.create=self.cancel_entry
        self.signal(1);self.e.tick()
        self.assertNotIn('AUSDT',self.e.s['trade']);self.assertIn('AUSDT',self.e.s['retry_pending'])
        self.assertFalse(self.notes)
    def test_retry_zero_then_fill(self):
        self.zero();old=self.api.created[0][3]
        self.api.create=self.original;self.signal(2);self.e.tick();self.e.tick()
        t=self.e.s['trade']['AUSDT'];self.assertTrue(t['is_retry']);self.assertEqual(t['retry_of'],1)
        self.assertNotEqual(t['entry'],old);self.assertEqual(self.e.s['retry_counts']['filled'],1)
        self.assertEqual(len(self.notes),1);self.assertIn('повторный вход',self.notes[0])
        self.assertFalse(self.e.s['retry_pending'])
    def test_retry_rechecks_turnover_and_does_not_allow_third(self):
        self.zero()
        self.api.create=self.original
        self.api.quote['turnover24h']='749999'
        self.signal(2)
        self.assertEqual(len(self.api.created),1)
        self.assertFalse(self.e.s['retry_pending'])
        self.assertEqual(self.e.s['skip_reasons']['Оборот 24ч <750 тыс. USDT'],1)
        self.api.quote['turnover24h']='2000000'
        self.signal(3)
        self.assertEqual(len(self.api.created),1)
        self.assertFalse(self.notes)
    def test_retry_zero_no_third(self):
        self.zero();self.signal(2);self.e.tick();self.signal(3)
        self.assertEqual(len(self.api.created),2);self.assertFalse(self.e.s['retry_pending'])
        self.assertEqual(self.e.s['retry_counts']['zero_fill'],1);self.assertFalse(self.notes)
    def test_no_retry_when_first_order_not_terminal(self):
        orig=self.api.create
        def pending(s,side,qty,link,price=None,reduce=False):
            self.api.created.append((s,side,qty,link,price,reduce));self.api.hist[link]=dict(symbol=s,orderLinkId=link,orderStatus='New',cumExecQty='0')
            return {'orderLinkId':link}
        self.api.create=pending;self.signal(1);self.e.tick();self.signal(2)
        self.assertEqual(len(self.api.created),1);self.assertFalse(self.e.s['retry_pending'])
    def test_no_retry_when_filled_qty_not_zero(self):
        self.zero();old=self.api.created[0][3];self.api.hist[old]['cumExecQty']='1'
        self.signal(2);self.assertEqual(len(self.api.created),1);self.assertFalse(self.e.s['retry_pending'])
    def test_no_retry_on_missing_original_order(self):
        self.zero();self.api.hist.clear();self.signal(2)
        self.assertEqual(len(self.api.created),1);self.assertFalse(self.e.s['retry_pending'])
    def test_no_retry_on_foreign_position(self):
        self.zero()
        self.api.ps['AUSDT']=dict(symbol='AUSDT',side='Buy',size='1',positionIdx=0,leverage='5')
        self.signal(2);self.assertFalse(self.e.s['enabled']);self.assertEqual(len(self.api.created),1)
    def test_wrong_direction_does_not_bypass_pause(self):
        self.zero();self.signal(2,side='Sell');self.assertEqual(len(self.api.created),1)
    def test_retry_window_expired(self):
        self.zero();self.e.s['retry_pending']['AUSDT']['epoch']-=61
        self.signal(2);self.assertEqual(len(self.api.created),1);self.assertFalse(self.e.s['retry_pending'])
    def test_retry_bypasses_only_cooldown_not_freshness(self):
        self.zero();self.e.s['retry_pending']['AUSDT']['epoch']-=30;self.signal(2,age=13)
        self.assertEqual(len(self.api.created),1)
    def test_retry_after_restart_not_allowed(self):
        self.zero();self.store.close();self.store=Store(self.d.name,'demo-v10')
        self.e=Engine(self.api,self.store,self.notes.append,new_time_stop=False);self.e.boot();self.e.set_live(True)
        self.signal(2);self.assertEqual(len(self.api.created),1);self.assertFalse(self.e.s['retry_pending'])
    def test_retry_after_pause_not_allowed(self):
        self.zero();self.e.command('/pause');self.e.command('/trade')
        self.signal(2);self.assertEqual(len(self.api.created),1);self.assertFalse(self.e.s['retry_pending'])
    def test_retry_no_partial_position(self):
        self.signal(1);self.e.tick();self.e.tick();self.signal(2)
        self.assertFalse(self.e.s['retry_pending']);self.assertEqual(sum(x[4] is None for x in self.api.created),1)
    def test_signal_log_unfilled_reason_not_telegram(self):
        with self.assertLogs('impulse',level='INFO') as logs:self.zero()
        self.assertTrue(any('EC_NoImmediateQtyToFill' in x for x in logs.output))
        self.assertFalse(self.notes);self.assertIn('Не исполнено входов (с V10): 1',self.e.command('/signals'))
    def opened(self,side='Buy'):
        self.signal(1,side=side);self.e.tick();self.e.tick()
        return self.e.s['trade']['AUSDT']
    def set_quote_for_net(self,t,net):
        p=exit_price(D(t['last_q']),t['side'],D(t['cash']),D('.00055'),D(t['tick']),D(net))
        if t['side']=='Buy':self.api.quote=dict(turnover24h='2000000',bid1Price=str(p),ask1Price=str(p+D('.001')),lastPrice=str(p))
        else:self.api.quote=dict(turnover24h='2000000',bid1Price=str(p-D('.001')),ask1Price=str(p),lastPrice=str(p))
    def finish(self,t,link,price,market=False):
        q=self.api.ps[t['symbol']]['size'];self.api.fill(t['symbol'],'Sell' if t['side']=='Buy' else 'Buy',q,str(price),link,not market)
        self.e.tick();self.e.tick();t['settle_since']=time.time()-10;self.e.tick()
        return self.e.s['closed'][-1]
    @patch('engine.NEW_UNCAPPED',False) # pre-V10.5 cohort
    def test_v10_long_all_steps_same_stop(self):
        t=self.opened();link=t['stop_link'];prev=D(self.api.os[link]['triggerPrice'])
        self.assertEqual(len(V10_LOCK_LEVELS),21)
        for level in V10_LOCK_LEVELS:
            self.set_quote_for_net(t,level+D('.18'));self.e.tick();self.e.tick()
            self.assertEqual(D(t['confirmed_floor']),level)
            self.assertGreater(D(self.api.os[link]['triggerPrice']),prev)
            prev=D(self.api.os[link]['triggerPrice'])
            self.assertEqual(t['stop_link'],link)
        self.assertEqual(len(self.api.stop_created),1);self.assertEqual(len(self.notes),1)
        self.set_quote_for_net(t,'8.2');self.e.tick()
        self.assertEqual(D(t['confirmed_floor']),D('9.5'))
        tp=self.api.os[t['tp_links'][-1]]
        self.assertGreaterEqual(exit_net(D(tp['qty']),'Buy',D(t['cash']),D(tp['price']),D(t['maker'])),D('10'))
    def test_v10_short_high_step_same_stop(self):
        t=self.opened('Sell');link=t['stop_link'];old=D(self.api.os[link]['triggerPrice'])
        self.set_quote_for_net(t,'4.18');self.e.tick();self.e.tick()
        self.assertEqual(D(t['confirmed_floor']),D('4'));self.assertLess(D(self.api.os[link]['triggerPrice']),old)
        self.assertEqual(len(self.api.stop_created),1)
    @patch('engine.NEW_UNCAPPED',False) # pre-V10.5 cohort
    def test_existing_v9_retains_80_target_and_old_steps(self):
        self.signal(1);t=self.e.s['trade']['AUSDT'];t['strategy_version']=9;t['risk_version']=9
        self.e.s['engine_version']=9;self.e.tick();self.e.tick();tp=t['tp_links'][-1];old=self.api.os[tp]['price']
        self.set_quote_for_net(t,'.68');self.e.tick();self.e.tick();stop=t['stop_link']
        self.store.save();self.store.close();self.store=Store(self.d.name,'demo-v10')
        self.e=Engine(self.api,self.store,self.notes.append,new_time_stop=False);self.e.boot();self.e.set_live(True)
        t=self.e.s['trade']['AUSDT'];self.set_quote_for_net(t,'1.18');self.e.tick();self.e.tick()
        self.assertEqual(t['strategy_version'],9);self.assertEqual(t['stop_link'],stop);self.assertEqual(D(t['confirmed_floor']),D('.50'))
        self.assertEqual(self.api.os[tp]['price'],old);self.assertFalse(self.e.s['v9_migration_pending'])
    def test_stop_loss_notification_only_filled(self):
        t=self.opened();self.assertEqual(len(self.notes),1)
        st=self.api.os[t['stop_link']];res=self.finish(t,t['stop_link'],D(st['triggerPrice'])*(1-STOP_SLIP),True)
        self.assertTrue(res['hard_stop_exit']);self.assertEqual(len(self.notes),2)
        self.assertIn('🛑 STOP-LOSS',self.notes[1]);self.assertIn('Чистый PnL',self.notes[1])
        self.assertLess(D(res['pnl']),0)
    def test_pos_protection_take_notification(self):
        t=self.opened();self.set_quote_for_net(t,'2.18');self.e.tick();self.e.tick()
        st=self.api.os[t['stop_link']]
        res=self.finish(t,t['stop_link'],D(st['triggerPrice'])*(1-STOP_SLIP),True)
        self.assertFalse(res['hard_stop_exit']);self.assertEqual(len(self.notes),2);self.assertIn('💰 TAKE',self.notes[-1])
        self.assertIn('Защищённая ступень +2.00',self.notes[-1])
    def test_average_and_diagnostics_silent(self):
        t=self.opened();a=self.api.os[t['avg_link']]
        self.api.fill('AUSDT','Buy',a['qty'],a['price'],a['orderLinkId']);self.e.tick();self.e.tick()
        self.e.warn('example','example critical')
        self.assertEqual(len(self.notes),1)
        self.assertTrue(any('усреднение исполнено' in ev['message'] for ev in self.e.s['technical_events']))
        self.assertIn('example critical',self.e.command('/signals'))
    def test_period_stats_midnight_minsk(self):
        now=datetime(2026,12,26,0,30,tzinfo=MINSK).timestamp()
        rows=[dict(pnl='2',closed_at=now-600),dict(pnl='-3',closed_at=now-3600),dict(pnl='4',closed_at=now-8*86400),dict(pnl='7',closed_at=now-31*86400),dict(pnl='1',closed_at=now-8640)]
        msg=self.e.period_stats(rows,now)
        self.assertIn('Сегодня · Минск: +2.00',msg)
        self.assertIn('Последние 7 дней: +0.00',msg)
        self.assertIn('Последние 30 дней: +4.00',msg)
        self.assertIn('Всё время: +11.00',msg)
        self.assertIn('Сделок 5 · 🟢 4 · 🔴 1',msg)
    def test_telegram_escapes_markup_and_keeps_keyboard(self):
        tg=TG('fake',123,None,None)
        with patch.object(tg,'api') as call:tg.send('🟢 A<&>\nline <test>')
        method,body=call.call_args.args;self.assertEqual(method,'sendMessage')
        self.assertEqual(body['parse_mode'],'HTML');self.assertEqual(body['reply_markup'],MENU)
        self.assertEqual(body['text'],'<b>🟢 A&lt;&amp;&gt;</b>\nline &lt;test&gt;')

    def test_retry_cannot_bypass_full_slots(self):
        self.zero();self.api.create=self.original
        for i in range(7):self.signal(i+2,f'B{i}USDT')
        self.signal(9);self.assertEqual(len(self.e.s['trade']),7)
        self.assertEqual(sum(x[0]=='AUSDT' for x in self.api.created),1)
        self.assertFalse(self.e.s['retry_pending'])
    def test_retry_cannot_bypass_two_circle_cap(self):
        self.zero();self.api.create=self.original;self.signal(2,'BUSDT',dots=2);self.signal(3,'CUSDT',dots=2)
        self.signal(4,dots=2);self.assertEqual(sum(x[0]=='AUSDT' for x in self.api.created),1)
    def test_no_retry_for_mismatched_terminal_identity(self):
        self.api.create=self.cancel_entry;self.signal(1)
        t=self.e.s['trade']['AUSDT'];self.api.hist[t['entry']]['symbol']='WRONGUSDT'
        self.e.tick();self.assertIn('AUSDT',self.e.s['trade']);self.assertFalse(self.e.s['retry_pending'])
    def test_bybit_history_explicit_cancel_filter(self):
        from bybit import Bybit
        api=Bybit('demo','offline')
        row=dict(symbol='AUSDT',orderLinkId='entry',orderStatus='Cancelled',cumExecQty='0')
        with patch.object(api,'call',side_effect=[dict(list=[]),dict(list=[]),dict(list=[row])]) as call:
            self.assertEqual(api.order('AUSDT','entry'),row)
            path,query=call.call_args.args
            self.assertEqual(path,'/v5/order/history');self.assertEqual(query['orderStatus'],'Cancelled,Rejected,Deactivated')
            self.assertEqual(query['orderLinkId'],'entry')
