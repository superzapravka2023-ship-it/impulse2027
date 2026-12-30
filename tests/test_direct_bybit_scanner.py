import io,json,os,time,tempfile,unittest
from decimal import Decimal as D
from unittest.mock import patch,Mock
from bybit_signal_ws import RollingImpulse,TickerShard,DirectScanner,load_universe,Crossing
from strategy import Signal,V124_LOSS_FLOOR,cycle_loss_floor
from engine import Engine
from state import Store
from test_engine import Fake
from app import Config
class Clock:
    def __init__(self,t=1000):self.t=t
    def __call__(self):return self.t
class DetectorTests(unittest.TestCase):
    def test_up_immediate(self):
        for duration in (100,1000,60000,120000,240000,300000,360000,420000):
            r=RollingImpulse();self.assertIsNone(r.feed(10000,'100'))
            x=r.feed(10000+duration,'103');self.assertEqual(x.side,'Buy');self.assertEqual(x.percent,D('3'));self.assertEqual(x.end_ms-x.start_ms,duration)
    def test_down_immediate(self):
        r=RollingImpulse();r.feed(10000,'100');x=r.feed(10001,'97')
        self.assertEqual(x.side,'Sell');self.assertEqual(x.percent,D('3'))
    def test_down_within_seven_minutes(self):
        for duration in (60000,300000,360000,420000):
            r=RollingImpulse();r.feed(10000,'100')
            x=r.feed(10000+duration,'97')
            self.assertEqual(x.side,'Sell');self.assertEqual(x.percent,D('3'))
        r=RollingImpulse();r.feed(10000,'100')
        self.assertIsNone(r.feed(430001,'97'))
    def test_window_boundary(self):
        r=RollingImpulse();r.feed(10000,'100');self.assertIsNone(r.feed(430001,'103'))
        r=RollingImpulse();r.feed(10000,'100');self.assertEqual(r.feed(430000,'103').side,'Buy')
    def test_rolling_extrema_not_fixed_candle(self):
        r=RollingImpulse();r.feed(0,'102');r.feed(60000,'100')
        x=r.feed(240000,'103');self.assertEqual(x.start_ms,60000);self.assertEqual(x.end_ms,240000)
    def test_cross_once_and_rearm(self):
        r=RollingImpulse();r.feed(0,'100');self.assertIsNotNone(r.feed(1000,'103'))
        self.assertIsNone(r.feed(2000,'104'))
        self.assertIsNone(r.feed(3000,'102.9'))
        self.assertIsNotNone(r.feed(4000,'103'))
    def test_large_shock_not_ignored(self):
        r=RollingImpulse();r.feed(0,'100');self.assertEqual(r.feed(1000,'118').percent,D('18'))
    def test_invalid_out_of_order(self):
        r=RollingImpulse();r.feed(5000,'100');self.assertIsNone(r.feed(4999,'200'));self.assertIsNone(r.feed(5100,'NaN'));self.assertIsNone(r.feed(5200,0));self.assertEqual(r.feed(5300,'103').side,'Buy')
class StreamTests(unittest.TestCase):
    def setUp(self):
        self.wall=Clock();self.s=TickerShard(['ABCUSDT'],self.wall)
    def msg(self,kind,price=None,ts=None,cs=1,symbol='ABCUSDT'):
        msg={'topic':'tickers.'+symbol,'type':kind,'ts':int(self.wall.t*1000) if ts is None else ts,'cs':cs,'data':{'symbol':symbol}}
        if price is not None:msg['data']['lastPrice']=price
        return msg
    def test_snapshot_required(self):
        self.assertIsNone(self.s.ingest(self.msg('delta','100')))
        self.assertIsNone(self.s.ingest(self.msg('snapshot','100',cs=2)))
        self.wall.t+=1
        self.assertEqual(self.s.ingest(self.msg('delta','103',cs=3))[1].side,'Buy')
    def test_omitted_lastprice_preserves_baseline(self):
        self.s.ingest(self.msg('snapshot','100'))
        self.wall.t+=299
        self.assertIsNone(self.s.ingest(self.msg('delta',cs=2)))
        self.wall.t+=10
        self.assertEqual(self.s.ingest(self.msg('delta','103',cs=3))[1].percent,D('3'))
    def test_stale_future_and_unknown(self):
        self.assertIsNone(self.s.ingest(self.msg('snapshot','100',ts=999000-4000)))
        self.assertIsNone(self.s.ingest(self.msg('snapshot','100',ts=1002000)))
        self.assertIsNone(self.s.ingest(self.msg('snapshot','100',symbol='OTHERUSDT')))
        self.assertFalse(self.s.snapshots)
    def test_reconnect_resets_window(self):
        self.s.ingest(self.msg('snapshot','100'))
        s2=TickerShard(['ABCUSDT'],self.wall)
        self.wall.t+=1
        self.assertIsNone(s2.ingest(self.msg('snapshot','110',cs=2)))
    def test_exact_source_timestamp_and_sequence(self):
        self.s.ingest(self.msg('snapshot','100',cs=10))
        self.wall.t+=1
        self.assertIsNone(self.s.ingest(self.msg('delta','115',cs=9)))
        self.assertEqual(self.s.ingest(self.msg('delta','103',cs=11))[1].side,'Buy')
    def test_universe_pagination_only_active_usdt_perps(self):
        def row(s,**kw):return dict(symbol=s,status='Trading',contractType='LinearPerpetual',settleCoin='USDT',**{'symbolType':'',**kw})
        rows=[{'retCode':0,'result':{'list':[row('ABCUSDT'),{**row('XYZUSDT'),'status':'PreLaunch'},row('PREUSDT',isPreListing=True),row('TRUSTUSDT',symbolType='innovation'),row('STOCKUSDT',symbolType='stock'),row('UNKNOWNUSDT',symbolType=None),{**row('ETHUSDT'),'contractType':'LinearFutures'}],'nextPageCursor':'next'}},
              {'retCode':0,'result':{'list':[row('DEFUSDT'),{**row('USDCUSDT'),'settleCoin':'USDC'}],'nextPageCursor':''}}]
        open_url=Mock(side_effect=[io.BytesIO(json.dumps(x).encode()) for x in rows])
        self.assertEqual(load_universe(open_url),{'ABCUSDT','DEFUSDT'})
        self.assertIn('cursor=next',open_url.call_args.args[0].full_url)
    def test_generation_and_readiness(self):
        wall,mono=Clock(),Clock()
        sc=DirectScanner(seed=123,wall=wall,mono=mono)
        sc.health={0:None,1:None};sc._up(0)
        cross=Crossing('Buy',D(3),999000,D(100),1000000,D(103))
        sc._publish('ABCUSDT',cross);self.assertIsNone(sc.pop())
        sc._up(1);sc._publish('ABCUSDT',cross)
        sig=sc.pop();self.assertTrue(sc.valid(sig));self.assertGreater(sig.message_id,123)
        sc._down(1);self.assertFalse(sc.valid(sig));sc._up(1);self.assertFalse(sc.valid(sig))
        sc._publish('ABCUSDT',cross);self.assertTrue(sc.valid(sc.pop()))
        mono.t+=21;self.assertFalse(sc.ready())
    def test_recover_after_stale_explicit_price(self):
        self.s.ingest(self.msg('snapshot','100'))
        self.wall.t+=10
        self.assertIsNone(self.s.ingest(self.msg('delta','104',ts=1000000,cs=2)))
        self.assertIsNone(self.s.ingest(self.msg('delta','110',cs=3)))
        self.wall.t+=1
        self.assertEqual(self.s.ingest(self.msg('delta','113.3',cs=4))[1].percent,D('3'))
    def test_websocket_worker_full_readonly_flow(self):
        import threading
        from contextlib import contextmanager
        wall=Clock(1000);sc=DirectScanner(wall=wall)
        sc.health={0:None};rotate=threading.Event();sent=[];captured=[]
        class WS:
            def __init__(self):self.i=0
            def send(self,value):sent.append(json.loads(value))
            def recv(self,timeout):
                self.i+=1
                if self.i==1:return json.dumps({'op':'subscribe','success':True})
                if self.i==2:return json.dumps({'topic':'tickers.ABCUSDT','type':'snapshot','ts':1000000,'cs':1,'data':{'lastPrice':'100'}})
                if self.i==3:
                    wall.t+=1
                    return json.dumps({'topic':'tickers.ABCUSDT','type':'delta','ts':1001000,'cs':2,'data':{'lastPrice':'103'}})
                sig=sc.pop();captured.append((sig,sc.valid(sig)));rotate.set()
                raise TimeoutError()
        @contextmanager
        def connector(*args,**kwargs):yield WS()
        with patch('websockets.sync.client.connect',connector):
            sc._worker(0,['ABCUSDT'],rotate)
        self.assertEqual(sent,[{'op':'subscribe','args':['tickers.ABCUSDT']}])
        self.assertEqual(captured[0][0].side,'Buy');self.assertTrue(captured[0][1])
        self.assertFalse(sc.valid(captured[0][0]))
    def test_no_telegram_credentials_needed(self):
        with patch.dict(os.environ,dict(BYBIT_API_KEY='dummy',BYBIT_API_SECRET='dummy',TELEGRAM_BOT_TOKEN='dummy',TELEGRAM_ADMIN_ID='1',BYBIT_MODE='DEMO'),clear=True):
            self.assertEqual(Config().admin,1)
class EngineIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.store=Store(self.tmp.name,'fake');self.api=Fake();self.notes=[]
        self.e=Engine(self.api,self.store,self.notes.append,hybrid_revision=124);self.e.boot();self.e.set_live(True);self.e.s['enabled']=True
        self.e.signal_source='bybit';self.e.source_ready=lambda sig:True
        self.e.s['last_message']=482500
    def tearDown(self):self.store.close();self.tmp.cleanup()
    def sig(self,n=1,sym='ABCUSDT',side='Buy',age=0,pct='3'):
        return Signal(sym,side,1,D(pct),time.time()-age,10**15+n,0,source='bybit',window_seconds=120,start_price='100',end_price='103',source_generation=1)
    def test_up_trades_long_preserves_cursor(self):
        self.e.handle_bybit_signal(self.sig())
        self.assertEqual(self.api.created[0][1],'Buy')
        self.assertEqual(self.e.s['last_message'],482500)
        t=self.e.s['trade']['ABCUSDT'];self.assertEqual(cycle_loss_floor(t),D('-5'))
        self.assertTrue(t['direct_momentum_v124']);self.assertFalse(t['fade_v124']);self.assertEqual(t['signal_source'],'bybit');self.assertEqual(t['signal_percent'],'3')
        self.assertEqual(self.e.capacity(),3)
        self.e.handle_bybit_signal(self.sig());self.assertEqual(len(self.api.created),1)
    def test_innovation_rejected_at_order_gate(self):
        orig=self.api.instrument
        for n,typ in enumerate(('innovation','stock',None),1):
            self.api.instrument=lambda sym,typ=typ:{**orig(sym),'symbolType':typ}
            self.e.handle_bybit_signal(self.sig(n,sym=f'TEST{n}USDT'))
        self.assertFalse(self.api.created)
    def test_stall_disabled_for_new_momentum(self):
        t={'direct_momentum_v124':True,'entered_ms':0,'confirmed_floor':'0'}
        with patch('engine.STALL_ENABLED',True):
            self.e.stall_observe(t,D(1),D(100),{'bid1Price':'1','ask1Price':'1'})
        self.assertNotIn('stall_due',t)
    def test_missing_classification_rejected_at_order_gate(self):
        orig=self.api.instrument
        self.api.instrument=lambda sym:{k:v for k,v in orig(sym).items() if k!='symbolType'}
        self.e.handle_bybit_signal(self.sig())
        self.assertFalse(self.api.created)
    def _protect(self, side):
        self.e.handle_bybit_signal(self.sig(side=side))
        self.e.tick()
        t=self.e.s['trade']['ABCUSDT'];t['entry_confirmed_at']=time.time()-2
        for _ in range(3):self.e.tick()
        self.assertTrue(t['risk_ready'])
        self.assertEqual(D(t['confirmed_floor']),D('-5'))
        o=self.api.os[t['stop_link']]
        self.assertEqual(o['side'],'Sell' if side=='Buy' else 'Buy')
        self.assertEqual(o['orderType'],'Market')
        self.assertTrue(o['reduceOnly']);self.assertTrue(o['closeOnTrigger'])
        self.assertEqual(D(o['qty']),D(self.api.ps['ABCUSDT']['size']))
        return t
    def test_long_hard_stop_full_qty_and_ladder(self):
        t=self._protect('Buy')
        for i in range(10001,10080):
            p=D(i)/1000;self.api.quote.update(bid1Price=str(p),ask1Price=str(p+D('.001')),lastPrice=str(p))
            if self.e.activation_goal(t,D(t['last_q']),D(t['cash']),self.api.quote)==D('.10'):break
        else:self.fail('first rung not reached')
        for _ in range(4):self.e.tick()
        self.assertEqual(D(t['confirmed_floor']),D('.10'))
    def test_short_hard_stop_full_qty(self):
        self._protect('Sell')
    def test_ladder(self):
        from strategy import V124_LEVELS,V124_STEP
        self.assertEqual(V124_LEVELS,tuple(map(D,('.10','.25','.40','.60','.80','1','1.20'))))
        self.assertEqual(V124_STEP,D('.20'))
    def test_down_trades_short(self):
        self.e.handle_bybit_signal(self.sig(side='Sell'));self.assertEqual(self.api.created[0][1],'Sell')
    def test_no_telegram_group_events(self):
        self.e.handle_message(482501,time.time(),'🟢 ABCUSDT up to 4%')
        self.assertFalse(self.api.created);self.assertEqual(self.e.s['last_message'],482500)
    def test_blacklist_turnover_and_signal_age(self):
        self.e.permanent_blacklist_add('MAGMA')
        self.e.handle_bybit_signal(self.sig(1,'MAGMAUSDT'))
        self.api.quote['turnover24h']='10000'
        self.e.handle_bybit_signal(self.sig(2,'ABCUSDT'))
        self.e.handle_bybit_signal(self.sig(3,'DEFUSDT',age=90))
        self.assertFalse(self.api.created)
    def test_gate_before_order_submit(self):
        self.e.source_ready=Mock(side_effect=[True,True,False])
        self.e.handle_bybit_signal(self.sig())
        self.assertFalse(self.api.created);self.assertNotIn('ABCUSDT',self.e.s['trade'])
    def test_engine_accepts_full_seven_minutes(self):
        from dataclasses import replace
        self.e.handle_bybit_signal(replace(self.sig(),window_seconds=420))
        self.assertEqual(self.api.created[0][1],'Buy')
    def test_invalid_under_threshold_or_over_window(self):
        self.e.handle_bybit_signal(self.sig(pct='2.99'))
        from dataclasses import replace
        self.e.handle_bybit_signal(replace(self.sig(2),window_seconds=421))
        self.assertFalse(self.api.created)
    def test_signal_cursor_compatible_with_rollback(self):
        self.e.handle_bybit_signal(self.sig())
        self.assertEqual(self.e.s['last_message'],482500)
        self.store.save()
        # Existing code uses only last_message for Telegram, so next one still passes.
        self.e.signal_source='telegram';self.e.handle_message(482501,time.time(),'🟢 DEFUSDT up to 3%')
        self.assertEqual(self.e.s['last_message'],482501)
    def test_menu_source_label(self):
        self.assertIn('Bybit WS',self.e.command('/signals'));self.assertNotIn('@Impulse_ITradingBot',self.e.command('/signals'))
if __name__=='__main__':unittest.main()
