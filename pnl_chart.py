"""Read-only, locally rendered chart of reconciled daily realized PnL.

No exchange calls, no external graph service, no changes to saved state.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_FLOOR, ROUND_CEILING
from pathlib import Path
from io import BytesIO
from math import isfinite
import time

ZERO = Decimal('0')
FONT_DIR = Path(__file__).with_name('fonts')

@dataclass(frozen=True)
class TradeRow:
    symbol: str
    side: str
    pnl: Decimal
    duration: float
    closed_at: float
    hard_stop: bool
    time_exit: bool

@dataclass(frozen=True)
class PnlSeries:
    dates: tuple
    daily: tuple
    counts: tuple
    undated: int
    invalid: int
    unreconciled: int
    best: tuple = ()
    worst: tuple = ()

    @property
    def cumulative(self):
        result=[ZERO]
        for p in self.daily:result.append(result[-1]+p)
        return tuple(result)

    @property
    def total(self):return sum(self.daily,ZERO)

    @property
    def count(self):return sum(self.counts)

def _trade_row(row):
    value=Decimal(str(row['pnl']))
    if not value.is_finite():raise ValueError('non-finite PnL')
    stamp=row.get('closed_at')
    if stamp is None:raise ValueError('no closed_at')
    stamp=float(stamp)
    if not isfinite(stamp):raise ValueError('non-finite timestamp')
    dur=float(row.get('duration') or 0)
    if not isfinite(dur) or dur<0:dur=0.
    return TradeRow(
        symbol=str(row.get('symbol') or '?'),
        side=str(row.get('side') or ''),
        pnl=value,
        duration=dur,
        closed_at=stamp,
        hard_stop=bool(row.get('hard_stop_exit')),
        time_exit=bool(row.get('time_exit')),
    )

def summarize(closed, zone, now=None, unreconciled=0, top_n=10):
    """30 Minsk calendar days, including today; no invented timestamps."""
    now=time.time() if now is None else now
    end=datetime.fromtimestamp(now,zone).date()
    start=end-timedelta(days=29)
    dates=tuple(start+timedelta(days=i) for i in range(30))
    daily=[ZERO]*30;counts=[0]*30
    undated=invalid=0
    ranked=[]
    for row in closed:
        try:
            value=Decimal(str(row['pnl']))
            if not value.is_finite():raise ValueError('non-finite PnL')
        except (KeyError,ValueError,TypeError,InvalidOperation):
            invalid+=1;continue
        if row.get('closed_at') is None:
            undated+=1;continue
        try:
            stamp=float(row['closed_at'])
            if not isfinite(stamp):raise ValueError('non-finite timestamp')
            day=datetime.fromtimestamp(stamp,zone).date()
        except (ValueError,TypeError,OverflowError,OSError):
            undated+=1;continue
        i=(day-start).days
        if 0<=i<30 and stamp<=now:
            daily[i]+=value;counts[i]+=1
            try:ranked.append(_trade_row(row))
            except (KeyError,ValueError,TypeError,InvalidOperation):pass
    ranked.sort(key=lambda t:t.pnl)
    losses=tuple(t for t in ranked if t.pnl<ZERO)
    wins=tuple(t for t in reversed(ranked) if t.pnl>ZERO)
    worst=losses[:top_n]
    best=wins[:top_n]
    return PnlSeries(dates,tuple(daily),tuple(counts),undated,invalid,unreconciled,best,worst)

def money(value, signed=True):
    value=ZERO if abs(value)<Decimal('.005') else value
    return format(value, '+,.2f' if signed else ',.2f').replace(',',' ')

def _dur(seconds):
    s=int(seconds)
    if s<60:return f'{s}с'
    if s<3600:return f'{s//60}м'
    if s<86400:return f'{s//3600}ч {(s%3600)//60}м'
    return f'{s//86400}д {(s%86400)//3600}ч'

def _exit_tag(t):
    if t.hard_stop:return 'SL'
    if t.time_exit:return 'TIME'
    if t.pnl>=ZERO:return 'TP'
    return 'EXIT'

def caption(series):
    period=f"{series.dates[0].strftime('%d.%m')}–{series.dates[-1].strftime('%d.%m.%Y')}"
    out=(f"📈 Чистый PnL закрытых сделок · {period} (Минск)\n"
         f"Итог: {money(series.total)} USDT · Закрыто: {series.count}\n"
         "30 календарных дней, сегодня неполный день. Открытые позиции не включены.")
    if not series.count:out+="\nЗа этот период нет сохранённых датированных сделок."
    if series.best:
        out+="\n\n🏆 Топ прибыльных:"
        for i,t in enumerate(series.best[:5],1):
            side='L' if t.side=='Buy' else 'S'
            out+=f"\n{i}. {t.symbol} {side} {money(t.pnl)} · {_dur(t.duration)}"
    if series.worst and any(t.pnl<ZERO for t in series.worst):
        out+="\n\n📉 Топ убыточных:"
        for i,t in enumerate([x for x in series.worst if x.pnl<ZERO][:5],1):
            side='L' if t.side=='Buy' else 'S'
            out+=f"\n{i}. {t.symbol} {side} {money(t.pnl)} · {_dur(t.duration)}"
    if series.undated:out+=f"\nЗаписей без даты: {series.undated} (не включены в график)."
    if series.invalid:out+=f"\nНекорректных записей: {series.invalid} (не включены)."
    if series.unreconciled:out+=f"\nЗакрытия без сверенного PnL: {series.unreconciled} (не включены)."
    out+="\nНажми на график, чтобы увеличить."
    return out[:1024]

def render(series):
    from PIL import Image, ImageDraw, ImageFont, ImageFilter
    W,H=1200,1680
    bg='#060E18';card='#0C1A28';card2='#0F2233';grid='#1E3446'
    text='#F2F7FA';muted='#8AA0B2';soft='#5C7388'
    green='#3DDBA0';red='#FF6B7A';cyan='#6EC8F0';gold='#F0C14A';line='#A8D4F0'
    im=Image.new('RGB',(W,H),bg);d=ImageDraw.Draw(im)

    def font(size,bold=False):
        name='DejaVuSans-Bold.ttf' if bold else 'DejaVuSans.ttf'
        path=FONT_DIR/name
        try:return ImageFont.truetype(str(path),size)
        except OSError:return ImageFont.load_default()

    def label(x,y,s,size=28,color=text,bold=False,anchor='la'):
        d.text((x,y),str(s),font=font(size,bold),fill=color,anchor=anchor)

    def box(coords,fill=card,r=24,outline=None,width=1):
        d.rounded_rectangle(coords,radius=r,fill=fill,outline=outline,width=width)

    def pill(x,y,w,h,fill,r=10):
        d.rounded_rectangle((x,y,x+w,y+h),radius=r,fill=fill)

    # —— Header ——
    label(52,32,'IMPULSE  /  DEMO',24,cyan,True)
    label(W-52,32,'30 ДНЕЙ  •  МИНСК',22,muted,True,'ra')
    label(52,78,'Чистая прибыль и убытки',40,text,True)
    label(52,132,'Накопленный PnL · топ сделок сессии',26,muted)
    period=f"{series.dates[0].strftime('%d.%m')} – {series.dates[-1].strftime('%d.%m.%Y')}"
    label(W-52,132,period,24,muted,False,'ra')

    # —— Summary cards ——
    box((44,178,580,320),card)
    box((620,178,1156,320),card)
    label(68,196,'ИТОГ ЗА ПЕРИОД',22,muted,True)
    total=money(series.total)
    tcol=green if series.total>0 else red if series.total<0 else text
    label(68,240,total,56 if len(total)<14 else 40,tcol,True)
    label(68,300,'USDT чистыми',22,soft)

    wins=sum(1 for t in series.best if t.pnl>ZERO)+sum(1 for t in series.worst if t.pnl>ZERO)
    # count wins from daily is weak; use best+worst ranked universe
    all_ranked=list(series.best)+list(series.worst)
    # de-dupe by identity of objects is fine within one summarize call
    seen=set();uniq=[]
    for t in list(series.best)+list(series.worst):
        key=(t.symbol,t.closed_at,str(t.pnl))
        if key in seen:continue
        seen.add(key);uniq.append(t)
    # Prefer counting from daily trade count vs wins from ranked window only
    label(644,196,'СДЕЛКИ',22,muted,True)
    label(644,240,str(series.count),56,text,True)
    label(644,300,f'{sum(c>0 for c in series.counts)} торговых дней',22,soft)

    # —— Equity curve ——
    box((44,348,1156,780),card)
    label(68,366,'Кривая накопленного PnL',26,text,True)
    left,right,top,bottom=110,1120,420,720
    values=series.cumulative
    lo,hi=min(values),max(values)
    pad=(hi-lo)*Decimal('.14') if hi!=lo else Decimal('1')
    lo-=pad;hi+=pad
    raw=(hi-lo)/4
    base=Decimal(10)**(raw.adjusted() if raw!=0 else 0)
    step=next(base*m for m in map(Decimal,('1','2','2.5','5','10')) if base*m>=raw)
    lo=(lo/step).to_integral_value(rounding=ROUND_FLOOR)*step
    hi=(hi/step).to_integral_value(rounding=ROUND_CEILING)*step
    if hi==lo:hi=lo+step

    def yy(v):
        return int(bottom-float((v-lo)/(hi-lo))*(bottom-top))
    def xx(i):
        return round(left+(right-left)*i/30)

    v=lo
    while v<=hi+step/10:
        y=yy(v)
        d.line((left,y,right,y),fill=grid,width=1)
        label(left-12,y,money(v,False),18,soft,False,'rm')
        v+=step

    zy=yy(ZERO)
    for x in range(left,right,16):
        d.line((x,zy,min(x+8,right),zy),fill=soft,width=1)

    # Area under curve (polygon)
    pts=[(xx(i),yy(values[i])) for i in range(31)]
    area=pts+[(xx(30),zy),(xx(0),zy)]
    fill_col='#0F3D32' if series.total>=0 else '#3A1820'
    try:d.polygon(area,fill=fill_col)
    except Exception:pass

    # Soft glow under main stroke
    for i in range(1,31):
        x1,y1=pts[i-1];x2,y2=pts[i]
        col=green if series.daily[i-1]>0 else red if series.daily[i-1]<0 else line
        d.line((x1,y1,x2,y2),fill=col,width=8)
    for i in range(1,31):
        x1,y1=pts[i-1];x2,y2=pts[i]
        col=green if series.daily[i-1]>0 else red if series.daily[i-1]<0 else line
        d.line((x1,y1,x2,y2),fill='#E8F6FF' if col==line else col,width=3)

    for i in range(31):
        if i==0 or series.counts[i-1]>0 or i==30:
            col=green if (i and series.daily[i-1]>0) else red if (i and series.daily[i-1]<0) else cyan
            r=6 if i not in (0,30) else 8
            d.ellipse((pts[i][0]-r,pts[i][1]-r,pts[i][0]+r,pts[i][1]+r),fill=col,outline=bg,width=2)

    for i in (1,5,10,15,20,25,30):
        label(xx(i),742,series.dates[i-1].strftime('%d.%m'),18,muted,False,'ma')

    # —— Daily bars ——
    box((44,804,1156,980),card)
    label(68,822,'PnL по дням',24,text,True)
    scale=max((abs(p) for p in series.daily),default=ZERO) or Decimal(1)
    mid=910
    d.line((left,mid,right,mid),fill=soft,width=1)
    bar_w=max(8,int((right-left)/30*0.55))
    for i,p in enumerate(series.daily,1):
        x=xx(i)
        height=int(float(abs(p)/scale)*42)
        if p:
            y1,y2=(mid-max(3,height),mid) if p>0 else (mid,mid+max(3,height))
            d.rounded_rectangle((x-bar_w//2,y1,x+bar_w//2,y2),radius=3,fill=green if p>0 else red)
        else:
            d.line((x-bar_w//2,mid,x+bar_w//2,mid),fill=soft,width=2)
    for i in (1,5,10,15,20,25,30):
        label(xx(i),952,series.dates[i-1].strftime('%d.%m'),16,muted,False,'ma')

    # —— Top 10 best / worst ——
    box((44,1004,590,1620),card)
    box((610,1004,1156,1620),card)
    label(68,1024,'🏆  10 лучших',26,gold,True)
    label(634,1024,'📉  10 худших',26,red,True)

    def draw_list(rows, x0, empty_msg, positive_side=True):
        y=1072
        if not rows:
            label(x0,y,empty_msg,22,soft)
            return
        for i,t in enumerate(rows,1):
            side='LONG' if t.side=='Buy' else 'SHORT'
            col=green if t.pnl>0 else red if t.pnl<0 else text
            tag=_exit_tag(t)
            tag_col=red if tag=='SL' else gold if tag=='TIME' else green if tag=='TP' else soft
            # rank + symbol
            label(x0,y,f'{i:2d}',20,soft,True)
            label(x0+36,y,t.symbol[:12],22,text,True)
            label(x0+220,y,side,18,muted)
            # pnl
            label(x0+320,y,money(t.pnl),22,col,True)
            # meta line
            when=datetime.fromtimestamp(t.closed_at).strftime('%d.%m %H:%M') if t.closed_at else '—'
            label(x0+36,y+28,f'{tag}  ·  {_dur(t.duration)}  ·  {when}',17,soft)
            # separator
            d.line((x0,y+54,x0+500,y+54),fill=grid,width=1)
            y+=56
            if y>1580:break

    draw_list(series.best,68,'Пока нет прибыльных сделок')
    draw_list(series.worst,634,'Пока нет убыточных сделок')

    foot='История сессии · Открытые позиции не включены · Нажми, чтобы увеличить'
    if not series.count:foot='Нет сохранённых датированных сделок за этот период'
    elif series.undated or series.invalid or series.unreconciled:foot='Неполные записи исключены — см. подпись к фото'
    label(52,1640,foot,20,soft)

    out=BytesIO();im.save(out,format='PNG',optimize=True)
    return out.getvalue()
