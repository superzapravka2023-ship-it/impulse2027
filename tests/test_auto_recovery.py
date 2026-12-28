import tempfile,time,unittest
from unittest.mock import patch
from urllib.error import HTTPError
from bybit import Bybit,TransportError,ApiError
from engine import Engine,StatusNotice
from state import Store
from strategy import D,MIN_TURNOVER_24H
from test_engine import Fake

class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.d=tempfile.TemporaryDirectory()
        self.store=Store(self.d.name,'demo')
        self.api=Fake();self.notes=[]
        self.e=Engine(self.api,self.store,self.notes.append,new_time_stop=False)
        self.e.boot();self.e.set_live(True);self.e.s['enabled']=True
    def tearDown(self):
        self.store.close();self.d.cleanup()
    def signal(self,i,symbol='JCTUSDT'):
        self.e.handle_message(i,time.time(),f'🟢 {symbol} up to 3.5%')
    def open(self):
        self.signal(1);self.e.tick();self.e.tick()
        return self.e.s['trade']['JCTUSDT']
    def notices(self):
        return [n for n in self.notes if isinstance(n,StatusNotice)]
    def pass_tick(self):
        self.e.recovery_next=0;self.e.tick()
    def restart(self):
        self.store.save();self.store.close()
        self.store=Store(self.d.name,'demo')
        self.e=Engine(self.api,self.store,self.notes.append,new_time_stop=False);self.e.boot();self.e.set_live(True)
    def test_screenshot_error_then_two_fresh_checks(self):
        t=self.open();link=t['stop_link'];original=self.api.ticker
        self.api.ticker=lambda _: (_ for _ in ()).throw(TransportError('URLError'))
        self.e.tick();self.assertFalse(self.e.s['enabled'])
        self.assertTrue(self.e.s['recovery']['auto'])
        self.assertIn('JCTUSDT: ошибка сверки',self.notices()[0]);self.assertIn('URLError',self.notices()[0])
        self.signal(2,'NEWUSDT');self.assertNotIn('NEWUSDT',self.api.ps)
        self.e.tick();self.assertEqual(len(self.notices()),1)
        self.api.ticker=original
        self.pass_tick();self.assertFalse(self.e.s['enabled']);self.assertEqual(self.e.recovery_good,1)
        self.e.tick();self.assertFalse(self.e.s['enabled']) # interval not elapsed
        self.pass_tick();self.assertTrue(self.e.s['enabled']);self.assertIsNone(self.e.s['recovery'])
        self.assertEqual(len(self.notices()),2);self.assertIn('Входы разрешены',self.notices()[1])
        self.assertEqual(t['stop_link'],link);self.assertIn(link,self.api.os)
        self.api.quote['turnover24h']='749999'
        self.signal(3,'LOWUSDT');self.assertNotIn('LOWUSDT',self.api.ps)
        self.api.quote['turnover24h']='750000'
        self.signal(4,'NEWERUSDT');self.assertIn('NEWERUSDT',self.api.ps)
    def test_no_positions_api_recovers(self):
        original=self.api.positions
        self.api.positions=lambda: (_ for _ in ()).throw(TransportError('URLError'))
        self.e.tick();self.assertFalse(self.e.s['enabled'])
        self.api.positions=original
        self.pass_tick();self.assertFalse(self.e.s['enabled'])
        self.pass_tick();self.assertTrue(self.e.s['enabled'])
    def test_channel_loss_and_healthy_return(self):
        self.e.set_live(False);self.e.set_live(False)
        self.assertEqual(len(self.notices()),1);self.assertFalse(self.e.s['enabled'])
        self.pass_tick();self.pass_tick()
        self.assertFalse(self.e.s['enabled'])
        self.e.set_live(True);self.pass_tick();self.pass_tick()
        self.assertTrue(self.e.s['enabled']);self.assertEqual(len(self.notices()),2)
    def test_manual_pause_revokes_auto(self):
        self.e.stop('temporary',True);self.pass_tick()
        self.e.command('/pause');self.pass_tick();self.pass_tick()
        self.assertFalse(self.e.s['enabled']);self.assertIsNone(self.e.s['recovery'])
        self.restart();self.pass_tick();self.pass_tick();self.assertFalse(self.e.s['enabled'])
        self.assertIn('разрешены',self.e.command('/trade'))
    def test_existing_disabled_never_arms_recovery(self):
        self.e.s['enabled']=False
        self.e.stop('temporary',True);self.pass_tick();self.pass_tick()
        self.assertIsNone(self.e.s['recovery']);self.assertFalse(self.e.s['enabled'])
        self.assertEqual(len(self.notices()),0)
    def test_pause_persists_and_notifications_are_acknowledged(self):
        self.e.stop('temporary',True)
        notice=self.notices()[0];self.e.ack_notice(notice.notice_id)
        self.restart();self.assertEqual(len(self.notices()),1)
        self.pass_tick();self.pass_tick();self.assertTrue(self.e.s['enabled'])
        self.assertEqual(len(self.notices()),2)
        resumed=self.notices()[-1]
        self.restart();self.assertEqual(self.notices()[-1].notice_id,resumed.notice_id)
        self.e.ack_notice(resumed.notice_id);self.assertFalse(self.e.s['status_outbox'])
    def test_foreign_position_cannot_auto_resume(self):
        self.e.stop('temporary',True)
        self.api.ps['OTHERUSDT']=dict(symbol='OTHERUSDT',side='Buy',size='1',positionIdx=0,leverage='5')
        self.pass_tick();self.assertFalse(self.e.s['recovery']['auto'])
        self.api.ps.clear()
        self.pass_tick();self.pass_tick();self.assertFalse(self.e.s['enabled'])
        self.assertEqual(len(self.notices()),2);self.assertIn('ручная проверка',self.notices()[-1])
        self.assertIn('разрешены',self.e.command('/trade'))
    def test_wrong_margin_is_manual_hold(self):
        self.e.stop('temporary',True);self.api.account_mode='ISOLATED_MARGIN'
        self.pass_tick();self.assertFalse(self.e.s['recovery']['auto'])
        self.api.account_mode='REGULAR_MARGIN';self.pass_tick();self.pass_tick()
        self.assertFalse(self.e.s['enabled'])
    def test_unknown_entry_never_frees_slot(self):
        self.api.fail_create=True;self.signal(1)
        self.pass_tick();self.pass_tick()
        self.assertFalse(self.e.s['enabled']);self.assertIn('JCTUSDT',self.e.s['trade'])
        self.assertEqual(len(self.api.created),1)
    def test_unconfirmed_stop_cannot_resume(self):
        t=self.open();self.e.stop('temporary',True)
        stop=t['stop_link'];self.api.os.pop(stop)
        self.pass_tick();self.pass_tick()
        self.assertFalse(self.e.s['enabled']);self.assertIn('JCTUSDT',self.e.s['trade'])
        self.assertEqual(len(self.api.stop_created),1)
    def test_restart_does_not_count_cached_pass(self):
        self.e.stop('temporary',True);self.pass_tick();self.assertEqual(self.e.recovery_good,1)
        self.restart();self.pass_tick();self.assertFalse(self.e.s['enabled'])
        self.pass_tick();self.assertTrue(self.e.s['enabled'])
    def test_second_snapshot_changed_prevents_recovery(self):
        self.e.stop('temporary',True);orig=self.api.positions
        calls=[0]
        def positions():
            calls[0]+=1
            if calls[0]==3:
                return [dict(symbol='OTHERUSDT',side='Buy',size='1',positionIdx=0,leverage='5')]
            return orig()
        self.api.positions=positions
        self.pass_tick();self.assertFalse(self.e.s['enabled']);self.assertFalse(self.e.s['recovery']['auto'])
    def test_hard_error_never_arms_auto_resume(self):
        original=self.api.positions
        self.api.positions=lambda: (_ for _ in ()).throw(ApiError(10005,'Permission denied'))
        self.e.tick();self.assertFalse(self.e.s['recovery']['auto'])
        self.api.positions=original;self.pass_tick();self.pass_tick();self.assertFalse(self.e.s['enabled'])
    def test_failed_check_resets_success_count(self):
        self.e.stop('temporary',True);self.pass_tick();self.assertEqual(self.e.recovery_good,1)
        original=self.api.account
        self.api.account=lambda: (_ for _ in ()).throw(TransportError('URLError'))
        self.pass_tick();self.assertEqual(self.e.recovery_good,0)
        self.api.account=original;self.pass_tick();self.assertFalse(self.e.s['enabled'])
        self.pass_tick();self.assertTrue(self.e.s['enabled'])

class APIRecoveryTests(unittest.TestCase):
    def test_403_uses_backoff_and_requires_manual(self):
        api=Bybit('fake','fake')
        err=HTTPError('https://api-demo.bybit.com',403,'Forbidden',None,None)
        with patch('bybit.urllib.request.urlopen',side_effect=err) as url:
            with self.assertRaises(TransportError) as cm:api.positions()
            self.assertFalse(cm.exception.retryable)
            with self.assertRaises(TransportError):api.positions()
            self.assertEqual(url.call_count,1)
    def test_malformed_list_is_not_empty_account(self):
        api=Bybit('fake','fake')
        with patch.object(api,'call',return_value={}):
            with self.assertRaises(TransportError):api.positions()

class TelegramStatusTests(unittest.TestCase):
    def test_status_notice_retried_and_acknowledged(self):
        import app,queue,threading,itertools
        incoming=queue.Queue();outgoing=queue.Queue()
        tg=app.TG('fake',1,outgoing,incoming);sent=[];attempts=[]
        done=threading.Event()
        def send(text):
            attempts.append(text.notice_id)
            if len(attempts)==1:raise RuntimeError('Telegram transport: URLError')
            sent.append(text.notice_id)
            if text.notice_id==2:done.set()
        tg.send=send
        outgoing.put(StatusNotice('pause',1));outgoing.put(StatusNotice('resume',2))
        counter=itertools.count(step=20)
        with patch.object(app,'stop',done),patch('app.time.monotonic',side_effect=lambda:next(counter)):
            thread=threading.Thread(target=tg.notify_loop);thread.start();thread.join(5)
            if thread.is_alive():done.set();thread.join(2)
        self.assertEqual(attempts,[1,1,2]);self.assertEqual(sent,[1,2])
        self.assertEqual(incoming.get_nowait(),('notice_ack',1))
        self.assertEqual(incoming.get_nowait(),('notice_ack',2))

if __name__=='__main__':unittest.main()
