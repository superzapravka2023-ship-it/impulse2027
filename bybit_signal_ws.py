"""Public read-only USDT perpetual scanner, independent of the Telegram reader.

The engine remains the only owner of account credentials, orders and state.
Signals use exchange timestamps and rolling extrema. No synthetic trades or
backfill signals are emitted on startup/reconnect.
"""
import json
import logging
import queue
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from market_ws import PUBLIC_URL, SYMBOL
from strategy import Signal, allowed_crypto_perpetual, BYBIT_IMPULSE_WINDOW_SECONDS, BYBIT_IMPULSE_THRESHOLD_PCT

LOG = logging.getLogger('impulse')
INSTRUMENTS_URL = 'https://api.bybit.com/v5/market/instruments-info'
WINDOW_MS = BYBIT_IMPULSE_WINDOW_SECONDS * 1000
THRESHOLD = BYBIT_IMPULSE_THRESHOLD_PCT / 100
MAX_SOURCE_AGE_MS = 2500
MAX_FUTURE_MS = 1000
MAX_SHARD_SILENCE = 20.0
SHARD_SIZE = 100
UNIVERSE_REFRESH = 900
MAX_POINTS_PER_SYMBOL = 1200

@dataclass(frozen=True)
class Crossing:
    side: str
    percent: Decimal
    start_ms: int
    start_price: Decimal
    end_ms: int
    end_price: Decimal

class RollingImpulse:
    """O(1) amortized extrema; one event per upward/downward threshold crossing.

    Rearm a direction only once its rolling change falls below the threshold.
    The current tick is compared to earlier prices within the impulse window (~60s).
    """
    def __init__(self):
        self.lows = deque()
        self.highs = deque()
        self.last_ms = None
        self.last_price = None
        self.up_active = False
        self.down_active = False

    def feed(self, ts, price):
        if not isinstance(ts, int) or isinstance(ts, bool):
            return None
        try: price = Decimal(str(price))
        except (InvalidOperation, TypeError, ValueError): return None
        if not price.is_finite() or price <= 0:
            return None
        if self.last_ms is not None and ts < self.last_ms:
            return None
        if self.last_ms == ts and self.last_price == price:
            return None
        cutoff = ts - WINDOW_MS
        for d in (self.lows, self.highs):
            while d and d[0][0] < cutoff: d.popleft()
        if not self.lows or not self.highs:
            self.up_active = self.down_active = False
        up = (price / self.lows[0][1] - 1) if self.lows else Decimal(0)
        down = (1 - price / self.highs[0][1]) if self.highs else Decimal(0)
        up_now, down_now = up >= THRESHOLD, down >= THRESHOLD
        candidates = []
        if up_now and not self.up_active:
            old_t, old_p = self.lows[0]
            candidates.append(Crossing('Buy', up * 100, old_t, old_p, ts, price))
        if down_now and not self.down_active:
            old_t, old_p = self.highs[0]
            candidates.append(Crossing('Sell', down * 100, old_t, old_p, ts, price))
        # Avoid simultaneous conflicting signals: choose the direction
        # of the current price move, otherwise the larger crossing.
        result = None
        if len(candidates) == 1: result = candidates[0]
        elif candidates:
            if self.last_price is not None and price != self.last_price:
                wanted = 'Buy' if price > self.last_price else 'Sell'
                result = next(c for c in candidates if c.side == wanted)
            else: result = max(candidates, key=lambda c: c.percent)
        self.up_active, self.down_active = up_now, down_now
        while self.lows and self.lows[-1][1] >= price: self.lows.pop()
        while self.highs and self.highs[-1][1] <= price: self.highs.pop()
        self.lows.append((ts, price)); self.highs.append((ts, price))
        self.last_ms, self.last_price = ts, price
        # The exchange sends ticker updates at ~100ms. Bound abnormal input
        # without silently changing the window; reset and begin fresh.
        if max(len(self.lows), len(self.highs)) > MAX_POINTS_PER_SYMBOL:
            self.__init__()
            return None
        return result

def load_universe(open_url=urllib.request.urlopen):
    """Paginate public instruments; only currently tradable USDT perpetuals."""
    out = set()
    cursor = None
    seen = set()
    for _ in range(100):
        params = {'category':'linear', 'status':'Trading', 'limit':1000}
        if cursor: params['cursor'] = cursor
        request = urllib.request.Request(INSTRUMENTS_URL+'?'+urllib.parse.urlencode(params),
                                         headers={'User-Agent':'ImpulsePublicScanner/1.0'})
        with open_url(request, timeout=10) as response:
            payload = json.load(response)
        if payload.get('retCode') != 0:
            raise RuntimeError('public instruments retCode='+str(payload.get('retCode')))
        result = payload.get('result')
        if not isinstance(result,dict) or not isinstance(result.get('list'),list):
            raise RuntimeError('invalid public instruments page')
        for row in result['list']:
            sym = row.get('symbol','')
            if (isinstance(sym,str) and SYMBOL.fullmatch(sym) and allowed_crypto_perpetual(row)):
                out.add(sym)
        cursor = result.get('nextPageCursor')
        if not cursor:
            if not out: raise RuntimeError('empty tradable USDT universe')
            return out
        if cursor in seen: raise RuntimeError('repeated instruments cursor')
        seen.add(cursor)
    raise RuntimeError('instruments pagination limit')

class TickerShard:
    """One connection generation. Deltas require a preceding fresh snapshot."""
    def __init__(self, symbols, wall=time.time):
        self.symbols = frozenset(symbols)
        self.wall = wall
        self.snapshots = set()
        self.latest = {}
        self.windows = {}
        self.prices = {}

    def ingest(self, msg):
        if not isinstance(msg,dict): return None
        topic = msg.get('topic')
        if not isinstance(topic,str) or not topic.startswith('tickers.'): return None
        s = topic[8:]
        if s not in self.symbols: return None
        data = msg.get('data')
        if not isinstance(data,dict) or data.get('symbol',s)!=s: return None
        ts = msg.get('ts')
        if isinstance(ts,bool) or not isinstance(ts,int): return None
        age = self.wall()*1000-ts
        if age > MAX_SOURCE_AGE_MS or age < -MAX_FUTURE_MS:
            # Discard all rolling history, but on an already snapshotted
            # subscription a later fresh explicit lastPrice can safely seed anew.
            self.latest.pop(s,None);self.windows.pop(s,None);self.prices.pop(s,None)
            return None
        kind=msg.get('type')
        if kind not in ('snapshot','delta'): return None
        old=self.latest.get(s)
        cs=msg.get('cs')
        if old is not None:
            old_ts,old_cs=old
            if ts<old_ts or (isinstance(cs,int) and isinstance(old_cs,int) and (cs<old_cs or (cs==old_cs and ts==old_ts))):
                return None
        if kind=='snapshot':
            self.snapshots.discard(s);self.windows.pop(s,None);self.prices.pop(s,None)
        elif s not in self.snapshots: return None
        # In a ticker delta, omitted lastPrice means the last price is unchanged.
        # Fresh delta timestamps therefore keep a quiet contract's baseline alive.
        if 'lastPrice' not in data and kind=='snapshot':return None
        try: price=Decimal(str(data.get('lastPrice',self.prices.get(s))))
        except (InvalidOperation,TypeError,ValueError):return None
        if not price.is_finite() or price<=0:return None
        if kind=='snapshot':self.snapshots.add(s)
        self.latest[s]=(ts,cs);self.prices[s]=price
        win=self.windows.setdefault(s,RollingImpulse())
        cross=win.feed(ts,price)
        return (s,cross) if cross is not None else None

class DirectScanner:
    """Public scanner only. Signals in a bounded queue; fail closed on outage.

    A global generation invalidates pre-disconnect queued events. The engine
    checks readiness before processing and again before any order submission.
    """
    def __init__(self, seed=0, wall=time.time, mono=time.monotonic, universe_loader=load_universe):
        self.wall=wall;self.mono=mono;self.loader=universe_loader
        self.lock=threading.RLock();self.stop=threading.Event()
        self.events=queue.Queue(maxsize=256)
        self.universe=set();self.health={};self.generation=0
        self.last_id=int(seed);self.dropped=0;self.thread=None

    def ready(self):
        with self.lock:
            now=self.mono()
            return bool(self.health) and not self.stop.is_set() and all(
                t is not None and now-t <= MAX_SHARD_SILENCE for t in self.health.values())

    def valid(self, sig):
        with self.lock:
            return sig.source=='bybit' and sig.source_generation==self.generation and self.ready()

    def status(self):
        with self.lock:
            n=len(self.health);ok=sum(v is not None and self.mono()-v<=MAX_SHARD_SILENCE for v in self.health.values())
            return f'Bybit scanner · {len(self.universe)} USDT perpetual · WS {ok}/{n} · пропусков очереди {self.dropped}'

    def _down(self, shard):
        with self.lock:
            self.health[shard]=None
            self.generation+=1

    def _up(self, shard):
        with self.lock:self.health[shard]=self.mono()

    def _publish(self, symbol, cross):
        with self.lock:
            if not self.ready(): return
            self.last_id=max(self.last_id+1,int(self.wall()*1_000_000))
            # No 4-circle exclusion for direct Bybit: cap display bucket at 3.
            circles=1 if cross.percent<5 else 2 if cross.percent<7 else 3
            sig=Signal(symbol,cross.side,circles,cross.percent,cross.end_ms/1000,
                       self.last_id,0,source='bybit',window_seconds=(cross.end_ms-cross.start_ms)/1000,
                       start_price=str(cross.start_price),end_price=str(cross.end_price),source_generation=self.generation)
            try:
                self.events.put_nowait(sig)
                LOG.info('BYBIT_IMPULSE %s %s %.3f%% in %.3fs (%s -> %s) id=%s',
                         symbol,cross.side,float(cross.percent),sig.window_seconds,
                         sig.start_price,sig.end_price,sig.message_id)
            except queue.Full:
                self.dropped+=1
                if self.dropped%50==1: LOG.warning('BYBIT_SCANNER queue full; fresh signals discarded (%s)',self.dropped)

    def pop(self):
        try:return self.events.get_nowait()
        except queue.Empty:return None

    def start(self):
        if self.thread is None:
            self.thread=threading.Thread(target=self._run,daemon=True,name='bybit-universe')
            self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread:self.thread.join(timeout=5)

    def _worker(self,index,symbols,rotate):
        try:from websockets.sync.client import connect
        except ImportError:
            LOG.error("BYBIT_SCANNER unavailable: websockets dependency missing");self._down(index);return
        delay=1
        while not self.stop.is_set() and not rotate.is_set():
            self._down(index)
            try:
                shard=TickerShard(symbols,self.wall)
                with connect(PUBLIC_URL,open_timeout=8,close_timeout=1,ping_interval=20,ping_timeout=10,
                             max_size=2**20,max_queue=256) as ws:
                    # One subscription ACK per shard, within documented topic limits.
                    ws.send(json.dumps({'op':'subscribe','args':['tickers.'+s for s in sorted(symbols)]}))
                    started=last_rx=last_ping=self.mono();acked=False;seen=False
                    while not self.stop.is_set() and not rotate.is_set():
                        now=self.mono()
                        if now-last_rx>MAX_SHARD_SILENCE or (not seen and now-started>MAX_SHARD_SILENCE):
                            raise TimeoutError('no usable ticker snapshot')
                        if not acked and now-started>10:raise TimeoutError('subscription acknowledgement')
                        if now-last_ping>=20:
                            ws.send(json.dumps({'op':'ping'}));last_ping=now
                        try:raw=ws.recv(timeout=.25)
                        except TimeoutError:continue
                        try:m=json.loads(raw)
                        except (ValueError,TypeError):continue
                        if not isinstance(m,dict):continue
                        if m.get('op')=='subscribe':
                            if m.get('success') is not True:raise RuntimeError('subscription rejected')
                            acked=True
                        result=shard.ingest(m)
                        # Only fresh market messages (not pong/ack) prove feed liveness.
                        if isinstance(m.get('topic'),str) and m['topic'].startswith('tickers.'):
                            ts=m.get('ts')
                            if isinstance(ts,int) and not isinstance(ts,bool) and -MAX_FUTURE_MS<=self.wall()*1000-ts<=MAX_SOURCE_AGE_MS:
                                last_rx=self.mono()
                                seen=bool(shard.snapshots)
                        if acked and seen and self.mono()-last_rx<=MAX_SHARD_SILENCE:
                            # Preserve last genuine ticker timestamp, not pong time.
                            with self.lock:self.health[index]=last_rx
                            if now-started>30:delay=1
                            if result:self._publish(*result)
                LOG.info('BYBIT_SCANNER shard %s disconnected',index)
            except Exception as e:
                if not self.stop.is_set() and not rotate.is_set():
                    LOG.warning('BYBIT_SCANNER shard %s unavailable (%s), reconnect %ss',index,type(e).__name__,delay)
            finally:self._down(index)
            rotate.wait(delay);delay=min(delay*2,30)

    def _run(self):
        workers=[];rotate=threading.Event();next_refresh=0;dead_seen=False
        try:
            while not self.stop.is_set():
                dead=bool(workers) and any(not t.is_alive() for t in workers)
                if dead and not dead_seen:next_refresh=min(next_refresh,self.mono())
                dead_seen=dead
                if self.mono()>=next_refresh:
                    try:
                        universe=self.loader()
                        if universe!=self.universe or not workers or rotate.is_set() or not all(t.is_alive() for t in workers):
                            with self.lock:self.generation+=1;self.health={i:None for i in self.health}
                            rotate.set()
                            for t in workers:t.join(timeout=12)
                            # Never reuse shard indices while an old worker is alive.
                            if any(t.is_alive() for t in workers):
                                raise RuntimeError('previous scanner workers still closing')
                            rotate=threading.Event();ordered=sorted(universe)
                            chunks=[ordered[i:i+SHARD_SIZE] for i in range(0,len(ordered),SHARD_SIZE)]
                            with self.lock:
                                self.generation+=1;self.universe=set(universe);self.health={i:None for i in range(len(chunks))}
                            workers=[]
                            for i,part in enumerate(chunks):
                                w=threading.Thread(target=self._worker,args=(i,part,rotate),daemon=True,name=f'bybit-scan-{i}')
                                workers.append(w);w.start()
                            LOG.info('BYBIT_SCANNER %s USDT perpetual instruments in %s shards',len(universe),len(chunks))
                        next_refresh=self.mono()+UNIVERSE_REFRESH
                    except Exception as e:
                        LOG.warning('BYBIT_SCANNER universe refresh failed (%s); retry in 30s',type(e).__name__)
                        next_refresh=self.mono()+30
                self.stop.wait(.5)
        finally:
            rotate.set()
            for t in workers:t.join(timeout=2)
            with self.lock:self.generation+=1;self.health={}
