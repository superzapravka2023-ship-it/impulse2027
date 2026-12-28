import unittest,tempfile,time
from unittest.mock import patch
from engine import Engine
from state import Store
from strategy import D
from bybit import TransportError
from app import command_reply,StatisticsReply
from test_engine import Fake

class NegativeTimerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.store=Store(self.tmp.name,'demo')
        self.api=Fake();self.notes=[];self.e=Engine(self.api,self.store,self.notes.append,hybrid=False)
        self.e.boot();self.e.set_live(True);self.e.s['enabled']=True
        self.clock=1000.0;self.p=patch('engine.time.monotonic',side_effect=lambda:self.clock);self.p.start()
    def tearDown(self):
        self.p.stop();self.store.close();self.tmp.cleanup()
    def tick(self,delta=1):
        self.clock+=delta;self.e.tick()
    def price(self,bid,ask=None):
        self.api.quote.update(bid1Price=str(bid),ask1Price=str(ask if ask is not None else D(str(bid))+D('.001')),lastPrice=str(bid))
    def open(self,side='Buy'):
        dot,word=('🟢','up') if side=='Buy' else ('🔴','down')
        self.e.handle_message(1,time.time(),f'{dot} BELUSDT {word} to 3.5%')
        self.tick();self.tick()
        return self.e.s['trade']['BELUSDT']
    def elapse(self,seconds):
        while seconds>0:
            step=min(10,seconds);self.tick(step);seconds-=step
    def restart(self):
        self.store.save();self.store.close();self.store=Store(self.tmp.name,'demo')
        self.e=Engine(self.api,self.store,self.notes.append,hybrid=False);self.e.boot();self.e.set_live(True)
    def settle(self,t):
        self.tick();self.tick();t['settle_since']=time.time()-10;self.tick()
    def test_continuous_negative_closes_after_120_not_before_and_logs(self):
        t=self.open();self.assertEqual(t['timer_seconds'],120);self.assertIsNone(t['stop_link']);self.assertTrue(t['risk_ready'])
        self.elapse(118);self.assertFalse(self.api.market_exits)
        self.tick(1);self.assertTrue(t['timer_exit_pending']);self.assertFalse(self.api.market_exits)
        self.tick();self.assertEqual(len(self.api.market_exits),1);self.settle(t)
        self.assertEqual(self.e.s['closed'][0]['timer_mode'],'negative_continuous')
        self.assertTrue(self.e.s['closed'][0]['time_exit'])
        self.assertIn('по таймеру 1',self.e.command('/stats'))
    def test_positive_at_119_seconds_resets_and_new_negative_gets_full_two_minutes(self):
        t=self.open();self.elapse(117)
        self.price('10.042');self.tick() # clean +~.25, not ladder activation
        self.assertGreater(D(t['negative_net']),0)
        self.assertNotIn('negative_since',t);self.assertEqual(D(t['floor_goal']),0)
        self.elapse(20);self.assertFalse(self.api.market_exits)
        self.price('10');self.tick();start=t['negative_since']
        self.elapse(119);self.assertFalse(t.get('timer_exit_pending'))
        self.assertEqual(t['negative_since'],start)
        self.tick();self.tick();self.assertEqual(len(self.api.market_exits),1)
    def test_short_positive_and_negative_timer(self):
        t=self.open('Sell');self.price('9.957','9.958');self.tick()
        self.assertGreater(D(t['negative_net']),0);self.assertNotIn('negative_since',t)
        self.price('10','10.001');self.tick();self.elapse(120);self.tick()
        self.assertEqual(self.api.market_exits[0][1],'Buy')
    def test_ladder_exemption_never_expires(self):
        t=self.open();self.price('10.07');self.tick();self.tick()
        self.assertGreaterEqual(D(t['confirmed_floor']),D('.30'))
        self.assertNotIn('negative_since',t);link=t['stop_link']
        self.elapse(180);self.assertFalse(self.api.market_exits);self.assertIn(link,self.api.os)
        self.price('11.2');self.tick();self.tick();self.assertGreater(D(t['confirmed_floor']),D('10'))
    def test_price_recovers_during_cancel_not_closed(self):
        t=self.open();self.elapse(119);self.assertTrue(t['timer_exit_pending'])
        self.price('10.042');self.tick()
        self.assertFalse(t.get('timer_exit_pending'));self.assertFalse(t.get('stop_exit_pending'))
        self.assertFalse(self.api.market_exits);self.assertTrue(t['risk_ready'])
    def test_second_quote_at_submission_recovers_no_market_order(self):
        t=self.open();self.elapse(119);self.assertTrue(t['timer_exit_pending'])
        old=self.api.quote.copy();positive={**old,'bid1Price':'10.042','ask1Price':'10.043','lastPrice':'10.042'}
        quotes=iter([old,positive]);self.api.ticker=lambda _:next(quotes,positive)
        self.tick();self.assertFalse(self.api.market_exits);self.assertFalse(t.get('timer_exit_pending'))
    def test_restart_breaks_continuity_not_pending_market(self):
        t=self.open();self.elapse(90);self.restart();t=self.e.s['trade']['BELUSDT']
        self.assertNotIn('negative_since',t);self.tick();start=t['negative_since']
        self.elapse(119);self.assertFalse(self.api.market_exits);self.assertEqual(t['negative_since'],start)
        self.tick();self.tick();self.assertEqual(len(self.api.market_exits),1)
    def test_quote_gap_restarts_clock(self):
        t=self.open();self.elapse(90);prev=t['negative_since'];self.tick(31)
        self.assertGreater(t['negative_since'],prev);self.assertFalse(self.api.market_exits)
    def test_quote_error_restarts_clock(self):
        t=self.open();self.elapse(90);original=self.api.ticker
        self.api.ticker=lambda _:(_ for _ in ()).throw(TransportError('URLError'));self.tick()
        self.assertNotIn('negative_since',t);self.api.ticker=original;self.tick()
        self.assertEqual(t['negative_since'],self.clock);self.assertFalse(self.api.market_exits)
    def test_unknown_market_intent_no_duplicate_after_restart(self):
        t=self.open();self.elapse(119)
        def fail(s,side,q,link):
            self.api.market_exits.append((s,side,q,link));raise TransportError('URLError')
        self.api.market_exit=fail;self.tick();self.assertEqual(len(self.api.market_exits),1)
        lid=t['stop_link'];self.restart();self.price('10.05');self.tick()
        self.assertEqual(self.e.s['trade']['BELUSDT']['stop_link'],lid)
        self.assertEqual(len(self.api.market_exits),1)
    def test_average_fill_recomputes_clean_pnl(self):
        t=self.open();self.elapse(60);avg=self.api.os[t['avg_link']]
        self.price('9.8');self.api.fill('BELUSDT','Buy',avg['qty'],avg['price'],avg['orderLinkId'])
        self.tick();self.price('9.92');self.tick()
        self.assertGreater(D(t['negative_net']),0);self.assertNotIn('negative_since',t)
        self.assertFalse(self.api.market_exits)
    def test_manual_pause_still_monitors_timer(self):
        t=self.open();self.e.command('/pause');self.elapse(119);self.tick()
        self.assertEqual(len(self.api.market_exits),1);self.assertFalse(self.e.s['enabled'])
    def test_no_hard_stop_or_limit_for_new_cycle(self):
        t=self.open();self.assertEqual(t['timer_mode'],'negative_continuous')
        self.assertEqual(t['tp_links'],[]);self.assertEqual(t['stop_links'],[]);self.assertTrue(self.e.recovery_verified())
    def test_legacy_eight_hour_cohort_unchanged(self):
        self.e.negative_timer=False;t=self.open();stamp=t['timer_started_ms'];self.restart();self.tick()
        t=self.e.s['trade']['BELUSDT'];self.assertEqual(t['timer_seconds'],28800);self.assertEqual(t['timer_started_ms'],stamp)
        self.assertFalse(self.e.is_negative_timer(t));self.assertFalse(self.api.stop_created)
    def test_reset_requires_pause_and_exchange_flat(self):
        self.e.s['closed']=[dict(pnl='-25',closed_at=time.time())]
        self.assertIn('Сначала',self.e.command('/reset_stats'));self.assertEqual(len(self.e.session_closed()),1)
        t=self.open();self.e.command('/pause')
        self.assertIn('сверке',self.e.command('/reset_stats'));self.assertEqual(len(self.e.session_closed()),1)
    def test_reset_rejects_unowned_exchange_orders(self):
        self.e.command('/pause');self.api.os['foreign']=dict(symbol='ZZUSDT',orderLinkId='foreign')
        self.assertIn('невозможен',self.e.command('/reset_stats'));self.assertNotIn('stats_session',self.e.s)
    def test_reset_text_chart_and_restart_original_history_intact(self):
        old=dict(pnl='-50',closed_at=time.time());self.e.s['closed']=[old]
        self.e.s['unreconciled_closed']=[dict(symbol='OLD')]
        self.e.command('/pause');msg=self.e.command('/reset_stats')
        self.assertIn('Стартовый equity: 1300.00',msg)
        reply=command_reply(self.e,'/stats');self.assertIsInstance(reply,StatisticsReply)
        self.assertEqual(reply.series.count,0);self.assertEqual(reply.series.total,0);self.assertEqual(reply.series.unreconciled,0)
        self.assertIn('Всё время: +0.00',reply.text)
        self.assertEqual(self.e.s['closed'],[old]);self.assertFalse(self.e.s['enabled'])
        self.restart();self.assertEqual(self.e.session_closed(),[]);self.assertFalse(self.e.s['enabled'])
        self.e.s['closed'].append(dict(pnl='2',closed_at=time.time()))
        reply=command_reply(self.e,'/stats')
        self.assertEqual(reply.series.total,D('2'));self.assertIn('Всё время: +2.00',reply.text)
        self.assertEqual(len(self.e.s['closed']),2)
        self.assertIn('НОВЫЙ ЭКСПЕРИМЕНТ',self.e.command('/reset_stats'))
        self.assertEqual(len(self.e.s['stats_session_history']),1)
    def test_manual_loss_is_archived_not_new_experiment(self):
        t=self.open();self.e.command('/pause')
        q=self.api.ps['BELUSDT']['size'];self.api.fill('BELUSDT','Sell',q,'9.6','manual',False)
        self.tick();self.tick();t['settle_since']=time.time()-10;self.tick()
        self.assertFalse(self.e.s['trade']);self.assertLess(D(self.e.s['closed'][0]['pnl']),0)
        old=self.e.s['closed'][0].copy()
        self.e.s['signals']=15;self.e.s['skipped']=7;self.e.s['skip_reasons']={'old':7};self.e.s['entry_unfilled']=2
        self.e.s['retry_counts']['attempts']=1
        self.assertIn('НОВЫЙ ЭКСПЕРИМЕНТ',self.e.command('/reset_stats'))
        self.assertIn('Получено сигналов: 0',self.e.command('/signals'))
        self.assertIn('Пропущено: 0',self.e.command('/signals'))
        self.assertIn('повторов 0',self.e.command('/signals'))
        self.assertNotIn('• old:',self.e.command('/signals'))
        self.assertIn('Закрытых сделок: 1',self.e.command('/stats_archive'))
        self.assertEqual(self.e.s['closed'],[old])
        self.assertEqual(self.e.s['signals'],15)
        self.assertIn('Всё время: +0.00',self.e.command('/stats'))
    def test_recovery_can_resume_with_positive_unprotected_timer(self):
        t=self.open();self.price('10.042');self.tick();self.assertNotIn('negative_since',t)
        self.e.stop('temporary DEMO exchange error',True);self.e.recovery_next=0;self.tick()
        self.e.recovery_next=0;self.tick()
        self.assertTrue(self.e.s['enabled']);self.assertFalse(self.api.market_exits)
        self.assertTrue(t['risk_ready'])
    def test_reset_transport_error_leaves_old_history_and_boundary(self):
        self.e.command('/pause')
        self.e.s['closed']=[dict(pnl='-50',closed_at=time.time())]
        self.api.positions=lambda:(_ for _ in ()).throw(TransportError('URLError'))
        self.assertIn('не выполнен',self.e.command('/reset_stats'))
        self.assertEqual(len(self.e.session_closed()),1);self.assertNotIn('stats_session',self.e.s)
