import unittest,tempfile,time
from unittest.mock import Mock
from decimal import Decimal as D
from engine import Engine
from strategy import cycle_loss_floor,exit_net,STOP_SLIP,V117_DUPLICATE_SECONDS
from state import Store
from test_engine import Fake

class Broad117(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.store=Store(self.tmp.name,'demo');self.api=Fake();self.notes=[]
        self.e=Engine(self.api,self.store,self.notes.append,hybrid_revision=117);self.e.boot();self.e.set_live(True);self.e.s['enabled']=True
        self.now=int(time.time())
    def tearDown(self):self.store.close();self.tmp.cleanup()
    def signal(self,msg,sym='BELUSDT',side='Buy',circles=1,pct='3.5',epoch=None,warm=False):
        dot,word=('🟢','up') if side=='Buy' else ('🔴','down');self.e.handle_message(msg,self.now if epoch is None else epoch,dot*circles+f' {sym} {word} to {pct}%',warm)
    def manage(self):self.e.tick();self.e.tick()
    def test_circles_all_and_percent_filter_removed(self):
        for i,n,p,side in [(1,1,'1.1','Buy'),(2,2,'9.9','Sell'),(3,3,'12.2','Sell')]:
            sym=f'A{i}USDT';self.signal(i,sym,side,n,p);self.manage();t=self.e.s['trade'][sym];o=self.api.os[t['stop_link']];self.assertEqual(t['circles'],n);self.assertEqual(D(t['confirmed_floor']),D('-1.20'));self.assertTrue(t['fixed_v117']);self.assertTrue(self.e.v115_order_matches(o,side));self.assertEqual(D(o['qty']),D(t['last_q']));self.assertFalse(self.e.is_negative_timer(t));self.assertIsNone(t['avg_link']);price=D(o['triggerPrice'])*(1-STOP_SLIP if side=='Buy' else 1+STOP_SLIP);self.assertGreaterEqual(exit_net(D(t['last_q']),side,D(t['cash']),price,D(t['taker'])),D('-1.20'))
    def test_four_and_zero_rejected(self):self.signal(1,'AUSDT',circles=4,pct='12');self.signal(2,'BUSDT',pct='0');self.assertFalse(self.api.created)
    def test_repeat_same_ticker_exactly_three_blocked_and_four_allowed(self):
        self.signal(1,epoch=self.now-7,warm=True);self.signal(2,side='Sell',epoch=self.now-4);self.assertFalse(self.api.created);self.assertIn('Повтор тикера ≤3 сек',self.e.s['skip_reasons']);self.signal(3,epoch=self.now);self.assertEqual(len(self.api.created),1)
    def test_repeat_burst_updates_cooldown(self):
        self.signal(1,epoch=self.now-6,warm=True);self.signal(2,epoch=self.now-4);self.signal(3,epoch=self.now-2);self.signal(4,epoch=self.now);self.assertFalse(self.api.created)
    def test_distinct_symbols_independent_and_seven_total_no_double_quota(self):
        for i in range(1,9):self.signal(i,f'A{i}USDT',circles=2 if i<6 else 3,pct='6.5');self.manage()
        self.assertEqual(len(self.api.created),7);self.assertEqual(self.e.double_slots(),5);self.assertEqual(len(self.e.s['trade']),7);self.assertTrue(self.e.recovery_verified());self.assertIn('Заняты все 7 слотов',self.e.s['skip_reasons'])
    def test_same_symbol_still_blocked_when_position_exists(self):self.signal(1,epoch=self.now-6);self.manage();self.signal(2,epoch=self.now);self.assertEqual(len(self.api.created),1);self.assertIn('Позиция по тикеру уже существует',self.e.s['skip_reasons'])
    def test_turnover_750k_unchanged_without_spread_filter(self):
        self.api.quote['turnover24h']='749999';self.signal(1,'AUSDT');self.assertFalse(self.api.created);self.api.quote.update(turnover24h='750000',bid1Price='9.98',ask1Price='10.02',lastPrice='10');self.signal(2,'BUSDT');self.assertEqual(len(self.api.created),1)
    def test_stale_signal_still_blocked(self):self.signal(1,epoch=self.now-14,circles=3);self.assertFalse(self.api.created);self.assertIn('Устаревший сигнал',self.e.s['skip_reasons'])
    def test_no_impulse_feed_and_recovery(self):
        mock=Mock();mock.evaluate.side_effect=AssertionError('WS filter must not run');self.e.impulse_feed=mock;self.signal(1);self.manage();mock.evaluate.assert_not_called();self.assertTrue(self.e.recovery_verified())
    def test_zero_fill_retry_does_not_bypass_three_second_gate(self):
        old=self.api.create
        def cancel(s,side,qty,link,price=None,reduce=False):
            self.api.created.append((s,side,qty,link,price,reduce));self.api.hist[link]=dict(symbol=s,orderLinkId=link,orderStatus='Cancelled',cumExecQty='0');return {'orderLinkId':link}
        self.api.create=cancel;self.signal(1,epoch=self.now-7);self.e.tick();self.assertIn('BELUSDT',self.e.s['retry_pending']);self.api.create=old;self.signal(2,epoch=self.now-4);self.assertEqual(len(self.api.created),1);self.assertIn('BELUSDT',self.e.s['retry_pending']);self.signal(3,epoch=self.now);self.manage();self.assertEqual(len(self.api.created),2);self.assertTrue(self.e.s['trade']['BELUSDT']['is_retry'])
    def test_legacy_floors_and_protection_survive_restart(self):
        self.e.hybrid_revision=115;self.signal(1,'AUSDT');self.manage();old=self.e.s['trade']['AUSDT'];link1=old['stop_link']
        self.e.hybrid_revision=116;self.e.impulse_feed=Mock();self.e.impulse_feed.evaluate.return_value=(True,'OK',{});self.signal(2,'BUSDT');self.manage();link2=self.e.s['trade']['BUSDT']['stop_link']
        self.e.hybrid_revision=117;self.signal(3,'CUSDT',circles=3,pct='8');self.manage();link3=self.e.s['trade']['CUSDT']['stop_link'];self.store.save();self.store.close();self.store=Store(self.tmp.name,'demo');self.e=Engine(self.api,self.store,self.notes.append,hybrid_revision=117);self.e.boot();self.e.set_live(True);self.manage()
        for sym,floor,link in [('AUSDT','-2.40',link1),('BUSDT','-1',link2),('CUSDT','-1.20',link3)]:t=self.e.s['trade'][sym];self.assertEqual(D(t['loss_floor']),D(floor));self.assertEqual(t['stop_link'],link);self.assertTrue(t['risk_ready'])
        self.assertTrue(self.e.recovery_verified());self.assertEqual(len(self.api.stop_created),3)
    def test_triple_pnl_not_counted_as_single(self):
        self.signal(1,circles=3,pct='8');self.manage();t=self.e.s['trade']['BELUSDT'];self.api.fill('BELUSDT','Sell',self.api.ps['BELUSDT']['size'],'9.94',t['stop_link'],False);self.manage();t['settle_since']=time.time()-10;self.e.tick();r=self.e.s['closed'][-1];self.assertTrue(r['fixed_v117']);self.assertTrue(r['hard_stop_exit']);self.assertEqual(r['circles'],3);stats=self.e.command('/stats');self.assertIn('1 кружок (закрыто): 0',stats);self.assertIn('3 кружка (закрыто): 1',stats);self.assertIn('V11.7 (Market −1,20; 1–3 кружка): 1',stats)
    def test_ladder_unchanged(self):self.signal(1);self.manage();t=self.e.s['trade']['BELUSDT'];self.api.quote.update(bid1Price='10.04',ask1Price='10.041',lastPrice='10.04');self.manage();self.assertGreaterEqual(D(t['confirmed_floor']),D('.35'));self.assertFalse(t['tp_links'])
    def test_floor_validation(self):
        with self.assertRaises(ValueError):cycle_loss_floor({'fixed_v117':True,'fixed_v115':True,'loss_floor':'-1'})
        with self.assertRaises(ValueError):cycle_loss_floor({'fixed_v117':True,'loss_floor':'-1.20'})
    def test_menu_correct(self):
        for msg in ('/start','/signals'):
            result=self.e.command(msg);self.assertIn('1–3 кружка',result);self.assertIn('750 тыс.',result);self.assertIn('−1,20',result);self.assertIn('WS-фильтр входа выключен',result)

if __name__=='__main__':unittest.main()
