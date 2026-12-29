import unittest,tempfile,time
from unittest.mock import Mock,patch
from decimal import Decimal as D
from engine import Engine
from fast_ladder import FastLadder,SweepClock,Watch,OBS_INTERVAL,FAST_SWEEP_INTERVAL
from strategy import cycle_loss_floor,exit_net,STOP_SLIP
from state import Store
from test_engine import Fake
from pathlib import Path

class Engine119(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.store=Store(self.tmp.name,'demo');self.api=Fake();self.notes=[];self.e=Engine(self.api,self.store,self.notes.append,hybrid_revision=119);self.e.boot();self.e.set_live(True);self.e.s['enabled']=True
    def tearDown(self):self.store.close();self.tmp.cleanup()
    def signal(self,n=1,s='BELUSDT',side='Buy',dots=1):
        dot,act=('🟢','up') if side=='Buy' else ('🔴','down');self.e.handle_message(n,time.time(),dot*dots+f' {s} {act} to 8.5%')
    def open(self,side='Buy',symbol='BELUSDT',msg=1):self.signal(msg,symbol,side,3);self.e.tick();self.e.tick();return self.e.s['trade'][symbol]
    def price(self,bid,ask=None):self.api.quote.update(bid1Price=str(bid),ask1Price=str(ask if ask is not None else D(str(bid))+D('.001')),lastPrice=str(bid))
    def test_stop_minus_one_thirty_long_short_no_timer_and_broad_signals(self):
        for n,s,side in [(1,'BELUSDT','Buy'),(2,'AAAUSDT','Sell')]:
            t=self.open(side,s,n);self.assertTrue(t['fixed_v119']);self.assertEqual(cycle_loss_floor(t),D('-1.30'));self.assertEqual(D(t['confirmed_floor']),D('-1.30'));self.assertFalse(self.e.is_negative_timer(t));self.assertIsNone(t['avg_link']);self.assertEqual(t['circles'],3);o=self.api.os[t['stop_link']];self.assertTrue(self.e.v115_order_matches(o,side));raw=D(o['triggerPrice'])*(1-STOP_SLIP if side=='Buy' else 1+STOP_SLIP);self.assertGreaterEqual(exit_net(D(t['last_q']),side,D(t['cash']),raw,D(t['taker'])),D('-1.30'))
    def test_amend_ack_is_not_confirmation_and_no_repeat(self):
        t=self.open();link=t['stop_link'];old=self.api.os[link]['triggerPrice'];self.price('10.04');orig=self.api.amend_stop;calls=[]
        def ack(s,l,q,p):calls.append((s,l,q,p));return {'orderId':'exchange-'+l}
        self.api.amend_stop=ack;self.e.tick();self.assertEqual(len(calls),1);self.assertEqual(D(t['confirmed_floor']),D('-1.30'));self.assertTrue(t['v118_amend_pending']);self.assertEqual(self.api.os[link]['triggerPrice'],old)
        self.price('10.10');self.e.last_positive_amend=-1e9;t['stop_amend_at']=0
        for _ in range(4):self.e.tick()
        self.assertEqual(len(calls),1);self.assertTrue(t['v118_amend_pending']);self.assertEqual(D(t['confirmed_floor']),D('-1.30'))
        s,l,q,p=calls[0];orig(s,l,q,p);self.e.tick();self.assertGreater(D(t['confirmed_floor']),D('0'));self.assertEqual(len(calls),2);self.assertTrue(t['v118_amend_pending']);s,l,q,p=calls[-1];orig(s,l,q,p);self.e.tick();self.assertFalse(t.get('v118_amend_pending'));self.assertGreater(D(t['confirmed_floor']),D('.35'));self.assertEqual(t['stop_link'],link);self.assertFalse(self.api.market_exits)
    def test_unknown_transport_amend_no_retry_and_old_stop_live(self):
        t=self.open();link=t['stop_link'];old=self.api.os[link]['triggerPrice'];self.api.amend_stop=Mock(side_effect=OSError('timeout'));self.price('10.04');self.e.tick();t['stop_amend_at']=0;self.e.last_positive_amend=-1e9;self.e.tick();self.api.amend_stop.assert_called_once();self.assertEqual(self.api.os[link]['triggerPrice'],old);self.assertTrue(t['risk_ready']);self.assertTrue(t['v118_amend_pending'])
    def test_normal_and_fast_targeted_tick_does_not_manage_unrelated(self):
        a=self.open('Buy','AUSDT',1);b=self.open('Buy','BUSDT',2);self.price('10.04');self.e.last_positive_amend=-1e9;self.e.manage=Mock(wraps=self.e.manage);self.e.tick(priority=['AUSDT'],fast_only=True);self.assertEqual(self.e.manage.call_count,1);self.assertEqual(self.e.manage.call_args.args[0]['symbol'],'AUSDT');self.e.manage.reset_mock();self.e.tick();self.assertEqual(self.e.manage.call_count,2)
    def test_recovery_blocks_fast_tick(self):self.open();self.e.s['recovery']={'auto':True};self.e.refresh=Mock();self.e.tick(priority=['BELUSDT'],fast_only=True);self.e.refresh.assert_not_called();self.assertFalse(self.e.ladder_watch())
    def test_global_amend_budget(self):
        a=self.open('Buy','AUSDT',1);b=self.open('Buy','BUSDT',2);self.price('10.08');self.e.last_positive_amend=-1e9
        with patch('engine.time.monotonic',return_value=100):self.e.tick()
        self.assertEqual(len(self.api.stop_amends),1)
        with patch('engine.time.monotonic',return_value=100.26):self.e.tick()
        self.assertEqual(len(self.api.stop_amends),2)
    def test_older_v118_unchanged_on_restart_and_own_new_cohort(self):
        self.e.hybrid_revision=118;old=self.open('Buy','AUSDT',1);link=old['stop_link'];self.e.hybrid_revision=119;new=self.open('Buy','BUSDT',2);self.store.save();self.store.close();self.store=Store(self.tmp.name,'demo');self.e=Engine(self.api,self.store,self.notes.append,hybrid_revision=119);self.e.boot();self.e.set_live(True);self.e.tick();self.e.tick();self.assertEqual(D(self.e.s['trade']['AUSDT']['loss_floor']),D('-6.00'));self.assertEqual(self.e.s['trade']['AUSDT']['stop_link'],link);self.assertEqual(D(self.e.s['trade']['BUSDT']['loss_floor']),D('-1.30'))
    def test_missing_ws_fallback_normal_declines_no_new_filter(self):self.e.impulse_feed=Mock();self.e.impulse_feed.evaluate.side_effect=AssertionError();self.open();self.e.impulse_feed.evaluate.assert_not_called();self.assertTrue(self.e.ladder_watch());self.price('10.04');self.e.tick();self.e.tick();self.assertGreater(D(self.e.s['trade']['BELUSDT']['confirmed_floor']),D(0))
    def test_app_and_docker(self):self.assertIn('hybrid_revision=123',Path('app.py').read_text());self.assertIn('observer.start()',Path('app.py').read_text());self.assertIn('fast_ladder.py',Path('Dockerfile').read_text());self.assertIn('V11.9',self.e.command('/start'));self.assertIn('−1,30',self.e.command('/signals'))
if __name__=='__main__':unittest.main()
