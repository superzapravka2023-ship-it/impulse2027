import time,unittest
from decimal import Decimal as D
from unittest.mock import Mock,patch
from engine import Engine
import stall

def trade(**kw):
    t=dict(symbol='XUSDT',side='Buy',base='c1',entry='e1',links=['e1'],qty='1',last_q='1',cash='-10',
           taker='.00055',tick='0.001',entered_ms=int((time.time()-60)*1000),fixed_v124=True,
           confirmed_floor='0',floor_goal='0',stop_links=[],timer_exit_links=[])
    t.update(kw);return t

class StallEngine(unittest.TestCase):
    def setUp(self):
        self.e=Engine.__new__(Engine)
        self.e.s={'trade':{}};self.e.save=Mock();self.e.force_hybrid_exit=Mock()
    def quote(self,bid):
        return {'bid1Price':str(bid),'ask1Price':str(bid+D('0.001')),'lastPrice':str(bid)}
    def test_flags_stalled_cycle(self):
        t=trade()
        self.e.stall_observe(t,D('1'),D('-10'),self.quote(D('9.9')))
        self.assertTrue(t.get('stall_due'))
    def test_moved_cycle_not_flagged(self):
        t=trade()
        self.e.stall_observe(t,D('1'),D('-10'),self.quote(D('20')))
        self.assertFalse(t.get('stall_due'))
    def test_confirmed_ladder_never_flagged(self):
        t=trade(confirmed_floor='0.30')
        self.e.stall_observe(t,D('1'),D('-10'),self.quote(D('9.9')))
        self.assertFalse(t.get('stall_due'))
    def test_disabled_by_env(self):
        t=trade()
        with patch('engine.STALL_ENABLED',False):
            self.e.stall_observe(t,D('1'),D('-10'),self.quote(D('9.9')))
        self.assertFalse(t.get('stall_due'))

if __name__=='__main__':unittest.main()
