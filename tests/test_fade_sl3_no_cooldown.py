"""Isolated simulated exchange; no actual orders or API credentials."""
import tempfile,time,unittest
from decimal import Decimal as D
from unittest.mock import Mock,patch
from engine import Engine
from strategy import V124_LEVELS,V124_LOSS_FLOOR,V124_BLACKLIST_SECONDS,cycle_loss_floor,STOP_SLIP,exit_net
from state import Store
from test_engine import Fake
from fast_ladder import FastLadder

class FadeSL3Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.store=Store(self.tmp.name,'sl3-test')
        self.api=Fake();self.api.klines=lambda *_:[[str(n),'10','10','10','10','100','1000'] for n in range(20)]
        self.notes=[];self.start()
    def start(self):
        self.e=Engine(self.api,self.store,self.notes.append,hybrid_revision=124,max_age=8)
        self.e.boot();self.e.set_live(True);self.e.s['enabled']=True
    def tearDown(self):
        self.store.close();self.tmp.cleanup()
    def restart(self):
        self.store.save();self.store.close();self.store=Store(self.tmp.name,'sl3-test');self.start()
    def tick(self,n=3):
        for _ in range(n):self.e.tick()
    def quote(self,p):
        p=D(p);self.api.quote.update(bid1Price=str(p),ask1Price=str(p+D('.001')),lastPrice=str(p))
    def signal(self,n=1,s='AUSDT',direction='Buy',age=0):
        mark,move=('🔴','down') if direction=='Buy' else ('🟢','up')
        self.e.handle_message(n,time.time()-age,f'{mark} {s} {move} to 3.5%')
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
        self.assert_stop(self.opened(),'-3')
    def test_new_short_stop(self):
        self.assert_stop(self.opened(direction='Sell'),'-3')
    def test_old_stop_preserved_on_restart(self):
        with patch('engine.V124_LOSS_FLOOR',D('-10')):
            t=self.opened()
        self.assert_stop(t,'-10');link=t['stop_link'];old=dict(self.api.os[link])
        self.restart();self.tick()
        t=self.e.s['trade']['AUSDT'];self.assert_stop(t,'-10');self.assertEqual(self.api.os[link],old)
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
        self.assertTrue(any('STOP-LOSS' in x and 'Расчётный стоп: -3' in x and 'Blacklist' not in x for x in self.notes))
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
        self.assertEqual(V124_LOSS_FLOOR,D('-3'));self.assertEqual(V124_BLACKLIST_SECONDS,0)
        self.assertEqual(self.e.capacity(),3);self.assertIn('без паузы после стопа',self.e.fixed124_text())
        self.e.s['enabled']=False;self.signal();self.assertFalse(self.api.created)
if __name__=='__main__':unittest.main()
