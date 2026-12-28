import unittest,time,tempfile
from unittest.mock import patch,Mock
from decimal import Decimal as D
from market_ws import QuoteFeed,PUBLIC_URL
from strategy import uncapped_lock,exit_net,LEGACY_ACTIVATION_GAP,ACTIVATION_GAP
from bybit import Bybit,DEMO_URL
from engine import Engine
from state import Store
from test_engine import Fake

class FeedTests(unittest.TestCase):
    def setUp(self):
        self.m=1000.;self.w=1800000000.
        self.f=QuoteFeed(lambda:self.m,lambda:self.w)
        self.f.set_symbols(['TESTUSDT']);self.f.begin();self.f.mark_subscribed(['TESTUSDT'])
    def msg(self,kind='snapshot',seq=1,**data):
        if not data:data={'bid1Price':'10','ask1Price':'10.01','lastPrice':'10.005'}
        return {'topic':'tickers.TESTUSDT','type':kind,'cs':seq,'ts':int(self.w*1000),'data':{'symbol':'TESTUSDT',**data}}
    def tick(self,dt=.1):self.m+=dt;self.w+=dt
    def test_snapshot_delta_preserves_unchanged_fields(self):
        self.assertTrue(self.f.ingest(self.msg()))
        self.tick();self.assertTrue(self.f.ingest(self.msg('delta',2,lastPrice='10.006')))
        q=self.f.get('TESTUSDT')
        self.assertEqual((q['bid1Price'],q['ask1Price'],q['lastPrice']),('10','10.01','10.006'))
        self.assertEqual(q['_source'],'WS')
    def test_delta_without_snapshot_rejected(self):
        self.assertFalse(self.f.ingest(self.msg('delta',1,bid1Price='10')))
        self.assertIsNone(self.f.get('TESTUSDT'))
    def test_out_of_order_does_not_regress(self):
        self.f.ingest(self.msg(seq=3));self.tick()
        self.assertFalse(self.f.ingest(self.msg('delta',2,lastPrice='15')))
        self.assertEqual(self.f.get('TESTUSDT')['lastPrice'],'10.005')
    def test_old_source_and_future_rejected(self):
        m=self.msg();m['ts']-=3000
        self.assertFalse(self.f.ingest(m));self.assertIsNone(self.f.get('TESTUSDT'))
        m=self.msg();m['ts']+=2000
        self.assertFalse(self.f.ingest(m));self.assertIsNone(self.f.get('TESTUSDT'))
    def test_stale_quote_and_delta_gap_need_fresh_snapshot(self):
        self.f.ingest(self.msg());self.tick(2.1)
        self.assertIsNone(self.f.get('TESTUSDT'))
        self.assertFalse(self.f.ingest(self.msg('delta',2,lastPrice='10.006')))
        self.assertTrue(self.f.ingest(self.msg(seq=3)))
    def test_disconnect_and_resubscribe_drop_old_quote(self):
        self.f.ingest(self.msg());self.f.end();self.assertIsNone(self.f.get('TESTUSDT'));self.f.begin()
        self.f.mark_subscribed(['TESTUSDT']);self.assertFalse(self.f.ingest(self.msg('delta',2,lastPrice='11')))
        self.assertTrue(self.f.ingest(self.msg(seq=3)))
    def test_remove_symbol_and_readd_invalidates(self):
        self.f.ingest(self.msg());self.f.set_symbols([]);self.assertIsNone(self.f.get('TESTUSDT'))
        self.f.set_symbols(['TESTUSDT']);self.assertIsNone(self.f.get('TESTUSDT'))
    def test_invalid_prices_invalidate(self):
        self.f.ingest(self.msg());self.tick()
        self.assertFalse(self.f.ingest(self.msg('delta',2,bid1Price='NaN')))
        self.assertIsNone(self.f.get('TESTUSDT'))
    def test_mismatched_symbol_and_unsubscribed_rejected(self):
        m=self.msg();m['data']['symbol']='OTHERUSDT'
        self.assertFalse(self.f.ingest(m))
        m=self.msg();m['topic']='tickers.OTHERUSDT';m['data']['symbol']='OTHERUSDT'
        self.assertFalse(self.f.ingest(m))
    def test_only_management_uses_public_cache_entry_rest_authoritative(self):
        self.f.ingest(self.msg());api=Bybit('demo','demo',self.f)
        with patch.object(api,'call',return_value={'list':[{'bid1Price':'9','ask1Price':'9.01','lastPrice':'9','turnover24h':'900000'}]}) as call:
            self.assertEqual(api.management_ticker('TESTUSDT')['_source'],'WS');call.assert_not_called()
            self.assertEqual(api.ticker('TESTUSDT')['turnover24h'],'900000');call.assert_called_once()
            self.tick(2.1)
            self.assertEqual(api.management_ticker('TESTUSDT')['_source'],'REST')
        self.assertEqual(DEMO_URL,'https://api-demo.bybit.com')
        self.assertEqual(PUBLIC_URL,'wss://stream.bybit.com/v5/public/linear')
    def test_degraded_stream_never_blocks_rest_fallback(self):
        api=Bybit('demo','demo',self.f);self.f.end()
        with patch.object(api,'ticker',return_value={'bid1Price':'10','ask1Price':'10.01','lastPrice':'10'}) as c:
            self.assertEqual(api.management_ticker('TESTUSDT')['_source'],'REST');c.assert_called_once()

class AccelerationTests(unittest.TestCase):
    def setUp(self):
        self.d=tempfile.TemporaryDirectory();self.store=Store(self.d.name,'demo')
        self.api=Fake();self.notes=[];self.e=Engine(self.api,self.store,self.notes.append,hybrid=False)
        self.e.boot();self.e.set_live(True);self.e.s['enabled']=True
        self.e.handle_message(1,time.time(),'🟢 TESTUSDT up to 3.5%')
        self.e.tick();self.e.tick()
        self.t=self.e.s['trade']['TESTUSDT']
    def tearDown(self):self.store.close();self.d.cleanup()
    def quote(self,target):
        q=D(self.t['last_q']);cash=D(self.t['cash']);fee=D(self.t['taker'])
        bid=(D(str(target))-cash)/(q*(1-fee))
        return dict(bid1Price=str(bid),ask1Price=str(bid+D('.001')),lastPrice=str(bid),_source='WS',_quote_age_ms=15)
    def test_first_stage_earlier_with_cushion_intact(self):
        self.assertEqual(ACTIVATION_GAP,D('.05'));self.assertEqual(LEGACY_ACTIVATION_GAP,D('.10'))
        quote=self.quote('.38')
        self.assertEqual(self.e.activation_goal(self.t,D(self.t['last_q']),D(self.t['cash']),quote),D('.30'))
        self.assertEqual(uncapped_lock(self.t['last_q'],'Buy',self.t['cash'],self.t['taker'],self.t['tick'],quote['bid1Price'],quote['ask1Price'],quote['lastPrice'],LEGACY_ACTIVATION_GAP),D(0))
        # +0.35 alone is not sufficient once modeled fee/slip cushion and tick are applied.
        self.assertEqual(self.e.activation_goal(self.t,D(self.t['last_q']),D(self.t['cash']),self.quote('.35')),D(0))
    def test_ws_wake_only_read_only_then_prioritized_private_reconcile_and_stop(self):
        feed=Mock();feed.get.return_value=self.quote('.38')
        before=list(self.api.stop_created)
        priority=self.e.fast_priority(feed);self.assertEqual(priority,['TESTUSDT']);self.assertEqual(self.api.stop_created,before)
        self.api.management_ticker=lambda sym:feed.get(sym)
        self.e.tick(priority=priority);self.e.tick()
        self.assertGreaterEqual(D(self.t['confirmed_floor']),D('.30'));self.assertEqual(len(self.api.stop_created),1)
        self.assertEqual(self.e.fast_priority(feed),[])
    def test_positive_sign_change_wakes_timer_reset_without_market_close(self):
        feed=Mock();feed.get.return_value=self.quote('.25')
        priority=self.e.fast_priority(feed);self.assertEqual(priority,['TESTUSDT'])
        self.api.management_ticker=lambda sym:feed.get(sym)
        self.e.tick(priority=priority)
        self.assertNotIn('negative_since',self.t);self.assertFalse(self.api.market_exits)
    def test_no_wake_when_rest_backoff_or_recovery_or_invalid_quote(self):
        feed=Mock();feed.get.return_value=self.quote('.38')
        self.api.blocked_until=time.monotonic()+30;self.assertEqual(self.e.fast_priority(feed),[])
        self.api.blocked_until=0;self.e.s['recovery']={'auto':True};self.assertEqual(self.e.fast_priority(feed),[])
        self.e.s['recovery']=None;feed.get.return_value=None;self.assertEqual(self.e.fast_priority(feed),[])
    def test_old_cycle_uses_old_activation_gap(self):
        q=self.quote('.38');self.t.pop('timer_mode')
        self.assertEqual(self.e.activation_goal(self.t,D(self.t['last_q']),D(self.t['cash']),q),D(0))
    def test_earlier_protection_still_never_weakens_confirmed_floor(self):
        self.api.management_ticker=lambda sym:self.quote('1.2')
        self.e.tick();self.e.tick();old=D(self.t['confirmed_floor'])
        self.api.management_ticker=lambda sym:self.quote('.5')
        self.e.tick();self.assertEqual(D(self.t['confirmed_floor']),old)
    def test_rest_final_timer_recheck_unchanged(self):
        # Normal manage sees WS; actual final exit still verifies REST.
        self.api.management_ticker=lambda sym:self.quote('-1')
        old=self.t['negative_since'];self.t['negative_since']=time.monotonic()-121
        self.t['negative_last_seen']=time.monotonic()
        self.e.tick();self.assertTrue(self.t.get('timer_exit_pending'))
        positive=self.quote('.25')
        self.api.ticker=lambda sym:positive
        self.e.tick();self.assertFalse(self.api.market_exits);self.assertFalse(self.t.get('timer_exit_pending'))

class TransportThreadTests(unittest.TestCase):
    def test_transport_subscribe_and_drop_without_credentials(self):
        import json,threading
        from websockets.sync import client
        event=threading.Event()
        class Socket:
            def __init__(self):self.sent=[];self.i=0
            def __enter__(self):return self
            def __exit__(self,*a):return False
            def send(self,payload):self.sent.append(json.loads(payload))
            def recv(self,timeout):
                self.i+=1
                if self.i==1:return json.dumps({'op':'subscribe','success':True})
                if self.i==2:
                    return json.dumps({'type':'snapshot','topic':'tickers.TESTUSDT','cs':1,'ts':int(time.time()*1000),'data':{'symbol':'TESTUSDT','bid1Price':'10','ask1Price':'10.001','lastPrice':'10'}})
                event.wait(1)
                raise ConnectionError('test disconnect')
        sock=Socket();f=QuoteFeed();f.set_symbols(['TESTUSDT'])
        with patch.object(client,'connect',return_value=sock) as connect:
            f.start()
            try:
                for _ in range(50):
                    if f.get('TESTUSDT'):break
                    time.sleep(.01)
                self.assertIsNotNone(f.get('TESTUSDT'))
                self.assertEqual(sock.sent[0],{'op':'subscribe','args':['tickers.TESTUSDT']})
                self.assertEqual(connect.call_args.args,(PUBLIC_URL,))
                self.assertTrue(all(p['op'] in ('subscribe','unsubscribe','ping') for p in sock.sent))
                event.set()
                for _ in range(50):
                    if not f.get('TESTUSDT'):break
                    time.sleep(.01)
                self.assertIsNone(f.get('TESTUSDT'))
            finally:f.close()
