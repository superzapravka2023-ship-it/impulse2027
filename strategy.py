"""Pure trading math, parser and signal rules. No network access."""
from decimal import Decimal, ROUND_DOWN, ROUND_UP, InvalidOperation
from dataclasses import dataclass
import re, hashlib

D = Decimal
ZERO=D('0')
NOTIONAL=D('100') # legacy cycles
HYBRID_NOTIONAL=D('200')
V114_ADD_NOTIONAL=D('200')
V114_ADD_MOVE=D('.015')
HYBRID_LOSS_FLOOR=D('-20')
V115_LOSS_FLOOR=D('-2.40')
V116_LOSS_FLOOR=D('-1.00')
V117_LOSS_FLOOR=D('-1.20')
V118_LOSS_FLOOR=D('-6.00')
V119_LOSS_FLOOR=D('-1.30')
V120_LOSS_FLOOR=D('-2.50')
BYBIT_IMPULSE_WINDOW_SECONDS=25 # early impulse: short window to ride the move
BYBIT_IMPULSE_THRESHOLD_PCT=D('0.35') # fire on ≥0.35% (start of move, not after 0.7%)
# Entry is FADE: signal Buy→Sell, signal Sell→Buy (see engine.entry_side).
BYBIT_IMPULSE_MAX_PCT=D('0.85') # already >0.85% in window → late, skip
MAX_24H_MOVE_PCT=D('45') # |price24hPcnt| ≥ this → skip daily pump/dump
TREND_ALIGN_MINUTES=3  # mild 1m alignment (flat OK; only clear counter blocked)
TREND_ALIGN_MIN_MOVE_PCT=D('0')
BYBIT_IMPULSE_CONFIRM_SECONDS=2 # hold after threshold so it is not a one-tick spike
BYBIT_IMPULSE_VOLUME_RATIO=D('1.0') # window turnover delta ≥ EMA average
ORDERBOOK_LIMIT=50
ORDERBOOK_BAND_PCT=D('0.003')  # ±0.3% from mid for depth sum
ORDERBOOK_MIN_RATIO=D('1.15')  # bid/ask (long) or ask/bid (short)
V124_LOSS_FLOOR=D('-5.00') # legacy positions only
ACCOUNT_EQUITY_FLOOR=D('50')
QUICK_EXIT_NET_FLOOR=D('0')
V124_LOSS_FLOOR_LEGACY=D('-.75') # older open cycles
V124_LOSS_FLOOR_PREV=D('-1.00') # previous floors still valid for open cycles
V124_LOSS_FLOOR_TIGHT=D('-.35') # prior tight-stop experiment
V124_CAPACITY=7
# V12.4 profit ladder (absolute USDT net): +0.10 first, denser early steps, then +0.20
V124_LEVELS=tuple(map(D,('.10','.25','.40','.60','.80','1.00','1.20')))
V124_STEP=D('.20')
# After first rung (+0.10) is confirmed, loss floor is never below break-even net.
V124_BE_FLOOR=D('0')
# Burst limit for new V12.4 entries (wave control).
V124_ENTRY_BURST_WINDOW=60
V124_ENTRY_BURST_MAX=2
V124_BLACKLIST_SECONDS=6*3600  # 6h after hard stop-loss
BTC_GUARD_SYMBOL='BTCUSDT'
BTC_GUARD_WINDOW_MIN=15
BTC_GUARD_MOVE_PCT=D('1.5')  # |move| over window triggers pause
BTC_GUARD_CALM_PCT=D('0.6')  # below this → auto resume
BTC_GUARD_CHECK_SECONDS=30
GRID_LOSS_FLOOR=D('-50')
GRID122_SIZES=tuple(map(D,('50','75','125')))
GRID122_MOVES=tuple(map(D,('.015','.025')))
GRID122_LOSS_FLOOR=D('-10')
GRID122_CAPACITY=3
GRID123_SIZES=tuple(map(D,('100','200','300')))
GRID123_MOVES=GRID122_MOVES
GRID123_LOSS_FLOOR=D('-20')
GRID123_CAPACITY=3
GRID_LEVELS=tuple(map(D,('.30','.60','.80','.95','1','1.10','1.20','1.40')))
GRID_ADDS=((D('200'),D('.03')),(D('400'),D('.05')))
V117_DUPLICATE_SECONDS=3
V117_CIRCLES=(1,2,3)
HYBRID_GAP=D('.10')
HYBRID_CUSHION=D('.04')
HYBRID_LEVELS=tuple(map(D,('.60','.80','.95','1.00','1.10','1.20','1.40')))
HYBRID_STEP=D('.20')
V113_EARLY_FLOOR=D('.35')
V113_LEVELS=(V113_EARLY_FLOOR,)+HYBRID_LEVELS
MIN_TURNOVER_24H=D('750000') # USDT perpetual quote turnover at entry
TARGET=D('0.30')
LEVERAGE=10
MAX_POSITIONS=7
MAX_DOUBLE_POSITIONS=2
IMPULSE_RANGES={1:(D("3"),D("5")),2:(D("5"),D("7"))}
COOLDOWN_SECONDS=3*60
COOLDOWN_MINUTES=COOLDOWN_SECONDS//60
FINAL_TARGET=D('.80') # retained for V8/V9 cycles
V10_FINAL_TARGET=D('10.00')
RETRY_WINDOW_SECONDS=60
LOSS_FLOOR=D('-39') # legacy cycles, preserved across upgrades
PREVIOUS_LOSS_FLOOR=D('-8') # historical V10.4–10.6
NEW_LOSS_FLOOR=D('-50') # V10.7, including migrated owned cycles; modeled trigger
LOSS_BUDGET=D('-40')
LOCK_LEVELS=(D('.30'),D('.50')) # retained for V8/V9 cycles
NEW_UNCAPPED=True # only new V10.5 reservations
V10_LOCK_LEVELS=LOCK_LEVELS+(D('.80'),D('1.00'))+tuple(D(i)/2 for i in range(3,20))
ACTIVATION_GAP=D('.05') # V11.1
LEGACY_ACTIVATION_GAP=D('.10')
STOP_SLIP=D('.0005')
STOP_CUSHION=D('.02')
AVERAGE_MOVE=D('0.02')
SOURCE='Impulse_ITradingBot'
PATTERN=re.compile(r'([🟢🔴](?:[\s\ufe0f]*[🟢🔴])*)[\s\ufe0f]+([^\W_]+USDT)\s+(up|down)\s+to\s+([+-]?\d+(?:\.\d+)?)%',re.I)



def micro_trend_aligned(side, rows, minutes=None, min_move_pct=None):
    """Mild 1m trend check: allow flat, block only clear counter-move.

    rows: Bybit klines newest-first [start, open, high, low, close, ...].
    Long: close_now >= close_N_min_ago * (1 - eps) roughly via min_move_pct<=0.
    Short: mirror. Returns (ok, detail).
    """
    minutes = TREND_ALIGN_MINUTES if minutes is None else int(minutes)
    min_move = TREND_ALIGN_MIN_MOVE_PCT if min_move_pct is None else dec(min_move_pct)
    if not isinstance(rows, list) or len(rows) <= minutes:
        return True, 'klines_short'  # fail-open if not enough bars
    try:
        # index 0 ≈ current/newest; index minutes ≈ N minutes ago
        now = dec(rows[0][4])
        ref = dec(rows[minutes][4])
    except (IndexError, TypeError, ValueError, InvalidOperation):
        return True, 'klines_bad'
    if now <= ZERO or ref <= ZERO:
        return True, 'klines_zero'
    chg = (now / ref - 1) * D('100')
    if side == 'Buy':
        # Block only if window is clearly down beyond min_move (default 0 → any drop blocks)
        ok = chg >= -min_move if min_move > ZERO else chg >= ZERO
        return ok, f'1m×{minutes} {chg:+.3f}%'
    if side == 'Sell':
        ok = chg <= min_move if min_move > ZERO else chg <= ZERO
        return ok, f'1m×{minutes} {chg:+.3f}%'
    return True, 'side'

def orderbook_supports(side, bids, asks, band_pct=None, min_ratio=None):
    """True if near-mid depth leans with the impulse side.

    side: 'Buy' (long) or 'Sell' (short).
    bids/asks: sequences of [price, size] from Bybit orderbook (best first).
    Long needs bid_depth/ask_depth >= min_ratio within ±band of mid.
    Short needs the inverse. Empty/invalid book → False (fail closed).
    """
    band = ORDERBOOK_BAND_PCT if band_pct is None else dec(band_pct)
    ratio_need = ORDERBOOK_MIN_RATIO if min_ratio is None else dec(min_ratio)
    try:
        b0 = dec(bids[0][0]); a0 = dec(asks[0][0])
    except (IndexError, TypeError, ValueError, KeyError):
        return False, 'empty', ZERO, ZERO
    if b0 <= ZERO or a0 <= ZERO or a0 < b0:
        return False, 'cross/empty', ZERO, ZERO
    mid = (b0 + a0) / 2
    lo = mid * (1 - band)
    hi = mid * (1 + band)
    bid_sz = ZERO
    ask_sz = ZERO
    for row in bids or []:
        try:
            p, q = dec(row[0]), dec(row[1])
        except (TypeError, ValueError, IndexError, KeyError):
            continue
        if p < lo:
            break
        if p <= mid * (1 + band):  # still near
            bid_sz += q
    for row in asks or []:
        try:
            p, q = dec(row[0]), dec(row[1])
        except (TypeError, ValueError, IndexError, KeyError):
            continue
        if p > hi:
            break
        if p >= mid * (1 - band):
            ask_sz += q
    if bid_sz <= ZERO and ask_sz <= ZERO:
        return False, 'zero_depth', bid_sz, ask_sz
    if side == 'Buy':
        if ask_sz <= ZERO:
            return True, 'ask_empty', bid_sz, ask_sz
        r = bid_sz / ask_sz
        return (r >= ratio_need), f'bid/ask={r:.2f}', bid_sz, ask_sz
    if side == 'Sell':
        if bid_sz <= ZERO:
            return True, 'bid_empty', bid_sz, ask_sz
        r = ask_sz / bid_sz
        return (r >= ratio_need), f'ask/bid={r:.2f}', bid_sz, ask_sz
    return False, 'side', bid_sz, ask_sz

def allowed_crypto_perpetual(row):
    """Require authoritative ordinary crypto classification for new entries.
    Missing/malformed symbolType is not proof of Main Board status.
    """
    return (isinstance(row,dict) and row.get('status')=='Trading'
            and row.get('contractType')=='LinearPerpetual'
            and row.get('settleCoin')=='USDT'
            and row.get('symbolType')==''
            and not row.get('isPreListing')
            and str(row.get('innovation','0'))!='1')

def dec(v):
    return D(str(v)) if v not in ('',None) else ZERO

def cycle_loss_floor(trade):
    # Validate historical values before migration and the current persisted floor.
    floor=dec(trade.get('loss_floor',LOSS_FLOOR))
    if trade.get("fixed_v124") is True:
        if trade.get("fixed_v115") is not True or any(trade.get(k) for k in ("fixed_v116","fixed_v117","fixed_v118","fixed_v119","fixed_v120","grid_v121","grid_v122","grid_v123","timer_only","avg_link")) or (floor!=ZERO if trade.get("quick_zero_v124") is True else floor not in (V124_LOSS_FLOOR,V124_LOSS_FLOOR_PREV,V124_LOSS_FLOOR_LEGACY,V124_LOSS_FLOOR_TIGHT)):raise ValueError("Некорректный стоп V12.4")
        return floor
    if trade.get("grid_v123") is True:
        if trade.get("grid_v121") is not True or trade.get("grid_v122") or trade.get("fixed_v115") is not True or floor!=GRID123_LOSS_FLOOR or any(trade.get(k) for k in ("fixed_v116","fixed_v117","fixed_v118","fixed_v119","fixed_v120")):raise ValueError("Некорректная сетка V12.3")
        return floor
    if trade.get("grid_v122") is True:
        if trade.get("grid_v121") is not True or trade.get("fixed_v115") is not True or floor!=GRID122_LOSS_FLOOR or any(trade.get(k) for k in ("fixed_v116","fixed_v117","fixed_v118","fixed_v119","fixed_v120")):raise ValueError("Некорректная сетка V12.2")
        return floor
    if trade.get("grid_v121") is True:
        if trade.get("fixed_v115") is not True or floor!=GRID_LOSS_FLOOR or any(trade.get(k) for k in ("fixed_v116","fixed_v117","fixed_v118","fixed_v119","fixed_v120")):raise ValueError("Некорректная сетка V12.1")
        return floor
    if trade.get("fixed_v120") is True:
        if trade.get("fixed_v115") is not True or any(trade.get(k) for k in ("fixed_v116","fixed_v117","fixed_v118","fixed_v119")) or floor!=V120_LOSS_FLOOR:raise ValueError("Некорректный стоп V12.0")
        return floor
    if trade.get("fixed_v119") is True:
        if trade.get("fixed_v115") is not True or any(trade.get(k) for k in ("fixed_v116","fixed_v117","fixed_v118")) or floor!=V119_LOSS_FLOOR:raise ValueError("Некорректный стоп V11.9")
        return floor
    if trade.get("fixed_v118") is True:
        if trade.get("fixed_v115") is not True or trade.get("fixed_v116") or trade.get("fixed_v117") or floor!=V118_LOSS_FLOOR:raise ValueError("Некорректный стоп V11.8")
        return floor
    if trade.get("fixed_v117") is True:
        if trade.get("fixed_v115") is not True or trade.get("fixed_v116") or floor!=V117_LOSS_FLOOR:raise ValueError("Некорректный стоп V11.7")
        return floor
    if trade.get("fixed_v116") is True:
        if trade.get("fixed_v115") is not True or floor!=V116_LOSS_FLOOR:raise ValueError("Некорректный стоп V11.6")
        return floor
    if trade.get("fixed_v115") is True:
        if floor!=V115_LOSS_FLOOR:raise ValueError("Некорректный стоп V11.5")
        return floor
    if floor not in (LOSS_FLOOR,PREVIOUS_LOSS_FLOOR,NEW_LOSS_FLOOR,HYBRID_LOSS_FLOOR):
        raise ValueError('Некорректный сохранённый стоп цикла')
    return floor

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
    source:str="telegram"
    window_seconds:float=0.0
    start_price:str=""
    end_price:str=""
    source_generation:int=0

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

def average_price(initial,side,tick,move=AVERAGE_MOVE):
    p=dec(initial)*(1-dec(move) if side=='Buy' else 1+dec(move))
    return floor_step(p,tick) if side=='Buy' else ceil_step(p,tick)

def exit_price(qty,side,cash,fee,tick,target=TARGET):
    # cash: sum of all executed signed cashflows incl. fees and funding so far.
    # Future sale receives q*p*(1-fee), buy pays q*p*(1+fee).
    q,fee,cash=dec(qty),dec(fee),dec(cash)
    if q<=0 or not ZERO<=fee<D('.01'): raise ValueError('Invalid exit inputs')
    if side=='Buy':
        return ceil_step((dec(target)-cash)/(q*(1-fee)),tick)
    return floor_step((cash-dec(target))/(q*(1+fee)),tick)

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

def exit_net(qty,side,cash,price,fee):
    q,c,p,f=map(dec,(qty,cash,price,fee))
    return c+q*p*(1-f) if side=='Buy' else c-q*p*(1+f)

def protection_price(qty,side,cash,taker,tick,floor):
    # Trigger compensates estimated taker fee and adverse 0.05% market execution.
    # Rounding is toward more protection, never toward less.
    q,c,f,k,g=map(dec,(qty,cash,taker,tick,floor))
    if q<=0 or k<=0 or f<ZERO or f>=D('.01'):raise ValueError('Invalid protection inputs')
    if side=='Buy':return ceil_step((g-c)/(q*(1-f)*(1-STOP_SLIP)),k)
    return floor_step((c-g)/(q*(1+f)*(1+STOP_SLIP)),k)

def eligible_lock(qty,side,cash,taker,tick,bid,ask,last,levels=LOCK_LEVELS,activation_gap=ACTIVATION_GAP,cushion=STOP_CUSHION):
    # Activation uses the immediately executable side, not theoretical mid/mark.
    # A stop must also sit strictly behind last traded price and have a cohort-specific
    # cushion beyond the modeled fill at the stop.
    q,c,f,k,b,a,l=map(dec,(qty,cash,taker,tick,bid,ask,last))
    if not (q>0 and b>0 and a>=b and l>0):return ZERO
    touch=b if side=='Buy' else a
    net=exit_net(q,side,c,touch,f)
    est=exit_net(q,side,c,touch*(1-STOP_SLIP if side=='Buy' else 1+STOP_SLIP),f)
    for floor in reversed(levels):
        trigger=protection_price(q,side,c,f,k,floor)
        valid=(trigger+k<=l and trigger+k<=b) if side=='Buy' else (trigger-k>=l and trigger-k>=a)
        if trigger>0 and valid and net>=floor+dec(activation_gap) and est>=floor+dec(cushion):return floor
    return ZERO

def uncapped_lock(qty,side,cash,taker,tick,bid,ask,last,activation_gap=ACTIVATION_GAP):
    """Largest feasible discrete positive floor, without a finite ladder.
    Use executable quote, fees, slippage cushion and exchange tick constraints.
    The continuous upper bound avoids scanning thousands of half-dollar levels.
    """
    q,c,f,k,b,a,l=map(dec,(qty,cash,taker,tick,bid,ask,last))
    if not (q>0 and k>0 and b>0 and a>=b and l>0):return ZERO
    touch=b if side=='Buy' else a
    slip=1-STOP_SLIP if side=='Buy' else 1+STOP_SLIP
    boundary=floor_step(min(b,l)-k,k) if side=='Buy' else ceil_step(max(a,l)+k,k)
    if boundary<=0:return ZERO
    cap=min(exit_net(q,side,c,touch,f)-dec(activation_gap),
            exit_net(q,side,c,touch*slip,f)-STOP_CUSHION,
            exit_net(q,side,c,boundary*slip,f))
    if cap>=D('1'):
        candidate=floor_step(cap,D('.50'))
        if eligible_lock(q,side,c,f,k,b,a,l,(candidate,),activation_gap)==candidate:return candidate
        # At exact decimal/rounding boundaries the adjacent lower step is safe
        # only if independently verified. Never invent a protection level.
        if candidate>D('1'):
            candidate-=D('.50')
            if eligible_lock(q,side,c,f,k,b,a,l,(candidate,),activation_gap)==candidate:return candidate
    return eligible_lock(q,side,c,f,k,b,a,l,(D('.30'),D('.50'),D('.80'),D('1.00')),activation_gap)


def hybrid_lock(qty,side,cash,taker,tick,bid,ask,last,levels=HYBRID_LEVELS):
    """Hybrid net floors by persisted cohort, then unlimited $0.20 increments."""
    q,c,f,k,b,a,l=map(dec,(qty,cash,taker,tick,bid,ask,last))
    if not (q>0 and k>0 and b>0 and a>=b and l>0):return ZERO
    touch=b if side=='Buy' else a
    slip=1-STOP_SLIP if side=='Buy' else 1+STOP_SLIP
    boundary=floor_step(min(b,l)-k,k) if side=='Buy' else ceil_step(max(a,l)+k,k)
    if boundary<=0:return ZERO
    cap=min(exit_net(q,side,c,touch,f)-HYBRID_GAP,
            exit_net(q,side,c,touch*slip,f)-HYBRID_CUSHION,
            exit_net(q,side,c,boundary*slip,f))
    if cap>=levels[-1]:
        candidate=levels[-1]+floor_step(cap-levels[-1],HYBRID_STEP)
        if eligible_lock(q,side,c,f,k,b,a,l,(candidate,),HYBRID_GAP,HYBRID_CUSHION)==candidate:return candidate
        if candidate>levels[-1]:
            candidate-=HYBRID_STEP
            if eligible_lock(q,side,c,f,k,b,a,l,(candidate,),HYBRID_GAP,HYBRID_CUSHION)==candidate:return candidate
    return eligible_lock(q,side,c,f,k,b,a,l,levels,HYBRID_GAP,HYBRID_CUSHION)

def grid_lock(qty,side,cash,taker,tick,bid,ask,last,scale,base_levels=None,step=None):
    # Scale protection from executed nominal, not intended order amounts.
    # base_levels/step override GRID_LEVELS for dedicated cohorts (V12.4).
    q,c,f,k,b,a,l,z=map(dec,(qty,cash,taker,tick,bid,ask,last,scale))
    if not (q>0 and z>0 and k>0 and 0<b<=a and l>0):return ZERO
    src=base_levels if base_levels is not None else GRID_LEVELS
    step_unit=dec(step) if step is not None else D('.20')
    levels=tuple(x*z for x in src);gap=D('.05')*z;cushion=D('.04')*z;step=step_unit*z
    touch=b if side=='Buy' else a;slip=1-STOP_SLIP if side=='Buy' else 1+STOP_SLIP
    boundary=floor_step(min(b,l)-k,k) if side=='Buy' else ceil_step(max(a,l)+k,k)
    if boundary<=0:return ZERO
    cap=min(exit_net(q,side,c,touch,f)-gap,exit_net(q,side,c,touch*slip,f)-cushion,exit_net(q,side,c,boundary*slip,f))
    if cap>=levels[-1]:
        candidate=levels[-1]+floor_step(cap-levels[-1],step)
        for x in (candidate,candidate-step):
            if x>=levels[-1] and eligible_lock(q,side,c,f,k,b,a,l,(x,),gap,cushion)==x:return x
    return eligible_lock(q,side,c,f,k,b,a,l,levels,gap,cushion)

def grid_policy(trade):
    # Cohort parameters are immutable across upgrades; old V12.1 untouched.
    if trade.get('grid_v123'):return GRID123_SIZES,GRID123_MOVES
    if trade.get('grid_v122'):return GRID122_SIZES,GRID122_MOVES
    return (D(100),GRID_ADDS[0][0],GRID_ADDS[1][0]),(GRID_ADDS[0][1],GRID_ADDS[1][1])
