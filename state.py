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
        if self.data['account']!=fingerprint:raise RuntimeError('Volume принадлежит другому ключу Bybit. Не удаляйте его при открытых позициях.')
        self.save()
    def save(self):
        raw=json.dumps(self.data,ensure_ascii=False,separators=(',',':'))
        with self.db:self.db.execute('INSERT INTO state VALUES (1,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data',(raw,))
    def close(self):
        self.db.close();self.lock.close()
