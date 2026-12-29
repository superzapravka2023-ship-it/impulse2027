import unittest
from decimal import Decimal as D
from unittest.mock import Mock
from test_v123_grid import GridFake
from test_v123_grid import Grid123Tests
from strategy import exit_net,STOP_SLIP

class FirstStepTests(Grid123Tests):
    # Inherited tests repeat the new policy; additional tests cover the
    # actual BANK-style cancellation / price retracement race.
    def test_unconfirmed_first_rung_retrace_restores_same_limits(self):
        t=self.open();original={g['level']:(lid,D(g['qty']),g['price']) for lid,g in t['grid_orders'].items()}
        self.quote('10.055');self.e.tick()
        self.assertTrue(t['grid_positive_pending']);self.assertEqual(D(t['floor_goal']),0);self.assertFalse(self.api.os)
        self.quote('10.005');self.e.tick()
        self.assertFalse(self.api.market_exits);self.assertFalse(t['stop_link']);self.assertFalse(t['grid_frozen'])
        t['grid_restore_at']=0;self.e.tick()
        t['grid_restore_at']=0;self.e.tick()
        live=[g for lid,g in t['grid_orders'].items() if lid in self.api.os]
        self.assertEqual(len(live),2)
        for g in live:
            self.assertEqual(D(g['qty']),original[g['level']][1]);self.assertEqual(g['price'],original[g['level']][2])
        self.quote('10.055');self.e.tick();self.e.tick();self.e.tick()
        self.assertFalse(self.api.market_exits);self.assertTrue(t['stop_link'])
        self.assertEqual(D(t['confirmed_floor']).quantize(D('.01')),D('.30'))
        order=self.api.os[t['stop_link']]
        floor=exit_net(D(order['qty']),'Buy',D(t['cash']),D(order['triggerPrice'])*(1-STOP_SLIP),D(t['taker']))
        self.assertGreaterEqual(floor,D(t['confirmed_floor']))
    def test_partial_second_fill_rearm_only_unfilled_quantity(self):
        t=self.open();lid,g=self.levels(t)[0];full=D(g['qty']);part=(full/2).quantize(D('.001'))
        original=self.api.os[lid].copy()
        self.api.fill(t['symbol'],'Buy',str(part),g['price'],lid)
        self.api.os[lid]={**original,'orderStatus':'PartiallyFilled','cumExecQty':str(part),'leavesQty':str(full-part)}
        self.quote('10.055');self.e.tick()
        self.assertTrue(t['grid_positive_pending'])
        self.quote('9.94');self.e.tick();t['grid_restore_at']=0;self.e.tick()
        rest=[r for k,r in t['grid_orders'].items() if k!=lid and r['level']==2]
        self.assertEqual(len(rest),1);self.assertEqual(D(rest[0]['qty'])+part,full)
        self.assertFalse(self.api.market_exits)
    def test_cancel_not_proven_no_restore_no_market(self):
        t=self.open();self.quote('10.055')
        self.api.cancel=Mock() # ACK/loss of response; orders remain visible
        self.e.tick();self.quote('9.99');self.e.tick()
        self.assertTrue(t['grid_positive_pending']);self.assertEqual(len(t['grid_orders']),2)
        self.assertFalse(self.api.market_exits);self.assertFalse(t['stop_link'])
    def test_actual_taker_fee_used_for_new_first_floor(self):
        self.sig();entry=self.api.ex[0];entry['execFee']=str(D(entry['execQty'])*D(entry['execPrice'])*D('.0011'))
        for _ in range(5):self.e.tick()
        t=self.e.s['trade']['AUSDT'];self.assertEqual(D(t['taker']),D('.0011'))
        self.quote('10.04');self.e.tick();self.assertFalse(t.get('grid_positive_pending'))
        self.quote('10.08')
        for _ in range(4):self.e.tick()
        self.assertTrue(t['stop_link'])
        self.assertGreaterEqual(D(t['confirmed_floor']),D('.29'))
    def test_manual_pause_during_tentative_cancellation_does_not_restore(self):
        t=self.open();self.quote('10.055');self.e.tick();self.e.command('/pause')
        self.quote('9.99')
        for _ in range(4):self.e.tick()
        self.assertFalse(self.e.s['enabled']);self.assertTrue(t['grid_manual_frozen'])
        self.assertFalse(self.api.market_exits);self.assertEqual(len(t['grid_orders']),2)
    def test_ui(self):
        self.assertIn('V12.3.1', self.e.command('/start'))
        self.assertIn('V12.3.1', self.e.command('/signals'))

# Avoid duplicated import discovery of Grid123Tests, keep inherited checks in
# the separate suite and run only explicit additional methods here.
for attr in list(dir(Grid123Tests)):
    if attr.startswith('test_') and attr not in FirstStepTests.__dict__:setattr(FirstStepTests,attr,None)
del Grid123Tests
if __name__=='__main__':unittest.main()
