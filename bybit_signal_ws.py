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
from strategy import (
    Signal, allowed_crypto_perpetual,
    BYBIT_IMPULSE_WINDOW_SECONDS, BYBIT_IMPULSE_THRESHOLD_PCT, BYBIT_IMPULSE_MAX_PCT,
    BYBIT_IMPULSE_CONFIRM_SECONDS, BYBIT_IMPULSE_VOLUME_RATIO,
)

LOG = logging.getLogger('impulse')
INSTRUMENTS_URL = 'https://api.bybit.com/v5/market/instruments-info'
WINDOW_MS = BYBIT_IMPULSE_WINDOW_SECONDS * 1000
THRESHOLD = BYBIT_IMPULSE_THRESHOLD_PCT / 100
MAX_PCT = BYBIT_IMPULSE_MAX_PCT
CONFIRM_MS = int(BYBIT_IMPULSE_CONFIRM_SECONDS * 1000)
VOLUME_RATIO = BYBIT_IMPULSE_VOLUME_RATIO
MAX_SOURCE_AGE_MS = 2500
MAX_FUTURE_MS = 1000
MAX_SHARD_SILENCE = 20.0
SHARD_SIZE = 100
UNIVERSE_REFRESH = 900
MAX_POINTS_PER_SYMBOL = 1400

@dataclass(frozen=True)
class Crossing:
    side: str
    percent: Decimal
    start_ms: int
    start_price: Decimal
    end_ms: int
    end_price: Decimal

class RollingImpulse:
    """Extrema in WINDOW_MS; emit after CONFIRM_MS hold; volume filter via turnover EMA.

    1) First cross of THRESHOLD arms a pending signal (does not publish yet).
    2) For CONFIRM_MS the move must stay active; mild pullback allowed.
    3) On confirm: percent must be <= MAX_PCT and window turnover delta >= EMA.
    Rearm only after rolling change falls back below THRESHOLD.
    """
    def __init__(self):
        self.lows = deque()
        self.highs = deque()
        self.vol = deque()  # (ts, turnover24h)
        self.ticks = deque()  # ts of price updates in window
        self.last_ms = None
        self.last_price = None
        self.up_active = False
        self.down_active = False
        self.pending = None  # dict side/start_ms/start_price/armed_ms/peak
        self.vol_ema = None

    def _trim(self, ts):
        cutoff = ts - WINDOW_MS
        while self.lows and self.lows[0][0] < cutoff: self.lows.popleft()
        while self.highs and self.highs[0][0] < cutoff: self.highs.popleft()
        while self.vol and self.vol[0][0] < cutoff: self.vol.popleft()
        while self.ticks and self.ticks[0] < cutoff: self.ticks.popleft()

    def _window_vol(self):
        if len(self.vol) < 2: return None
        return self.vol[-1][1] - self.vol[0][1]

    def _volume_ok(self):
        wv = self._window_vol()
        if wv is None:
            # No turnover in feed: require enough ticker activity in the window.
            return len(self.ticks) >= 12
        if wv < 0: wv = Decimal(0)
        if self.vol_ema is None:
            self.vol_ema = wv
            return wv > 0 and len(self.ticks) >= 8
        # EMA of window turnover deltas; require at/above average ("with money").
        self.vol_ema = self.vol_ema * Decimal('0.9') + wv * Decimal('0.1')
        if self.vol_ema <= 0:
            return len(self.ticks) >= 12
        return wv >= self.vol_ema * VOLUME_RATIO

    def feed(self, ts, price, turnover=None):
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

        self._trim(ts)
        if turnover is not None:
            try:
                tv = Decimal(str(turnover))
                if tv.is_finite() and tv >= 0:
                    if not self.vol or self.vol[-1][0] != ts:
                        self.vol.append((ts, tv))
            except (InvalidOperation, TypeError, ValueError):
                pass
        self.ticks.append(ts)

        if not self.lows or not self.highs:
            self.up_active = self.down_active = False
            self.pending = None

        up = (price / self.lows[0][1] - 1) if self.lows else Decimal(0)
        down = (1 - price / self.highs[0][1]) if self.highs else Decimal(0)
        up_now, down_now = up >= THRESHOLD, down >= THRESHOLD

        result = None

        # Manage pending confirmation
        if self.pending is not None:
            side = self.pending['side']
            active = up_now if side == 'Buy' else down_now
            peak = self.pending['peak']
            if side == 'Buy':
                if price > peak: self.pending['peak'] = price
                # Fail if move dies or hard pullback >35% of threshold from peak
                pull = (self.pending['peak'] - price) / self.pending['peak'] if self.pending['peak'] else Decimal(0)
            else:
                if price < peak: self.pending['peak'] = price
                pull = (price - self.pending['peak']) / self.pending['peak'] if self.pending['peak'] else Decimal(0)
            if not active or pull > THRESHOLD * Decimal('0.5'):
                self.pending = None
            elif ts - self.pending['armed_ms'] >= CONFIRM_MS:
                pct = (up * 100) if side == 'Buy' else (down * 100)
                if pct <= MAX_PCT and self._volume_ok():
                    sp = self.pending['start_price']
                    st = self.pending['start_ms']
                    result = Crossing(side, pct, st, sp, ts, price)
                self.pending = None

        # Arm new pending only if none and direction freshly crossed
        if result is None and self.pending is None:
            candidates = []
            if up_now and not self.up_active and self.lows:
                old_t, old_p = self.lows[0]
                candidates.append(('Buy', old_t, old_p, up * 100))
            if down_now and not self.down_active and self.highs:
                old_t, old_p = self.highs[0]
                candidates.append(('Sell', old_t, old_p, down * 100))
            chosen = None
            if len(candidates) == 1:
                chosen = candidates[0]
            elif candidates:
                if self.last_price is not None and price != self.last_price:
                    wanted = 'Buy' if price > self.last_price else 'Sell'
                    chosen = next((c for c in candidates if c[0] == wanted), max(candidates, key=lambda c: c[3]))
                else:
                    chosen = max(candidates, key=lambda c: c[3])
            if chosen is not None and chosen[3] <= MAX_PCT:
                side, st, sp, _ = chosen
                self.pending = dict(side=side, start_ms=st, start_price=sp, armed_ms=ts, peak=price)

        self.up_active, self.down_active = up_now, down_now
        while self.lows and self.lows[-1][1] >= price: self.lows.pop()
        while self.highs and self.highs[-1][1] <= price: self.highs.pop()
        self.lows.append((ts, price)); self.highs.append((ts, price))
        self.last_ms, self.last_price = ts, price
        if self.lows and (ts - self.lows[0][0] > WINDOW_MS * 3):
            self.lows.clear(); self.highs.clear(); self.pending = None
            self.up_active = self.down_active = False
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
        turnover=data.get('turnover24h')
        if kind=='snapshot':self.snapshots.add(s)
        self.latest[s]=(ts,cs);self.prices[s]=price
        win=self.windows.setdefault(s,RollingImpulse())
        cross=win.feed(ts,price,turnover=turnover)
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
