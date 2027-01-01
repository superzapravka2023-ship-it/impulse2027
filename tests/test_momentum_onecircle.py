import unittest,time
from unittest.mock import patch
from test_momentum_no_stop import MomentumNoStopTests
from strategy import Signal,D

class OneCircleTests(MomentumNoStopTests):
    def setUp(self):
        super().setUp()
        self.e.one_circle_only=True
    def signal_raw(self,n,sym,circles,pct,side='Buy'):
        self.e.handle_message(n,time.time(),('🟢' if side=='Buy' else '🔴')*circles+' '+sym+' '+('up' if side=='Buy' else 'down')+' to '+str(pct)+'%')
    def test_reject_other_circles_and_outside_range(self):
        for i,(dots,pct) in enumerate([(2,5),(3,8),(4,11),(1,2.99),(1,5.01)],1):
            self.signal_raw(i,f'A{i}USDT',dots,pct)
        self.assertEqual(self.api.created,[])
        self.assertEqual(self.e.s['skip_reasons']['Только 1 кружок и импульс 3–5%'],5)
    def test_inclusive_boundaries_long_short(self):
        self.signal_raw(1,'AUSDT',1,3)
        self.e.tick();self.e.s['trade']['AUSDT']['entry_confirmed_at']=time.time()-5;self.e.tick()
        self.signal_raw(2,'BUSDT',1,5,'Sell')
        self.assertEqual([r[1] for r in self.api.created],['Buy','Sell'])
    def test_direct_entry_guard_blocks_retry(self):
        self.e.enter(Signal('AUSDT','Buy',2,D('5'),time.time(),1,0),retry={'side':'Buy'})
        self.assertEqual(self.api.created,[])
    def test_menu(self):
        self.assertIn('только 1 кружок',self.e.command('/signals'))
        self.assertIn('1 кружок (3–5%)',self.e.command('/trade'))
if __name__=='__main__':unittest.main()
