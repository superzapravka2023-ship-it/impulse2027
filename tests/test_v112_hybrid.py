import unittest,tempfile,time,random
from unittest.mock import patch
from strategy import *
from engine import Engine
from state import Store
from test_engine import Fake
from bybit import ApiError,TransportError

class HybridTests(unittest.TestCase):
    REVISION=112
    SECONDS=55
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.store=Store(self.tmp.name,'demo')
        self.api=Fake();self.notes=[];self.clock=1000.
        self.p=patch('engine.time.monotonic',side_effect=lambda:self.clock);self.p.start()
        self.e=Engine(self.api,self.store,self.notes.append,hybrid_revision=self.REVISION)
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
    def open(self,side='Buy',message=1,sym='BELUSDT'):
        c,w=('🟢','up') if side=='Buy' else ('🔴','down')
        self.e.handle_message(message,time.time(),f'{c} {sym} {w} to 3.5%')
        self.tick();self.tick()
        return self.e.s['trade'][sym]
    def advance_due(self,t):
        # Deadline is monotonic from first observed loss, not entry timestamp.
        remain=self.SECONDS-(self.clock-t['negative_since'])
        self.elapse(remain)
    def restart(self):
        self.store.save();self.store.close();self.store=Store(self.tmp.name,'demo')
        self.e=Engine(self.api,self.store,self.notes.append,hybrid_revision=self.REVISION);self.e.boot();self.e.set_live(True)
    def settle(self,t):
        self.tick();self.tick();t['settle_since']=time.time()-10;self.tick()
    def test_new_position_200_no_average_and_full_stop_both_sides(self):
        for side,sym,i in [('Buy','BELUSDT',1),('Sell','ABCUSDT',2)]:
            t=self.open(side,i,sym)
            q=D(self.api.ps[sym]['size']);self.assertGreater(q*10,D('199'))
            self.assertLessEqual(q*10,200)
            self.assertTrue(self.e.is_hybrid(t));self.assertEqual(t['timer_seconds'],self.SECONDS)
            self.assertEqual(t['avg_state'],'disabled');self.assertIsNone(t['avg_link'])
            self.assertEqual(t['tp_links'],[]);self.assertEqual(t['confirmed_floor'],'-20')
            o=self.api.os[t['stop_link']]
            self.assertEqual(D(o['qty']),q);self.assertTrue(o['reduceOnly']);self.assertTrue(o['closeOnTrigger'])
            self.assertEqual(o['side'],'Sell' if side=='Buy' else 'Buy')
            trigger=D(o['triggerPrice']);cash=D(t['cash'])
            self.assertGreaterEqual(exit_net(q,side,cash,trigger*(1-STOP_SLIP if side=='Buy' else 1+STOP_SLIP),D(t['taker'])),D('-20'))
            self.assertTrue(t['risk_ready'])
        self.assertEqual(len(self.api.created),2);self.assertTrue(self.e.recovery_verified())
    def test_timer_55_not_before_and_insurance_not_cancelled(self):
        t=self.open();lid=t['stop_link']
        remain=self.SECONDS-1-(self.clock-t['negative_since']);self.elapse(remain)
        self.assertFalse(self.api.market_exits);self.assertIn(lid,self.api.os)
        self.tick()
        self.assertEqual(len(self.api.market_exits),1)
        self.assertEqual(t['stop_link'],lid);self.assertIn(lid,self.api.os)
        self.assertNotEqual(t['timer_market_link'],lid)
        self.settle(t)
        self.assertFalse(self.api.ps);self.assertFalse(self.api.os)
        r=self.e.s['closed'][0];self.assertTrue(r['hybrid_v112']);self.assertTrue(r['time_exit']);self.assertFalse(r['hard_stop_exit'])
        self.assertIn(f'{self.SECONDS} сек',self.notes[-1]);self.assertIn('TIME STOP 1',self.e.command('/stats'))
    def test_positive_reset_restarts_full_55(self):
        t=self.open();self.elapse(self.SECONDS-3);self.price('10.025');self.tick()
        self.assertGreater(D(t['negative_net']),0);self.assertNotIn('negative_since',t)
        self.assertFalse(self.api.market_exits);self.elapse(30)
        self.price('10');self.tick();self.elapse(self.SECONDS-1);self.assertFalse(self.api.market_exits)
        self.tick();self.assertEqual(len(self.api.market_exits),1)
    def test_final_quote_positive_cancels_timer_without_removing_insurance(self):
        t=self.open();lid=t['stop_link']
        self.elapse(self.SECONDS-1-(self.clock-t['negative_since']))
        old=self.api.quote.copy();positive=dict(old,bid1Price='10.025',ask1Price='10.026',lastPrice='10.025')
        quotes=iter([old,positive]);self.api.ticker=lambda _:next(quotes,positive)
        self.tick();self.assertFalse(self.api.market_exits);self.assertNotIn('timer_exit_pending',t);self.assertIn(lid,self.api.os)
    def test_positive_ladder_amends_same_order_and_skips_steps(self):
        t=self.open();link=t['stop_link'];self.price('10.06');self.tick();self.tick()
        self.assertGreaterEqual(D(t['confirmed_floor']),D('.60'));self.assertEqual(t['stop_link'],link)
        self.assertEqual(len(self.api.stop_created),1);self.assertEqual(len(self.api.stop_amends),1)
        self.price('12.0');self.tick();self.tick();self.assertGreater(D(t['confirmed_floor']),20)
        stop=self.api.os[link]['triggerPrice'];self.price('10.5');self.tick()
        self.assertEqual(self.api.os[link]['triggerPrice'],stop)
        self.assertFalse(self.api.market_exits);self.assertNotIn('negative_since',t)
    def test_unconfirmed_ladder_does_not_disable_timer(self):
        t=self.open();link=t['stop_link']
        def ack(*a):self.api.stop_amends.append(a);return {'orderId':'exchange-'+link}
        self.api.amend_stop=ack
        self.price('10.06');self.tick()
        self.assertGreater(D(t['floor_goal']),0);self.assertEqual(t['confirmed_floor'],'-20')
        self.price('10');self.tick();self.elapse(self.SECONDS-1);self.assertFalse(self.api.market_exits)
        self.tick();self.assertEqual(len(self.api.market_exits),1);self.assertIn(link,self.api.os)
    def test_hard_trigger_not_timer(self):
        t=self.open();lid=t['stop_link'];q=self.api.ps['BELUSDT']['size']
        self.api.fill('BELUSDT','Sell',q,'9',lid,False);self.settle(t)
        r=self.e.s['closed'][0];self.assertTrue(r['hard_stop_exit']);self.assertFalse(r['time_exit'])
        self.assertIn('STOP-LOSS',self.notes[-1]);self.assertFalse(self.api.market_exits)
    def test_triggered_insurance_already_executing_blocks_timer(self):
        t=self.open();lid=t['stop_link'];self.api.os[lid]['orderStatus']='Triggered'
        self.advance_due(t);self.assertFalse(self.api.market_exits);self.assertTrue(t['stop_exit_pending'])
        self.api.fill('BELUSDT','Sell',self.api.ps['BELUSDT']['size'],'9',lid,False)
        self.settle(t);self.assertTrue(self.e.s['closed'][0]['hard_stop_exit'])
    def test_trigger_races_timer_submission_reduce_rejected(self):
        t=self.open();lid=t['stop_link'];q=self.api.ps['BELUSDT']['size']
        def race(s,side,qty,link):
            self.api.market_exits.append((s,side,qty,link))
            self.api.fill(s,side,q,'9',lid,False)
            raise ApiError(110017,'position already closed')
        self.api.market_exit=race;self.advance_due(t)
        self.assertEqual(len(self.api.market_exits),1);self.settle(t)
        self.assertTrue(self.e.s['closed'][0]['hard_stop_exit']);self.assertFalse(self.e.s['closed'][0]['time_exit'])
        self.assertEqual(len(self.api.market_exits),1)
    def test_partial_market_remainder_reconciled_with_protection_live(self):
        t=self.open();lid=t['stop_link'];actual=self.api.market_exit
        def partial(s,side,qty,link):
            self.api.market_exits.append((s,side,qty,link));self.api.fill(s,side,str(D(qty)/2),'9.9',link,False)
            self.api.hist[link]['orderStatus']='PartiallyFilledCanceled'
            return {'orderId':'exchange-'+link}
        self.api.market_exit=partial;self.advance_due(t);self.assertIn(lid,self.api.os)
        first=self.api.market_exits[0][3];self.api.market_exit=actual;t['timer_market_at']=time.time()-3
        self.tick();self.assertEqual(len(self.api.market_exits),2);self.assertNotEqual(first,self.api.market_exits[1][3])
        self.assertEqual(D(self.api.market_exits[1][2]),D(self.api.market_exits[0][2])/2)
        self.assertIn(lid,self.api.os);self.settle(t);self.assertTrue(self.e.s['closed'][0]['time_exit'])
    def test_uncertain_market_no_duplicate_on_restart(self):
        t=self.open();lid=t['stop_link']
        def timeout(s,side,qty,link):
            self.api.market_exits.append((s,side,qty,link));raise TransportError('URLError')
        self.api.market_exit=timeout;self.advance_due(t);tm=t['timer_market_link'];self.assertEqual(len(self.api.market_exits),1)
        self.restart();self.tick();self.tick()
        t=self.e.s['trade']['BELUSDT'];self.assertEqual(t['timer_market_link'],tm)
        self.assertEqual(len(self.api.market_exits),1);self.assertIn(lid,self.api.os);self.assertNotIn('negative_since',t)
    def test_restart_and_gap_reset_uncommitted_clock(self):
        t=self.open();lid=t['stop_link'];self.elapse(40);self.tick(16)
        self.assertFalse(self.api.market_exits);self.assertEqual(t['negative_since'],self.clock)
        self.elapse(40);self.restart();t=self.e.s['trade']['BELUSDT']
        self.assertNotIn('negative_since',t);self.tick();self.elapse(self.SECONDS-1)
        self.assertFalse(self.api.market_exits);self.tick();self.assertEqual(len(self.api.market_exits),1);self.assertIn(lid,self.api.os)
    def test_legacy_position_not_rewritten_after_upgrade(self):
        self.e.hybrid=False;t=self.open();self.assertFalse(self.e.is_hybrid(t));self.assertEqual(t['timer_seconds'],120)
        avg=t['avg_link'];self.restart();t=self.e.s['trade']['BELUSDT']
        self.assertEqual(t['timer_seconds'],120);self.assertEqual(t['avg_link'],avg);self.assertIsNone(t['stop_link']);self.assertFalse(self.e.is_hybrid(t))
        self.tick() # boot readiness must reconcile the saved V11.1 cycle first
        t2=self.open('Buy',2,'NEWUSDT');self.assertTrue(self.e.is_hybrid(t2));self.assertEqual(t2['timer_seconds'],self.SECONDS)
    def test_pause_continues_hybrid_exit(self):
        t=self.open();self.e.command('/pause');self.advance_due(t)
        self.assertEqual(len(self.api.market_exits),1);self.assertFalse(self.e.s['enabled'])
    def test_no_more_exposure_until_stop_confirmed(self):
        self.e.handle_message(1,time.time(),'🟢 BELUSDT up to 3.5%')
        self.e.handle_message(2,time.time(),'🟢 NEWUSDT up to 3.5%')
        self.assertEqual(len(self.api.created),1)
        self.tick();self.tick();self.e.handle_message(3,time.time(),'🟢 OTHERUSDT up to 3.5%')
        self.assertEqual(len(self.api.created),2)
    def test_api_error_does_not_cancel_insurance(self):
        t=self.open();lid=t['stop_link'];orig=self.api.ticker
        self.api.ticker=lambda _:(_ for _ in ()).throw(TransportError('URLError'));self.tick()
        self.assertIn(lid,self.api.os);self.assertNotIn('negative_since',t)
        self.api.ticker=orig;self.tick();self.assertEqual(t['negative_since'],self.clock)

class CustomLadderMath(unittest.TestCase):
    def test_matches_exhaustive_both_sides_and_unlimited(self):
        r=random.Random(112)
        levels=HYBRID_LEVELS+tuple(D('1.40')+HYBRID_STEP*i for i in range(1,2001))
        for side in ('Buy','Sell'):
            q=D('20');fee=D('.00055');tick=D('.0001');cash=-D('200.11') if side=='Buy' else D('199.89')
            for _ in range(45):
                bid=D(str(round(r.uniform(9.0,11.0),4)));ask=bid+tick;last=bid
                answer=hybrid_lock(q,side,cash,fee,tick,bid,ask,last)
                expected=eligible_lock(q,side,cash,fee,tick,bid,ask,last,levels,HYBRID_GAP,HYBRID_CUSHION)
                self.assertEqual(answer,expected,(side,bid,ask))
        self.assertGreater(hybrid_lock(D('20'),'Buy',D('-200.11'),fee,tick,D('1000'),D('1000.01'),D('1000')),D('10000'))

class Hybrid113Tests(HybridTests):
    REVISION=113
    SECONDS=120
    def test_new_early_stage_long_short_full_confirmation(self):
        for side,sym,i in [('Buy','BELUSDT',1),('Sell','ABCUSDT',2)]:
            self.price('10')
            t=self.open(side,i,sym)
            self.assertTrue(self.e.is_v113(t))
            q=D(self.api.ps[sym]['size']);lid=t['stop_link']
            t['tick']='.001'
            if side=='Buy':self.price('10.037')
            else:self.price('9.962','9.963')
            self.tick();self.tick()
            self.assertEqual(D(t['confirmed_floor']),D('.35'))
            self.assertTrue(self.e.timer_protected(t))
            self.assertEqual(t['stop_link'],lid)
            self.assertNotIn('negative_since',t)
            o=self.api.os[lid]
            self.assertEqual(D(o['leavesQty']),q)
            self.assertTrue(o['reduceOnly']);self.assertTrue(o['closeOnTrigger'])
            trigger=D(o['triggerPrice']);fee=D(t['taker']);cash=D(t['cash'])
            effective=trigger*(1-STOP_SLIP if side=='Buy' else 1+STOP_SLIP)
            self.assertGreaterEqual(exit_net(q,side,cash,effective,fee),D('.35'))
            # Fake exchange does not automatically trigger stops on quote;
            # simulate the verified closing execution before opening next side.
            self.api.fill(sym,'Sell' if side=='Buy' else 'Buy',str(q),str(effective),lid,False)
            self.settle(t)
            self.assertIn('V11.3',self.notes[-1])
            self.assertFalse(self.e.s['closed'][-1]['hard_stop_exit'])
            self.assertTrue(self.e.s['closed'][-1]['hybrid_v113'])
    def test_old_saved_v112_and_new_v113_policies_are_separate(self):
        self.e.hybrid_revision=112
        old=self.open()
        old.pop('hybrid_v113',None) # exact prior version's state
        old_link=old['stop_link'];self.restart()
        old=self.e.s['trade']['BELUSDT']
        self.assertEqual(self.e.negative_seconds(old),55)
        self.assertFalse(self.e.is_v113(old));self.assertEqual(old['stop_link'],old_link)
        self.tick()
        new=self.open('Buy',2,'NEWUSDT');self.assertTrue(self.e.is_v113(new))
        self.assertEqual(self.e.negative_seconds(new),120)
        self.price('10.037');self.tick();self.tick()
        self.assertEqual(D(old['confirmed_floor']),D('-20'))
        self.assertEqual(D(new['confirmed_floor']),D('.35'))
        self.assertEqual(old['stop_link'],old_link)
        new_link=new['stop_link'];self.restart()
        old=self.e.s['trade']['BELUSDT'];new=self.e.s['trade']['NEWUSDT']
        self.assertEqual(self.e.negative_seconds(old),55)
        self.assertEqual(self.e.negative_seconds(new),120)
        self.assertTrue(self.e.is_v113(new));self.assertEqual(new['stop_link'],new_link)
        self.assertEqual(D(new['confirmed_floor']),D('.35'))
    def test_early_stage_pending_does_not_disable_timer(self):
        t=self.open();link=t['stop_link']
        self.api.amend_stop=lambda *a: {'orderId':'exchange-'+link}
        self.price('10.037');self.tick()
        self.assertEqual(D(t['floor_goal']),D('.35'))
        self.assertEqual(D(t['confirmed_floor']),D('-20'))
        self.assertFalse(self.e.timer_protected(t))
        self.price('10');self.tick()
        self.elapse(119);self.assertFalse(self.api.market_exits)
        self.tick();self.assertEqual(len(self.api.market_exits),1)
        self.assertIn(link,self.api.os)
    def test_session_stats_new_and_old_not_counted_twice(self):
        self.e.s['closed']=[
            dict(pnl='1.00',strategy_version=10,risk_version=10,ladder_unbounded=True,timer_only=True,timer_mode='negative_continuous',hybrid_v112=True,timer_seconds=55),
            dict(pnl='2.00',strategy_version=10,risk_version=10,ladder_unbounded=True,timer_only=True,timer_mode='negative_continuous',hybrid_v112=True,hybrid_v113=True,timer_seconds=120)]
        msg=self.e.command('/stats')
        self.assertIn('V11.2 (55 сек + −20, закрыто): 1',msg)
        self.assertIn('V11.3 (120 сек + защита 0,35 + −20, закрыто): 1',msg)
        self.assertIn('V10 (закрыто): 0',msg)
        self.assertIn('V10.5 (без потолка, закрыто): 0',msg)
        self.assertIn('Всё время: +3.00 USDT',msg)

class V113Math(unittest.TestCase):
    def test_early_ladder_exact_exhaustive_and_tick_safety(self):
        rand=random.Random(113)
        levels=V113_LEVELS+tuple(D('1.40')+HYBRID_STEP*i for i in range(1,501))
        for side in ('Buy','Sell'):
            q=D('20');fee=D('.00055');cash=-D('200.11') if side=='Buy' else D('199.89')
            for tick in (D('.0001'),D('.001'),D('.01')):
                for _ in range(35):
                    bid=floor_step(D(str(rand.uniform(9.6,10.4))),tick);ask=bid+tick
                    last=bid
                    expected=eligible_lock(q,side,cash,fee,tick,bid,ask,last,levels,HYBRID_GAP,HYBRID_CUSHION)
                    actual=hybrid_lock(q,side,cash,fee,tick,bid,ask,last,V113_LEVELS)
                    self.assertEqual(actual,expected,(side,bid,ask,tick))
        self.assertEqual(V113_LEVELS[0],D('.35'))
        self.assertEqual(V113_LEVELS[1:],HYBRID_LEVELS)
    def test_default_v113_main_policy_early_stage_without_changing_legacy(self):
        args=(D('20'),'Buy',D('-200.11'),D('.00055'),D('.001'),D('10.037'),D('10.038'),D('10.037'))
        self.assertEqual(hybrid_lock(*args),ZERO)
        self.assertEqual(hybrid_lock(*args,V113_LEVELS),D('.35'))

class V113ReleaseChecks(unittest.TestCase):
    def test_main_constructor_and_close_persistence_atomic(self):
        with tempfile.TemporaryDirectory() as directory:
            store=Store(directory,'demo')
            try:
                api=Fake();engine=Engine(api,store,lambda _:None,hybrid_revision=113)
                engine.boot();engine.set_live(True);engine.s['enabled']=True
                engine.handle_message(1,time.time(),'🟢 BELUSDT up to 3.5%')
                engine.tick();engine.tick()
                t=engine.s['trade']['BELUSDT']
                self.assertTrue(engine.is_v113(t))
                self.assertEqual(t['timer_seconds'],120)
                self.assertEqual(engine.display_version(t),'11.3')
                snapshots=[];original_save=store.save
                def save():
                    if store.data['closed']:snapshots.append(dict(store.data['closed'][-1]))
                    original_save()
                store.save=save
                api.fill('BELUSDT','Sell',api.ps['BELUSDT']['size'],'9',t['stop_link'],False)
                engine.tick();engine.tick();t['settle_since']=time.time()-10;engine.tick()
                self.assertTrue(snapshots)
                self.assertTrue(all(r.get('hard_stop_exit') is True for r in snapshots))
            finally:store.close()
    def test_pending_exit_blocks_new_fill_even_with_valid_stale_readiness(self):
        with tempfile.TemporaryDirectory() as directory:
            store=Store(directory,'demo')
            try:
                api=Fake();engine=Engine(api,store,lambda _:None,hybrid_revision=113)
                engine.boot();engine.set_live(True);engine.s['enabled']=True
                engine.handle_message(1,time.time(),'🟢 BELUSDT up to 3.5%')
                engine.tick();engine.tick()
                t=engine.s['trade']['BELUSDT']
                self.assertTrue(t['risk_ready']);t['timer_exit_pending']=True
                engine.handle_message(2,time.time(),'🟢 OTHERUSDT up to 3.5%')
                self.assertEqual(len(api.created),1)
                self.assertNotIn('OTHERUSDT',engine.s['trade'])
            finally:store.close()
