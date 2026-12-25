"""Pure trading math, parser and signal rules. No network access."""
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from dataclasses import dataclass
import re, hashlib

D = Decimal
ZERO=D('0')
NOTIONAL=D('100')
TARGET=D('0.30')
LEVERAGE=5
MAX_POSITIONS=7
MAX_DOUBLE_POSITIONS=1
IMPULSE_RANGES={1:(D("3"),D("5")),2:(D("5"),D("7"))}
COOLDOWN_SECONDS=6*60
COOLDOWN_MINUTES=COOLDOWN_SECONDS//60
MAX_SPREAD=D(".0020")
MAX_SPREAD_LABEL=f"{MAX_SPREAD*100:.2f}".replace(".",",")+"%"
AVERAGE_MOVE=D('0.02')
SOURCE='Impulse_ITradingBot'
PATTERN=re.compile(r'([🟢🔴](?:[\s\ufe0f]*[🟢🔴])*)[\s\ufe0f]+([^\W_]+USDT)\s+(up|down)\s+to\s+([+-]?\d+(?:\.\d+)?)%',re.I)

def dec(v):
    return D(str(v)) if v not in ('',None) else ZERO

def fmt(v):
    return format(dec(v),'f')

def floor_step(v,step):
    v,step=dec(v),dec(step)
    if step<=0: raise ValueError('Invalid step')
    return (v/step).to_integral_value(rounding=ROUND_DOWN)*step

def ceil_step(v,step):
    v,step=dec(v),dec(step)
    if step<=0: raise ValueError('Invalid step')
    return (v/step).to_integral_value(rounding=ROUND_UP)*step

@dataclass(frozen=True)
class Signal:
    symbol:str
    side:str
    circles:int
    percent:Decimal
    epoch:float
    message_id:int
    index:int

def parse(text,epoch,message_id):
    out=[]
    for i,m in enumerate(PATTERN.finditer(text or '')):
        dots=[c for c in m[1] if c in '🟢🔴']
        direct=m[3].lower()
        if len(set(dots))!=1: continue
        side='Buy' if dots[0]=='🟢' else 'Sell'
        if (side=='Buy')!=(direct=='up'): continue
        out.append(Signal(m[2].upper(),side,len(dots),abs(dec(m[4])),epoch,message_id,i))
    return out

def impulse_valid(s):
    bounds=IMPULSE_RANGES.get(s.circles)
    return bounds is not None and bounds[0]<=s.percent<=bounds[1]

def signal_fresh(s,last,now,max_age=10):
    return (impulse_valid(s) and
            (last is None or s.epoch-last>=COOLDOWN_SECONDS) and
            -2<=now-s.epoch<=max_age)

def link_id(s):
    fingerprint=f'{s.message_id}:{s.index}:{s.symbol}'
    return 'im'+hashlib.sha256(fingerprint.encode()).hexdigest()[:22]

def qty_for(notional,price,step,minqty,minnotional,maxqty):
    q=floor_step(dec(notional)/dec(price),step)
    if q<dec(minqty) or q*dec(price)<dec(minnotional) or (dec(maxqty)>0 and q>dec(maxqty)):
        raise ValueError('Номинал не соответствует лимитам контракта')
    return q

def average_price(initial,side,tick):
    p=dec(initial)*(1-AVERAGE_MOVE if side=='Buy' else 1+AVERAGE_MOVE)
    return floor_step(p,tick) if side=='Buy' else ceil_step(p,tick)

def exit_price(qty,side,cash,fee,tick):
    # cash: sum of all executed signed cashflows incl. fees and funding so far.
    # Future sale receives q*p*(1-fee), buy pays q*p*(1+fee).
    q,fee,cash=dec(qty),dec(fee),dec(cash)
    if q<=0 or not ZERO<=fee<D('.01'): raise ValueError('Invalid exit inputs')
    if side=='Buy':
        return ceil_step((TARGET-cash)/(q*(1-fee)),tick)
    return floor_step((cash-TARGET)/(q*(1+fee)),tick)

def ledger(executions, funding=()):
    signed_qty=ZERO;cash=ZERO;fees=ZERO
    for e in executions:
        q=dec(e.get('execQty')); price=dec(e.get('execPrice')); fee=dec(e.get('execFee'))
        if q<=0 or price<=0: continue
        if e['side']=='Buy': signed_qty+=q;cash-=q*price
        elif e['side']=='Sell': signed_qty-=q;cash+=q*price
        else: raise ValueError('Unknown execution side')
        cash-=fee;fees+=fee
    f=sum((dec(x.get('funding')) for x in funding),ZERO)
    return signed_qty,cash+f,fees,f
