import unittest,time,tempfile
from unittest.mock import patch
from engine import Engine,StatusNotice
from strategy import D,ledger
from state import Store
from test_engine import Fake

class ActiveRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.store=Store(self.tmp.name,'demo')
        self.api=Fake();self.notes=[]
        self.e=Engine(self.api,self.store,self.notes.append,new_time_stop=False)
        self.e.boot();self.e.set_live(True);self.e.s['enabled']=True
    def tearDown(self):
        self.store.close();self.tmp.cleanup()
    def enter(self,side='Buy'):
        self.e.handle_message(1,time.time(),('🟢 BELUSDT up' if side=='Buy' else '🔴 BELUSDT down')+' to 3.5%')
        return self.e.s['trade']['BELUSDT']
    def terminal(self,t,row):
        link=row['orderLinkId']
        self.api.hist[link].update(orderId='ex-'+link,side=row['side'],cumExecValue=str(D(row['execQty'])*D(row['execPrice'])),cumFeeDetail={'USDT':row['execFee']},updatedTime=row['execTime'])
    def tick(self):
        self.e.recovery_next=0;self.e.tick()
    def test_bel_missing_entry_six_hours_later_profit_restores_protection_and_resumes(self):
        t=self.enter();row=self.api.ex.pop()
        self.assertNotIn('v9_migrated_at',t)
        self.tick()
        t['risk_unconfirmed_since']=time.time()-31
        t['ledger_since']=time.time()-31
        self.tick()
        self.assertFalse(self.e.s['enabled'])
        self.assertIsNone(t['stop_link'])
        # Simulate missing execution endpoint but complete terminal order
        # history arriving after six hours, when profit has reached $14+.
        self.terminal(t,row)
        self.api.quote.update(bid1Price='11.45',ask1Price='11.451',lastPrice='11.45')
        base=time.time()+21600
        with patch('engine.time.time',return_value=base):
            self.tick()
            self.assertEqual(len(self.api.stop_created),1)
            self.assertFalse(self.e.s['enabled'])
            self.assertIn('BELUSDT',self.api.ps)
            self.assertGreaterEqual(D(t['floor_goal']),D('14'))
        with patch('engine.time.time',return_value=base+11):
            self.tick()
            self.assertTrue(t['risk_ready'])
            self.assertEqual(D(t['confirmed_floor']),D(t['floor_goal']))
            self.assertEqual(D(self.api.os[t['stop_link']]['qty']),D(self.api.ps['BELUSDT']['size']))
        with patch('engine.time.time',return_value=base+22):
            self.tick()
        self.assertTrue(self.e.s['enabled'])
        self.assertEqual(len(self.api.stop_created),1)
        self.assertFalse(self.api.market_exits)
        self.assertEqual(len([n for n in self.notes if isinstance(n,StatusNotice)]),2)
        # When individual history finally arrives, aggregate is not double-counted.
        self.api.ex.append(row)
        t['exec_until']=0
        self.tick()
        self.assertEqual(ledger(self.e.flat_executions(t))[0],D(self.api.ps['BELUSDT']['size']))
        self.assertEqual(ledger(self.e.flat_executions(t))[1],ledger([row])[1])
    def test_missing_entry_uses_exact_order_id_when_link_omitted(self):
        t=self.enter();row=self.api.ex.pop()
        self.terminal(t,row)
        row['orderId']=self.api.hist[t['entry']]['orderId'];row['orderLinkId']=''
        self.api.executions_for_order=lambda s,oid,start,end:[row] if oid==row['orderId'] else []
        self.tick();self.tick()
        self.assertTrue(t['risk_ready'])
        self.assertEqual(t['executions'][row['execId']]['orderLinkId'],t['entry'])
        self.assertEqual(len(self.api.stop_created),1)
    def test_missing_link_in_live_execution_is_recoverable_not_foreign(self):
        t=self.enter();row=self.api.ex[0]
        self.terminal(t,row);row['orderId']=self.api.hist[t['entry']]['orderId'];row['orderLinkId']=''
        self.tick();self.tick();self.tick()
        self.assertTrue(t['risk_ready'])
        self.assertFalse(t.get('unmapped_exec'))
        self.assertTrue(self.e.s['enabled'])
    def test_unmapped_execution_remains_paused_until_identity_verified(self):
        t=self.enter();row=self.api.ex[0];row['orderLinkId']='';row['orderId']='unknown'
        self.tick();self.tick();self.tick()
        self.assertFalse(self.e.s['enabled'])
        self.assertTrue(t['unmapped_exec'])
        self.assertFalse(self.api.stop_created)
        self.assertFalse(self.api.market_exits)
    def test_partial_entry_uses_cumulative_exchange_values_only_once(self):
        t=self.enter('Sell');row=self.api.ex[0].copy()
        self.terminal(t,row)
        self.api.ex[0]['execQty']=str(D(row['execQty'])/2)
        self.api.ex[0]['execFee']=str(D(row['execFee'])/2)
        self.tick();self.tick()
        self.assertTrue(t['risk_ready'])
        self.assertEqual(ledger(self.e.flat_executions(t))[0],ledger([row])[0])
        self.assertEqual(ledger(self.e.flat_executions(t))[1],ledger([row])[1])
        self.api.ex[0]=row;t['exec_until']=0;self.tick()
        self.assertEqual(ledger(self.e.flat_executions(t))[1],ledger([row])[1])
    def test_incomplete_fee_cannot_fake_exact_ledger(self):
        t=self.enter();row=self.api.ex.pop()
        self.terminal(t,row);self.api.hist[t['entry']].pop('cumFeeDetail')
        self.tick();t['risk_unconfirmed_since']=time.time()-31;self.tick()
        self.assertFalse(self.e.s['enabled'])
        self.assertIsNone(t['stop_link'])
    def test_missing_average_fills_recover_full_protection(self):
        t=self.enter();self.tick();self.tick()
        old=t['stop_link'];avg=self.api.os[t['avg_link']]
        self.api.quote.update(bid1Price='9.79',ask1Price='9.791',lastPrice='9.79')
        self.api.fill('BELUSDT','Buy',avg['qty'],avg['price'],avg['orderLinkId'])
        row=self.api.ex.pop();self.terminal(t,row)
        self.tick();self.tick()
        self.assertTrue(t['risk_ready'])
        self.assertEqual(t['stop_link'],old)
        self.assertEqual(D(self.api.os[old]['qty']),D(self.api.ps['BELUSDT']['size']))
        self.assertEqual(len(self.api.stop_created),1)
    def test_unknown_foreign_order_never_adopted(self):
        t=self.enter();self.tick();self.tick()
        self.api.os['foreign']=dict(symbol='BELUSDT',orderId='foreign-id',orderLinkId='',side='Sell',qty='1',orderStatus='New',reduceOnly=True)
        self.tick()
        self.assertFalse(self.e.s['enabled'])
        self.assertFalse(self.e.s['recovery']['auto'])
        self.assertIn('foreign',self.api.os)
    def test_exact_saved_stop_id_recovers_omitted_link_in_open_orders(self):
        t=self.enter();self.tick();self.tick();lid=t['stop_link']
        self.api.os[lid]['orderId']='exchange-'+lid
        self.api.os[lid]['orderLinkId']=''
        self.tick()
        self.assertTrue(self.e.s['enabled'])
        self.assertTrue(t['risk_ready'])
        self.assertEqual(len(self.api.stop_created),1)
    def test_manual_pause_does_not_resume_after_ledger_repair(self):
        t=self.enter();row=self.api.ex.pop();self.terminal(t,row)
        self.e.command('/pause')
        self.tick();self.tick();self.tick()
        self.assertTrue(t['risk_ready'])
        self.assertFalse(self.e.s['enabled'])
        self.assertFalse(self.e.s.get('recovery'))

    def test_exact_saved_id_recovers_history_omitted_link(self):
        t=self.enter();row=self.api.ex.pop();self.terminal(t,row)
        oid=self.api.hist[t['entry']]['orderId'];t['order_ids']={oid:t['entry']}
        self.api.hist[t['entry']]['orderLinkId']=''
        original=self.api.order
        self.api.order=lambda s,l:None if l==t['entry'] else original(s,l)
        self.tick();self.tick()
        self.assertTrue(t['risk_ready'])
        self.assertEqual(D(self.api.os[t['stop_link']]['qty']),D(self.api.ps['BELUSDT']['size']))

    def test_fresh_position_changed_during_history_replay_defers_stop(self):
        t=self.enter();row=self.api.ex.pop();self.terminal(t,row)
        pos=self.api.positions
        calls=[0]
        def positions():
            calls[0]+=1
            if calls[0]==2:
                return [{**x,'size':'1'} for x in pos()]
            return pos()
        self.api.positions=positions
        self.tick()
        self.assertFalse(self.api.stop_created)
        self.api.positions=pos
        self.tick();self.tick()
        self.assertTrue(t['risk_ready'])
