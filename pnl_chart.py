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
class PnlSeries:
    dates: tuple
    daily: tuple
    counts: tuple
    undated: int
    invalid: int
    unreconciled: int

    @property
    def cumulative(self):
        result=[ZERO]
        for p in self.daily:result.append(result[-1]+p)
        return tuple(result)

    @property
    def total(self):return sum(self.daily,ZERO)

    @property
    def count(self):return sum(self.counts)

def summarize(closed, zone, now=None, unreconciled=0):
    """30 Minsk calendar days, including today; no invented timestamps."""
    now=time.time() if now is None else now
    end=datetime.fromtimestamp(now,zone).date()
    start=end-timedelta(days=29)
    dates=tuple(start+timedelta(days=i) for i in range(30))
    daily=[ZERO]*30;counts=[0]*30
    undated=invalid=0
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
    return PnlSeries(dates,tuple(daily),tuple(counts),undated,invalid,unreconciled)

def money(value, signed=True):
    # Only display rounded cents; retain full decimal precision in aggregation.
    value=ZERO if abs(value)<Decimal('.005') else value
    return format(value, '+,.2f' if signed else ',.2f').replace(',',' ')

def caption(series):
    period=f"{series.dates[0].strftime('%d.%m')}–{series.dates[-1].strftime('%d.%m.%Y')}"
    out=(f"📈 Чистый PnL закрытых сделок · {period} (Минск)\n"
         f"Итог: {money(series.total)} USDT · Закрыто: {series.count}\n"
         "30 календарных дней, сегодня неполный день. Открытые позиции не включены.")
    if not series.count:out+="\nЗа этот период нет сохранённых датированных сделок."
    if series.undated:out+=f"\nЗаписей без даты: {series.undated} (не включены в график)."
    if series.invalid:out+=f"\nНекорректных записей: {series.invalid} (не включены)."
    if series.unreconciled:out+=f"\nЗакрытия без сверенного PnL: {series.unreconciled} (не включены)."
    out+="\nНажми на график, чтобы увеличить."
    return out

def render(series):
    from PIL import Image, ImageDraw, ImageFont
    W,H=1200,1040
    bg='#071522';card='#102536';grid='#2B4354';text='#F2F7FA';muted='#9CB3C4'
    green='#49E2AA';red='#FF7784';cyan='#83D4F5';neutral='#94AEC1'
    im=Image.new('RGB',(W,H),bg);d=ImageDraw.Draw(im)
    def font(size,bold=False):
        return ImageFont.truetype(str(FONT_DIR/('DejaVuSans-Bold.ttf' if bold else 'DejaVuSans.ttf')),size)
    def label(x,y,s,size=28,color=text,bold=False,anchor='la'):
        # All labels drawn as plain text from trusted numerical data.
        d.text((x,y),str(s),font=font(size,bold),fill=color,anchor=anchor)
    def box(coords,fill=card,r=28,outline=None):
        d.rounded_rectangle(coords,radius=r,fill=fill,outline=outline,width=2)
    def dot(x,y,r,color):
        d.ellipse((x-r,y-r,x+r,y+r),fill=color,outline=bg,width=2)
    label(52,36,'IMPULSE  /  DEMO',26,cyan,True)
    label(W-52,36,'30 ДНЕЙ  •  МИНСК',25,muted,True,'ra')
    label(52,85,'Чистая прибыль и убытки',42,text,True)
    label(52,151,'Накопленный PnL закрытых сделок',30,muted)
    period=f"{series.dates[0].strftime('%d.%m')} – {series.dates[-1].strftime('%d.%m.%Y')}"
    label(W-52,155,period,26,muted,False,'ra')
    box((44,205,1156,366))
    label(72,224,'ИТОГ ЗА ПЕРИОД',25,muted,True)
    total=money(series.total)
    size=70 if len(total)<15 else 48
    label(72,271,total, size, green if series.total>0 else red if series.total<0 else text,True)
    label(652,225,'USDT',25,muted,True)
    label(652,272,f'{series.count} сделок',37,text,True)
    label(652,323,f'{sum(c>0 for c in series.counts)} торговых дней',23,muted)
    # True 30 daily points plus pre-period baseline at zero. We do not smooth,
    # therefore the line never overshoots a measured daily PnL.
    box((44,386,1156,774))
    left,right,top,bottom=198,1120,425,704
    values=series.cumulative
    lo,hi=min(values),max(values)
    pad=(hi-lo)*Decimal('.12') if hi!=lo else Decimal(1)
    lo-=pad;hi+=pad
    raw=(hi-lo)/4
    base=Decimal(10)**raw.adjusted()
    step=next(base*m for m in map(Decimal,('1','2','2.5','5','10')) if base*m>=raw)
    lo=(lo/step).to_integral_value(rounding=ROUND_FLOOR)*step
    hi=(hi/step).to_integral_value(rounding=ROUND_CEILING)*step
    def yy(v):return int(bottom-(v-lo)/(hi-lo)*(bottom-top))
    def xx(i):return round(left+(right-left)*i/30)
    v=lo
    while v<=hi:
        y=yy(v)
        d.line((left,y,right,y),fill=grid,width=2)
        label(left-14,y,money(v,False),22,muted,False,'rm')
        v+=step
    zy=yy(ZERO)
    for x in range(left,right,14):d.line((x,zy,min(x+7,right),zy),fill=neutral,width=2)
    # Gradient-free colored underlay, segment colors follow profit direction.
    for i in range(1,31):
        x1,x2=xx(i-1),xx(i);y1,y2=yy(values[i-1]),yy(values[i])
        col=green if series.daily[i-1]>0 else red if series.daily[i-1]<0 else neutral
        d.line((x1,y1,x2,y2),fill=col,width=6)
        dot(x2,y2,5,col)
    dot(xx(30),yy(values[-1]),10,green if series.total>0 else red if series.total<0 else neutral)
    for i in (1,5,10,15,20,25,30):
        label(xx(i),727,series.dates[i-1].strftime('%d.%m'),22,muted,False,'ma')
    box((44,794,1156,981))
    label(70,810,'Прибыль и убыток по дням',26,text,True)
    scale=max((abs(p) for p in series.daily),default=ZERO) or Decimal(1)
    mid=905
    d.line((left,mid,right,mid),fill=neutral,width=2)
    for i,p in enumerate(series.daily,1):
        x=xx(i);height=int(abs(p)/scale*48)
        if p:
            y1,y2=(mid-max(2,height),mid) if p>0 else (mid,mid+max(2,height))
            d.rounded_rectangle((x-9,y1,x+9,y2),radius=3,fill=green if p>0 else red)
        else:d.line((x-7,mid,x+7,mid),fill=neutral,width=2)
    for i in (1,5,10,15,20,25,30):
        label(xx(i),951,series.dates[i-1].strftime('%d.%m'),20,muted,False,'ma')
    foot='По сохранённой истории • Открытые позиции не включены'
    if not series.count:foot='Нет сохранённых датированных сделок за этот период'
    elif series.undated or series.invalid or series.unreconciled:foot='Неполные записи исключены — подробности в подписи'
    label(52,1001,foot,23,muted)
    out=BytesIO();im.save(out,format='PNG',optimize=True)
    return out.getvalue()
