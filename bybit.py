"""Bybit V5 HTTP. DEMO or LIVE (mainnet) via BYBIT_MODE env."""
import hashlib,hmac,json,time,os,urllib.parse,urllib.request,urllib.error
from strategy import dec

DEMO_URL='https://api-demo.bybit.com'
LIVE_URL='https://api.bybit.com'

def bybit_base_url(mode=None):
    m=(mode or os.getenv('BYBIT_MODE','DEMO')).strip().upper()
    if m in ('LIVE','MAINNET','REAL','PROD','PRODUCTION'):
        return LIVE_URL,'LIVE'
    return DEMO_URL,'DEMO'

class ApiError(RuntimeError):
    def __init__(self,code,msg):
        self.code=code
        super().__init__(f'Bybit {code}: {str(msg)[:180]}')
class TransportError(RuntimeError):
    def __init__(self,kind,retryable=True):
        self.retryable=retryable
        super().__init__('Bybit transport/response error: '+kind)
class Bybit:
    def __init__(self,key,secret,quote_feed=None,mode=None):
        self.key=key;self.secret=secret.encode();self.quote_feed=quote_feed
        self.base_url,self.mode=bybit_base_url(mode)
        self.offset=0;self.blocked_until=0;self.blocked_retryable=True
    def call(self,path,params=None,post=False,allow=()):
        if time.monotonic()<self.blocked_until:
            raise TransportError('API backoff',self.blocked_retryable)
        params=params or {}
        payload=json.dumps(params,separators=(',',':'),ensure_ascii=False) if post else urllib.parse.urlencode(params)
        ts=str(int(time.time()*1000)+self.offset)
        window='5000'
        sig=hmac.new(self.secret,(ts+self.key+window+payload).encode(),hashlib.sha256).hexdigest()
        req=urllib.request.Request(self.base_url+path+('?' + payload if payload and not post else ''),
            data=payload.encode() if post else None, method='POST' if post else 'GET',
            headers={'Content-Type':'application/json','X-BAPI-API-KEY':self.key,
            'X-BAPI-TIMESTAMP':ts,'X-BAPI-RECV-WINDOW':window,'X-BAPI-SIGN':sig,'X-BAPI-SIGN-TYPE':'2'})
        # Never retry order-creating calls blindly. Reconcile by orderLinkId.
        try:
            with urllib.request.urlopen(req,timeout=7) as f: data=json.load(f)
        except urllib.error.HTTPError as e:
            # Honor Bybit frequency protection. A 403 may also be access
            # denial, so wait at least ten minutes and require manual review.
            if e.code in (403,429):
                self.blocked_until=time.monotonic()+(600 if e.code==403 else 30)
                self.blocked_retryable=e.code==429
            raise TransportError('HTTP '+str(e.code),retryable=e.code in (408,429,500,502,503,504)) from None
        except (OSError,ValueError) as e:
            raise TransportError(type(e).__name__) from None
        code=int(data.get('retCode',-1))
        if code!=0 and code not in allow:
            if code==10006:
                self.blocked_until=time.monotonic()+5;self.blocked_retryable=True
            raise ApiError(code,data.get('retMsg','unknown'))
        return data.get('result') or {}
    def pages(self,path,params):
        rows=[];cursor=None
        for _ in range(100):
            p=dict(params)
            if cursor:p['cursor']=cursor
            r=self.call(path,p)
            if not isinstance(r.get('list'),list):
                raise TransportError('missing or invalid list')
            rows.extend(r['list'])
            nxt=r.get('nextPageCursor')
            if not nxt:return rows
            if nxt==cursor:raise RuntimeError('Bybit pagination loop')
            cursor=nxt
        raise RuntimeError('Bybit pagination limit')
    def account(self):return self.call('/v5/account/info')
    def wallet(self):
        rows=self.call('/v5/account/wallet-balance',{'accountType':'UNIFIED','coin':'USDT'}).get('list',[])
        if not rows:raise RuntimeError('No unified account wallet')
        a=rows[0];coins=a.get('coin',[]);u=next((i for i in coins if i.get('coin')=='USDT'),{})
        raw=a.get('totalEquity')
        return {'equity':str(u.get('equity') or a.get('totalEquity') or 0),'account_equity':str(raw) if raw not in (None,'') else '', 'equity_verified':raw not in (None,''),'wallet':str(u.get('walletBalance') or 0),'available':a.get('totalAvailableBalance') or None}
    def positions(self):
        return [p for p in self.pages('/v5/position/list',{'category':'linear','settleCoin':'USDT','limit':200}) if dec(p.get('size'))>0]
    def orders(self):
        return self.pages('/v5/order/realtime',{'category':'linear','settleCoin':'USDT','openOnly':0,'limit':50})
    def lookup_order(self,symbol,selector,key,expected):
        par={'category':'linear','symbol':symbol,**selector}
        for path,query in [('/v5/order/realtime',par),('/v5/order/history',par),
                           ('/v5/order/history',{**par,'orderStatus':'Cancelled,Rejected,Deactivated'})]:
            # Bybit history excludes these unfilled terminal states by default.
            r=self.call(path,query).get('list')
            if not isinstance(r,list):raise TransportError('missing or invalid order list')
            row=next((o for o in r if o.get('symbol')==symbol and o.get(key)==expected),None)
            if row:return row
        return None
    def order(self,symbol,link):
        return self.lookup_order(symbol,{'orderLinkId':link},'orderLinkId',link)
    def order_by_id(self,symbol,oid):
        return self.lookup_order(symbol,{'orderId':oid},'orderId',oid)
    def instrument(self,s):
        a=self.call('/v5/market/instruments-info',{'category':'linear','symbol':s}).get('list',[])
        return a[0] if a else None
    def ticker(self,s):
        a=self.call('/v5/market/tickers',{'category':'linear','symbol':s}).get('list',[])
        if not a:raise ValueError('Нет котировки')
        return a[0]
    def orderbook(self,s,limit=50):
        """Public orderbook (no trading keys required for the path). Fail closed on errors."""
        import urllib.request, urllib.parse, json
        lim = max(1, min(int(limit or 50), 200))
        q = urllib.parse.urlencode({'category':'linear','symbol':s,'limit':str(lim)})
        # Prefer live public book for real depth; demo book can be sparse.
        base = LIVE_URL if self.mode == 'LIVE' else self.base_url
        req = urllib.request.Request(base+'/v5/market/orderbook?'+q, headers={'User-Agent':'ImpulsePublicOB/1.0'})
        try:
            with urllib.request.urlopen(req, timeout=3) as f:
                data = json.load(f)
        except Exception as e:
            raise TransportError('orderbook '+type(e).__name__, True) from e
        if not isinstance(data, dict) or data.get('retCode') not in (0, '0', None):
            raise ApiError(data.get('retCode') if isinstance(data, dict) else -1, data.get('retMsg','orderbook') if isinstance(data, dict) else 'orderbook')
        result = data.get('result') or {}
        return result
    def klines(self,s,interval='1',limit=20):
        # Public market klines; list is newest-first per Bybit V5.
        rows=self.call('/v5/market/kline',{'category':'linear','symbol':s,'interval':str(interval),'limit':str(limit)}).get('list')
        if not isinstance(rows,list):raise TransportError('missing kline list')
        return rows
    def public_ticker_universe(self):
        # Same documented market endpoint, independent background client.
        rows=self.call('/v5/market/tickers',{'category':'linear'}).get('list')
        if not isinstance(rows,list):raise TransportError('missing universe list')
        return rows
    def management_ticker(self,s):
        # Entry and final submission rechecks still use REST ticker.
        # Public WS is only a fresh read-only quote for the main manage pass.
        quote=self.quote_feed.get(s) if self.quote_feed else None
        if quote is not None:return quote
        return {**self.ticker(s),'_source':'REST'}
    def leverage(self,s):
        from strategy import LEVERAGE
        lev=str(int(LEVERAGE))
        self.call('/v5/position/set-leverage',{'category':'linear','symbol':s,'buyLeverage':lev,'sellLeverage':lev},True,allow=(110043,))
    def fee(self,s):
        try:
            r=self.call('/v5/account/fee-rate',{'category':'linear','symbol':s}).get('list',[])
            if r and r[0].get('makerFeeRate') not in ('',None):
                return dec(r[0]['makerFeeRate']),dec(r[0]['takerFeeRate']),True
        except (ApiError,RuntimeError):pass
        return dec('.0002'),dec('.00055'),False
    def create(self,s,side,qty,link,price=None,reduce=False):
        p={'category':'linear','symbol':s,'side':side,'qty':str(qty),'orderLinkId':link,
           'positionIdx':0,'reduceOnly':reduce,'orderType':'Market' if price is None else 'Limit'}
        p.update({'timeInForce':'IOC'} if price is None else
                 {'timeInForce':'PostOnly','price':str(price)})
        return self.call('/v5/order/create',p,True)
    def grid_limit(self,s,side,qty,link,price):
        return self.call("/v5/order/create",dict(category="linear",symbol=s,side=side,qty=qty,orderLinkId=link,positionIdx=0,reduceOnly=False,orderType="Limit",timeInForce="GTC",price=price),True)
    def protective_stop(self,s,side,qty,link,trigger):
        # Conditional market order, exchange-hosted; slippageTolerance is unsupported on conditional orders.
        # Both flags are required to protect against reversal if the TP races the stop.
        return self.call('/v5/order/create',{'category':'linear','symbol':s,'side':side,'qty':str(qty),
            'orderLinkId':link,'positionIdx':0,'reduceOnly':True,'closeOnTrigger':True,'orderType':'Market',
            'triggerPrice':str(trigger),'triggerDirection':2 if side=='Sell' else 1,'triggerBy':'LastPrice','timeInForce':'IOC'},True)
    def amend_stop(self,s,link,qty,trigger):
        # ACK alone is not evidence that the trigger changed.
        return self.call('/v5/order/amend',{'category':'linear','symbol':s,'orderLinkId':link,
            'qty':str(qty),'triggerPrice':str(trigger)},True)
    def market_exit(self,s,side,qty,link):
        # Protective reduce-only exit. Hybrid timer may retain a verified insurance order;
        # the engine reconciles the exact position, order identities and remainder.
        # No entry slippage limit here: a market exit may slip substantially.
        return self.call('/v5/order/create',{'category':'linear','symbol':s,'side':side,'qty':str(qty),
            'orderLinkId':link,'positionIdx':0,'reduceOnly':True,'closeOnTrigger':True,
            'orderType':'Market','timeInForce':'IOC'},True)
    def cancel(self,s,link):
        return self.call('/v5/order/cancel',{'category':'linear','symbol':s,'orderLinkId':link},True,allow=(110001,110008,110010))
    def amend(self,s,link,qty,price):
        return self.call('/v5/order/amend',{'category':'linear','symbol':s,'orderLinkId':link,'qty':str(qty),'price':str(price)},True,allow=(110001,110008,110010,110043))
    def executions(self,s,start,end):
        rows=[]
        a=max(0,int(start));end=int(end)
        while a<=end:
            z=min(end,a+7*86400000-1000)
            rows+=self.pages('/v5/execution/list',{'category':'linear','symbol':s,'startTime':a,'endTime':z,'limit':100})
            a=z+1
        return rows
    def executions_for_order(self,s,oid,start,end):
        rows=[];a=max(0,int(start));end=int(end)
        while a<=end:
            z=min(end,a+7*86400000-1000)
            rows+=self.pages('/v5/execution/list',{'category':'linear','orderId':oid,'startTime':a,'endTime':z,'limit':100})
            a=z+1
        return [r for r in rows if r.get('symbol')==s and r.get('orderId')==oid]
    def funding(self,start,end):
        rows=[];a=max(0,int(start));end=int(end)
        while a<=end:
            z=min(end,a+7*86400000-1000)
            rows+=self.pages('/v5/account/transaction-log',{'accountType':'UNIFIED','category':'linear','currency':'USDT','type':'SETTLEMENT','startTime':a,'endTime':z,'limit':50})
            a=z+1
        return rows
