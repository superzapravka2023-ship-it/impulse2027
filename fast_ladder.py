"""Read-only 100 ms quote observer; never calls authenticated API or writes state."""
import threading,time,logging
from dataclasses import dataclass
from decimal import InvalidOperation
from strategy import hybrid_lock,grid_lock,exit_net,V113_LEVELS,V124_LEVELS,V124_STEP,dec,ZERO
LOG=logging.getLogger('impulse')
import os
def _f(name,default):
    try:return float(os.environ.get(name,default))
    except ValueError:return float(default)
OBS_INTERVAL=.10
HINT_MAX_AGE=.25
MAX_FAST_QUOTE_AGE_MS=500
# Speed knobs (Railway variables). Lower = faster reaction, more REST calls.
# If Bybit returns rate-limit errors (retCode 10006/10018), raise these back.
FAST_SWEEP_INTERVAL=_f('FAST_SWEEP_INTERVAL','.25')
FULL_SWEEP_INTERVAL=_f('FULL_SWEEP_INTERVAL','.50')

@dataclass(frozen=True)
class Watch:
    symbol:str
    cycle:str
    side:str
    qty:str
    cash:str
    taker:str
    tick:str
    goal:str
    confirmed:str
    pending:bool=False
    grid_scale:str=""
    v124:bool=False
    quick_exit:bool=False

class FastLadder:
    def __init__(self,feed,mono=time.monotonic):
        self.feed=feed;self.mono=mono;self.lock=threading.Lock();self.stop=threading.Event()
        self.watch=();self.generation=0;self.hints={};self.thread=None
    def set_watch(self,watch):
        snapshot=tuple(watch)
        with self.lock:
            if snapshot!=self.watch:
                self.watch=snapshot;self.generation+=1;self.hints={}
    def scan(self):
        with self.lock:watch=self.watch;gen=self.generation
        hints={};now=self.mono()
        for w in watch:
            quote=self.feed.get(w.symbol)
            if not quote:continue
            try:
                if not 0<=int(quote.get('_quote_age_ms',999999))<=MAX_FAST_QUOTE_AGE_MS or not -250<=int(quote.get('_source_age_ms',999999))<=MAX_FAST_QUOTE_AGE_MS:continue
                if w.quick_exit:
                    touch=quote['bid1Price' if w.side=='Buy' else 'ask1Price']
                    if exit_net(w.qty,w.side,w.cash,touch,w.taker)<=ZERO:
                        hints[w.symbol]=(w.cycle,now,ZERO);continue
                if w.v124:
                    goal=grid_lock(w.qty,w.side,w.cash,w.taker,w.tick,quote['bid1Price'],quote['ask1Price'],quote['lastPrice'],'1',V124_LEVELS,V124_STEP)
                elif w.grid_scale:
                    goal=grid_lock(w.qty,w.side,w.cash,w.taker,w.tick,quote['bid1Price'],quote['ask1Price'],quote['lastPrice'],w.grid_scale)
                else:
                    goal=hybrid_lock(w.qty,w.side,w.cash,w.taker,w.tick,quote['bid1Price'],quote['ask1Price'],quote['lastPrice'],V113_LEVELS)
                if (goal>ZERO and goal>dec(w.confirmed) and goal>=dec(w.goal)) or w.pending:
                    hints[w.symbol]=(w.cycle,now,goal)
            except (ValueError,TypeError,KeyError,InvalidOperation):continue
        with self.lock:
            if gen==self.generation:self.hints=hints
    def get(self):
        now=self.mono()
        with self.lock:return {s:(cycle,goal) for s,(cycle,ts,goal) in self.hints.items() if 0<=now-ts<=HINT_MAX_AGE}
    def start(self):
        if self.thread is None:
            self.thread=threading.Thread(target=self.run,daemon=True,name='ladder-observer');self.thread.start()
    def run(self):
        LOG.info('FAST_LADDER observer_ms=100 targeted_REST_min_gap_ms=500 (public cache only)')
        while not self.stop.is_set():
            started=self.mono()
            try:self.scan()
            except Exception:
                with self.lock:self.hints={}
                LOG.exception('FAST_LADDER observer failed; ordinary REST protection continues')
                self.stop.wait(1)
            self.stop.wait(max(0,OBS_INTERVAL-(self.mono()-started)))
    def close(self):
        self.stop.set();self.set_watch(())
        if self.thread:self.thread.join(timeout=1)

class SweepClock:
    """Normal sweeps are independent of extra sweeps, no REST per quote."""
    def __init__(self):self.full_due=0.;self.fast_due=0.
    def due(self,now,priority):
        if now>=self.full_due:return 'full'
        if priority and now>=self.fast_due:return 'fast'
        return None
    def finished(self,kind,now,priority=False):
        if kind=='full':self.full_due=now+FULL_SWEEP_INTERVAL
        if kind=='fast' or priority:self.fast_due=now+FAST_SWEEP_INTERVAL
    def urgent(self,now):self.full_due=min(self.full_due,now)
    def failed(self,now):self.full_due=now+2;self.fast_due=now+2
