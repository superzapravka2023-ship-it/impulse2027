import unittest,tempfile,time
from unittest.mock import patch
from engine import Engine
from state import Store
from strategy import *
from test_engine import Fake

class Fixed115(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.store=Store(self.tmp.name,'demo')
        self.api=Fake();self.notes=[];self.clock=1000.
        self.p=patch('engine.time.monotonic',side_effect=lambda:self.clock);self.p.start()
        self.e=Engine(self.api,self.store,self.notes.append)
        self.e.boot();self.e.set_live(True);self.e.s['enabled']=True
    def tearDown(self):
        self.p.stop();self.store.close();self.tmp.cleanup()
    def tick(self,delta=1):
        self.clock+=delta;self.e.tick()
    def price(self,bid,ask=None):
        self.api.quote.update(bid1Price=str(bid),ask1Price=str(ask if ask is not None else D(str(bid))+D('.001')),lastPrice=str(bid))
    def open(self,side='Buy',sym='BELUSDT',msg=1):
        c,w=('🟢','up') if side=='Buy' else ('🔴','down')
        self.e.handle_message(msg,time.time(),f'{c} {sym} {w} to 3.5%')
        self.tick();self.tick()
        return self.e.s['trade'][sym]
    def restart(self):
        self.store.save();self.store.close();self.store=Store(self.tmp.name,'demo')
        self.e=Engine(self.api,self.store,self.notes.append);self.e.boot();self.e.set_live(True)
    def settle(self,t):
        self.tick();self.tick();t['settle_since']=time.time()-10;self.tick()
    def test_long_and_short_exact_net_target_and_no_avg(self):
        for side,sym,msg in [('Buy','BELUSDT',1),('Sell','ABCUSDT',2)]:
            t=self.open(side,sym,msg);o=self.api.os[t['stop_link']]
            self.assertTrue(self.e.is_v115(t));self.assertFalse(self.e.is_hybrid(t))
            self.assertFalse(self.e.is_negative_timer(t));self.assertFalse(t.get('timer_only'))
            self.assertTrue(t['risk_ready']);self.assertEqual(D(t['confirmed_floor']),D('-2.40'))
            q=D(self.api.ps[sym]['size']);self.assertEqual(q,D(o['qty']))
            self.assertGreater(q*D('10'),D('199.95'));self.assertLessEqual(q*D('10'),D('200'))
            self.assertTrue(self.e.v115_order_matches(o,side));self.assertTrue(o['reduceOnly']);self.assertTrue(o['closeOnTrigger'])
            tprice=D(o['triggerPrice']);fill=tprice*(1-STOP_SLIP if side=='Buy' else 1+STOP_SLIP)
            net=exit_net(q,side,D(t['cash']),fill,D(t['taker']))
            self.assertGreaterEqual(net,D('-2.40'))
            self.assertLess(net,D('-2.37'))
            self.assertIsNone(t['avg_link']);self.assertEqual(t['avg_state'],'disabled')
            self.assertEqual(len(t['links']),2)
    def test_no_time_stop_even_after_long_loss(self):
        t=self.open();s=t['stop_link'];self.price('9.94')
        for _ in range(30):self.tick(60)
        self.assertFalse(self.api.market_exits);self.assertFalse(self.e.timer_due(t))
        self.assertIsNone(self.e.timer_deadline(t));self.assertNotIn('negative_since',t)
        self.assertEqual(t['stop_link'],s);self.assertTrue(t['risk_ready'])
        self.assertEqual(len(self.api.created),1)
    def test_no_average_even_if_old_avg_state_none(self):
        t=self.open();t['avg_state']='none'
        self.e.place_average(t,D('10'),D('10.001'));self.tick()
        self.assertEqual(len(self.api.created),1);self.assertIsNone(t['avg_link'])
    def test_infinite_ladder_same_protective_link(self):
        t=self.open();s=t['stop_link']
        self.price('10.037');self.tick();self.tick()
        self.assertEqual(D(t['confirmed_floor']),D('.35'));self.assertEqual(t['stop_link'],s)
        # Direct high quote shows uncapped ladder, and no terminal TP.
        self.price('11.00');t['stop_amend_at']=0;self.tick();self.tick()
        self.assertGreater(D(t['confirmed_floor']),D('10'));self.assertFalse(t['tp_links'])
        old=D(self.api.os[s]['triggerPrice']);self.price('10.8');self.tick()
        self.assertGreaterEqual(D(self.api.os[s]['triggerPrice']),old)
        self.assertEqual(len(self.api.stop_created),1);self.assertEqual(len(self.api.created),1)
    def test_short_ladder(self):
        t=self.open('Sell');s=t['stop_link'];self.price('9.963','9.964')
        self.tick();self.tick();self.assertEqual(D(t['confirmed_floor']),D('.35'))
        self.price('9.0','9.001');t['stop_amend_at']=0;self.tick();self.tick()
        self.assertGreater(D(t['confirmed_floor']),D('10'));self.assertEqual(t['stop_link'],s)
    def test_restart_preserves_stop_and_statistics(self):
        t=self.open();s=t['stop_link'];floor=t['loss_floor']
        self.restart();self.tick();self.tick();t=self.e.s['trade']['BELUSDT']
        self.assertEqual(t['loss_floor'],floor);self.assertEqual(t['stop_link'],s);self.assertTrue(t['risk_ready'])
        self.assertTrue(self.e.recovery_verified());self.assertEqual(len(self.api.stop_created),1)
        self.assertFalse(t.get('loss_migration_pending'))
        self.assertIn('−2,40',self.e.command('/stats'))
    def test_wrong_order_type_cannot_confirm_or_resume(self):
        t=self.open();s=t['stop_link'];self.api.os[s]['orderType']='Limit'
        self.tick()
        self.assertFalse(t['risk_ready']);self.assertFalse(self.e.recovery_verified())
        self.assertEqual(len(self.api.stop_created),1)
    def test_wrong_trigger_reference_cannot_confirm(self):
        t=self.open();s=t['stop_link'];self.api.os[s]['triggerBy']='MarkPrice'
        self.tick();self.assertFalse(t['risk_ready'])
    def test_new_entry_blocks_before_prior_stop_confirmed(self):
        self.e.handle_message(1,time.time(),'🟢 BELUSDT up to 3.5%');self.tick()
        t=self.e.s['trade']['BELUSDT'];self.assertFalse(t['risk_ready'])
        self.e.handle_message(2,time.time(),'🟢 ABCUSDT up to 3.5%')
        self.assertEqual(len(self.api.created),1)
        self.tick();self.assertTrue(t['risk_ready'])
        self.e.handle_message(3,time.time(),'🟢 XYZUSDT up to 3.5%')
        self.assertEqual(len(self.api.created),2)
    def test_stop_fill_records_v115_and_real_stop_message(self):
        t=self.open();s=t['stop_link'];q=self.api.ps['BELUSDT']['size']
        self.api.fill('BELUSDT','Sell',q,'9.88',s,False);self.settle(t)
        r=self.e.s['closed'][0]
        self.assertTrue(r['fixed_v115']);self.assertFalse(r['time_exit']);self.assertFalse(r['averaged'])
        self.assertTrue(r['hard_stop_exit']);self.assertEqual(D(r['loss_floor']),D('-2.40'))
        self.assertTrue(any('STOP-LOSS' in n and 'V11.5' in n for n in self.notes))
    def test_partial_stop_closes_only_remainder(self):
        t=self.open();s=t['stop_link'];q=D(self.api.ps['BELUSDT']['size'])
        self.api.fill('BELUSDT','Sell',str(q/2),'9.88',s,False)
        self.api.hist[s]['orderStatus']='PartiallyFilledCanceled'
        self.price('9.88');self.tick();self.tick()
        self.assertEqual(len(self.api.market_exits),1)
        self.assertEqual(D(self.api.market_exits[0][2]),q/2);self.assertFalse(self.api.ps)
        self.settle(t);self.assertTrue(self.e.s['closed'][0]['hard_stop_exit'])
    def test_old_v114_preserved(self):
        self.e.hybrid_revision=114;t=self.open();s=t['stop_link'];a=t['avg_link']
        self.assertIsNotNone(a);self.assertTrue(self.e.is_v114(t))
        self.restart();self.tick();self.tick();t=self.e.s['trade']['BELUSDT']
        self.assertTrue(self.e.is_v114(t));self.assertEqual(D(t['loss_floor']),D('-20'));self.assertEqual(t['timer_seconds'],120)
        self.assertEqual(t['stop_link'],s);self.assertEqual(t['avg_link'],a)
        t2=self.open('Buy','ABCUSDT',2)
        self.assertTrue(self.e.is_v115(t2));self.assertIsNone(t2['avg_link'])
    def test_manual_pause_preserves_stop(self):
        t=self.open();s=t['stop_link']
        self.e.command('/pause');self.tick()
        self.assertIn(s,self.api.os);self.assertFalse(self.e.s['enabled'])
        self.restart();self.tick()
        self.assertFalse(self.e.s['enabled']);self.assertIn(s,self.api.os)
    def test_first_stop_already_crossed_market_reduce_exit(self):
        self.e.handle_message(1,time.time(),'🟢 BELUSDT up to 3.5%')
        self.price('9.80')
        self.tick();self.tick()
        self.assertEqual(len(self.api.stop_created),0);self.assertEqual(len(self.api.market_exits),1)
        self.assertFalse(self.api.ps)
    def test_fixed_floor_validation(self):
        self.assertEqual(cycle_loss_floor({'fixed_v115':True,'loss_floor':'-2.40'}),D('-2.40'))
        with self.assertRaises(ValueError):cycle_loss_floor({'fixed_v115':True,'loss_floor':'-20'})
        with self.assertRaises(ValueError):cycle_loss_floor({'loss_floor':'-2.40'})
if __name__=='__main__':unittest.main()
