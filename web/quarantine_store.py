"""Durable quarantine lifecycle store (runtime_db SQLite/MySQL)."""
import json, os, sqlite3, threading, time
import runtime_db

T = runtime_db.table('quarantine')
J = runtime_db.table('quarantine_steps')
_init = threading.Lock()
_ready = False


def _sqlite():
    import siteconf
    return sqlite3.connect(siteconf.path('runtime.sqlite3'), timeout=15,
                           isolation_level=None, check_same_thread=False)


def init():
    global _ready
    with _init:
        if _ready: return
        if runtime_db.backend('quarantine') == 'sqlite':
            cn = _sqlite()
            try:
                cn.executescript('''CREATE TABLE IF NOT EXISTS %s(
 id TEXT PRIMARY KEY, idem TEXT UNIQUE NOT NULL, group_name TEXT NOT NULL,
 generation INTEGER NOT NULL, status TEXT NOT NULL, target_json TEXT NOT NULL,
 original_json TEXT NOT NULL, error TEXT, lease_until REAL NOT NULL DEFAULT 0,
 updated REAL NOT NULL); CREATE INDEX IF NOT EXISTS q_group ON %s(group_name,status);
 CREATE TABLE IF NOT EXISTS %s(id TEXT, seq INTEGER, step TEXT, detail TEXT,
 ts REAL, PRIMARY KEY(id,seq));''' % (T,T,J))
            finally: cn.close()
        else:
            runtime_db.execute_ddl('quarantine', [
                '''CREATE TABLE IF NOT EXISTS %s(id VARCHAR(64) PRIMARY KEY,
 idem VARCHAR(128) UNIQUE NOT NULL, group_name VARCHAR(128) NOT NULL,
 generation INT NOT NULL, status VARCHAR(24) NOT NULL, target_json LONGTEXT NOT NULL,
 original_json LONGTEXT NOT NULL, error TEXT, lease_until DOUBLE NOT NULL DEFAULT 0,
 updated DOUBLE NOT NULL, INDEX q_group(group_name,status)) ENGINE=InnoDB''' % T,
                '''CREATE TABLE IF NOT EXISTS %s(id VARCHAR(64), seq INT, step VARCHAR(64),
 detail TEXT, ts DOUBLE, PRIMARY KEY(id,seq)) ENGINE=InnoDB''' % J])
        _ready = True


def _row(r):
    if not r: return None
    d = dict(r)
    d['target'] = json.loads(d.pop('target_json')); d['original'] = json.loads(d.pop('original_json'))
    return d


def _one(sql, args=()):
    init()
    if runtime_db.backend('quarantine') == 'sqlite':
        cn = _sqlite(); cn.row_factory = sqlite3.Row
        try: return cn.execute(sql, args).fetchone()
        finally: cn.close()
    with runtime_db.connect('quarantine') as cn, cn.cursor() as cur:
        cur.execute(runtime_db.params(sql), args); return cur.fetchone()


def _exec(sql, args=()):
    init()
    if runtime_db.backend('quarantine') == 'sqlite':
        cn = _sqlite()
        try: return cn.execute(sql, args).rowcount
        finally: cn.close()
    with runtime_db.connect('quarantine') as cn, cn.cursor() as cur:
        cur.execute(runtime_db.params(sql), args); return cur.rowcount


def get(qid): return _row(_one('SELECT * FROM %s WHERE id=?' % T, (qid,)))


def by_idem(key):
    r = _one('SELECT * FROM %s WHERE idem=?' % T, (key,))
    return _row(r) if r else None


def insert(row):
    return _exec('INSERT INTO %s(id,idem,group_name,generation,status,target_json,original_json,error,lease_until,updated) VALUES(?,?,?,?,?,?,?,?,?,?)' % T,
      (row['id'],row['idem'],row['group_name'],row['generation'],row['status'],json.dumps(row['target']),json.dumps(row['original']),row.get('error'),0,time.time()))


def update(qid, **fields):
    allowed = {'status','error','lease_until','generation','target','original','idem'}
    sets=[]; args=[]
    for k,v in fields.items():
        if k not in allowed: raise ValueError(k)
        sets.append(k+'_json=?' if k in ('target','original') else k+'=?')
        args.append(json.dumps(v) if k in ('target','original') else v)
    sets.append('updated=?'); args.append(time.time()); args.append(qid)
    return _exec('UPDATE %s SET %s WHERE id=?' % (T,','.join(sets)), args)


def journal(qid, step, detail=''):
    maxrow = _one('SELECT COALESCE(MAX(seq),0)+1 AS n FROM %s WHERE id=?' % J,(qid,))
    n = int(maxrow['n'])
    _exec('INSERT INTO %s(id,seq,step,detail,ts) VALUES(?,?,?,?,?)' % J,
          (qid,n,step,str(detail),time.time()))


def steps(qid):
    rows=[]
    init()
    if runtime_db.backend('quarantine') == 'sqlite':
        cn=_sqlite(); cn.row_factory=sqlite3.Row
        try: rows=cn.execute('SELECT step,detail,ts FROM %s WHERE id=? ORDER BY seq'%J,(qid,)).fetchall()
        finally: cn.close()
    else:
        with runtime_db.connect('quarantine') as cn, cn.cursor() as cur:
            cur.execute(runtime_db.params('SELECT step,detail,ts FROM %s WHERE id=? ORDER BY seq'%J),(qid,)); rows=cur.fetchall()
    return [dict(r) for r in rows]


def claim(qid, owner, seconds=90):
    now=time.time()
    n=_exec('UPDATE %s SET lease_until=? WHERE id=? AND lease_until<? AND status NOT IN ("active","released","failed")'%(T,), (now+seconds,qid,now))
    return n == 1


def renew(qid, owner, seconds=90):
    return _exec('UPDATE %s SET lease_until=? WHERE id=? AND lease_until>?'%T,
                 (time.time()+seconds,qid,time.time())) == 1


def release_lease(qid): return _exec('UPDATE %s SET lease_until=0 WHERE id=?'%T,(qid,))


def active(name):
    rows=[]
    init()
    if runtime_db.backend('quarantine') == 'sqlite':
        cn=_sqlite(); cn.row_factory=sqlite3.Row
        try: rows=cn.execute('SELECT * FROM %s WHERE group_name=? AND status NOT IN ("released","failed") ORDER BY generation DESC'%T,(name,)).fetchall()
        finally: cn.close()
    else:
        with runtime_db.connect('quarantine') as cn, cn.cursor() as cur:
            cur.execute(runtime_db.params('SELECT * FROM %s WHERE group_name=? AND status NOT IN ("released","failed") ORDER BY generation DESC'%T),(name,)); rows=cur.fetchall()
    return [_row(r) for r in rows]


def retry_expired():
    """Requeue crashed leases; expired leases never discard recorded progress."""
    now=time.time()
    init()
    if runtime_db.backend('quarantine') == 'sqlite':
        cn=_sqlite(); cn.row_factory=sqlite3.Row
        try:
            ids=[r['id'] for r in cn.execute('SELECT id FROM %s WHERE lease_until<? AND lease_until>0 AND status NOT IN ("active","released","failed")'%T,(now,))]
            for qid in ids: cn.execute('UPDATE %s SET lease_until=0 WHERE id=?'%T,(qid,))
        finally: cn.close()
    else:
        with runtime_db.tx('quarantine') as (cn,cur):
            cur.execute('SELECT id FROM %s WHERE lease_until<? AND lease_until>0 AND status NOT IN ("active","released","failed") FOR UPDATE'%T,(now,))
            ids=[r['id'] for r in cur.fetchall()]
            for qid in ids: cur.execute('UPDATE %s SET lease_until=0 WHERE id=?'%T,(qid,))
    return ids


def list_all():
    rows=[]
    init()
    if runtime_db.backend('quarantine') == 'sqlite':
        cn=_sqlite(); cn.row_factory=sqlite3.Row
        try: rows=cn.execute('SELECT * FROM %s ORDER BY updated DESC'%T).fetchall()
        finally: cn.close()
    else:
        with runtime_db.connect('quarantine') as cn, cn.cursor() as cur:
            cur.execute('SELECT * FROM %s ORDER BY updated DESC'%T); rows=cur.fetchall()
    return [_row(r) for r in rows]
