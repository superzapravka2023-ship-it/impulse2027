import time,tempfile,unittest,copy
from decimal import Decimal as D
from app import command_reply,StatisticsReply,TG
from state import Store
from engine import Engine
from strategy import Signal
from test_engine import Fake
from pnl_chart import render
class DesignTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.store=Store(self.tmp.name,'fake');self.api=Fake();self.notes=[]
        self.api.klines=lambda *_:[['0','10','10','10','10','100','1000']]*20
        self.e=Engine(self.api,self.store,self.notes.append,hybrid_revision=124,auto_retry_all=True)
        self.e.trading_mode='LIVE';self.e.signal_source='bybit';self.e.source_ready=lambda s:True
        self.e.boot();self.e.set_live(True);self.e.command('/trade')
        for _ in range(2):self.e.recovery_next=0;self.e.tick()
        self.assertTrue(self.e.s['enabled'])
    def tearDown(self):self.store.close();self.tmp.cleanup()
    def open(self,side='Buy'):
        self.e.handle_bybit_signal(Signal('ABCUSDT',side,1,D('3'),time.time(),10**15+1,0,source='bybit',window_seconds=420,source_generation=1))
        self.e.tick();t=self.e.s['trade']['ABCUSDT'];t['entry_confirmed_at']=time.time()-2
        for _ in range(3):self.e.tick()
        self.assertTrue(t['risk_ready'])
        n=next(m for m in self.notes if 'ВХОД · ABCUSDT' in m)
        self.assertEqual(n.splitlines()[0],'➡️ ВХОД · ABCUSDT '+('LONG' if side=='Buy' else 'SHORT'))
        self.assertTrue(n.splitlines()[1].startswith('Открыта позиция · LIVE'))
        self.assertIn('Bybit WS · 3.00% за 420.0 сек',n);self.assertNotIn('━━━━━━━━',n)
        return t
    def finish(self,t,px):
        o=self.api.os[t['stop_link']]
        self.api.fill('ABCUSDT',o['side'],o['qty'],str(px),t['stop_link'],False)
        self.e.tick();t['settle_since']=time.time()-10;self.e.tick()
        self.assertNotIn('ABCUSDT',self.e.s['trade'])
    def test_entry_and_take_reference_design(self):
        t=self.open()
        self.api.quote.update(bid1Price='10.10',ask1Price='10.101',lastPrice='10.10')
        self.e.last_positive_amend=-1e9;t['stop_amend_at']=0
        for _ in range(4):self.e.tick()
        self.assertGreater(D(t['confirmed_floor']),0)
        self.finish(t,self.api.os[t['stop_link']]['triggerPrice'])
        n=next(m for m in self.notes if m.startswith('💰 TAKE · ABCUSDT'))
        self.assertEqual(n.splitlines()[0],'💰 TAKE · ABCUSDT 🍾💵')
        self.assertEqual(n.splitlines()[1],'Закрыта позиция')
        self.assertEqual(n.count('━━━━━━━━━━━━━━'),1)
        self.assertIn('💳 Комиссии',n);self.assertIn('📊 P&L СЕССИИ',n)
    def test_short_entry_and_red_stop_reference_design(self):
        t=self.open('Sell');self.finish(t,self.api.os[t['stop_link']]['triggerPrice'])
        n=next(m for m in self.notes if m.startswith('🔴 STOP-LOSS · ABCUSDT'))
        self.assertTrue(n.splitlines()[1].startswith('🔻 Чистый PnL'))
        self.assertNotIn('━━━━━━━━',n);self.assertIn('LIVE',n)
        self.assertIn('Blacklist 6ч',n)
    def test_stats_text_chart_and_session_reset_preserved(self):
        self.e.s['closed']=[dict(pnl='9.00',closed_at=time.time()-1000),dict(pnl='1.40',closed_at=time.time()-30),dict(pnl='-0.20',closed_at=time.time()-10)]
        self.e.s['stats_session']={'closed_index':1,'started_at':time.time()-100,'equity':'1300','unreconciled_index':0}
        before=copy.deepcopy(self.e.s)
        reply=command_reply(self.e,'📊 Статистика')
        self.assertIsInstance(reply,StatisticsReply);self.assertIn('СТАТИСТИКА · LIVE',reply.text);self.assertEqual(reply.series.total,D('1.20'))
        self.assertIn('+1.20 USDT',self.e.take_pnl_footer())
        self.assertEqual(self.e.s,before);self.assertTrue(render(reply.series).startswith(b'\x89PNG\r\n\x1a\n'))
        self.e.command('/pause');res=self.e.command('/reset_stats')
        self.assertIn('НОВЫЙ ЭКСПЕРИМЕНТ · LIVE',res);self.assertEqual(len(self.e.s['closed']),3);self.assertEqual(self.e.session_closed(),[])
        self.assertIn('Закрытых сделок: 3',self.e.command('/stats_archive'));self.assertFalse(self.e.s['run_requested'])
if __name__=='__main__':unittest.main()
