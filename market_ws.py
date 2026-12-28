"""Read-only public Bybit linear quote stream. No credentials or order operations.
All trading decisions and durable state remain in the single DEMO engine thread.
"""
import json,logging,re,threading,time
from decimal import Decimal,InvalidOperation

LOG=logging.getLogger('impulse')
PUBLIC_URL='wss://stream.bybit.com/v5/public/linear'
MAX_AGE=2.0
MAX_SOURCE_AGE_MS=2500
MAX_FUTURE_MS=1000
FIELDS=('bid1Price','ask1Price','lastPrice')
SYMBOL=re.compile(r'^[A-Z0-9]{2,32}USDT$')

class QuoteFeed:
    def __init__(self,monotonic=time.monotonic,wall=time.time):
        self._lock=threading.Lock()
        self._desired=set();self._subscribed=set();self._quotes={}
        self._connected=False;self._stop=threading.Event()
        self._mono=monotonic;self._wall=wall
        self._thread=None;self._last_error_log=-1e9
    def set_symbols(self,symbols):
        # Only own persisted USDT futures symbols are subscribed.
        desired={s for s in symbols if isinstance(s,str) and SYMBOL.fullmatch(s)}
        with self._lock:
            for s in self._desired-desired:self._quotes.pop(s,None)
            self._desired=desired
    def desired(self):
        with self._lock:return set(self._desired)
    def begin(self):
        with self._lock:
            self._quotes.clear();self._subscribed.clear();self._connected=True
    def end(self):
        with self._lock:
            self._connected=False;self._subscribed.clear();self._quotes.clear()
    def mark_subscribed(self,added=(),removed=()):
        with self._lock:
            for s in set(added)|set(removed):self._quotes.pop(s,None)
            self._subscribed.difference_update(removed);self._subscribed.update(added)
    def ingest(self,msg):
        # As documented by Bybit, deltas omit unchanged fields. A delta
        # must NEVER initialise a quote following connect or resubscribe.
        if not isinstance(msg,dict):return False
        kind=msg.get('type')
        topic=msg.get('topic','')
        if kind not in ('snapshot','delta') or not isinstance(topic,str) or not topic.startswith('tickers.'):return False
        sym=topic[8:];data=msg.get('data')
        if not isinstance(data,dict) or data.get('symbol',sym)!=sym:return False
        ts=msg.get('ts');cs=msg.get('cs')
        if isinstance(ts,bool) or isinstance(cs,bool) or not isinstance(ts,int) or not isinstance(cs,int):return False
        now=self._mono();age=self._wall()*1000-ts
        with self._lock:
            if not self._connected or sym not in self._desired or sym not in self._subscribed:return False
            old=self._quotes.get(sym)
            if old and (cs<old[2] or ts<old[1] or (cs==old[2] and ts==old[1])):return False
            if age>MAX_SOURCE_AGE_MS or age<-MAX_FUTURE_MS:
                # Keep no stale quote, and require a new complete snapshot or
                # complete fields on the next fresh snapshot after reconnect.
                self._quotes.pop(sym,None);return False
            if kind=='delta' and old is None:return False
            if kind=='delta' and old and now-old[0]>MAX_AGE:
                self._quotes.pop(sym,None);return False
            values={} if kind=='snapshot' else dict(old[3])
            for k in FIELDS:
                if k in data:values[k]=data[k]
            try:
                a,b,c=[Decimal(str(values[k])) for k in FIELDS]
                valid=all(x.is_finite() for x in (a,b,c)) and 0<a<=b and c>0
            except (KeyError,InvalidOperation,ValueError,TypeError):valid=False
            if not valid:
                self._quotes.pop(sym,None);return False
            self._quotes[sym]=(now,ts,cs,values)
            return True
    def get(self,symbol):
        with self._lock:
            row=self._quotes.get(symbol)
            if not self._connected or symbol not in self._desired or symbol not in self._subscribed or row is None:return None
            stamp,ts,cs,values=row
            age=self._mono()-stamp;source_age=self._wall()*1000-ts
            if not (0<=age<=MAX_AGE and -MAX_FUTURE_MS<=source_age<=MAX_SOURCE_AGE_MS):return None
            return {**values,'symbol':symbol,'_source':'WS','_quote_age_ms':int(age*1000),'_source_age_ms':int(source_age),'_ws_ts':ts}
    def status(self):
        with self._lock:
            connected=self._connected;wanted=list(self._desired)
        return 'WS '+('ожидает позиций' if not wanted else 'подключён' if connected else 'недоступен')+f' · свежих {sum(self.get(s) is not None for s in wanted)}/{len(wanted)} · REST резерв'
    def start(self):
        if self._thread is None:
            self._thread=threading.Thread(target=self.run,daemon=True,name='public-quotes')
            self._thread.start()
    def close(self):
        self._stop.set()
        if self._thread:self._thread.join(timeout=2)
        self.end()
    @staticmethod
    def _send(ws,op,symbols):
        if symbols:ws.send(json.dumps({'op':op,'args':['tickers.'+s for s in sorted(symbols)]}))
    def run(self):
        # Optional dependency import here: if unavailable, engine safely
        # continues on authenticated DEMO REST rather than failing startup.
        try:from websockets.sync.client import connect
        except ImportError:
            LOG.warning('MARKET_WS dependency unavailable; DEMO REST fallback')
            return
        delay=1
        while not self._stop.is_set():
            if not self.desired():
                self._stop.wait(.25);continue
            try:
                # Public ONLY. Never send DEMO keys to public mainnet URL.
                with connect(PUBLIC_URL,open_timeout=5,close_timeout=1,ping_interval=20,ping_timeout=10,max_size=262144,max_queue=64) as ws:
                    self.begin();LOG.info('MARKET_WS connected (public quotes only; all trade requests DEMO REST)')
                    sent=set();subscribed_at={};last_ping=self._mono();last_rx=last_ping;connected_at=last_ping
                    while not self._stop.is_set():
                        desired=self.desired()
                        added=desired-sent;removed=sent-desired
                        if removed:
                            self.mark_subscribed(removed=removed);self._send(ws,'unsubscribe',removed)
                            for sym in removed:subscribed_at.pop(sym,None)
                        if added:
                            self.mark_subscribed(added=added);self._send(ws,'subscribe',added)
                            subscribed_at.update({sym:self._mono() for sym in added})
                        sent=desired
                        now=self._mono()
                        # If just one symbol misses its fresh full snapshot,
                        # request a new subscription no more often than every
                        # 20 sec. Keep other valid subscriptions untouched.
                        stale={sym for sym in desired if now-subscribed_at.get(sym,now)>20 and self.get(sym) is None}
                        if stale and stale!=desired:
                            self.mark_subscribed(removed=stale);self._send(ws,'unsubscribe',stale)
                            self.mark_subscribed(added=stale);self._send(ws,'subscribe',stale)
                            subscribed_at.update({sym:now for sym in stale})
                        if now-last_ping>=20:ws.send(json.dumps({'op':'ping'}));last_ping=now
                        # Reconnect on a long silent or stalled stream. It
                        # cannot impede or alone pause the DEMO REST engine.
                        if now-last_rx>30:raise TimeoutError('no websocket messages')
                        if now-connected_at>30:delay=1
                        # A stale/malformed delta leaves a symbol without a
                        # snapshot. Reconnect if active symbols remain stale
                        # for a sustained interval; meanwhile REST is used.
                        if desired and now-connected_at>15 and all(self.get(s) is None for s in desired):
                            raise TimeoutError('no fresh complete quote')
                        try:raw=ws.recv(timeout=.20)
                        except TimeoutError:continue
                        last_rx=self._mono()
                        try:msg=json.loads(raw)
                        except (ValueError,TypeError):continue
                        if isinstance(msg,dict) and msg.get('success') is False and msg.get('op') in ('subscribe','unsubscribe'):
                            raise RuntimeError('subscription rejected')
                        self.ingest(msg)
            except Exception as e:
                if not self._stop.is_set() and self._mono()-self._last_error_log>=30:
                    LOG.warning('MARKET_WS unavailable (%s); DEMO REST fallback, reconnect in %ss',type(e).__name__,delay)
                    self._last_error_log=self._mono()
            finally:self.end()
            self._stop.wait(delay);delay=min(delay*2,30)
