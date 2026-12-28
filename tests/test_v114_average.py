import unittest,tempfile,time
from unittest.mock import patch
from strategy import *
from engine import Engine
from state import Store
from test_engine import Fake
from bybit import ApiError,TransportError

class Average114(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.store=Store(self.tmp.name,'demo')
        self.api=Fake();self.notes=[];self.clock=1000.
        self.p=patch('engine.time.monotonic',side_effect=lambda:self.clock);self.p.start()
        self.e=Engine(self.api,self.store,self.notes.append,hybrid_revision=114)
        self.e.boot();self.e.set_live(True);self.e.s['enabled']=True
    def tearDown(self):
        self.p.stop();self.store.close();self.tmp.cleanup()
    def tick(self,delta=1):
        self.clock+=delta;self.e.tick()
    def elapse(self,sec):
        while sec>0:
            step=min(10,sec);self.tick(step);sec-=step
    def price(self,bid,ask=None):
        self.api.quote.update(bid1Price=str(bid),ask1Price=str(ask if ask is not None else D(str(bid))+D('.001')),lastPrice=str(bid))
    def open(self,side='Buy',sym='BELUSDT',msg=1):
        c,w=('🟢','up') if side=='Buy' else ('🔴','down')
        self.e.handle_message(msg,time.time(),f'{c} {sym} {w} to 3.5%')
        self.tick();self.tick()
        return self.e.s['trade'][sym]
    def avg_fill(self,t,qty=None):
        lid=t['avg_link'];order=self.api.os[lid].copy()
        qty=qty or order['qty']
        self.api.fill(t['symbol'],t['side'],qty,order['price'],lid,True)
        return order
    def restart(self):
        self.store.save();self.store.close();self.store=Store(self.tmp.name,'demo')
        self.e=Engine(self.api,self.store,self.notes.append,hybrid_revision=114);self.e.boot();self.e.set_live(True)
    def settle(self,t):
        self.tick();self.tick();t['settle_since']=time.time()-10;self.tick()
    def test_exact_one_average_long_and_short_after_insurance(self):
        for side,sym,msg in [('Buy','BELUSDT',1),('Sell','ABCUSDT',2)]:
            t=self.open(side,sym,msg)
            self.assertTrue(self.e.is_v114(t));self.assertEqual(t['timer_seconds'],120)
            self.assertTrue(t['risk_ready']);self.assertEqual(t['confirmed_floor'],'-20')
            a=self.api.os[t['avg_link']]
            self.assertEqual(D(a['price']),D('9.85') if side=='Buy' else D('10.15'))
            self.assertGreater(D(a['qty'])*D(a['price']),D('199.98'))
            self.assertLessEqual(D(a['qty'])*D(a['price']),D('200'))
            self.assertFalse(a['reduceOnly']);self.assertEqual(a['side'],side)
            self.assertEqual(D(self.api.os[t['stop_link']]['qty']),D(self.api.ps[sym]['size']))
            self.assertEqual(t['links'].count(t['avg_link']),1)
            self.tick();self.assertEqual(t['links'].count(t['avg_link']),1)
    def test_full_add_resizes_same_stop_no_timer_reset(self):
        t=self.open();orig=t['negative_since'];stop=t['stop_link'];avg=t['avg_link']
        self.elapse(40);self.price('9.85');self.avg_fill(t);self.tick();self.tick()
        q=D(self.api.ps['BELUSDT']['size'])
        self.assertEqual(t['negative_since'],orig);self.assertEqual(t['avg_state'],'filled')
        self.assertGreater(q,D('39'))
        self.assertEqual(t['stop_link'],stop);self.assertEqual(D(self.api.os[stop]['qty']),q)
        self.assertEqual(t['confirmed_floor'],'-20');self.assertTrue(t['risk_ready'])
        self.assertEqual(D(t['protected_qty']),q)
        self.assertEqual(len([a for a in self.api.created if a[3]==avg]),1)
        # Existing confirmed full-size trigger has at least the requested floor.
        trigger=D(self.api.os[stop]['triggerPrice'])
        self.assertGreaterEqual(exit_net(q,'Buy',D(t['cash']),trigger*(1-STOP_SLIP),D(t['taker'])),D('-20'))
        remain=119-(self.clock-orig);self.elapse(remain)
        self.assertFalse(self.api.market_exits);self.tick()
        self.assertEqual(len(self.api.market_exits),1);self.assertIn(stop,self.api.os)
        self.assertEqual(D(self.api.market_exits[0][2]),q)
    def test_short_full_add_resizes(self):
        t=self.open('Sell');stop=t['stop_link'];orig=t['negative_since']
        self.price('10.149','10.150');self.avg_fill(t);self.tick();self.tick()
        q=D(self.api.ps['BELUSDT']['size']);self.assertEqual(t['negative_since'],orig)
        self.assertEqual(D(self.api.os[stop]['qty']),q)
        trigger=D(self.api.os[stop]['triggerPrice'])
        self.assertGreaterEqual(exit_net(q,'Sell',D(t['cash']),trigger*(1+STOP_SLIP),D(t['taker'])),D('-20'))
    def test_timer_cancel_resting_add_before_market(self):
        t=self.open();a=t['avg_link'];s=t['stop_link'];orig=t['negative_since']
        self.elapse(119-(self.clock-orig));self.assertIn(a,self.api.os)
        self.tick();self.assertNotIn(a,self.api.os);self.assertFalse(self.api.market_exits)
        self.assertIn(s,self.api.os);self.tick()
        self.assertEqual(len(self.api.market_exits),1);self.assertIn(s,self.api.os)
        self.assertEqual(self.api.hist[a]['orderStatus'],'Cancelled')
    def test_positive_step_cancels_avg_then_confirms_full_stop(self):
        t=self.open();s=t['stop_link'];a=t['avg_link'];self.price('10.037')
        self.tick();self.assertNotIn(a,self.api.os);self.assertEqual(D(t['confirmed_floor']),D('-20'))
        self.tick();self.tick()
        self.assertEqual(D(t['confirmed_floor']),D('.35'));self.assertTrue(self.e.timer_protected(t))
        self.assertEqual(s,t['stop_link']);self.assertEqual(len([x for x in self.api.created if x[3]==a]),1)
    def test_partial_add_cancel_remainder_and_resize(self):
        t=self.open();a=t['avg_link'];s=t['stop_link'];o=self.api.os[a].copy()
        fill=D(o['qty'])/2;self.price('9.85')
        self.api.fill('BELUSDT','Buy',str(fill),o['price'],a,True)
        # Emulate a resting remainder, not terminal until cancel observed.
        self.api.hist.pop(a);self.api.os[a]={**o,'orderStatus':'PartiallyFilled','cumExecQty':str(fill),'leavesQty':str(D(o['qty'])-fill)}
        self.tick();self.assertNotIn(a,self.api.os);self.tick();self.tick()
        self.assertEqual(D(t['avg_seen_qty']),fill);q=D(self.api.ps['BELUSDT']['size'])
        self.assertEqual(D(self.api.os[s]['qty']),q);self.assertTrue(t['risk_ready'])
        self.assertEqual(len([x for x in self.api.created if x[3]==a]),1)
    def test_add_cancel_ack_not_proof_blocks_time_close(self):
        t=self.open();a=t['avg_link'];s=t['stop_link'];original=self.api.cancel
        def delayed(sym,lid):
            if lid!=a:original(sym,lid)
        self.api.cancel=delayed
        self.elapse(120-(self.clock-t['negative_since']))
        self.assertIn(a,self.api.os);self.assertIn(s,self.api.os);self.assertFalse(self.api.market_exits)
        self.api.cancel=original;self.api.cancel('BELUSDT',a);self.tick()
        self.assertEqual(len(self.api.market_exits),1)
    def test_hard_stop_and_late_add_close_remainder_without_reopening(self):
        t=self.open();s=t['stop_link'];a=t['avg_link'];q=self.api.ps['BELUSDT']['size']
        self.api.fill('BELUSDT','Sell',q,'9',s,False)
        self.avg_fill(t) # delayed increasing order wins race after old stop
        self.price('9');self.tick();self.tick()
        self.assertEqual(len(self.api.market_exits),1);self.assertFalse(self.api.ps)
        self.settle(t);r=self.e.s['closed'][0]
        self.assertTrue(r['hard_stop_exit']);self.assertFalse(r['time_exit']);self.assertTrue(r['averaged'])
    def test_proven_terminal_average_recovery_and_restart(self):
        t=self.open();a=t['avg_link'];s=t['stop_link'];self.price('9.85');self.avg_fill(t)
        self.tick();self.tick()
        self.assertTrue(self.e.recovery_verified())
        self.restart();t=self.e.s['trade']['BELUSDT'];self.tick();self.tick()
        self.assertTrue(self.e.is_v114(t));self.assertTrue(self.e.recovery_verified())
        self.assertEqual(t['avg_link'],a);self.assertEqual(t['stop_link'],s)
        self.assertEqual(len([x for x in self.api.created if x[3]==a]),1)
    def test_old_v113_unchanged(self):
        self.e.hybrid_revision=113;t=self.open();self.assertIsNone(t['avg_link'])
        self.restart();self.tick();t=self.e.s['trade']['BELUSDT'];self.assertFalse(self.e.is_v114(t))
        self.assertIsNone(t['avg_link']);self.assertEqual(t['avg_state'],'disabled')
        t2=self.open('Buy','ABCUSDT',2);self.assertTrue(self.e.is_v114(t2));self.assertIsNotNone(t2['avg_link'])
    def test_explicit_reject_no_retry_and_timer_can_close(self):
        original=self.api.create
        def reject(sym,side,qty,link,price=None,reduce=False):
            if price is not None:raise ApiError(110007,'insufficient margin')
            return original(sym,side,qty,link,price,reduce)
        self.api.create=reject;t=self.open();self.tick()
        self.assertTrue(t['avg_terminal']);self.assertEqual(t['avg_state'],'rejected')
        self.elapse(120-(self.clock-t['negative_since']))
        self.assertEqual(len(self.api.market_exits),1)
    def test_add_timeout_does_not_repeat_request(self):
        original=self.api.create;attempt=[]
        def uncertain(sym,side,qty,link,price=None,reduce=False):
            if price is not None:attempt.append(link);raise TransportError('URLError')
            return original(sym,side,qty,link,price,reduce)
        self.api.create=uncertain;t=self.open();self.tick();self.restart();self.tick()
        self.assertEqual(len(attempt),1);self.assertIn(t['stop_link'],self.api.os)
        self.assertEqual(self.e.s['trade']['BELUSDT']['avg_link'],attempt[0])
    def test_hard_breach_after_add_uses_full_market_exit_with_old_stop_still_live(self):
        t=self.open();s=t['stop_link'];self.avg_fill(t);self.price('9.30')
        q=D(self.api.ps['BELUSDT']['size']);self.tick()
        self.assertEqual(len(self.api.market_exits),1);self.assertEqual(D(self.api.market_exits[0][2]),q)
        self.assertIn(s,self.api.os);self.assertTrue(t['hybrid_force_exit'])
        self.settle(t);r=self.e.s['closed'][0]
        self.assertTrue(r['hard_stop_exit']);self.assertFalse(r['time_exit'])
    def test_after_add_positive_net_resets_timer(self):
        t=self.open();orig=t['negative_since'];self.elapse(42)
        self.avg_fill(t);self.price('9.85');self.tick();self.tick()
        self.assertEqual(t['negative_since'],orig)
        # Choose a valid positive quote which cannot activate the early floor.
        q=D(t['last_q']);cash=D(t['cash']);fee=D(t['taker'])
        quote=(D('.10')-cash)/(q*(1-fee)*(1-STOP_SLIP))
        self.price(quote,quote+D('.001'));self.tick()
        self.assertGreater(D(t['negative_net']),0);self.assertNotIn('negative_since',t)
        self.assertEqual(D(t['confirmed_floor']),D('-20'))
        self.price('9.85');self.tick();self.elapse(119)
        self.assertFalse(self.api.market_exits);self.tick()
        self.assertEqual(len(self.api.market_exits),1)
    def test_manual_pause_cancels_only_add_and_never_recreates(self):
        t=self.open();a=t['avg_link'];s=t['stop_link'];self.e.command('/pause')
        self.tick();self.assertNotIn(a,self.api.os);self.assertIn(s,self.api.os)
        self.assertTrue(t['avg_terminal']);self.assertTrue(self.e.recovery_verified())
        self.e.command('/trade');self.tick()
        self.assertEqual(len([x for x in self.api.created if x[3]==a]),1)
        self.assertNotIn(a,self.api.os)
    def test_no_add_before_full_emergency_confirmation(self):
        self.e.handle_message(1,time.time(),'🟢 BELUSDT up to 3.5%')
        t=self.e.s['trade']['BELUSDT'];self.tick()
        self.assertIsNone(t['avg_link']);self.assertIsNotNone(t['stop_link'])
        self.tick();self.assertIsNotNone(t['avg_link'])
        self.assertTrue(t['risk_ready'])
    def test_auto_recovery_retires_live_average_and_resumes_after_two_checks(self):
        t=self.open();a=t['avg_link'];s=t['stop_link'];self.e.set_live(False)
        self.tick();self.assertNotIn(a,self.api.os);self.assertIn(s,self.api.os)
        self.e.set_live(True);self.tick(10);self.tick(10);self.tick(10)
        self.assertTrue(self.e.s['enabled'])
        self.assertIsNone(self.e.s['recovery'])
        self.assertEqual(len([x for x in self.api.created if x[3]==a]),1)
    def test_pending_average_blocks_new_position_when_cancellation_unconfirmed(self):
        t=self.open();a=t['avg_link'];s=t['stop_link']
        original=self.api.cancel
        self.api.cancel=lambda sym,lid:None if lid==a else original(sym,lid)
        self.price('10.037');self.tick()
        self.assertTrue(t.get('avg_cancel_pending'));self.assertIn(a,self.api.os);self.assertIn(s,self.api.os)
        self.e.handle_message(2,time.time(),'🟢 OTHERUSDT up to 3.5%')
        self.assertNotIn('OTHERUSDT',self.e.s['trade'])
        self.assertTrue(t['confirmed_floor']=='-20')
    def test_skip_add_when_full_position_cannot_fit_single_market_exit(self):
        original=self.api.instrument
        def small(sym):
            row=original(sym);row['lotSizeFilter']['maxMktOrderQty']='30';return row
        self.api.instrument=small
        t=self.open()
        self.assertEqual(t['avg_state'],'skipped');self.assertIsNone(t['avg_link'])
        self.assertTrue(t['risk_ready']);self.assertIn(t['stop_link'],self.api.os)
