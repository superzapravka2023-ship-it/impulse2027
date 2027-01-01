import unittest,tempfile,time
from unittest.mock import patch,Mock
from decimal import Decimal as D
from engine import Engine
from state import Store
from test_engine import Fake
from strategy import cycle_loss_floor,V124_LOSS_FLOOR,exit_net,STOP_SLIP
from fast_ladder import FastLadder

class MomentumNoStopTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.store=Store(self.tmp.name,'demo')
        self.api=Fake();self.notes=[]
        self.e=Engine(self.api,self.store,self.notes.append,hybrid_revision=124,momentum_no_stop=True)
        self.e.boot();self.e.set_live(True);self.e.s['enabled']=True
    def tearDown(self):
        self.store.close();self.tmp.cleanup()
    def signal(self,n=1,sym='AUSDT',side='Buy'):
        self.e.handle_message(n,time.time(),('🟢' if side=='Buy' else '🔴')+' '+sym+' '+('up' if side=='Buy' else 'down')+' to 3.5%')
        self.e.tick()
        t=self.e.s['trade'][sym];t['entry_confirmed_at']=time.time()-5
        self.e.tick();return t
    def quote(self,bid,ask=None):
        self.api.quote.update(bid1Price=str(bid),ask1Price=str(ask or D(str(bid))+D('.001')),lastPrice=str(bid))
    def test_long_short_no_initial_stop_multiple_slots(self):
        for n,sym,side in [(1,'AUSDT','Buy'),(2,'BUSDT','Sell')]:
            t=self.signal(n,sym,side)
            self.assertEqual(t['side'],side);self.assertTrue(t['momentum_no_stop'])
            self.assertIsNone(t['loss_floor']);self.assertIsNone(cycle_loss_floor(t));self.assertTrue(t['risk_ready'])
            self.assertEqual(t['stop_state'],'ladder_wait');self.assertFalse(t['stop_link'])
        self.assertEqual([x[1] for x in self.api.created],['Buy','Sell'])
        self.assertEqual(self.api.stop_created,[])
        self.assertTrue(self.e.recovery_verified())
    @patch('engine.STALL_ENABLED', True)
    def test_adverse_price_does_not_close_even_with_stall_enabled(self):
        t=self.signal();self.quote('8');t['entry_confirmed_at']=time.time()-180
        for _ in range(4):self.e.tick()
        self.assertFalse(self.api.stop_created);self.assertFalse(self.api.market_exits)
        self.assertTrue(t['risk_ready']);self.assertEqual(t['stop_state'],'ladder_wait')
    def test_ladder_long(self):
        t=self.signal();self.quote('10.06')
        self.assertTrue(self.e.ladder_watch())
        self.e.tick();self.e.tick()
        self.assertTrue(t['v9_stop_confirmed']);self.assertGreaterEqual(D(t['confirmed_floor']),D('.25'))
        self.assertTrue(self.e.recovery_verified())
        link=t['stop_link'];stop=self.api.os[link]
        self.assertEqual(stop['side'],'Sell');self.assertTrue(stop['reduceOnly'])
        self.quote('10.30');t['stop_amend_at']=0;self.e.last_positive_amend=-1e9
        self.e.tick();self.e.tick()
        self.assertGreater(D(t['confirmed_floor']),D('1'));self.assertEqual(t['stop_link'],link)
    def test_short_positive_ladder(self):
        t=self.signal(side='Sell');self.quote('9.94','9.941');self.e.tick();self.e.tick()
        self.assertTrue(t['v9_stop_confirmed']);self.assertGreaterEqual(D(t['confirmed_floor']),D('.25'))
        self.assertEqual(self.api.os[t['stop_link']]['side'],'Buy')
    def test_stale_rung_does_not_close_at_loss(self):
        t=self.signal();t['floor_goal']='.25';self.quote('9.90')
        self.e.tick();self.assertEqual(D(t['floor_goal']),0)
        self.assertFalse(self.api.market_exits);self.assertFalse(self.api.stop_created)
    def test_legacy_trade_retains_floor(self):
        self.e.momentum_no_stop=False
        t=self.signal();self.e.tick()
        self.assertEqual(cycle_loss_floor(t),V124_LOSS_FLOOR);self.assertEqual(t['side'],'Sell')
        link=t['stop_link'];self.assertTrue(link)
        self.e.momentum_no_stop=True;self.e.tick()
        self.assertEqual(t['stop_link'],link);self.assertEqual(cycle_loss_floor(t),V124_LOSS_FLOOR)
    def test_reboot_no_stop_reconciles(self):
        t=self.signal();self.e=Engine(self.api,self.store,self.notes.append,hybrid_revision=124,momentum_no_stop=True)
        self.e.boot();self.e.set_live(True);self.e.tick();self.assertTrue(self.e.recovery_verified())
        self.assertFalse(self.api.stop_created)
    def test_recovery_rejects_foreign_order(self):
        t=self.signal();self.api.os['foreign']=dict(symbol='AUSDT',orderLinkId='foreign')
        self.assertFalse(self.e.recovery_verified())
    def test_first_rung_unknown_ack_does_not_duplicate(self):
        t=self.signal();self.quote('10.06')
        original=self.api.protective_stop
        def ambiguous(*args):
            original(*args)
            raise TimeoutError('ACK lost')
        self.api.protective_stop=ambiguous
        self.e.tick();self.e.tick()
        self.assertEqual(len(self.api.stop_created),1)
        self.assertTrue(t['v9_stop_confirmed'])
    def test_profit_fill_and_no_hard_stop_statistic(self):
        t=self.signal();self.quote('10.06');self.e.tick();self.e.tick()
        l=t['stop_link'];q=self.api.os[l]['qty']
        self.api.fill('AUSDT','Sell',q,'10.055',l,False)
        self.e.tick();t['settle_since']=time.time()-10;self.e.tick()
        self.assertNotIn('AUSDT',self.e.s['trade'])
        r=self.e.s['closed'][-1];self.assertIsNone(r['loss_floor']);self.assertTrue(r['momentum_no_stop'])
        self.assertFalse(r['hard_stop_exit']);self.assertGreater(D(r['pnl']),0)
        self.assertIn('V12.4-MOM',self.e.command('/stats'))
    def test_status_no_wrong_loss_label(self):
        t=self.signal();self.assertIn('MOMENTUM',self.e.fixed124_text());self.assertIn('Без фиксированного',self.e.position_protection_text(t));self.assertIn('без фиксированного стопа',self.e.command('/balance'))
if __name__=='__main__':unittest.main()
