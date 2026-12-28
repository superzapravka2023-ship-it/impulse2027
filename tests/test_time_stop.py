import time,tempfile,unittest
from unittest.mock import patch
from engine import Engine, TIME_STOP_SECONDS, StatusNotice
from strategy import D,NEW_LOSS_FLOOR
from state import Store
from bybit import ApiError,TransportError
from test_engine import Fake

class TimerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.store=Store(self.tmp.name,'demo');self.api=Fake();self.notes=[]
        self.e=Engine(self.api,self.store,self.notes.append,negative_timer=False);self.e.boot();self.e.set_live(True);self.e.s['enabled']=True
    def tearDown(self):self.store.close();self.tmp.cleanup()
    def signal(self,i=1,sym='BELUSDT',side='Buy'):
        c,word=('🟢','up') if side=='Buy' else ('🔴','down')
        self.e.handle_message(i,time.time(),f'{c} {sym} {word} to 3.5%')
        return self.e.s['trade'][sym]
    def open(self,side='Buy'):
        t=self.signal(side=side);self.e.tick();self.e.tick();return t
    def restart(self):
        self.store.save();self.store.close();self.store=Store(self.tmp.name,'demo')
        self.e=Engine(self.api,self.store,self.notes.append,negative_timer=False);self.e.boot();self.e.set_live(True)
    def expire(self,t):
        t['timer_started_ms']=int((time.time()-TIME_STOP_SECONDS-1)*1000)
        # The persisted timestamp never gets extended by newly fetched execution times.
        self.e.save()
    def tick(self):self.e.recovery_next=0;self.e.tick()
    def settle(self,t):
        self.tick();self.tick();t['settle_since']=time.time()-10;self.tick()
    def test_new_timer_no_negative_stop_and_average(self):
        t=self.open()
        self.assertTrue(t['timer_only']);self.assertEqual(t['timer_seconds'],28800)
        self.assertTrue(t['risk_ready']);self.assertEqual(t['stop_state'],'timer')
        self.assertIsNone(t['stop_link']);self.assertFalse(self.api.stop_created)
        self.assertIn(t['avg_link'],self.api.os)
        self.assertIn('денежного стопа нет',self.e.command('/positions'))
        self.assertTrue(self.e.recovery_verified())
    def test_expired_long_cancels_average_then_reduce_only_exit_and_counts(self):
        t=self.open();self.expire(t)
        self.api.quote.update(bid1Price='9.7',ask1Price='9.701',lastPrice='9.7')
        self.tick()
        self.assertNotIn(t['avg_link'],self.api.os)
        self.assertFalse(self.api.market_exits)
        self.assertTrue(t['timer_exit_pending'])
        self.tick()
        self.assertEqual(len(self.api.market_exits),1)
        self.assertEqual(self.api.market_exits[-1][1],'Sell')
        self.assertNotIn('BELUSDT',self.api.ps)
        self.settle(t)
        r=self.e.s['closed'][-1]
        self.assertTrue(r['time_exit']);self.assertFalse(r['hard_stop_exit'])
        self.assertIsNone(r['loss_floor'])
        self.assertTrue(any('TIME STOP' in n for n in self.notes))
        self.assertIn('по таймеру 1',self.e.command('/stats'))
        self.assertTrue(self.e.s['enabled'])
    def test_expired_short_reduce_buy(self):
        t=self.open('Sell');self.expire(t);self.tick();self.tick()
        self.assertEqual(self.api.market_exits[-1][1],'Buy')
        self.assertNotIn('BELUSDT',self.api.ps)
    def test_average_does_not_restart_clock(self):
        t=self.open();stamp=t['timer_started_ms']
        avg=self.api.os[t['avg_link']]
        self.api.quote.update(bid1Price='9.79',ask1Price='9.791',lastPrice='9.79')
        self.api.fill('BELUSDT','Buy',avg['qty'],avg['price'],avg['orderLinkId'])
        self.tick();self.tick()
        self.assertEqual(t['timer_started_ms'],stamp)
        q=self.api.ps['BELUSDT']['size'];self.expire(t);self.tick()
        self.assertEqual(D(self.api.market_exits[-1][2]),D(q))
    def test_positive_stop_exempts_deadline(self):
        t=self.open()
        self.api.quote.update(bid1Price='10.06',ask1Price='10.061',lastPrice='10.06')
        self.tick();self.tick();link=t['stop_link']
        self.assertGreater(D(t['confirmed_floor']),0)
        self.expire(t);self.tick()
        self.assertIn(link,self.api.os);self.assertFalse(self.api.market_exits)
        self.assertTrue(t['risk_ready'])
        self.assertTrue(self.e.recovery_verified())
        self.api.quote.update(bid1Price='11',ask1Price='11.001',lastPrice='11')
        self.tick();self.tick();self.assertGreater(D(t['confirmed_floor']),D('8'))
    def test_restart_preserves_timer_and_does_not_install_negative_stop(self):
        t=self.open();stamp=t['timer_started_ms']
        self.restart();self.assertTrue(self.e.timer_boot_pending)
        self.assertFalse(self.e.ready)
        self.tick();t=self.e.s['trade']['BELUSDT']
        self.assertFalse(self.e.timer_boot_pending);self.assertTrue(self.e.ready)
        self.assertEqual(t['timer_started_ms'],stamp);self.assertFalse(self.api.stop_created)
    def test_restart_expired_timer_blocks_entries_until_exit(self):
        t=self.open();self.expire(t);self.restart()
        self.e.handle_message(2,time.time(),'🟢 OTHERUSDT up to 3.5%')
        self.assertNotIn('OTHERUSDT',self.api.ps)
        t=self.e.s['trade']['BELUSDT'];self.tick();self.tick();self.settle(t)
        self.assertFalse(self.e.timer_boot_pending);self.assertTrue(self.e.ready)
        self.assertEqual(len(self.api.market_exits),1)
    def test_expiry_while_manual_pause_closes_but_never_resumes(self):
        t=self.open();self.e.command('/pause');self.expire(t);self.tick();self.settle(t)
        self.assertFalse(self.e.s['enabled']);self.assertEqual(len(self.api.market_exits),1)
    def test_expired_does_not_require_ticker(self):
        t=self.open();self.expire(t)
        self.api.ticker=lambda _:(_ for _ in ()).throw(TransportError('URLError'))
        self.tick();self.tick()
        self.assertEqual(len(self.api.market_exits),1)
    def test_late_average_fill_after_cancel_uses_fresh_size(self):
        t=self.open();self.expire(t);avg=self.api.os[t['avg_link']].copy()
        oldcancel=self.api.cancel
        def late(sym,lid):
            if lid==t['avg_link']:self.api.fill(sym,'Buy',avg['qty'],avg['price'],lid)
            else:oldcancel(sym,lid)
        self.api.cancel=late
        self.tick();self.assertFalse(self.api.market_exits)
        q=D(self.api.ps['BELUSDT']['size']);self.tick()
        self.assertEqual(D(self.api.market_exits[-1][2]),q)
    def test_unknown_average_order_prevents_market_exit(self):
        t=self.open();self.expire(t);self.tick()
        self.api.hist.pop(t['avg_link'],None)
        self.tick()
        self.assertFalse(self.api.market_exits)
        self.assertTrue(t['timer_exit_pending'])
    def test_unknown_market_order_never_resubmitted_blindly(self):
        t=self.open();self.expire(t);self.tick()
        def fail(s,side,q,link):
            self.api.market_exits.append((s,side,q,link));raise TransportError('URLError')
        self.api.market_exit=fail
        self.tick();self.tick();self.tick()
        self.assertEqual(len(self.api.market_exits),1);self.assertFalse(self.e.s['enabled'])
        self.assertIn('BELUSDT',self.e.s['trade'])
    def test_definite_zero_fill_rejection_retries_with_new_id(self):
        t=self.open();self.expire(t);self.tick()
        original=self.api.market_exit
        def reject(s,side,q,link):
            self.api.market_exits.append((s,side,q,link));raise ApiError(110017,'reduce only')
        self.api.market_exit=reject;self.tick()
        t['explicit_reduce_rejects'][t['stop_link']]['time']=time.time()-3
        t['stop_market_at']=time.time()-3;self.api.market_exit=original
        self.tick();self.assertEqual(len(self.api.market_exits),2)
        self.assertNotEqual(self.api.market_exits[0][3],self.api.market_exits[1][3])
        self.assertNotIn('BELUSDT',self.api.ps)
    def test_legacy_stop_survives_upgrade(self):
        self.e.new_time_stop=False;t=self.open();link=t['stop_link'];old=dict(self.api.os[link])
        self.restart();self.tick()
        self.assertFalse(self.e.s['trade']['BELUSDT'].get('timer_only'))
        self.assertEqual(self.api.os[link],old)
        n=self.signal(2,'NEWUSDT');self.tick();self.tick()
        self.assertTrue(n['timer_only']);self.assertIsNone(n['stop_link'])
    def test_api_recovery_with_timer_position(self):
        t=self.open();self.e.stop('temporary',True)
        self.tick();self.tick()
        self.assertTrue(self.e.s['enabled'])
        self.assertIn('BELUSDT',self.api.ps)
        self.assertFalse(self.api.stop_created)
    def test_missing_entry_history_repair_applies_timer(self):
        t=self.signal();row=self.api.ex.pop()
        self.api.hist[t['entry']].update(side='Buy',cumExecQty=row['execQty'],cumExecValue=str(D(row['execQty'])*D(row['execPrice'])),cumFeeDetail={'USDT':row['execFee']},orderId='exchange-entry')
        self.tick();self.tick()
        self.assertTrue(t['risk_ready']);self.assertEqual(t['timer_started_ms'],t['entry_sent_ms'])
        self.assertFalse(self.api.stop_created)
    def test_deadline_wins_if_first_profit_only_arrives_at_deadline(self):
        t=self.open();self.expire(t)
        self.api.quote.update(bid1Price='10.5',ask1Price='10.501',lastPrice='10.5')
        self.tick();self.tick()
        self.assertTrue(t['timer_exit_pending'])
        self.assertFalse(self.api.stop_created)
        self.assertEqual(len(self.api.market_exits),1)
    def test_partial_exit_reconciles_remaining_quantity_and_resumes(self):
        t=self.open();self.expire(t);self.tick()
        original=self.api.market_exit
        def partial(sym,side,qty,link):
            self.api.market_exits.append((sym,side,qty,link))
            q=D(qty)/2
            self.api.fill(sym,side,q,'9.8',link,False)
            self.api.hist[link]['orderStatus']='PartiallyFilledCanceled'
            return {'orderId':'exchange-'+link}
        self.api.market_exit=partial;self.tick()
        remaining=self.api.ps['BELUSDT']['size']
        self.assertTrue(t['timer_exit_pending'])
        t['stop_market_at']=time.time()-3;self.api.market_exit=original;self.tick()
        self.assertEqual(D(self.api.market_exits[-1][2]),D(remaining))
        self.assertEqual(len(self.api.market_exits),2)
        self.settle(t);self.assertTrue(self.e.s['closed'][-1]['time_exit'])
    def test_restart_uncertain_timer_submission_does_not_duplicate(self):
        t=self.open();self.expire(t);self.tick()
        def unknown(sym,side,q,link):
            self.api.market_exits.append((sym,side,q,link))
            raise TransportError('URLError')
        self.api.market_exit=unknown;self.tick()
        lid=t['stop_link'];self.restart();self.tick()
        self.assertEqual(self.e.s['trade']['BELUSDT']['stop_link'],lid)
        self.assertEqual(len(self.api.market_exits),1)
        self.assertFalse(self.e.s['enabled'])
