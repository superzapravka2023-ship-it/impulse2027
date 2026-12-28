"""V11.6 public market observations only. No auth or order methods.
Prewarm liquid USDT symbols in background; fail closed for NEW entries.
"""
import json,logging,math,threading,time,urllib.request,zlib
from collections import deque
from market_ws import PUBLIC_URL,SYMBOL

LOG=logging.getLogger('impulse')
UNIVERSE_URL='https://api-demo.bybit.com/v5/market/tickers?category=linear'
WINDOW_MS=3000
MAX_TRADE_AGE_MS=750
MAX_BOOK_AGE_MS=500
MAX_SOURCE_FUTURE_MS=250
FLOW_SHARE=.60
MIN_MOVE=.0004
MIN_RECENT_MOVE=.0002
MAX_PULLBACK=.001
MAX_SPREAD=.001
DEPTH_BAND=.001
MIN_DEPTH_USDT=400.
MIN_TRADES=5
MIN_FLOW_USDT=1000.
MIN_PUBLIC_TURNOVER=750000.
SHARDS=12
MAX_TICKS=12000

def positive(v):
    x=float(v)
    if not math.isfinite(x) or x<=0:raise ValueError('invalid positive number')
    return x

def stamp(v):
    if isinstance(v,str) and v.isascii() and v.isdigit():v=int(v)
    if isinstance(v,bool) or not isinstance(v,int):raise ValueError('invalid timestamp')
    return v

def universe_rows(rows):
    out=set()
    for row in rows:
        try:
            sym=row['symbol']
            if isinstance(sym,str) and SYMBOL.fullmatch(sym) and positive(row['turnover24h'])>=MIN_PUBLIC_TURNOVER:out.add(sym)
        except (KeyError,ValueError,TypeError,OverflowError):continue
    return out

class SymbolTape:
    def __init__(self,wall=time.time,mono=time.monotonic):
        self.wall=wall;self.mono=mono;self.lock=threading.Lock();self.active=False
        self.reset()
    def reset(self,active=False):
        with self.lock:
            self.active=active;self.warm_ms=int(self.wall()*1000);self.trades=deque();self.ids=set();self.last_trade=0
            self.bids={};self.asks={};self.book_at=0;self.book_rx=0.;self.book_u=0;self.book_seq=0
    def trade(self,msg,symbol):
        now=int(self.wall()*1000)
        with self.lock:
            if not self.active:return False
            try:
                if msg.get('type')!='snapshot' or not isinstance(msg['data'],list):raise ValueError('trade shape')
                packet_at=stamp(msg['ts'])
                if not -MAX_SOURCE_FUTURE_MS<=now-packet_at<=MAX_TRADE_AGE_MS:raise ValueError('stale trade packet')
                batch=[]
                for r in msg['data']:
                    if r.get('s')!=symbol:raise ValueError('wrong symbol')
                    # Off-book block trades and RPI are not evidence of ordinary visible-book liquidity.
                    if r.get('BT') is True or r.get('RPI') is True:continue
                    ts=stamp(r['T']);tid=r['i'];side=r['S']
                    if not isinstance(tid,str) or not tid or side not in ('Buy','Sell'):raise ValueError('trade ID or side')
                    if ts>now+MAX_SOURCE_FUTURE_MS:raise ValueError('future trade')
                    p=positive(r['p']);v=positive(r['v']);value=positive(p*v)
                    if ts<now-WINDOW_MS or tid in self.ids:continue
                    batch.append((ts,tid,side,p,value))
                for row in sorted(batch,key=lambda x:x[0]):
                    if row[1] in self.ids:continue
                    if row[0]<self.last_trade:raise ValueError('out-of-order trade')
                    self.trades.append(row);self.ids.add(row[1]);self.last_trade=row[0]
                while self.trades and self.trades[0][0]<now-WINDOW_MS-500:
                    self.ids.discard(self.trades.popleft()[1])
                if len(self.trades)>MAX_TICKS:raise ValueError('trade buffer overflow')
                return True
            except (KeyError,ValueError,TypeError,OverflowError,AttributeError):
                self.trades.clear();self.ids.clear();self.last_trade=0;self.warm_ms=now;return False
    def book(self,msg,symbol):
        now=int(self.wall()*1000);rx=self.mono()
        with self.lock:
            if not self.active:return False
            try:
                data=msg['data'];kind=msg['type'];ts=stamp(msg['ts']);u=stamp(data['u']);seq=stamp(data['seq'])
                cts=stamp(data.get('cts',ts)) if 'cts' in data else stamp(msg.get('cts',ts))
                if data['s']!=symbol or kind not in ('snapshot','delta') or min(u,seq)<=0:raise ValueError('book shape')
                if not -MAX_SOURCE_FUTURE_MS<=now-ts<=MAX_BOOK_AGE_MS or not -MAX_SOURCE_FUTURE_MS<=now-cts<=MAX_BOOK_AGE_MS:raise ValueError('stale book')
                if kind=='delta' and (not self.book_at or u<=self.book_u or seq<self.book_seq or cts<self.book_at):raise ValueError('out-of-order/uninitialized delta')
                # Restart snapshot (u=1) is authoritative; reject older nonrestart snapshots.
                if kind=='snapshot' and self.book_at and u!=1 and (cts<self.book_at or seq<self.book_seq):raise ValueError('older snapshot')
                bids={} if kind=='snapshot' else self.bids
                asks={} if kind=='snapshot' else self.asks
                for book,levels in ((bids,data['b']),(asks,data['a'])):
                    if not isinstance(levels,list) or len(levels)>200:raise ValueError('book levels')
                    for raw in levels:
                        p=positive(raw[0]);q=float(raw[1])
                        if not math.isfinite(q) or q<0:raise ValueError('book qty')
                        if q==0:book.pop(p,None)
                        else:book[p]=q
                    if len(book)>100:raise ValueError('book overflow')
                if not bids or not asks or max(bids)>=min(asks):raise ValueError('crossed/empty book')
                self.bids=bids;self.asks=asks;self.book_at=cts;self.book_rx=rx;self.book_u=u;self.book_seq=seq;return True
            except (KeyError,ValueError,TypeError,OverflowError,AttributeError,IndexError):
                self.bids={};self.asks={};self.book_at=0;self.book_rx=0.;self.book_u=0;self.book_seq=0;return False
    def book_ready(self):
        with self.lock:return bool(self.book_at)
    def data_ready(self):
        now=int(self.wall()*1000)
        with self.lock:return bool(self.active and now-self.warm_ms>=WINDOW_MS and self.book_at and 0<=now-self.book_at<=MAX_BOOK_AGE_MS and 0<=now-self.last_trade<=MAX_TRADE_AGE_MS)
    def evaluate(self,side,notional=200.,rest_bid=None,rest_ask=None):
        now=int(self.wall()*1000);mono=self.mono();m={}
        def fail(reason):return False,reason,m
        with self.lock:
            if not self.active or now-self.warm_ms<WINDOW_MS:return fail('WS прогрев 3 сек')
            if not self.book_at or not -MAX_SOURCE_FUTURE_MS<=now-self.book_at<=MAX_BOOK_AGE_MS or not 0<=mono-self.book_rx<=MAX_BOOK_AGE_MS/1000:return fail('WS стакан устарел/нет снимка')
            # Only exchange prints already received and not from the future count.
            ticks=[r for r in self.trades if now-WINDOW_MS<=r[0]<=now]
            if len(ticks)<MIN_TRADES or now-ticks[-1][0]>MAX_TRADE_AGE_MS or ticks[0][0]>now-WINDOW_MS+1000:return fail('WS недостаточно свежих сделок за 3 сек')
            bids=dict(self.bids);asks=dict(self.asks);m['trade_age_ms']=now-ticks[-1][0];m['book_age_ms']=now-self.book_at
        if side not in ('Buy','Sell'):return fail('неизвестное направление')
        direction=1 if side=='Buy' else -1
        total=sum(r[4] for r in ticks);share=sum(r[4] for r in ticks if r[2]==side)/total
        first=ticks[0][3];last=ticks[-1][3];prior=[r[3] for r in ticks if r[0]<=now-1000]
        if not prior:return fail('WS нет цены 1 сек назад')
        move=direction*(last-first)/first;recent=direction*(last-prior[-1])/prior[-1]
        extreme=(max if direction==1 else min)(r[3] for r in ticks);pullback=direction*(extreme-last)/extreme
        bid=max(bids);ask=min(asks);mid=(bid+ask)/2;spread=(ask-bid)/mid
        biddepth=sum(p*q for p,q in bids.items() if p>=bid*(1-DEPTH_BAND));askdepth=sum(p*q for p,q in asks.items() if p<=ask*(1+DEPTH_BAND))
        m.update(flow_threshold=FLOW_SHARE,flow_share=round(share,4),flow_usdt=round(total,2),trades=len(ticks),move_pct=round(move*100,4),recent_pct=round(recent*100,4),pullback_pct=round(pullback*100,4),spread_pct=round(spread*100,4),bid_usdt=round(biddepth,2),ask_usdt=round(askdepth,2))
        if total<MIN_FLOW_USDT or share+1e-12<FLOW_SHARE:return fail('WS поток <60% или <$1000')
        if move<MIN_MOVE or recent<MIN_RECENT_MOVE:return fail('WS нет продолжения цены')
        if min(biddepth,askdepth)<max(MIN_DEPTH_USDT,2*float(notional)):return fail('WS недостаточная глубина стакана')
        if pullback>MAX_PULLBACK or spread>MAX_SPREAD:return fail('WS откат/спред >0,10%')
        # Both actual DEMO quotes and WS quotes must agree with a 0.10% band.
        # REST can have moved during normal preparation; reject rather than chase.
        if rest_bid is not None or rest_ask is not None:
            try:
                rb=positive(rest_bid);ra=positive(rest_ask)
                if rb>=ra or (ra-rb)/((ra+rb)/2)>MAX_SPREAD or abs(rb-bid)/bid>MAX_SPREAD or abs(ra-ask)/ask>MAX_SPREAD:return fail('WS/DEMO котировки разошлись')
            except (ValueError,TypeError,OverflowError):return fail('WS/DEMO некорректная котировка')
        # Last traded price should not be materially detached from current book.
        if last<bid*(1-MAX_SPREAD) or last>ask*(1+MAX_SPREAD):return fail('WS последняя сделка вне свежего стакана')
        return True,'OK',m

class ImpulseFeed:
    def __init__(self,universe_loader=None):
        self.universe_loader=universe_loader
        self.lock=threading.Lock();self.tapes={};self.desired=set();self.stop=threading.Event();self.workers=[];self.discovery=None
    @staticmethod
    def shard(sym):return zlib.crc32(sym.encode())%SHARDS
    def set_universe(self,symbols):
        with self.lock:
            for s in self.desired-symbols:
                t=self.tapes.pop(s,None)
                if t:t.reset()
            for s in symbols-self.desired:self.tapes[s]=SymbolTape()
            self.desired=set(symbols)
    def tape(self,s):
        with self.lock:return self.tapes.get(s)
    def symbols(self,i):
        with self.lock:return {s for s in self.desired if self.shard(s)==i}
    def evaluate(self,s,side,notional=200.,rest_bid=None,rest_ask=None):
        tape=self.tape(s)
        return tape.evaluate(side,notional,rest_bid,rest_ask) if tape else (False,'WS тикер не прогрет',{})
    def status(self):
        with self.lock:tapes=list(self.tapes.values())
        return f'WS импульс: {len(tapes)} тикеров наблюдается · свежие поток/стакан {sum(t.data_ready() for t in tapes)}'
    def start(self):
        self.discovery=threading.Thread(target=self.discover,daemon=True,name='impulse-universe');self.discovery.start()
        for i in range(SHARDS):
            t=threading.Thread(target=self.run,args=(i,),daemon=True,name=f'impulse-ws-{i}');self.workers.append(t);t.start()
    def close(self):
        self.stop.set();self.set_universe(set())
        for t in self.workers:t.join(timeout=.25)
    def discover(self):
        while not self.stop.is_set():
            try:
                if self.universe_loader is not None:
                    rows=self.universe_loader()
                else:
                    req=urllib.request.Request(UNIVERSE_URL,headers={'User-Agent':'Impulse-DEMO/11.6.1'})
                    with urllib.request.urlopen(req,timeout=8) as f:data=json.load(f)
                    if data.get('retCode')!=0:raise ValueError('bad public universe')
                    rows=data.get('result',{}).get('list')
                if not isinstance(rows,list):raise ValueError('bad public universe')
                symbols=universe_rows(rows)
                if not symbols:raise ValueError('empty public universe')
                with self.lock:old=set(self.desired)
                self.set_universe(symbols)
                if old!=symbols:LOG.info('IMPULSE_UNIVERSE symbols=%d added=%d removed=%d',len(symbols),len(symbols-old),len(old-symbols))
                self.stop.wait(60)
            except Exception as e:
                # Respect access denial / throttling. Never route around a block.
                LOG.warning('IMPULSE_UNIVERSE unavailable: %s; new/unwarmed symbols blocked',type(e).__name__)
                self.stop.wait(600 if getattr(e,'code',None)==403 else 60)
    @staticmethod
    def send(ws,op,symbols):
        syms=sorted(symbols)
        for i in range(0,len(syms),10):
            topics=[p+s for s in syms[i:i+10] for p in ('publicTrade.','orderbook.50.')]
            ws.send(json.dumps({'op':op,'args':topics}))
    def run(self,i):
        try:from websockets.sync.client import connect
        except ImportError:LOG.error('IMPULSE_WS missing dependency; new entries blocked');return
        self.stop.wait(i*.15);delay=1
        while not self.stop.is_set():
            if not self.symbols(i):self.stop.wait(.5);continue
            sent=set();since={}
            try:
                with connect(PUBLIC_URL,open_timeout=5,close_timeout=1,ping_interval=20,ping_timeout=10,max_size=2097152,max_queue=64) as ws:
                    LOG.info('IMPULSE_WS shard=%s connected',i);last_rx=last_ping=time.monotonic();connected_at=last_rx;next_sync=0
                    while not self.stop.is_set():
                        now=time.monotonic()
                        if now>=next_sync:
                            next_sync=now+.5
                            desired=self.symbols(i);removed=sent-desired;added=desired-sent
                            # Re-subscribe an invalidated/missing book after 20s without blocking others.
                            stale={s for s in sent&desired if now-since.get(s,now)>20 and (t:=self.tape(s)) and not t.book_ready()}
                            if removed or stale:
                                self.send(ws,'unsubscribe',removed|stale)
                                for s in removed|stale:
                                    t=self.tape(s)
                                    if t:t.reset()
                                    since.pop(s,None)
                            if added or stale:
                                for s in added|stale:
                                    t=self.tape(s)
                                    if t:t.reset(True)
                                    since[s]=now
                                self.send(ws,'subscribe',added|stale)
                            sent=desired
                            if not sent:break
                        if now-last_ping>=20:ws.send(json.dumps({'op':'ping'}));last_ping=now
                        if now-last_rx>30:raise TimeoutError('no public messages')
                        if now-connected_at>30:delay=1
                        try:raw=ws.recv(timeout=.20)
                        except TimeoutError:continue
                        last_rx=time.monotonic();msg=json.loads(raw)
                        if not isinstance(msg,dict):continue
                        if msg.get('success') is False and msg.get('op') in ('subscribe','unsubscribe'):raise ValueError('subscription rejected')
                        topic=msg.get('topic','')
                        if not isinstance(topic,str):continue
                        if topic.startswith('publicTrade.'):
                            sym=topic[len('publicTrade.'):];t=self.tape(sym)
                            if sym in sent and t:t.trade(msg,sym)
                        elif topic.startswith('orderbook.50.'):
                            sym=topic[len('orderbook.50.'):];t=self.tape(sym)
                            if sym in sent and t:t.book(msg,sym)
            except Exception as e:
                status=getattr(getattr(e,'response',None),'status_code',None)
                if status==403:delay=600
                elif status==429:delay=max(delay,60)
                if not self.stop.is_set():LOG.warning('IMPULSE_WS shard=%s unavailable (%s), reconnect in %ss',i,type(e).__name__,delay)
            finally:
                for sym in sent:
                    t=self.tape(sym)
                    if t:t.reset()
            self.stop.wait(delay);delay=min(30,delay*2)
