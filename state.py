import os,sqlite3,json,fcntl,hashlib
class Store:
    def __init__(self,directory,api_key):
        os.makedirs(directory,exist_ok=True)
        self.lock=open(os.path.join(directory,'worker.lock'),'a')
        try:fcntl.flock(self.lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise RuntimeError('Другой экземпляр уже использует Volume') from None
        self.db=sqlite3.connect(os.path.join(directory,'state.sqlite3'),check_same_thread=False)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.execute('CREATE TABLE IF NOT EXISTS state(id INTEGER PRIMARY KEY CHECK(id=1), data TEXT NOT NULL)')
        self.db.commit()
        row=self.db.execute('SELECT data FROM state WHERE id=1').fetchone()
        fingerprint=hashlib.sha256(api_key.encode()).hexdigest()[:24]
        self.data=json.loads(row[0]) if row else dict(account=fingerprint,enabled=False,trade={},closed=[],cooldown={},last_message=0,offset=None,signals=0,skipped=0,alerts=[])
        if self.data.get('account')!=fingerprint:
            open_trades=self.data.get('trade') or {}
            allow=os.getenv('ALLOW_ACCOUNT_REBIND','').strip() in ('1','true','TRUE','yes','YES')
            if open_trades and not allow:
                raise RuntimeError(
                    'Volume принадлежит другому ключу Bybit и в state есть открытые сделки. '
                    'Закройте их на старом (DEMO) счёте или поставьте ALLOW_ACCOUNT_REBIND=1 только если уверены.'
                )
            if not allow:
                raise RuntimeError(
                    'Volume принадлежит другому ключу Bybit (смена DEMO→LIVE или новый API key). '
                    'Если открытых позиций бота нет — добавьте ALLOW_ACCOUNT_REBIND=1, задеплойте, '
                    'затем переменную можно убрать. Не удаляйте Volume.'
                )
            # Intentional rebind DEMO→LIVE: clear live cycle state, keep closed/blacklist history.
            self.data['account']=fingerprint
            self.data['enabled']=False
            self.data['run_requested']=False
            self.data['btc_guard']={}
            self.data['trade']={}
            self.data['recovery']=None
            self.data['retry_pending']={}
            self.data['entry_quarantine']={}
            self.data['await_blacklist']=None
        self.save()
    def save(self):
        raw=json.dumps(self.data,ensure_ascii=False,separators=(',',':'))
        with self.db:self.db.execute('INSERT INTO state VALUES (1,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data',(raw,))
    def close(self):
        self.db.close();self.lock.close()
