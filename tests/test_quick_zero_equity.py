import tempfile,time,unittest
from unittest.mock import Mock,patch
from decimal import Decimal as D
from engine import Engine
from state import Store
from strategy import Signal,cycle_loss_floor
from fast_ladder import FastLadder
from test_engine import Fake
from bybit import TransportError
class QuickEquityTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.store=Store(self.tmp.name,'fake')
        self.api=Fake();self.notes=[];self.eq='1300'
        self.api.klines=lambda *_:[['0','10','10','10','10','100','1000']]*20
        self.api.wallet=lambda:dict(equity=self.eq,account_equity=self.eq,equity_verified=True,wallet=self.eq,available=self.eq)
        self.build()
        self.e.command('/trade');self.tick(2);self.assertTrue(self.e.s['enabled'])
    def build(self):
        self.e=Engine(self.api,self.store,self.notes.append,hybrid_revision=124,auto_retry_all=True,quick_zero_mode=True)
        self.e.signal_source='bybit';self.e.source_ready=lambda _:True
        self.e.boot();self.e.set_live(True)
    def tearDown(self):self.store.close();self.tmp.cleanup()
    def tick(self,n=1):
        for _ in range(n):
            self.e.equity_last_check=-1e9;self.e.recovery_next=0;self.e.s['btc_guard_checked_at']=0
            self.e.ensure_recovery_requested();self.e.tick()
    def signal(self,n=1,side='Buy',s='ABCUSDT'):
        self.e.handle_bybit_signal(Signal(s,side,1,D('3'),time.time(),10**15+n,0,source='bybit',window_seconds=420,source_generation=1))
    def quote(self,price):
        p=D(price);self.api.quote.update(bid1Price=str(p),ask1Price=str(p+D('.001')),lastPrice=str(p))
    def settle(self,s='ABCUSDT'):
        self.tick()
        if s in self.e.s['trade']:
            self.e.s['trade'][s]['settle_since']=time.time()-10;self.tick(2)
    def test_red_long_immediate_market_no_negative_stop(self):
        self.signal();t=self.e.s['trade']['ABCUSDT'];self.assertEqual(cycle_loss_floor(t),D(0));self.tick()
        self.assertEqual(len(self.api.market_exits),1);self.assertEqual(self.api.market_exits[0][1],'Sell');self.assertNotIn('ABCUSDT',self.api.ps);self.assertFalse(self.api.stop_created)
        self.settle();self.assertNotIn('ABCUSDT',self.e.s['trade']);self.assertEqual(self.e.s['closed'][-1]['forced_exit_reason'],'quick_zero');self.assertTrue(any('QUICK EXIT' in n for n in self.notes))
        self.assertFalse(self.e.is_blacklisted('ABCUSDT')[0])
    def test_red_short_immediate_market(self):
        self.signal(side='Sell');self.tick();self.assertEqual(self.api.market_exits[0][1],'Buy');self.assertFalse(self.api.stop_created)
    def test_first_green_then_red_and_watchdog_hint(self):
        self.signal();self.quote('10.015');self.tick();t=self.e.s['trade']['ABCUSDT']
        self.assertEqual(t['stop_state'],'quick_watch');self.assertTrue(t['risk_ready']);self.assertFalse(self.api.market_exits);self.assertFalse(self.api.stop_created)
        self.quote('10');feed=Mock();feed.get.return_value={**self.api.quote,'_quote_age_ms':5,'_source_age_ms':5}
        watcher=FastLadder(feed);watcher.set_watch(self.e.ladder_watch());watcher.scan();self.assertIn('ABCUSDT',watcher.get())
        self.tick();self.assertEqual(len(self.api.market_exits),1)
    def test_positive_ladder_without_prior_negative_stop(self):
        self.signal();self.quote('10.06');self.tick(3);t=self.e.s['trade']['ABCUSDT'];self.assertTrue(t['v9_stop_confirmed'])
        self.assertGreaterEqual(D(t['confirmed_floor']),D('.10'));self.assertEqual(len(self.api.stop_created),1)
        self.assertGreater(D(self.api.stop_created[0][4]),D('10'));self.assertFalse(self.api.market_exits)
        old=t['stop_link'];self.quote('10.40');t['stop_amend_at']=0;self.e.last_positive_amend=-100;self.tick(4)
        self.assertGreater(D(t['confirmed_floor']),D('1.20'));self.assertEqual(t['stop_link'],old)
    def test_global_equity_latch_closes_owned_protected_position(self):
        self.signal();self.quote('10.06');self.tick(3);t=self.e.s['trade']['ABCUSDT'];self.assertTrue(t['risk_ready'])
        self.eq='50';self.tick();self.assertTrue(self.e.s['equity_stop']);self.assertFalse(self.e.s['enabled']);self.assertFalse(self.e.s['run_requested'])
        self.assertEqual(len(self.api.market_exits),1);self.assertNotIn('ABCUSDT',self.api.ps)
        self.settle();self.assertFalse(self.api.os);self.assertNotIn('ABCUSDT',self.e.s['trade']);self.assertEqual(self.e.s['closed'][-1]['forced_exit_reason'],'equity_stop')
        self.eq='1300';self.tick(3);self.assertFalse(self.e.s['enabled']);self.assertIn('/unlock_equity',self.e.command('/trade'))
        self.store.save();self.store.close();self.store=Store(self.tmp.name,'fake');self.build();self.tick(2);self.assertFalse(self.e.s['enabled'])
        self.assertIn('снят вручную',self.e.command('/unlock_equity'));self.assertFalse(self.e.s['enabled'])
        self.e.command('/trade');self.tick(2);self.assertTrue(self.e.s['enabled'])
    def test_equity_flattens_two_owned_directions(self):
        self.signal(1,'Buy','ABCUSDT');self.quote('10.06');self.tick(3)
        self.quote('10');self.signal(2,'Sell','DEFUSDT');self.quote('9.94');self.tick(3)
        self.assertEqual(set(self.api.ps),{'ABCUSDT','DEFUSDT'})
        self.eq='49.9';self.tick()
        self.assertEqual(len(self.api.market_exits),2);self.assertFalse(self.api.ps)
        self.assertEqual({(x[0],x[1]) for x in self.api.market_exits},{('ABCUSDT','Sell'),('DEFUSDT','Buy')})
        self.assertFalse(self.e.s['enabled']);self.assertTrue(self.e.s['equity_stop'])
    def test_pre_fill_ws_quote_replaced_with_rest(self):
        self.signal()
        self.api.management_ticker=lambda sym:{'bid1Price':'9','ask1Price':'9.001','lastPrice':'9','_source':'WS','_ws_ts':1}
        self.quote('10.015');self.tick()
        self.assertFalse(self.api.market_exits);self.assertEqual(self.e.s['trade']['ABCUSDT']['stop_state'],'quick_watch')
    def test_equity_check_before_entry(self):
        self.eq='49.99';self.signal();self.assertTrue(self.e.s['equity_stop']);self.assertEqual(len(self.api.created),0)
    def test_equity_invalid_no_fabricated_liquidation(self):
        self.api.wallet=lambda:{'equity':'0','equity_verified':False}
        self.tick();self.assertFalse(self.e.s.get('equity_stop'));self.assertFalse(self.e.s['enabled'])
    def test_no_temporary_blacklist_permanent_preserved(self):
        self.e.s['blacklist']={'ABCUSDT':time.time()+21600};self.e.s['permanent_blacklist']=['MAGMAUSDT']
        self.assertFalse(self.e.is_blacklisted('ABCUSDT')[0]);self.assertTrue(self.e.is_blacklisted('MAGMAUSDT')[0]);self.assertEqual(self.e.blacklist_add('ABCUSDT'),0)
        self.assertIn('отключён',self.e.command('/blacklist'))
    def test_unknown_forced_exit_does_not_duplicate(self):
        self.signal();calls=[]
        def fail(*args):calls.append(args);raise TransportError('timeout')
        self.api.market_exit=fail;self.tick();self.tick(4)
        self.assertEqual(len(calls),1);self.assertIn('ABCUSDT',self.api.ps);self.assertFalse(self.e.s['enabled'])
    def test_equity_stop_foreign_position_not_touched(self):
        self.api.ps['OTHERUSDT']=dict(symbol='OTHERUSDT',side='Buy',size='1',positionIdx=0,leverage='5')
        self.eq='49';self.tick(3);self.assertTrue(self.e.s['equity_stop']);self.assertTrue('OTHERUSDT' in self.api.ps);self.assertFalse(self.api.market_exits)
if __name__=='__main__':unittest.main()
