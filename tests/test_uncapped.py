import unittest,tempfile,time
from unittest.mock import patch
from strategy import *
from engine import Engine
from state import Store
from test_engine import Fake

class UncappedTests(unittest.TestCase):
    def setUp(self):
        self.d=tempfile.TemporaryDirectory();self.store=Store(self.d.name,'demo-v105')
        self.api=Fake();self.notes=[];self.start()
        self.e.s['enabled']=True
    def start(self):
        self.e=Engine(self.api,self.store,self.notes.append,new_time_stop=False);self.e.boot();self.e.set_live(True)
    def tearDown(self):
        self.store.close();self.d.cleanup()
    def restart(self):
        self.store.save();self.store.close();self.store=Store(self.d.name,'demo-v105');self.start()
    def open(self,sym='AUSDT',side='Buy',legacy=False):
        dot,w=('🟢','up') if side=='Buy' else ('🔴','down')
        with patch('engine.NEW_UNCAPPED',not legacy),patch('engine.NEW_LOSS_FLOOR',LOSS_FLOOR if legacy else NEW_LOSS_FLOOR):
            self.e.handle_message(len(self.e.s['trade'])+1,time.time(),f'{dot} {sym} {w} to 3.5%')
        self.e.tick();self.e.tick()
        return self.e.s['trade'][sym]
    def price(self,t,net):
        p=exit_price(D(t['last_q']),t['side'],D(t['cash']),D(t['taker']),D(t['tick']),D(str(net)))
        b,a=(p,p+D('.001')) if t['side']=='Buy' else (p-D('.001'),p)
        self.api.quote.update(bid1Price=str(b),ask1Price=str(a),lastPrice=str(p))
    def assert_no_tp(self,t):
        self.assertTrue(t['ladder_unbounded'])
        self.assertEqual(t['tp_links'],[])
        self.assertFalse(any(x[5] for x in self.api.created if x[0]==t['symbol']))
    def test_new_cycle_has_stop_and_one_average_but_no_take(self):
        t=self.open();self.assert_no_tp(t)
        self.assertEqual(D(t['confirmed_floor']),NEW_LOSS_FLOOR)
        self.assertIn(t['avg_link'],self.api.os);self.assertTrue(self.e.recovery_verified())
        self.assertIn('без лимитки (лестница)',self.e.command('/positions'))
    def test_long_steps_beyond_10_same_stop_and_no_downgrade(self):
        t=self.open();link=t['stop_link'];old=D(self.api.os[link]['triggerPrice'])
        for floor in map(D,['.30','.50','.80','1','1.50','9.50','10','10.50','13','15','25','80']):
            self.price(t,floor+D('.25'));self.e.tick();self.e.tick()
            self.assertEqual(D(t['confirmed_floor']),floor)
            self.assertEqual(t['stop_link'],link)
            new=D(self.api.os[link]['triggerPrice']);self.assertGreater(new,old);old=new
            self.assert_no_tp(t)
        self.assertNotIn(t['avg_link'],self.api.os)
        self.assertEqual(len(self.api.stop_created),1)
        self.price(t,79);self.e.tick()
        self.assertEqual(D(t['confirmed_floor']),D('80'))
        self.assertEqual(D(self.api.os[link]['triggerPrice']),old)
    def test_short_steps_beyond_10(self):
        t=self.open(side='Sell');link=t['stop_link'];old=D(self.api.os[link]['triggerPrice'])
        for floor in map(D,['.30','1','10','13.50','20']):
            self.price(t,floor+D('.20'));self.e.tick();self.e.tick()
            self.assertEqual(D(t['confirmed_floor']),floor)
            new=D(self.api.os[link]['triggerPrice']);self.assertLess(new,old);old=new
            self.assert_no_tp(t)
    def test_persist_high_lock_restart_and_take_notification(self):
        t=self.open();self.price(t,'15.25');self.e.tick();self.e.tick()
        link=t['stop_link'];old=dict(self.api.os[link])
        self.restart();self.e.tick();t=self.e.s['trade']['AUSDT']
        self.assertEqual(self.api.os[link],old);self.assertEqual(D(t['confirmed_floor']),D('15'))
        self.assert_no_tp(t);self.assertTrue(self.e.recovery_verified())
        self.api.fill('AUSDT','Sell',old['qty'],str(D(old['triggerPrice'])*(1-STOP_SLIP)),link,False)
        self.e.tick();self.e.tick();t['settle_since']=time.time()-10;self.e.tick()
        r=self.e.s['closed'][-1];self.assertTrue(r['ladder_unbounded']);self.assertGreaterEqual(D(r['pnl']),D('15'))
        self.assertIn('Защищённая ступень +15.00',self.notes[-1])
        self.assertIn('V10.5 (без потолка, закрыто): 1',self.e.command('/stats'))
    def test_old_cycle_keeps_limit_and_confirmed_protection(self):
        t=self.open('OLDUSDT',legacy=True);self.price(t,'1.25');self.e.tick();self.e.tick()
        tp=t['tp_links'][-1];stop=t['stop_link'];old=dict(self.api.os[tp]);prot=dict(self.api.os[stop])
        t.pop('ladder_unbounded');t.pop('loss_floor') # Actual older snapshot
        self.restart();self.e.tick()
        t=self.e.s['trade']['OLDUSDT'];self.assertFalse(t.get('ladder_unbounded'))
        self.assertEqual(t['loss_floor'],'-50');self.assertEqual(self.api.os[tp],old);self.assertEqual(self.api.os[stop],prot)
    def test_pause_preserves_existing_high_stop(self):
        t=self.open();self.price(t,'12.25');self.e.tick();self.e.tick()
        stop=t['stop_link'];self.e.command('/pause');self.e.tick()
        self.assertEqual(D(t['confirmed_floor']),D('12'));self.assertIn(stop,self.api.os);self.assert_no_tp(t)
    def test_dynamic_math_matches_exhaustive_ladder(self):
        levels=(D('.30'),D('.50'),D('.80'),D('1'))+tuple(D(i)/2 for i in range(3,401))
        for side in ('Buy','Sell'):
            cash=D('-100.055') if side=='Buy' else D('99.945')
            for tick in map(D,['.0001','.01','.25']):
                for q in map(D,['9.99','20']):
                    for i in range(5,31):
                        b=D(i)/2;a=b+tick;last=(a if i%2 else b)
                        expected=eligible_lock(q,side,cash,D('.00055'),tick,b,a,last,levels)
                        self.assertEqual(uncapped_lock(q,side,cash,D('.00055'),tick,b,a,last),expected)
    def test_very_high_profit_uses_no_artificial_cap(self):
        self.assertGreater(uncapped_lock('10','Buy','-100.055','.00055','.001','100000','100000.001','100000'),D('900000'))
    def test_no_limit_on_failed_stop_confirmation(self):
        t=self.open();self.price(t,'20.25')
        orig=self.api.amend_stop
        def fail(*a):raise RuntimeError('transport')
        self.api.amend_stop=fail;self.e.tick()
        self.assertEqual(D(t['confirmed_floor']),NEW_LOSS_FLOOR);self.assert_no_tp(t)
        self.api.amend_stop=orig;t['stop_amend_at']=0
        self.e.tick();self.e.tick();self.assertEqual(D(t['confirmed_floor']),D('20'))
