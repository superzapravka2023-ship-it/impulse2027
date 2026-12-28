import unittest,tempfile,time
from unittest.mock import patch
from strategy import D,STOP_SLIP,ledger
from engine import Engine, StatusNotice
from state import Store
from bybit import ApiError
from test_engine import Fake

class FlatRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.d=tempfile.TemporaryDirectory();self.store=Store(self.d.name,'demo-flat')
        self.api=Fake();self.notes=[];self.e=Engine(self.api,self.store,self.notes.append,new_time_stop=False);self.e.boot();self.e.set_live(True);self.e.s['enabled']=True
    def tearDown(self):
        self.store.close();self.d.cleanup()
    @patch('engine.NEW_UNCAPPED',False) # historical TP-versus-stop race
    def open(self):
        self.e.handle_message(1,time.time(),'🟢 IDOLUSDT up to 3.5%')
        self.e.tick();self.e.tick()
        return self.e.s['trade']['IDOLUSDT']
    def race(self):
        t=self.open()
        # First hard stop confirmed. Move to +.30, which cancels add, then
        # old conditional becomes terminal and a market protection is attempted.
        self.api.quote=dict(turnover24h='2000000',bid1Price='10.054',ask1Price='10.055',lastPrice='10.054')
        self.e.tick();self.e.tick()
        old=t['stop_link'];self.assertEqual(D(t['confirmed_floor']),D('.30'))
        self.api.cancel('IDOLUSDT',old)
        self.api.quote=dict(turnover24h='2000000',bid1Price='10.02',ask1Price='10.021',lastPrice='10.02')
        def close_then_reject(sym,side,qty,link):
            # TP gets filled while stale position snapshot is still in manage().
            tp=t['tp_links'][0];o=self.api.os[tp]
            self.api.fill(sym,side,o['qty'],o['price'],tp)
            raise ApiError(110017,'orderQty will be truncated to zero')
        self.api.market_exit=close_then_reject
        self.e.tick()
        self.assertNotIn('IDOLUSDT',self.api.ps)
        self.assertFalse(self.e.s['enabled'])
        self.assertIn(t['stop_link'],t['explicit_reduce_rejects'])
        self.assertNotIn(t['stop_link'],self.api.os)
        self.assertNotIn(t['stop_link'],self.api.hist)
        return t
    def test_new_110017_race_releases_with_actual_pnl(self):
        t=self.race()
        self.e.tick();t['settle_since']=time.time()-10;self.e.tick()
        self.assertNotIn('IDOLUSDT',self.e.s['trade'])
        self.assertEqual(len(self.e.s['closed']),1)
        self.assertEqual(D(self.e.s['closed'][0]['pnl']),ledger(self.api.ex)[1])
        self.assertFalse(self.e.s['enabled'])
        self.assertIn('разрешены',self.e.command('/trade'))
        trade_notes=[n for n in self.notes if not isinstance(n,StatusNotice)]
        self.assertEqual(len(trade_notes),2);self.assertIn('💰 TAKE',trade_notes[-1])
    def test_110017_automatic_resume_after_verified_release(self):
        t=self.race()
        self.e.tick();t['settle_since']=time.time()-10;self.e.tick()
        self.assertNotIn('IDOLUSDT',self.e.s['trade'])
        self.assertFalse(self.e.s['enabled'])
        self.e.recovery_next=0;self.e.tick()
        self.assertFalse(self.e.s['enabled'])
        self.e.recovery_next=0;self.e.tick()
        self.assertTrue(self.e.s['enabled'])
        notices=[n for n in self.notes if isinstance(n,StatusNotice)]
        self.assertEqual(len(notices),2);self.assertIn('Входы разрешены',notices[-1])
        self.assertEqual(len(self.e.s['closed']),1)
    def legacy_race(self):
        t=self.race()
        # V10 archive persisted the intent but NOT the definitive code.
        t.pop('explicit_reduce_rejects',None);t.pop('reduce_reject_count',None)
        t['stop_intent_at']=time.time()-100;t['settle_since']=time.time()-10
        self.store.save();self.store.close();self.store=Store(self.d.name,'demo-flat')
        self.e=Engine(self.api,self.store,self.notes.append,new_time_stop=False);self.e.boot();self.e.set_live(True)
        return self.e.s['trade']['IDOLUSDT']
    def test_v10_legacy_phantom_slot_releases_only_after_three_checks(self):
        t=self.legacy_race();base=time.time()
        with patch('engine.time.time',return_value=base):
            self.e.tick()
            self.assertEqual(t['flat_reduce_proof']['checks'],1)
            self.assertIn('IDOLUSDT',self.e.s['trade'])
            self.assertFalse(self.e.s['closed'])
            self.assertFalse(self.e.s['enabled'])
        with patch('engine.time.time',return_value=base+16):
            self.e.tick()
            self.assertEqual(t['flat_reduce_proof']['checks'],2)
            self.assertIn('IDOLUSDT',self.e.s['trade'])
        with patch('engine.time.time',return_value=base+32):
            self.e.tick()
            self.assertNotIn('IDOLUSDT',self.e.s['trade'])
            self.assertFalse(self.e.s['enabled'])
            self.assertGreaterEqual(self.e.s['cooldown']['IDOLUSDT'],base+32)
            self.assertEqual(len(self.e.s['closed']),1)
            self.assertEqual(D(self.e.s['closed'][0]['pnl']),ledger(self.api.ex)[1])
            self.assertIn('разрешены',self.e.command('/trade'))
            self.assertEqual(len([n for n in self.notes if not isinstance(n,StatusNotice)]),2)
    def test_legacy_acknowledged_stop_is_not_assumed_absent(self):
        t=self.legacy_race();t.setdefault('order_ids',{})['acknowledged']=t['stop_link']
        self.e.tick()
        self.assertIn('IDOLUSDT',self.e.s['trade']);self.assertFalse(self.e.s['closed'])
        self.assertNotIn('flat_reduce_proof',t)
    def test_legacy_unknown_average_is_not_assumed_absent(self):
        t=self.legacy_race();self.api.hist.pop(t['avg_link'],None)
        self.e.tick()
        self.assertIn('IDOLUSDT',self.e.s['trade']);self.assertNotIn('flat_reduce_proof',t)
        self.assertFalse(self.e.s['enabled'])
    def test_reappearing_order_resets_proof(self):
        t=self.legacy_race();self.e.tick();self.assertEqual(t['flat_reduce_proof']['checks'],1)
        link=t['stop_link']
        self.api.os[link]=dict(symbol='IDOLUSDT',orderLinkId=link,orderStatus='Untriggered',side='Sell',qty='10',reduceOnly=True,closeOnTrigger=True)
        self.e.tick()
        self.assertNotIn('flat_reduce_proof',t);self.assertIn('IDOLUSDT',self.e.s['trade'])
        self.assertNotIn(link,self.api.os)
    def test_reappearing_position_resets_proof(self):
        t=self.legacy_race();self.e.tick()
        self.api.ps['IDOLUSDT']=dict(symbol='IDOLUSDT',side='Buy',size='1',avgPrice='10',positionIdx=0,leverage='5')
        self.e.tick()
        self.assertIn('IDOLUSDT',self.e.s['trade']);self.assertNotIn('flat_reduce_proof',t)
        self.assertFalse(self.e.s['closed'])
    def test_cannot_release_missing_fill_ledger(self):
        t=self.legacy_race()
        # Remove confirmed exit from both the saved and exchange histories.
        self.api.ex=[e for e in self.api.ex if e['side']=='Buy']
        t['executions']={e['execId']:e for e in self.api.ex}
        self.e.tick()
        self.assertIn('IDOLUSDT',self.e.s['trade']);self.assertNotIn('flat_reduce_proof',t)
        self.assertFalse(self.e.s['closed'])
