import unittest, tempfile,time
from unittest.mock import patch
from engine import Engine
from strategy import D, LOSS_FLOOR, PREVIOUS_LOSS_FLOOR, NEW_LOSS_FLOOR, STOP_SLIP, exit_net, protection_price
from state import Store
from test_engine import Fake

class CohortTests(unittest.TestCase):
    def setUp(self):
        self.d=tempfile.TemporaryDirectory();self.store=Store(self.d.name,'demo')
        self.api=Fake();self.notes=[]
        self.e=Engine(self.api,self.store,self.notes.append,new_time_stop=False);self.e.boot();self.e.set_live(True);self.e.s['enabled']=True
    def tearDown(self):
        self.store.close();self.d.cleanup()
    def sig(self,i,symbol='OLDUSDT',side='Buy'):
        c,d=('🟢','up') if side=='Buy' else ('🔴','down')
        self.e.handle_message(i,time.time(),f'{c} {symbol} {d} to 3.5%')
    def open(self,i,symbol,side='Buy',legacy=False):
        with patch('engine.NEW_LOSS_FLOOR',LOSS_FLOOR if legacy else NEW_LOSS_FLOOR), patch('engine.NEW_UNCAPPED',not legacy):
            self.sig(i,symbol,side)
        self.e.tick();self.e.tick()
        t=self.e.s['trade'][symbol]
        if legacy:t.pop('loss_floor');t.pop('ladder_unbounded') # V10.3 snapshot truly lacks the field.
        return t
    def restart(self):
        self.store.save();self.store.close();self.store=Store(self.d.name,'demo')
        self.e=Engine(self.api,self.store,self.notes.append,new_time_stop=False);self.e.boot();self.e.set_live(True)
    def set_price(self,p):
        self.api.quote.update(bid1Price=str(p),ask1Price=str(D(p)+D('.001')),lastPrice=str(p))
    def assert_floor(self,sym,expected):
        t=self.e.s['trade'][sym];q=D(self.api.ps[sym]['size'])
        self.assertEqual(D(t['loss_floor']),expected)
        self.assertEqual(D(t['confirmed_floor']),expected)
        st=self.api.os[t['stop_link']]
        self.assertEqual(D(st['qty']),q)
        fill=D(st['triggerPrice'])*(1-STOP_SLIP if t['side']=='Buy' else 1+STOP_SLIP)
        self.assertGreaterEqual(exit_net(q,t['side'],D(t['cash']),fill,D('.00055')),expected)
    def test_old_loss_17_is_not_closed_and_stop_is_widened_on_upgrade(self):
        t=self.open(1,'OLDUSDT',legacy=True)
        link=t['stop_link'];before=dict(self.api.os[link]);count=len(self.api.stop_created)
        self.set_price('8.30')
        self.restart()
        self.assertTrue(self.e.s['v9_migration_pending'])
        self.e.tick();self.e.tick()
        self.assertFalse(self.e.s['v9_migration_pending']);self.assert_floor('OLDUSDT',NEW_LOSS_FLOOR)
        self.assertLess(D(self.api.os[link]['triggerPrice']),D(before['triggerPrice']))
        self.assertEqual(len(self.api.stop_created),count)
        self.assertFalse(self.api.market_exits)
        self.assertIn('OLDUSDT',self.api.ps)
    def test_mixed_old_new_and_restart(self):
        self.open(1,'OLDUSDT',legacy=True);self.restart();self.e.tick();self.e.tick()
        self.open(2,'NEWUSDT','Sell')
        self.assert_floor('OLDUSDT',NEW_LOSS_FLOOR);self.assert_floor('NEWUSDT',NEW_LOSS_FLOOR)
        self.restart();self.e.tick()
        self.assert_floor('OLDUSDT',NEW_LOSS_FLOOR);self.assert_floor('NEWUSDT',NEW_LOSS_FLOOR)
        msg=self.e.command('/positions');self.assertEqual(msg.count('запрос -50'),2)
        self.assertTrue(self.e.recovery_verified()) # mixed hard floors accepted
    def test_legacy_positive_lock_survives(self):
        t=self.open(1,'OLDUSDT',legacy=True)
        self.set_price('10.054');self.e.tick();self.e.tick()
        t=self.e.s['trade']['OLDUSDT'];link=t['stop_link'];before=dict(self.api.os[link])
        self.assertEqual(D(t['confirmed_floor']),D('.30'))
        self.restart();self.e.tick()
        self.assertEqual(self.e.s['trade']['OLDUSDT']['loss_floor'],'-50')
        self.assertEqual(self.api.os[link],before)
        self.assertFalse(self.api.market_exits)
    def test_new_hard_stop_notification_and_statistics(self):
        t=self.open(1,'NEWUSDT')
        self.assert_floor('NEWUSDT',NEW_LOSS_FLOOR)
        link=t['stop_link'];self.api.fill('NEWUSDT','Sell',self.api.ps['NEWUSDT']['size'],'4.99',link,False)
        self.e.tick();self.e.tick();t['settle_since']=time.time()-10;self.e.tick()
        self.assertEqual(self.e.s['closed'][-1]['loss_floor'],'-50')
        self.assertTrue(self.e.s['closed'][-1]['hard_stop_exit'])
        self.assertTrue(any('STOP-LOSS' in n and 'Расчётный стоп: -50 USDT' in n for n in self.notes))
        self.assertIn('V10.5 (без потолка, закрыто): 1',self.e.command('/stats'))
    def test_pending_legacy_entry_gets_new_floor(self):
        self.api.fail_create=True
        self.sig(1,'OLDUSDT');t=self.e.s['trade']['OLDUSDT'];t.pop('loss_floor')
        self.restart()
        self.assertEqual(self.e.s['trade']['OLDUSDT']['loss_floor'],'-50')
        self.assertTrue(self.e.s['v9_migration_pending'])
        self.assertFalse(self.e.s['enabled'])

    def test_new_stop_reprices_after_average_without_loosening(self):
        for i,side,sym,near in [(1,'Buy','LONGUSDT','9.79'),(2,'Sell','SHORTUSDT','10.21')]:
            self.set_price('10')
            t=self.open(i,sym,side)
            link=t['stop_link'];previous=D(self.api.os[link]['triggerPrice'])
            add=self.api.os[t['avg_link']]
            self.set_price(near)
            self.api.fill(sym,side,add['qty'],add['price'],add['orderLinkId'])
            self.e.tick();self.e.tick()
            t=self.e.s['trade'][sym];q=D(self.api.ps[sym]['size'])
            self.assertEqual(t['stop_link'],link)
            self.assert_floor(sym,NEW_LOSS_FLOOR)
            exact=protection_price(q,side,D(t['cash']),D(t['taker']),D(t['tick']),NEW_LOSS_FLOOR)
            self.assertEqual(D(self.api.os[link]['triggerPrice']),max(previous,exact) if side=='Buy' else min(previous,exact))
            # Finish the isolated cycle before changing the quote for the next side.
            self.api.fill(sym,'Sell' if side=='Buy' else 'Buy',q,near,link,False)
            self.e.tick();self.e.tick();t['settle_since']=time.time()-10;self.e.tick()
    def test_legacy_averaged_loss_adjusts_full_stop_size(self):
        t=self.open(1,'OLDUSDT',legacy=True)
        add=self.api.os[t['avg_link']]
        self.set_price('9.79');self.api.fill('OLDUSDT','Buy',add['qty'],add['price'],add['orderLinkId'])
        self.e.tick();self.e.tick()
        link=t['stop_link'];before=dict(self.api.os[link])
        self.set_price('9.05')
        self.restart();self.e.tick();self.e.tick()
        self.assert_floor('OLDUSDT',NEW_LOSS_FLOOR)
        self.assertLess(D(self.api.os[link]['triggerPrice']),D(before['triggerPrice']))
        self.assertFalse(self.api.market_exits)

    def test_v106_long_and_short_migrate_same_live_order_and_restart(self):
        for i, sym, side in [(1,'LONGUSDT','Buy'),(2,'SHORTUSDT','Sell')]:
            with patch('engine.NEW_LOSS_FLOOR',PREVIOUS_LOSS_FLOOR):
                self.sig(i,sym,side)
            self.e.tick();self.e.tick()
        old={s:(t['stop_link'],D(self.api.os[t['stop_link']]['triggerPrice'])) for s,t in self.e.s['trade'].items()}
        self.restart()
        self.assertTrue(self.e.s['v9_migration_pending'])
        self.sig(3,'BLOCKEDUSDT')
        self.assertNotIn('BLOCKEDUSDT',self.e.s['trade'])
        self.e.tick()
        self.assertTrue(self.e.s['v9_migration_pending'])
        self.assertTrue(all(t['loss_migration_pending'] and not t['risk_ready'] for t in self.e.s['trade'].values()))
        self.restart() # crash after amendment, before confirmation
        self.e.tick()
        self.assertFalse(self.e.s['v9_migration_pending'])
        for sym,(lid,px) in old.items():
            t=self.e.s['trade'][sym]
            self.assertEqual(t['stop_link'],lid)
            self.assert_floor(sym,NEW_LOSS_FLOOR)
            trigger=D(self.api.os[lid]['triggerPrice'])
            self.assertEqual(trigger,protection_price(D(t['last_q']),t['side'],D(t['cash']),D(t['taker']),D(t['tick']),NEW_LOSS_FLOOR))
            self.assertTrue(trigger<px if t['side']=='Buy' else trigger>px)
            self.assertFalse(t.get('loss_migration_pending'))
        self.assertEqual(len(self.api.stop_created),2)
        count=len(self.api.stop_amends)
        self.restart();self.e.tick()
        self.assertEqual(count,len(self.api.stop_amends))
        self.assertTrue(self.e.recovery_verified())

    def test_failed_amend_keeps_old_exchange_protection_and_blocks_entries(self):
        with patch('engine.NEW_LOSS_FLOOR',PREVIOUS_LOSS_FLOOR):
            self.sig(1,'OLDUSDT')
        self.e.tick();self.e.tick()
        t=self.e.s['trade']['OLDUSDT'];lid=t['stop_link'];old=dict(self.api.os[lid])
        self.restart()
        orig=self.api.amend_stop
        def error(*args):raise RuntimeError('Timeout')
        self.api.amend_stop=error
        self.e.tick()
        t=self.e.s['trade']['OLDUSDT']
        self.assertEqual(self.api.os[lid],old)
        self.assertEqual(t['confirmed_floor'],'-8')
        self.assertFalse(t['risk_ready'])
        self.assertTrue(self.e.s['v9_migration_pending'])
        self.assertFalse(self.e.recovery_verified())
        self.assertIn('перенос: ожидаю подтверждения',self.e.command('/positions'))
        self.assertEqual(len(self.api.stop_created),1)
        self.api.amend_stop=orig;t['stop_amend_at']=0
        self.e.tick();self.e.tick()
        self.assert_floor('OLDUSDT',NEW_LOSS_FLOOR)
        self.assertFalse(self.e.s['v9_migration_pending'])
        self.assertEqual(len(self.api.stop_created),1)

    def test_migrate_while_manual_pause_keeps_pause(self):
        with patch('engine.NEW_LOSS_FLOOR',PREVIOUS_LOSS_FLOOR):
            self.sig(1,'OLDUSDT')
        self.e.tick();self.e.tick()
        self.e.command('/pause')
        self.restart();self.e.tick();self.e.tick()
        self.assert_floor('OLDUSDT',NEW_LOSS_FLOOR)
        self.assertFalse(self.e.s['enabled'])
        self.assertFalse(self.e.s['v9_migration_pending'])

    def test_prior_exit_already_triggered_is_not_widened(self):
        with patch('engine.NEW_LOSS_FLOOR',PREVIOUS_LOSS_FLOOR):
            self.sig(1,'OLDUSDT')
        self.e.tick();self.e.tick()
        t=self.e.s['trade']['OLDUSDT'];lid=t['stop_link']
        self.api.os[lid]['orderStatus']='Triggered'
        self.restart();self.e.tick()
        t=self.e.s['trade']['OLDUSDT']
        self.assertTrue(t['stop_exit_pending'])
        self.assertTrue(t['loss_migration_pending'])
        self.assertFalse(self.api.stop_amends)
        self.assertFalse(self.api.market_exits)
        self.assertTrue(self.e.s['v9_migration_pending'])
