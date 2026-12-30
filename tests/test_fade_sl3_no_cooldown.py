"""Isolated simulated exchange; no actual orders or API credentials."""
import tempfile,time,unittest
from decimal import Decimal as D
from unittest.mock import Mock,patch
from engine import Engine
from strategy import V124_LEVELS,V124_LOSS_FLOOR,V124_BLACKLIST_SECONDS,cycle_loss_floor,STOP_SLIP,exit_net
from state import Store
from test_engine import Fake
from fast_ladder import FastLadder

class MomentumSL5Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.store=Store(self.tmp.name,'momentum-sl5-test')
        self.api=Fake();self.api.klines=lambda *_:[[str(n),'10','10','10','10','100','1000'] for n in range(20)]
        self.notes=[];self.start()
    def start(self):
        self.e=Engine(self.api,self.store,self.notes.append,hybrid_revision=124,max_age=8)
        self.e.boot();self.e.set_live(True);self.e.s['enabled']=True
    def tearDown(self):
        self.store.close();self.tmp.cleanup()
    def restart(self):
        self.store.save();self.store.close();self.store=Store(self.tmp.name,'momentum-sl5-test');self.start()
    def tick(self,n=3):
        for _ in range(n):self.e.tick()
    def quote(self,p):
        p=D(p);self.api.quote.update(bid1Price=str(p),ask1Price=str(p+D('.001')),lastPrice=str(p))
    def signal(self,n=1,s='AUSDT',direction='Buy',age=0,circles=1):
        mark,move=('🟢','up') if direction=='Buy' else ('🔴','down')
        self.e.handle_message(n,time.time()-age,f'{mark*circles} {s} {move} to 3.5%')
    def opened(self,n=1,s='AUSDT',direction='Buy'):
        self.signal(n,s,direction);self.tick(1);t=self.e.s['trade'][s]
        t['entry_confirmed_at']=time.time()-2
        self.tick();self.assertTrue(t['risk_ready'])
        return t
    def assert_stop(self,t,floor):
        self.assertEqual(cycle_loss_floor(t),D(floor));self.assertEqual(D(t['confirmed_floor']),D(floor))
        o=self.api.os[t['stop_link']]
        self.assertTrue(self.e.v115_order_matches(o,t['side']))
        self.assertEqual(D(o['qty']),D(t['last_q']))
        raw=D(o['triggerPrice'])*(1-STOP_SLIP if t['side']=='Buy' else 1+STOP_SLIP)
        self.assertGreaterEqual(exit_net(D(t['last_q']),t['side'],D(t['cash']),raw,D(t['taker'])),D(floor))
    def test_new_long_stop(self):
        t=self.opened();self.assertEqual(t['side'],'Buy');self.assertEqual(self.api.created[-1][1],'Buy');self.assert_stop(t,'-5')
    def test_new_short_stop(self):
        t=self.opened(direction='Sell');self.assertEqual(t['side'],'Sell');self.assertEqual(self.api.created[-1][1],'Sell');self.assert_stop(t,'-5')
    def test_old_stop_preserved_on_restart(self):
        with patch('engine.V124_LOSS_FLOOR',D('-3')):
            t=self.opened()
        t.update(fade_v124=True,signal_side='Sell')
        self.assert_stop(t,'-3');link=t['stop_link'];old=dict(self.api.os[link])
        self.restart();self.tick()
        t=self.e.s['trade']['AUSDT'];self.assert_stop(t,'-3');self.assertEqual(t['side'],'Buy');self.assertTrue(t['fade_v124']);self.assertEqual(self.api.os[link],old)
    def test_legacy_floor_validation(self):
        for value in ('-10','-5','-3','-1','-.75','-.35'):
            self.assertEqual(cycle_loss_floor(dict(fixed_v124=True,fixed_v115=True,loss_floor=value)),D(value))
    def test_old_temp_bans_ignored_but_permanent_preserved(self):
        self.e.s['blacklist']={'AUSDT':time.time()+21600,'MAGMAUSDT':time.time()+21600}
        self.e.s['permanent_blacklist']=['MAGMAUSDT','CLOUSDT']
        self.restart()
        self.assertFalse(self.e.is_blacklisted('AUSDT')[0])
        self.assertTrue(self.e.is_blacklisted('MAGMAUSDT')[0]);self.assertTrue(self.e.is_blacklisted('CLOUSDT')[0])
        self.assertEqual(self.e.blacklist_add('BUSDT'),0)
        self.assertNotIn('BUSDT',self.e.s['blacklist'])
        self.signal(1,'MAGMAUSDT');self.assertFalse(self.api.created)
        self.opened(2,'AUSDT')
    def test_hard_stop_reentry_no_temp_ban(self):
        t=self.opened()
        link=t['stop_link'];o=self.api.os[link]
        self.api.fill('AUSDT','Sell',o['qty'],o['triggerPrice'],link,False)
        self.tick();t['settle_since']=time.time()-10;self.tick()
        self.assertNotIn('AUSDT',self.e.s['trade'])
        self.assertTrue(self.e.s['closed'][-1]['hard_stop_exit'])
        self.assertFalse(self.e.is_blacklisted('AUSDT')[0])
        self.assertNotIn('AUSDT',self.e.s.get('blacklist',{}))
        self.assertTrue(any('STOP-LOSS' in x and 'Расчётный стоп: -5' in x and 'Blacklist' not in x for x in self.notes))
        # A duplicate arriving immediately after close remains blocked.
        self.signal(2,'AUSDT');self.assertEqual(len(self.api.created),1)
        # The next fresh signal after the duplicate interval may enter.
        time.sleep(3.1)
        self.opened(3,'AUSDT')
        self.assertEqual(len(self.api.created),2)
    def test_first_rung_and_observer(self):
        self.assertEqual(V124_LEVELS,tuple(map(D,('.10','.25','.40','.60','.80','1.00','1.20'))))
        t=self.opened();link=t['stop_link']
        for i in range(10001,10080):
            self.quote(D(i)/1000)
            if self.e.activation_goal(t,D(t['last_q']),D(t['cash']),self.api.quote)==D('.10'):break
        else:self.fail('no price for first rung')
        feed=Mock();feed.get.return_value={**self.api.quote,'_quote_age_ms':10,'_source_age_ms':10}
        observer=FastLadder(feed);observer.set_watch(self.e.ladder_watch());observer.scan()
        self.assertEqual(observer.get()['AUSDT'][1],D('.10'))
        self.tick(4);self.assertEqual(D(t['confirmed_floor']),D('.10'))
        self.assertTrue(t.get('v124_be_armed'));self.assertEqual(t['stop_link'],link)
        self.quote('10.50');t['stop_amend_at']=0;self.e.last_positive_amend=-1e9;self.tick(4)
        self.assertGreater(D(t['confirmed_floor']),D('1.20'))
        self.assertEqual(t['stop_link'],link)
    def test_controls_preserved(self):
        self.assertEqual(V124_LOSS_FLOOR,D('-5'));self.assertEqual(V124_BLACKLIST_SECONDS,0)
        self.assertEqual(self.e.capacity(),3);self.assertIn('без паузы после стопа',self.e.fixed124_text())
        self.e.s['enabled']=False;self.signal();self.assertFalse(self.api.created)
    def test_only_one_circle_both_sides(self):
        for n,(circles,side) in enumerate(((2,'Buy'),(3,'Sell'),(4,'Buy'),(2,'Sell'),(3,'Buy')),1):
            self.signal(n,f'X{n}USDT',direction=side,circles=circles)
        self.assertEqual(len(self.api.created),0)
        self.assertEqual(self.e.s['skip_reasons']['Только 1 кружок'],5)
        self.opened(6,'AUSDT','Buy');self.opened(7,'BUSDT','Sell')
        self.assertEqual([o[1] for o in self.api.created],['Buy','Sell'])
    def test_notification_and_commands(self):
        t=self.opened()
        self.assertFalse(t['fade_v124'])
        self.assertTrue(any('MOMENTUM по сигналу' in n and 'ВХОД' in n and 'стоп -5.00' in n for n in self.notes))
        self.assertIn('long→long / short→short',self.e.fixed124_text())
        self.assertIn('только 1 кружок',self.e.command('📡 Сигналы'))
        self.assertIn('Временный бан после стопа отключён',self.e.command('/blacklist'))
    def test_short_ladder(self):
        t=self.opened(direction='Sell')
        link=t['stop_link']
        for i in range(9999,9800,-1):
            self.quote(D(i)/1000)
            if self.e.activation_goal(t,D(t['last_q']),D(t['cash']),self.api.quote)==D('.10'):break
        else:self.fail('no short price for first rung')
        self.tick(4);self.assertEqual(D(t['confirmed_floor']),D('.10'))
        self.assertEqual(t['stop_link'],link)
        self.assertTrue(self.e.v115_order_matches(self.api.os[link],'Sell'))
    def canceled_entry(self,s,side,qty,link,price=None,reduce=False):
        self.api.created.append((s,side,qty,link,price,reduce))
        self.api.hist[link]=dict(symbol=s,orderLinkId=link,orderStatus='Cancelled',cumExecQty='0')
        return {'orderLinkId':link}
    def test_zero_fill_retry_only_single_circle(self):
        original=self.api.create;self.api.create=self.canceled_entry
        self.signal(1,age=7);self.tick(1)
        self.assertIn('AUSDT',self.e.s['retry_pending'])
        self.api.create=original
        self.signal(2,age=3.5,circles=2);self.assertEqual(len(self.api.created),1)
        self.opened(3)
        self.assertTrue(self.e.s['trade']['AUSDT']['is_retry'])
        self.assertEqual([v[1] for v in self.api.created],['Buy','Buy'])
    def test_old_fade_zero_fill_does_not_grant_retry(self):
        self.api.create=self.canceled_entry
        self.signal(1,age=7)
        t=self.e.s['trade']['AUSDT'];t.update(fade_v124=True,signal_side='Sell')
        self.tick(1)
        self.assertNotIn('AUSDT',self.e.s['trade'])
        self.assertNotIn('AUSDT',self.e.s['retry_pending'])
if __name__=='__main__':unittest.main()
