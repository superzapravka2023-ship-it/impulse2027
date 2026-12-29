import time,tempfile,unittest
from unittest.mock import patch
from decimal import Decimal as D
from pathlib import Path
from engine import Engine
from state import Store
from strategy import grid_lock,protection_price,exit_net,STOP_SLIP,GRID123_SIZES
from test_engine import Fake
class GridFake(Fake):
    def grid_limit(self,s,side,qty,link,price):
        return self.create(s,side,qty,link,price,False)
class Grid123Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.store=Store(self.tmp.name,'demo');self.api=GridFake()
        self.notes=[];self.e=Engine(self.api,self.store,self.notes.append,hybrid_revision=123);self.e.boot();self.e.set_live(True);self.e.s['enabled']=True
    def tearDown(self):self.store.close();self.tmp.cleanup()
    def sig(self,n=1,s='AUSDT',side='Buy',dots=3):
        c,w=('🟢','up') if side=='Buy' else ('🔴','down')
        self.e.handle_message(n,time.time(),c*dots+f' {s} {w} to 8.5%')
    def quote(self,p):
        p=D(str(p));self.api.quote.update(bid1Price=str(p),ask1Price=str(p+D('.001')),lastPrice=str(p))
    def open(self,side='Buy',s='AUSDT',n=1):
        self.sig(n,s,side)
        for _ in range(5):self.e.tick()
        return self.e.s['trade'][s]
    def levels(self,t):return sorted(t['grid_orders'].items(),key=lambda a:a[1]['level'])
    def fill_grid(self,t,n):
        link,g=self.levels(t)[n-2];self.api.fill(t['symbol'],t['side'],g['qty'],g['price'],link)
        self.quote(g['price']);self.e.tick();self.e.tick()
    def test_long_levels_no_stop_before_third(self):
        t=self.open();r=self.levels(t);self.assertTrue(t['grid_v123']);self.assertEqual(len(r),2)
        self.assertEqual([D(g['price']) for _,g in r],[D('9.85'),D('9.603')]);self.assertEqual(D(t['grid_scale']).quantize(D('.01')),GRID123_SIZES[0]/100)
        self.assertFalse(t['stop_link']);self.fill_grid(t,2);self.assertFalse(t['stop_link']);self.assertEqual(D(t['grid_scale']).quantize(D('.01')),sum(GRID123_SIZES[:2])/100)
        self.fill_grid(t,3);self.assertTrue(t['grid_hard']);self.assertTrue(t['grid_frozen']);self.assertEqual(D(t['grid_scale']).quantize(D('.01')),sum(GRID123_SIZES)/100)
        self.assertEqual(D(t['confirmed_floor']),D('-20'));o=self.api.os[t['stop_link']]
        self.assertEqual(D(o['qty']),D(self.api.ps['AUSDT']['size']))
        self.assertGreaterEqual(exit_net(D(o['qty']),'Buy',D(t['cash']),D(o['triggerPrice'])*(1-STOP_SLIP),D(t['taker'])),D('-20'))
    def test_short_levels(self):
        t=self.open('Sell');self.assertEqual([D(g['price']) for _,g in self.levels(t)],[D('10.15'),D('10.404')]);self.fill_grid(t,2);self.assertFalse(t['stop_link']);self.fill_grid(t,3);self.assertEqual(D(t['confirmed_floor']),D('-20'))
    def test_early_take_cancels_both_before_stop(self):
        t=self.open();self.quote('10.1');self.e.tick()
        self.assertFalse(t.get('stop_link'));self.assertTrue(t['grid_frozen']);self.assertFalse(self.api.os)
        for _ in range(3):self.e.tick()
        self.assertTrue(t['stop_link']);self.assertGreater(D(t['confirmed_floor']),0);self.assertEqual(len(self.api.os),1)
        self.assertTrue(all(g['terminal'] for g in t['grid_orders'].values()))
    def test_three_slots_any_circles(self):
        for i in range(5):
            self.sig(i+1,f'A{i}USDT',dots=1+i%3)
            for _ in range(5):self.e.tick()
        self.assertEqual(len(self.e.s['trade']),3)
    def test_restart_with_grid_no_hard_stop(self):
        t=self.open();self.store.save();self.store.close();self.store=Store(self.tmp.name,'demo');self.e=Engine(self.api,self.store,self.notes.append,hybrid_revision=123);self.e.boot();self.e.set_live(True)
        for _ in range(3):self.e.tick()
        self.assertTrue(self.e.recovery_verified());self.assertEqual(len(self.api.created),3);self.assertIsNone(self.e.s['trade']['AUSDT']['stop_link'])
    def test_old_grid122_preserved(self):
        self.e.hybrid_revision=122;old=self.open();self.e.hybrid_revision=123;self.e.tick()
        self.assertTrue(old['grid_v122']);self.assertFalse(old.get('grid_v123'))
        self.assertEqual(D(old['grid_scale']).quantize(D('.01')),D('.50'))
        self.fill_grid(old,2);self.assertEqual(D(old['grid_scale']).quantize(D('.01')),D('1.25'))
        self.fill_grid(old,3);self.assertEqual(D(old['confirmed_floor']),D('-10'))
    def test_exact_grid_target_scale(self):
        t=self.open();self.assertEqual(D(t['grid_scale']).quantize(D('.01')),GRID123_SIZES[0]/100)
        for index,(lid,g) in enumerate(self.levels(t),start=1):
            actual=D(g['qty'])*D(g['price'])
            self.assertLessEqual(actual,GRID123_SIZES[index])
            self.assertLess(GRID123_SIZES[index]-actual,D(g['price'])*D(t['qty_step']))
    def test_unknown_entry_three_checks_no_retry(self):
        self.api.fail_create=True;self.sig();t=self.e.s['trade']['AUSDT'];now=time.time();t['entry_sent_ms']=(now-90)*1000
        for offset in (0,15.1,30.2):
            with patch('engine.time.time',return_value=now+offset):
                self.e.tick()
        self.assertNotIn('AUSDT',self.e.s['trade']);self.assertIn('AUSDT',self.e.s['entry_quarantine']);self.assertEqual(len(self.e.s['unconfirmed_entry_archive']),1)
        self.assertFalse(self.e.s['retry_pending']);self.assertEqual(len(self.e.s['closed']),0)
        self.e.recovery_good=1;self.e.recovery_next=0;self.e.tick();self.assertTrue(self.e.s['enabled'])
    def test_acked_missing_entry_not_released(self):
        self.api.fail_create=True;self.sig();t=self.e.s['trade']['AUSDT'];t['order_ids']={'accepted':t['entry']};now=time.time();t['entry_sent_ms']=(now-90)*1000
        for offset in (0,15.1,30.2,45.3):
            with patch('engine.time.time',return_value=now+offset):self.e.tick()
        self.assertIn('AUSDT',self.e.s['trade']);self.assertFalse(self.e.s['enabled'])
    def test_partial_third_fill_protect_actual_quantity(self):
        t=self.open();self.fill_grid(t,2);lid,g=self.levels(t)[1]
        requested=D(g['qty']);partial=(requested/D(2)).quantize(D('.001'))
        original=dict(self.api.os[lid]);self.api.fill('AUSDT','Buy',str(partial),g['price'],lid)
        self.api.os[lid]={**original,'orderStatus':'PartiallyFilled','cumExecQty':str(partial),'leavesQty':str(requested-partial)}
        self.quote(g['price']);self.e.tick();self.assertTrue(t['grid_frozen']);self.assertFalse(t.get('stop_link'))
        for _ in range(3):self.e.tick()
        self.assertTrue(t['grid_hard']);self.assertTrue(t['grid_orders'][lid]['terminal']);self.assertEqual(D(t['confirmed_floor']),D('-20'))
        self.assertEqual(D(self.api.os[t['stop_link']]['qty']),D(self.api.ps['AUSDT']['size']))
    def test_manual_pause_does_not_auto_resume(self):
        t=self.open();self.e.command('/pause')
        for _ in range(3):self.e.tick()
        self.assertTrue(t['grid_frozen']);self.assertFalse(self.e.s['enabled']);self.assertFalse(self.e.s.get('recovery'))
        self.assertTrue(all(g['terminal'] for g in t['grid_orders'].values()))
    def test_ui_and_entrypoint(self):
        self.assertIn('hybrid_revision=123',Path('app.py').read_text())
        self.assertIn('V12.3',self.e.command('/start'));self.assertIn('3',self.e.command('/signals'))
if __name__=='__main__':unittest.main()
