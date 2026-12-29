import unittest,tempfile,time
from unittest.mock import Mock,patch
from decimal import Decimal as D
from engine import Engine
from fast_ladder import FastLadder,SweepClock,Watch,OBS_INTERVAL,FAST_SWEEP_INTERVAL
from strategy import cycle_loss_floor,exit_net,STOP_SLIP
from state import Store
from test_engine import Fake
from pathlib import Path

class ObserverTests(unittest.TestCase):
    def setUp(self):self.t=100.;self.feed=Mock();self.observer=FastLadder(self.feed,lambda:self.t);self.watch=Watch('AUSDT','base','Buy','20','-200.11','.00055','.001','0','-6');self.observer.set_watch([self.watch]);self.feed.get.return_value=dict(bid1Price='10.08',ask1Price='10.081',lastPrice='10.08',_quote_age_ms=100,_source_age_ms=100)
    def test_hints_only_for_new_step(self):self.observer.scan();self.assertGreater(self.observer.get()['AUSDT'][1],D('.35'));self.feed.get.return_value.update(bid1Price='10',ask1Price='10.001',lastPrice='10');self.observer.scan();self.assertFalse(self.observer.get())
    def test_stale_dropped_and_snapshot_reset(self):self.observer.scan();self.t+=.26;self.assertFalse(self.observer.get());self.observer.scan();self.observer.set_watch(());self.assertFalse(self.observer.get())
    def test_old_quote_does_not_wake(self):self.feed.get.return_value['_quote_age_ms']=501;self.observer.scan();self.assertFalse(self.observer.get());self.feed.get.return_value['_quote_age_ms']=0;self.feed.get.return_value['_source_age_ms']=501;self.observer.scan();self.assertFalse(self.observer.get())
    def test_pending_hint_can_confirm_even_after_retracement(self):
        self.observer.set_watch([Watch('AUSDT','base','Buy','20','-200.11','.00055','.001','.35','-6',True)]);self.feed.get.return_value.update(bid1Price='10',ask1Price='10.001',lastPrice='10');self.observer.scan();self.assertIn('AUSDT',self.observer.get())
    @__import__('unittest').mock.patch.multiple('fast_ladder',FAST_SWEEP_INTERVAL=.5,FULL_SWEEP_INTERVAL=1.)
    def test_rate_scheduler_no_extra_if_idle_and_capped(self):
        c=SweepClock();self.assertEqual(c.due(0,[]),'full');c.finished('full',0);self.assertIsNone(c.due(.1,[]));self.assertEqual(c.due(.1,['A']),'fast');c.finished('fast',.1);self.assertIsNone(c.due(.2,['A']));self.assertEqual(c.due(.6,['A']),'fast');c.finished('fast',.6);self.assertEqual(c.due(1,['A']),'full');self.assertEqual(OBS_INTERVAL,.1);import fast_ladder as _fl;self.assertEqual(_fl.FAST_SWEEP_INTERVAL,.5)
    def test_rate_scheduler_urgent_and_backoff(self):c=SweepClock();c.finished('full',10);c.urgent(10.1);self.assertEqual(c.due(10.1,[]),'full');c.failed(10.1);self.assertIsNone(c.due(11,['A']));self.assertEqual(c.due(12.1,[]),'full')

class Engine118(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.store=Store(self.tmp.name,'demo');self.api=Fake();self.notes=[];self.e=Engine(self.api,self.store,self.notes.append,hybrid_revision=118);self.e.boot();self.e.set_live(True);self.e.s['enabled']=True
    def tearDown(self):self.store.close();self.tmp.cleanup()
    def signal(self,n=1,s='BELUSDT',side='Buy',dots=1):
        dot,act=('🟢','up') if side=='Buy' else ('🔴','down');self.e.handle_message(n,time.time(),dot*dots+f' {s} {act} to 8.5%')
    def open(self,side='Buy',symbol='BELUSDT',msg=1):self.signal(msg,symbol,side,3);self.e.tick();self.e.tick();return self.e.s['trade'][symbol]
    def price(self,bid,ask=None):self.api.quote.update(bid1Price=str(bid),ask1Price=str(ask if ask is not None else D(str(bid))+D('.001')),lastPrice=str(bid))
    def test_stop_minus_six_long_short_no_timer_and_broad_signals(self):
        for n,s,side in [(1,'BELUSDT','Buy'),(2,'AAAUSDT','Sell')]:
            t=self.open(side,s,n);self.assertTrue(t['fixed_v118']);self.assertEqual(cycle_loss_floor(t),D('-6'));self.assertEqual(D(t['confirmed_floor']),D('-6'));self.assertFalse(self.e.is_negative_timer(t));self.assertIsNone(t['avg_link']);self.assertEqual(t['circles'],3);o=self.api.os[t['stop_link']];self.assertTrue(self.e.v115_order_matches(o,side));raw=D(o['triggerPrice'])*(1-STOP_SLIP if side=='Buy' else 1+STOP_SLIP);self.assertGreaterEqual(exit_net(D(t['last_q']),side,D(t['cash']),raw,D(t['taker'])),D('-6'))
    def test_amend_ack_is_not_confirmation_and_no_repeat(self):
        t=self.open();link=t['stop_link'];old=self.api.os[link]['triggerPrice'];self.price('10.04');orig=self.api.amend_stop;calls=[]
        def ack(s,l,q,p):calls.append((s,l,q,p));return {'orderId':'exchange-'+l}
        self.api.amend_stop=ack;self.e.tick();self.assertEqual(len(calls),1);self.assertEqual(D(t['confirmed_floor']),D('-6'));self.assertTrue(t['v118_amend_pending']);self.assertEqual(self.api.os[link]['triggerPrice'],old)
        self.price('10.10');self.e.last_positive_amend=-1e9;t['stop_amend_at']=0
        for _ in range(4):self.e.tick()
        self.assertEqual(len(calls),1);self.assertTrue(t['v118_amend_pending']);self.assertEqual(D(t['confirmed_floor']),D('-6'))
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
    def test_older_v117_unchanged_on_restart_and_own_new_cohort(self):
        self.e.hybrid_revision=117;old=self.open('Buy','AUSDT',1);link=old['stop_link'];self.e.hybrid_revision=118;new=self.open('Buy','BUSDT',2);self.store.save();self.store.close();self.store=Store(self.tmp.name,'demo');self.e=Engine(self.api,self.store,self.notes.append,hybrid_revision=118);self.e.boot();self.e.set_live(True);self.e.tick();self.e.tick();self.assertEqual(D(self.e.s['trade']['AUSDT']['loss_floor']),D('-1.20'));self.assertEqual(self.e.s['trade']['AUSDT']['stop_link'],link);self.assertEqual(D(self.e.s['trade']['BUSDT']['loss_floor']),D('-6'))
    def test_missing_ws_fallback_normal_declines_no_new_filter(self):self.e.impulse_feed=Mock();self.e.impulse_feed.evaluate.side_effect=AssertionError();self.open();self.e.impulse_feed.evaluate.assert_not_called();self.assertTrue(self.e.ladder_watch());self.price('10.04');self.e.tick();self.e.tick();self.assertGreater(D(self.e.s['trade']['BELUSDT']['confirmed_floor']),D(0))
    def test_app_and_docker(self):self.assertIn('hybrid_revision=124',Path('app.py').read_text());self.assertIn('observer.start()',Path('app.py').read_text());self.assertIn('fast_ladder.py',Path('Dockerfile').read_text());self.assertIn('V11.8',self.e.command('/start'));self.assertIn('−6,00',self.e.command('/signals'))
if __name__=='__main__':unittest.main()
