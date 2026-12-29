import unittest,tempfile,time,json
from unittest.mock import Mock,patch
from decimal import Decimal as D
from pathlib import Path
from impulse_feed import SymbolTape,ImpulseFeed,universe_rows,UNIVERSE_URL,PUBLIC_URL
from engine import Engine
from bybit import Bybit,DEMO_URL
from strategy import cycle_loss_floor,exit_net,STOP_SLIP
from state import Store
from test_engine import Fake

class TapeTests(unittest.TestCase):
    def setUp(self):
        self.w=1800000000.;self.m=1000.;self.sym='HUSDT';self.t=SymbolTape(lambda:self.w,lambda:self.m);self.t.reset(True)
        self.advance(4)
    def advance(self,x):self.w+=x;self.m+=x
    def now(self):return int(self.w*1000)
    def book(self,bid='10',ask='10.001',q='80',typ='snapshot',seq=1,age=0):
        return {'topic':'orderbook.50.'+self.sym,'type':typ,'ts':self.now()-age,'cts':self.now()-age,'data':{'s':self.sym,'u':seq,'seq':seq,'b':[[bid,q]],'a':[[ask,q]]}}
    def trades(self,side='Buy',same=False,shallow=False,retreat=False,weak=False,stale=False):
        prices=[9.98,9.983,9.986,9.989,9.993,10.0] if side=='Buy' else [10.02,10.017,10.014,10.011,10.007,10.0]
        if same:prices=[10.0]*6
        if retreat:prices[2]=10.05 if side=='Buy' else 9.95
        times=[2700,2200,1700,1200,650,100] if not stale else [2990,2600,2300,1900,1500,1100]
        rows=[{'T':self.now()-ago,'s':self.sym,'S':('Sell' if side=='Buy' else 'Buy') if (weak or i==0) else side,'p':str(p),'v':'10' if shallow else '40','i':f'id-{i}','BT':False,'RPI':False} for i,(ago,p) in enumerate(zip(times,prices))]
        return {'topic':'publicTrade.'+self.sym,'type':'snapshot','ts':self.now(),'data':rows}
    def populate(self,side='Buy',**kw):self.assertTrue(self.t.trade(self.trades(side,**kw),self.sym));self.assertTrue(self.t.book(self.book(),self.sym))
    def test_long_and_short_pass(self):
        for side in ('Buy','Sell'):
            self.t.reset(True);self.advance(4);self.populate(side);ok,why,m=self.t.evaluate(side,200,10,10.001)
            self.assertTrue(ok,(why,m));self.assertGreater(m['flow_share'],.65);self.assertGreater(m['bid_usdt'],400)
    def test_sixty_percent_boundary_both_directions(self):
        for side in ('Buy','Sell'):
            for threshold,passes in ((.599,False),(.60,True),(.62,True),(.65,True)):
                self.t.reset(True);self.advance(4);msg=self.trades(side)
                # One contrary print with exact USDT share, five same-side prints.
                for i,r in enumerate(msg['data']):
                    notional=2000*(1-threshold) if i==0 else 2000*threshold/5
                    r['v']=str(notional/float(r['p']))
                self.assertTrue(self.t.trade(msg,self.sym));self.assertTrue(self.t.book(self.book(),self.sym))
                ok,why,metrics=self.t.evaluate(side,200,10,10.001)
                self.assertEqual(ok,passes,(side,threshold,why,metrics));self.assertEqual(metrics['flow_threshold'],.60)
    def test_wrong_side_rejected(self):self.populate(weak=True);self.assertIn('поток',self.t.evaluate('Buy')[1])
    def test_insufficient_flow_rejected(self):self.populate(shallow=True);self.assertIn('поток',self.t.evaluate('Buy')[1])
    def test_flat_price_rejected(self):self.populate(same=True);self.assertIn('продолжения',self.t.evaluate('Buy')[1])
    def test_pullback_rejected(self):self.populate(retreat=True);self.assertIn('откат',self.t.evaluate('Buy')[1])
    def test_spread_rejected(self):
        self.populate();self.t.book(self.book(ask='10.03',seq=2),self.sym);self.assertIn('откат/спред',self.t.evaluate('Buy')[1])
    def test_thin_exit_depth_rejected(self):
        self.populate();msg=self.book(seq=2);msg['data']['b']=[['10','5']];self.t.book(msg,self.sym);self.assertIn('глубина',self.t.evaluate('Buy')[1])
    def test_delta_delete_and_snapshot_reset(self):
        self.populate();msg=self.book(seq=2,typ='delta');msg['data']['b']=[['10','0'],['9.999','80']];msg['data']['a']=[];self.assertTrue(self.t.book(msg,self.sym));self.assertNotIn(10.,self.t.bids)
        self.assertTrue(self.t.book(self.book(seq=3),self.sym));self.assertNotIn(9.999,self.t.bids)
    def test_delta_before_snapshot_not_valid(self):self.assertFalse(self.t.book(self.book(typ='delta'),self.sym));self.assertFalse(self.t.evaluate('Buy')[0])
    def test_stale_book_rejected(self):self.populate();self.advance(.51);self.assertIn('стакан',self.t.evaluate('Buy')[1])
    def test_stale_print_rejected(self):self.populate(stale=True);self.assertIn('сделок',self.t.evaluate('Buy')[1])
    def test_disconnect_clears_warm_state(self):self.populate();self.t.reset();self.assertFalse(self.t.evaluate('Buy')[0]);self.t.reset(True);self.assertFalse(self.t.evaluate('Buy')[0])
    def test_duplicate_trade_not_counted(self):self.populate();self.t.trade(self.trades(),self.sym);self.assertEqual(len(self.t.trades),6)
    def test_trade_out_of_order_invalidates(self):
        self.populate();msg=self.trades();msg['data'][0]['i']='NEW';self.assertFalse(self.t.trade(msg,self.sym));self.assertFalse(self.t.evaluate('Buy')[0])
    def test_malformed_book_and_old_delta_clear(self):
        self.populate();msg=self.book(seq=2);msg['data']['a']=[['NaN','2']];self.assertFalse(self.t.book(msg,self.sym));self.assertFalse(self.t.evaluate('Buy')[0]);self.assertFalse(self.t.book(self.book(typ='delta',seq=3),self.sym))
    def test_future_trade_invalidates(self):self.populate();msg=self.trades();msg['data'][0]['T']=self.now()+500;self.assertFalse(self.t.trade(msg,self.sym));self.assertFalse(self.t.evaluate('Buy')[0])
    def test_block_print_excluded(self):
        msg=self.trades();msg['data'][0]['BT']=True;msg['data'][1]['RPI']=True;self.t.trade(msg,self.sym);self.t.book(self.book(),self.sym);self.assertEqual(len(self.t.trades),4);self.assertFalse(self.t.evaluate('Buy')[0])
    def test_disagreement_with_demo_rejected(self):self.populate();self.assertIn('разошлись',self.t.evaluate('Buy',200,10.05,10.051)[1])
    def test_universe_supports_single_char_and_rejects_low_turnover(self):
        self.assertEqual(universe_rows([{'symbol':'HUSDT','turnover24h':'1000000'},{'symbol':'ABCUSDT','turnover24h':'1'},{'symbol':'BTCUSDC','turnover24h':'10000000'}]),{'HUSDT'})
        f=ImpulseFeed();f.set_universe({'HUSDT'});t=f.tape('HUSDT');t.reset(True);f.set_universe(set());self.assertFalse(t.active);self.assertFalse(f.evaluate('HUSDT','Buy')[0]);self.assertIn('api-demo.bybit.com',UNIVERSE_URL)
    def test_demo_universe_uses_same_documented_endpoint(self):
        api=Bybit('demo','demo')
        with patch.object(api,'call',return_value={'list':[{'symbol':'HUSDT','turnover24h':'1000000'}]}) as call:
            self.assertEqual(universe_rows(api.public_ticker_universe()),{'HUSDT'});call.assert_called_once_with('/v5/market/tickers',{'category':'linear'})
        self.assertEqual(DEMO_URL,'https://api-demo.bybit.com')
    def test_public_worker_subscribes_and_clears_on_disconnect(self):
        f=ImpulseFeed();f.set_universe({'HUSDT'});sy=f.tape('HUSDT');now=int(time.time()*1000)
        class Socket:
            def __init__(self):self.sent=[];self.i=0
            def __enter__(self):return self
            def __exit__(self,*a):return False
            def send(self,payload):self.sent.append(json.loads(payload))
            def recv(self,timeout):
                self.i+=1
                if self.i==1:return json.dumps({'topic':'orderbook.50.HUSDT','type':'snapshot','ts':now,'cts':now,'data':{'s':'HUSDT','u':1,'seq':1,'b':[['10','80']],'a':[['10.001','80']]}})
                if self.i==2:return json.dumps({'topic':'publicTrade.HUSDT','type':'snapshot','ts':now,'data':[{'T':now,'s':'HUSDT','S':'Buy','v':'40','p':'10','i':'x'}]})
                f.stop.set();raise OSError('mock disconnect')
        sock=Socket()
        from websockets.sync import client
        with patch.object(client,'connect',return_value=sock) as connect:
            # No actual socket or credentials; remove startup stagger for test clock.
            original=f.stop.wait
            with patch.object(f.stop,'wait',side_effect=lambda t: original(0)):
                f.run(f.shard('HUSDT'))
            self.assertEqual(connect.call_args.args,(PUBLIC_URL,));self.assertEqual(sock.sent[0]['op'],'subscribe');self.assertFalse(sy.active);self.assertFalse(sy.trades);self.assertFalse(sy.book_ready())
    def test_subscribe_message_public_only(self):
        ws=Mock();ImpulseFeed.send(ws,'subscribe',{'HUSDT','BELUSDT'});msg=json.loads(ws.send.call_args.args[0]);self.assertEqual(set(msg['args']),{'publicTrade.HUSDT','orderbook.50.HUSDT','publicTrade.BELUSDT','orderbook.50.BELUSDT'});self.assertEqual(PUBLIC_URL,'wss://stream.bybit.com/v5/public/linear')

class Engine116(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.store=Store(self.tmp.name,'demo');self.api=Fake();self.notes=[];self.feed=Mock();self.feed.evaluate.return_value=(True,'OK',{'flow_share':.72});self.feed.status.return_value='WS fresh';self.e=Engine(self.api,self.store,self.notes.append,hybrid_revision=116,impulse_feed=self.feed);self.e.boot();self.e.set_live(True);self.e.s['enabled']=True
    def tearDown(self):self.store.close();self.tmp.cleanup()
    def signal(self,msg=1,sym='BELUSDT',side='Buy'):
        c,w=('🟢','up') if side=='Buy' else ('🔴','down');self.e.handle_message(msg,time.time(),f'{c} {sym} {w} to 3.5%')
    def manage(self):self.e.tick();self.e.tick()
    def test_pass_actual_stop_and_ladder_both_sides(self):
        for i,side,sym in [(1,'Buy','BELUSDT'),(2,'Sell','XYZUSDT')]:
            self.signal(i,sym,side);self.manage();t=self.e.s['trade'][sym];self.assertTrue(t['fixed_v116']);self.assertEqual(cycle_loss_floor(t),D('-1.00'));self.assertEqual(D(t['confirmed_floor']),D('-1.00'));self.assertEqual(self.e.display_version(t),'11.6');self.assertFalse(self.e.is_negative_timer(t));self.assertIsNone(t['avg_link']);o=self.api.os[t['stop_link']];self.assertTrue(self.e.v115_order_matches(o,side));self.assertEqual(D(o['qty']),D(self.api.ps[sym]['size']));p=D(o['triggerPrice'])*(1-STOP_SLIP if side=='Buy' else 1+STOP_SLIP);self.assertGreaterEqual(exit_net(D(t['last_q']),side,D(t['cash']),p,D(t['taker'])),D('-1'))
        self.assertEqual(self.feed.evaluate.call_count,6);self.assertEqual(len(self.api.created),2);self.assertTrue(all(t['impulse_quality']['flow_share']==.72 for t in self.e.s['trade'].values()))
        self.api.quote.update(bid1Price='10.08',ask1Price='10.081',lastPrice='10.08');self.manage();self.assertGreaterEqual(D(self.e.s['trade']['BELUSDT']['confirmed_floor']),D('.35'))
    def test_early_fail_no_api_or_order(self):
        self.feed.evaluate.return_value=(False,'cold',{});self.api.instrument=Mock(wraps=self.api.instrument);self.signal();self.api.instrument.assert_not_called();self.assertFalse(self.api.created);self.assertFalse(self.e.s['trade']);self.assertIn('Фильтр импульса: cold',self.e.s['skip_reasons'])
    def test_final_fail_drops_unsent_reservation(self):
        self.feed.evaluate.side_effect=[(True,'OK',{}),(True,'OK',{}),(False,'stale',{})];self.signal();self.assertFalse(self.api.created);self.assertFalse(self.e.s['trade']);self.assertTrue(self.e.s['enabled'])
    def test_prepare_fail_no_reservation(self):self.feed.evaluate.side_effect=[(True,'OK',{}),(False,'stale',{})];self.signal();self.assertFalse(self.e.s['trade']);self.assertFalse(self.api.created)
    def test_missing_feed_fails_closed(self):self.e.impulse_feed=None;self.signal();self.assertFalse(self.api.created)
    def test_feed_down_does_not_disable_existing_protection(self):
        self.signal();self.manage();t=self.e.s['trade']['BELUSDT'];self.feed.evaluate.return_value=(False,'offline',{});self.api.quote.update(bid1Price='10.08',ask1Price='10.081',lastPrice='10.08');self.manage();self.assertGreaterEqual(D(t['confirmed_floor']),D('.35'));self.assertTrue(self.e.s['enabled']);self.signal(2,'ABCUSDT');self.assertEqual(len(self.api.created),1)
    def test_old_v115_preserved_new_v116_not_migrated(self):
        self.e.hybrid_revision=115;self.signal();self.manage();old=self.e.s['trade']['BELUSDT'];self.assertEqual(cycle_loss_floor(old),D('-2.40'));link=old['stop_link'];self.e.hybrid_revision=116;self.signal(2,'XYZUSDT');self.manage();self.store.save();self.store.close();self.store=Store(self.tmp.name,'demo');self.e=Engine(self.api,self.store,self.notes.append,hybrid_revision=116,impulse_feed=self.feed);self.e.boot();self.e.set_live(True);self.manage();self.assertEqual(self.e.s['trade']['BELUSDT']['stop_link'],link);self.assertEqual(cycle_loss_floor(self.e.s['trade']['BELUSDT']),D('-2.40'));self.assertEqual(cycle_loss_floor(self.e.s['trade']['XYZUSDT']),D('-1'));self.assertEqual(len(self.api.stop_created),2)
    def test_stats_and_start_show_new_settings(self):
        self.assertIn('60%',self.e.command('/start'));self.assertIn('60%',self.e.command('/signals'));self.assertIn('−1,00',self.e.command('/start'));self.assertIn('−1,00',self.e.command('/signals'));self.assertIn('V11.6',self.e.command('/stats'))
    def test_retry_requires_fresh_quality_and_never_third_try(self):
        original=self.api.create
        def cancel(s,side,qty,link,price=None,reduce=False):
            self.api.created.append((s,side,qty,link,price,reduce));self.api.hist[link]=dict(symbol=s,orderLinkId=link,orderStatus='Cancelled',cumExecQty='0',rejectReason='EC_NoImmediateQtyToFill');return {'orderLinkId':link}
        self.api.create=cancel;self.signal();self.e.tick();self.assertIn('BELUSDT',self.e.s['retry_pending']);self.api.create=original;self.feed.evaluate.return_value=(False,'flow changed',{});self.signal(2);self.assertEqual(len(self.api.created),1);self.assertFalse(self.e.s['retry_pending']);self.feed.evaluate.return_value=(True,'OK',{});self.signal(3);self.assertEqual(len(self.api.created),1)
    def test_true_v116_closure_has_own_stats(self):
        self.signal();self.manage();t=self.e.s['trade']['BELUSDT'];link=t['stop_link'];q=self.api.ps['BELUSDT']['size'];self.api.fill('BELUSDT','Sell',q,'9.96',link,False);self.manage();t['settle_since']=time.time()-10;self.e.tick();r=self.e.s['closed'][-1];self.assertTrue(r['fixed_v116']);self.assertTrue(r['hard_stop_exit']);self.assertEqual(r['impulse_quality']['flow_share'],.72);self.assertTrue(any('STOP-LOSS' in n and 'V11.6' in n for n in self.notes));self.assertIn('V11.6 (Market −1,00; WS импульс): 1',self.e.command('/stats'))
    def test_floor_validation(self):
        for bad in [{'fixed_v116':True,'loss_floor':'-1'},{'fixed_v116':True,'fixed_v115':True,'loss_floor':'-2.40'}]:
            with self.assertRaises(ValueError):cycle_loss_floor(bad)
    def test_deployment_entrypoint(self):
        self.assertIn('hybrid_revision=123)',Path('app.py').read_text());self.assertNotIn('impulse.start()',Path('app.py').read_text());self.assertIn('impulse_feed.py',Path('Dockerfile').read_text());self.assertIn('https://api-demo.bybit.com',Path('bybit.py').read_text())

if __name__=='__main__':unittest.main()
