import unittest,tempfile,time
from decimal import Decimal as D
from unittest.mock import Mock
from engine import Engine
from strategy import V124_LOSS_FLOOR, cycle_loss_floor, protection_price, exit_net, STOP_SLIP
from state import Store
from test_engine import Fake
from fast_ladder import FastLadder

class MicroTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.store=Store(self.tmp.name,'demo')
        self.api=Fake();self.notes=[]
        self.e=Engine(self.api,self.store,self.notes.append,hybrid_revision=124)
        self.e.boot();self.e.set_live(True);self.e.s['enabled']=True
    def tearDown(self):
        self.store.close();self.tmp.cleanup()
    def signal(self,n=1,sym='AUSDT',side='Buy',circles=3):
        dot,act=('🟢','up') if side=='Buy' else ('🔴','down')
        self.e.handle_message(n,time.time(),dot*circles+f' {sym} {act} to 8.5%')
    def tick(self,n=3):
        for _ in range(n):self.e.tick()
    def quote(self,b,a=None):
        self.api.quote.update(bid1Price=str(b),ask1Price=str(a if a is not None else D(str(b))+D('.001')),lastPrice=str(b))
    def open(self,n=1,sym='AUSDT',side='Buy'):
        self.signal(n,sym,side);self.tick()
        return self.e.s['trade'][sym]
    def test_long_short_hard_stop_and_no_adds(self):
        for n,sym,side in [(1,'AUSDT','Buy'),(2,'BUSDT','Sell')]:
            t=self.open(n,sym,side)
            self.assertTrue(t['fixed_v124']);self.assertEqual(cycle_loss_floor(t),V124_LOSS_FLOOR)
            self.assertEqual(D(t['confirmed_floor']),V124_LOSS_FLOOR)
            self.assertFalse(t.get('grid_v121'));self.assertFalse(t.get('timer_only'))
            self.assertFalse(t.get('avg_link'));self.assertEqual(t['avg_state'],'disabled');self.assertTrue(t['ladder_unbounded'])
            self.assertLessEqual(abs(D(t['last_q'])*10-100),D('.05'))
            o=self.api.os[t['stop_link']];self.assertTrue(self.e.v115_order_matches(o,side))
            raw=D(o['triggerPrice'])*(1-STOP_SLIP if side=='Buy' else 1+STOP_SLIP)
            self.assertGreaterEqual(exit_net(t['last_q'],side,t['cash'],raw,t['taker']),V124_LOSS_FLOOR)
        self.assertEqual(len(self.api.created),2);self.assertEqual(self.e.capacity(),6)
    def test_exact_first_rung_and_amend_confirmation(self):
        t=self.open();link=t['stop_link'];self.quote('10.052')
        self.e.tick();self.assertTrue(t['v118_amend_pending']);self.assertEqual(D(t['confirmed_floor']),V124_LOSS_FLOOR)
        self.e.tick();self.assertEqual(D(t['confirmed_floor']),D('.30'));self.assertEqual(t['stop_link'],link)
        self.quote('10.30');t['stop_amend_at']=0;self.e.last_positive_amend=-1e9;self.tick()
        self.assertGreater(D(t['confirmed_floor']),D('2'))
        self.assertTrue(t['ladder_unbounded']);self.assertFalse(self.api.market_exits)
    def test_already_breached_on_first_reconciliation(self):
        self.signal();self.quote('9.85');self.e.tick()
        self.assertEqual(len(self.api.market_exits),1);self.assertFalse(self.api.stop_created)
        self.assertEqual(self.api.market_exits[0][0:2],('AUSDT','Sell'))
        self.tick(5);self.assertEqual(len(self.api.market_exits),1)
    def test_observed_fee_and_guard(self):
        self.signal();e=self.api.ex[0];e['execFee']=str(D(e['execQty'])*D(e['execPrice'])*D('.0011'))
        self.tick();t=self.e.s['trade']['AUSDT'];self.assertEqual(D(t['taker']),D('.0011'))
        self.assertTrue(t['risk_ready'])
        self.quote('10.052');self.tick();self.assertEqual(D(t['confirmed_floor']),V124_LOSS_FLOOR)
        self.quote('10.07');self.tick();self.assertEqual(D(t['confirmed_floor']),D('.30'))
    def test_six_slots_all_circles_and_no_filter(self):
        self.e.impulse_feed=Mock();self.e.impulse_feed.evaluate.side_effect=AssertionError()
        for i in range(7):
            self.signal(i+1,f'ALT{i}USDT',circles=i%3+1);self.tick()
        self.assertEqual(len(self.e.s['trade']),6);self.assertEqual(len(self.api.created),6)
        self.e.impulse_feed.evaluate.assert_not_called()
        self.assertIn('V12.4',self.e.command('/signals'))
        self.assertIn('6 слотов',self.e.command('/start'))
    def test_old_cohort_unchanged(self):
        self.e.hybrid_revision=123
        t=self.open()
        before={k:(v['qty'],v['price']) for k,v in t['grid_orders'].items()}
        self.assertTrue(before)
        self.e.hybrid_revision=124
        self.tick()
        self.assertTrue(t['grid_v123']);self.assertEqual(cycle_loss_floor(t),D('-20'))
        self.assertEqual({k:(t['grid_orders'][k]['qty'],t['grid_orders'][k]['price']) for k in before},before)
        self.assertFalse(t.get('fixed_v124'))
    def test_hard_stop_fill_closes_slot_and_records_version(self):
        t=self.open();link=t['stop_link'];qty=self.api.os[link]['qty']
        self.api.fill('AUSDT','Sell',qty,'9.93',link,False)
        self.e.tick();t['settle_since']=time.time()-9;self.tick(2)
        self.assertNotIn('AUSDT',self.e.s['trade'])
        self.assertTrue(self.e.s['closed'][-1]['fixed_v124'])
        self.assertTrue(self.e.s['closed'][-1]['hard_stop_exit'])
        self.assertIn('V12.4',self.e.command('/stats'))
    def test_initial_stop_confirmed_before_ladder(self):
        self.signal();self.quote('10.08');self.e.tick()
        t=self.e.s['trade']['AUSDT'];self.assertEqual(D(t['floor_goal']),0)
        self.assertEqual(len(self.api.stop_created),1)
        self.e.tick()
        self.assertEqual(D(t['confirmed_floor']),V124_LOSS_FLOOR)
        self.tick()
        self.assertGreaterEqual(D(t['confirmed_floor']),D('.30'))
    def test_absent_intent_recovery_in_new_version(self):
        self.api.fail_create=True
        self.signal()
        t=self.e.s['trade']['AUSDT']
        self.assertEqual(t['entry_state'],'intent')
        self.assertTrue(self.e.s.get('recovery'))
        self.assertFalse(self.e.s['enabled'])
        self.assertTrue(t['fixed_v124'])
    def test_observer_uses_same_ladder(self):
        t=self.open();watch=self.e.ladder_watch();self.assertEqual(watch[0].grid_scale,'1')
        self.quote('10.052')
        feed=Mock();feed.get.return_value={**self.api.quote,'_quote_age_ms':10,'_source_age_ms':10}
        observer=FastLadder(feed);observer.set_watch(watch);observer.scan()
        self.assertEqual(observer.get()['AUSDT'][1],D('.30'))

if __name__=='__main__':unittest.main()
