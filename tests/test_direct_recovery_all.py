import tempfile,unittest,time,threading
from unittest.mock import patch,Mock
from decimal import Decimal as D
from engine import Engine,StatusNotice
from state import Store
from bybit import ApiError,TransportError
from strategy import Signal
from test_engine import Fake
from app import LoopWatchdog,supervise
class RecoveryAllTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.store=Store(self.tmp.name,'fake');self.api=Fake();self.notes=[]
        self.move='10'
        self.api.klines=lambda *_:[['0','10','10','10',self.move,'100','1000']]+[['0','10','10','10','10','100','1000']]*19
        self.build()
    def build(self):
        self.e=Engine(self.api,self.store,self.notes.append,hybrid_revision=124,auto_retry_all=True)
        self.e.signal_source='bybit';self.e.source_ready=lambda sig:True
        self.e.boot();self.e.set_live(True)
    def tearDown(self):self.store.close();self.tmp.cleanup()
    def tick(self,n=1):
        for _ in range(n):
            self.e.s['btc_guard_checked_at']=0
            self.e.recovery_next=0;self.e.ensure_recovery_requested();self.e.tick()
    def start(self):
        self.assertIn('Старт сохранён',self.e.command('/trade'));self.tick(1);self.assertFalse(self.e.s['enabled']);self.tick(1);self.assertTrue(self.e.s['enabled'])
    def restart(self):
        self.store.save();self.store.close();self.store=Store(self.tmp.name,'fake');self.build()
        if self.e.s['run_requested']:self.e.fault('restart',True)
    def signal(self,n=1,symbol='TESTUSDT'):
        self.e.handle_bybit_signal(Signal(symbol,'Buy',1,D('3'),time.time(),10**15+n,0,source='bybit',window_seconds=420,source_generation=1))
    def test_initial_and_manual_pause_no_auto(self):
        self.tick(3);self.assertFalse(self.e.s['enabled']);self.assertFalse(self.e.s['run_requested'])
        self.start();self.e.command('/pause');self.e.stop('error',False);self.tick(3);self.restart();self.tick(3)
        self.assertFalse(self.e.s['run_requested']);self.assertFalse(self.e.s['enabled']);self.assertIsNone(self.e.s['recovery'])
    def test_permission_error_rechecks_and_recovers(self):
        self.start();orig=self.api.positions;self.api.positions=lambda:(_ for _ in ()).throw(ApiError(10005,'access denied'))
        self.tick(2);self.assertFalse(self.e.s['enabled']);self.assertTrue(self.e.s['recovery']['auto']);self.signal();self.assertFalse(self.api.created)
        self.api.positions=orig;self.tick();self.assertFalse(self.e.s['enabled']);self.tick();self.assertTrue(self.e.s['enabled'])
        self.assertTrue(any('ТОРГОВЛЯ ВОЗОБНОВЛЕНА' in n for n in self.notes))
    def test_foreign_order_blocks_until_removed_without_touching(self):
        self.start();self.api.os['foreign']=dict(symbol='OTHERUSDT',orderLinkId='foreign',orderStatus='New')
        self.tick(4);self.assertFalse(self.e.s['enabled']);self.assertIn('foreign',self.api.os);self.assertTrue(self.e.s['recovery']['auto'])
        self.api.os.clear();self.tick();self.assertFalse(self.e.s['enabled']);self.tick();self.assertTrue(self.e.s['enabled'])
    def test_wrong_margin_repaired(self):
        self.start();self.e.stop('temporary',True);self.api.account_mode='ISOLATED_MARGIN';self.tick(3);self.assertFalse(self.e.s['enabled'])
        self.api.account_mode='REGULAR_MARGIN';self.tick(2);self.assertTrue(self.e.s['enabled'])
    def test_guard_manual_pause_never_resumes(self):
        self.start();self.move='10.2';self.tick();self.assertTrue(self.e.s['btc_guard']['active']);self.assertFalse(self.e.s['enabled'])
        self.e.command('/pause');self.move='10';self.tick(4);self.assertFalse(self.e.s['enabled']);self.assertFalse(self.e.s['run_requested'])
    def test_guard_recovery_waits_until_calm_and_two_checks(self):
        self.start();self.move='10.2';self.tick();self.tick(3);self.assertFalse(self.e.s['enabled'])
        self.move='10';self.tick();self.assertFalse(self.e.s['enabled']);self.tick();self.assertTrue(self.e.s['enabled'])
    def test_guard_and_api_failure_never_enable_while_guard_active(self):
        self.start();self.move='10.2';self.tick();self.e.stop('API failed',False);self.tick(3);self.assertFalse(self.e.s['enabled'])
        self.move='10';self.tick(2);self.assertTrue(self.e.s['enabled'])
    def test_restart_forgets_cached_confirmation(self):
        self.start();self.e.stop('temporary',False);self.tick();self.assertEqual(self.e.recovery_good,1)
        self.restart();self.tick();self.assertFalse(self.e.s['enabled']);self.tick();self.assertTrue(self.e.s['enabled'])
    def test_start_requested_offline(self):
        self.e.set_live(False);self.assertIn('Старт сохранён',self.e.command('/trade'));self.tick(3);self.assertFalse(self.e.s['enabled'])
        self.e.set_live(True);self.tick(2);self.assertTrue(self.e.s['enabled'])
    def test_unknown_entry_does_not_dup_or_resume(self):
        self.start();self.api.fail_create=True;self.signal();self.tick(3)
        self.assertIn('TESTUSDT',self.e.s['trade']);self.assertEqual(len(self.api.created),1);self.assertFalse(self.e.s['enabled'])
    def test_owned_stop_preserved_through_recovery(self):
        self.start();self.signal();self.tick()
        t=self.e.s['trade']['TESTUSDT'];t['entry_confirmed_at']=time.time()-2
        self.tick(3);link=t['stop_link'];self.assertTrue(t['risk_ready'])
        before=dict(self.api.os[link])
        self.e.stop('unexpected error',False);self.tick();self.assertFalse(self.e.s['enabled'])
        self.tick();self.assertTrue(self.e.s['enabled']);self.assertEqual(t['stop_link'],link)
        self.assertEqual(self.api.os[link],before);self.assertEqual(len(self.api.stop_created),1)
    def test_missing_stop_never_bypassed(self):
        self.start();self.signal();self.tick()
        t=self.e.s['trade']['TESTUSDT'];t['entry_confirmed_at']=time.time()-2
        self.tick(3);link=t['stop_link'];self.api.os.pop(link)
        self.e.stop('stop missing',False);self.tick(3)
        self.assertFalse(self.e.s['enabled']);self.assertIn('TESTUSDT',self.e.s['trade'])
    def test_legacy_hard_episode_migrates_but_pause_does_not(self):
        self.store.data.pop('run_requested',None)
        self.store.data['enabled']=False
        self.store.data['recovery']=dict(reason='old fault',initial_reason='old fault',auto=False,started=time.time())
        self.store.save();self.store.close();self.store=Store(self.tmp.name,'fake');self.build()
        self.assertTrue(self.e.s['run_requested']);self.assertTrue(self.e.s['recovery']['auto'])
        self.tick(2);self.assertTrue(self.e.s['enabled'])
    def test_backoff_does_not_probe(self):
        self.start();self.e.stop('HTTP 403',False);self.api.blocked_until=time.monotonic()+600
        orig=self.api.account;self.api.account=Mock(wraps=orig)
        self.e.recovery_next=0;self.e.try_recovery()
        self.assertFalse(self.api.account.called);self.assertFalse(self.e.s['enabled'])
    def test_stale_btc_read_blocks(self):
        self.start();self.e.s['btc_guard_ok_at']=time.time()-100
        self.api.klines=lambda *_:(_ for _ in ()).throw(TransportError('timeout'))
        self.e.ensure_recovery_requested();self.tick(3);self.assertFalse(self.e.s['enabled'])
        self.assertTrue(self.e.s.get('recovery'))
class WatchdogTests(unittest.TestCase):
    def test_watchdog_only_exits_after_timeout(self):
        now=[0];stop=threading.Event();calls=[];w=LoopWatchdog(stop,mono=lambda:now[0],exit_fn=calls.append,timeout=300)
        now[0]=299;self.assertTrue(w.check());w.beat();now[0]=599;self.assertTrue(w.check());now[0]=600;self.assertFalse(w.check());self.assertEqual(calls,[76])
        stop.set();now[0]=999;self.assertTrue(w.check())
    def test_supervisor_restarts_then_honors_shutdown(self):
        class Stop:
            def __init__(self):self.stopped=False
            def is_set(self):return self.stopped
            def wait(self,delay):
                if delay==.5:self.stopped=True
                return self.stopped
        stop=Stop();first=Mock();first.poll.return_value=76;first.wait.return_value=76
        second=Mock();second.poll.return_value=None;second.wait.return_value=0
        spawn=Mock(side_effect=[first,second])
        supervise(spawn=spawn,stop_event=stop,mono=lambda:0)
        self.assertEqual(spawn.call_count,2);self.assertIn('Watchdog',spawn.call_args_list[1].kwargs['env']['IMPULSE_INTERNAL_RESTART_REASON'])
        second.terminate.assert_called_once();second.kill.assert_not_called()
if __name__=='__main__':unittest.main()
