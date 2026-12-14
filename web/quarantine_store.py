"""Durable quarantine lifecycle store (runtime_db SQLite/MySQL)."""
import json, sqlite3, threading, time
from contextlib import contextmanager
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
 original_json TEXT NOT NULL, evidence_json TEXT NOT NULL DEFAULT '{}', error TEXT,
 lease_owner TEXT, lease_until REAL NOT NULL DEFAULT 0, updated REAL NOT NULL);
 CREATE INDEX IF NOT EXISTS q_group ON %s(group_name,status);
 CREATE TABLE IF NOT EXISTS %s(id TEXT, seq INTEGER, step TEXT, detail TEXT,
 ts REAL, PRIMARY KEY(id,seq));''' % (T,T,J))
                cols={r[1] for r in cn.execute('PRAGMA table_info(%s)'%T)}
                for name,decl in [('evidence_json',"TEXT NOT NULL DEFAULT '{}'"),('lease_owner','TEXT')]:
                    if name not in cols: cn.execute('ALTER TABLE %s ADD COLUMN %s %s'%(T,name,decl))
            finally: cn.close()
        else:
            runtime_db.execute_ddl('quarantine', [
                '''CREATE TABLE IF NOT EXISTS %s(id VARCHAR(64) PRIMARY KEY,
 idem VARCHAR(128) UNIQUE NOT NULL, group_name VARCHAR(128) NOT NULL,
 generation INT NOT NULL, status VARCHAR(24) NOT NULL, target_json LONGTEXT NOT NULL,
 original_json LONGTEXT NOT NULL, evidence_json LONGTEXT NOT NULL,
 error TEXT, lease_owner VARCHAR(64), lease_until DOUBLE NOT NULL DEFAULT 0,
 updated DOUBLE NOT NULL, INDEX q_group(group_name,status)) ENGINE=InnoDB''' % T,
                '''CREATE TABLE IF NOT EXISTS %s(id VARCHAR(64), seq INT, step VARCHAR(64),
 detail TEXT, ts DOUBLE, PRIMARY KEY(id,seq)) ENGINE=InnoDB''' % J])
            # Old installations are upgraded without replacing lifecycle data.
            with runtime_db.connect('quarantine') as cn, cn.cursor() as cur:
                cur.execute('SHOW COLUMNS FROM %s'%T)
                cols={r[0] for r in cur.fetchall()}
                if 'lease_owner' not in cols:
                    cur.execute('ALTER TABLE %s ADD COLUMN lease_owner VARCHAR(64)'%T)
                if 'evidence_json' not in cols:
                    cur.execute("ALTER TABLE %s ADD COLUMN evidence_json LONGTEXT NOT NULL DEFAULT '{}'"%T)
        _ready = True


def _row(r):
    if not r: return None
    d = dict(r)
    d['target'] = json.loads(d.pop('target_json')); d['original'] = json.loads(d.pop('original_json'))
    d['evidence'] = json.loads(d.pop('evidence_json', None) or '{}')
    return d


class _Cursor:
    def __init__(self,obj):
        self.obj=obj
        self.cur=obj.cursor() if isinstance(obj,sqlite3.Connection) else obj
    def execute(self,*args): return self.cur.execute(*args)
    def fetchone(self): return self.cur.fetchone()
    def fetchall(self): return self.cur.fetchall()
    @property
    def rowcount(self): return self.cur.rowcount


@contextmanager
def _tx():
    init()
    if runtime_db.backend('quarantine') == 'sqlite':
        cn=_sqlite(); cn.row_factory=sqlite3.Row
        try:
            cn.execute('BEGIN IMMEDIATE')
            yield _Cursor(cn)
            cn.commit()
        except BaseException:
            cn.rollback(); raise
        finally: cn.close()
    else:
        with runtime_db.tx('quarantine') as (cn,cur):
            yield cur


def _get_cur(cur,qid):
    cur.execute('SELECT * FROM %s WHERE id=?'%T,(qid,))
    return cur.fetchone()


def _journal_cur(cur,qid,step,detail=''):
    cur.execute('SELECT COALESCE(MAX(seq),0)+1 AS n FROM %s WHERE id=?'%J,(qid,))
    n=int(cur.fetchone()['n'])
    cur.execute('INSERT INTO %s(id,seq,step,detail,ts) VALUES(?,?,?,?,?)'%J,
                (qid,n,step,str(detail),time.time()))


def _one(sql,args=()):
    init()
    if runtime_db.backend('quarantine') == 'sqlite':
        cn=_sqlite(); cn.row_factory=sqlite3.Row
        try: return cn.execute(sql,args).fetchone()
        finally: cn.close()
    with runtime_db.connect('quarantine') as cn, cn.cursor() as cur:
        cur.execute(runtime_db.params(sql),args); return cur.fetchone()


def _exec(sql,args=()):
    init()
    if runtime_db.backend('quarantine') == 'sqlite':
        cn=_sqlite()
        try: return cn.execute(sql,args).rowcount
        finally: cn.close()
    with runtime_db.connect('quarantine') as cn, cn.cursor() as cur:
        cur.execute(runtime_db.params(sql),args); return cur.rowcount


def get(qid): return _row(_one('SELECT * FROM %s WHERE id=?'%T,(qid,)))


def by_idem(key):
    return _row(_one('SELECT * FROM %s WHERE idem=?'%T,(key,)))


def insert(row):
    return _exec('INSERT INTO %s(id,idem,group_name,generation,status,target_json,original_json,evidence_json,error,lease_until,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?)'%T,
      (row['id'],row['idem'],row['group_name'],row['generation'],row['status'],
       json.dumps(row['target']),json.dumps(row['original']),json.dumps(row.get('evidence') or {}),row.get('error'),0,time.time()))


def update(qid, expected_owner=None, **fields):
    allowed={'status','error','lease_until','lease_owner','generation','target','original'}
    sets=[]; args=[]
    for k,v in fields.items():
        if k not in allowed: raise ValueError(k)
        sets.append(k+'_json=?' if k in ('target','original') else k+'=?')
        args.append(json.dumps(v) if k in ('target','original') else v)
    sets.append('updated=?'); args.extend([time.time(),qid])
    where='id=?'
    if expected_owner is not None:
        where+=' AND lease_owner=? AND lease_until>?'
        args.extend([expected_owner,time.time()])
    return _exec('UPDATE %s SET %s WHERE %s'%(T,','.join(sets),where),args)


def journal(qid,step,detail=''):
    with _tx() as cur: _journal_cur(cur,qid,step,detail)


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


def claim(qid,owner,seconds=90):
    now=time.time()
    with _tx() as cur:
        cur.execute('UPDATE %s SET lease_owner=?,lease_until=?,updated=? WHERE id=? AND (lease_until<? OR lease_owner=?) AND status NOT IN ("active","released","failed")'%T,
                    (owner,now+seconds,now,qid,now,owner))
        return cur.rowcount==1


def renew(qid,owner,seconds=90):
    return _exec('UPDATE %s SET lease_until=?,updated=? WHERE id=? AND lease_owner=? AND lease_until>?'%T,
                 (time.time()+seconds,time.time(),qid,owner,time.time()))==1


def release_lease(qid,owner=None):
    if owner:
        return _exec('UPDATE %s SET lease_until=0,lease_owner=NULL WHERE id=? AND lease_owner=?'%T,(qid,owner))
    return _exec('UPDATE %s SET lease_until=0,lease_owner=NULL WHERE id=?'%T,(qid,))


def confirm(qid,idempotency_key,expected_generation):
    """Serialize status transition, idempotency binding, group flag and journal.

    The callback runs while the row is locked, so concurrent confirmations cannot
    queue twice or rewrite an idempotency key.
    """
    with _tx() as cur:
        r=_get_cur(cur,qid)
        if not r: raise ValueError('隔离记录不存在')
        row=_row(r)
        if idempotency_key:
            cur.execute('SELECT * FROM %s WHERE idem=?'%T,(idempotency_key,))
            other=_row(cur.fetchone())
            if other and other['id']!=qid: raise ValueError('idempotency key mismatch')
            if row['status']=='draft' and idempotency_key!=row['idem']:
                # Bind the confirmation key exactly once, inside this transaction.
                cur.execute('UPDATE %s SET idem=? WHERE id=? AND status="draft"'%T,(idempotency_key,qid))
            if row['status']!='draft' and row['idem']!=idempotency_key:
                raise ValueError('idempotency key mismatch')
        if expected_generation is not None and int(expected_generation)!=row['generation']:
            raise ValueError('generation mismatch')
        if row['status']!='draft':
            if row['status'] not in ('confirm_queue','applying','active','releasing','released','failed'):
                raise ValueError('current status cannot be confirmed')
            return row
        from quarantine import _save_quarantine_state
        _save_quarantine_state(row)
        cur.execute('UPDATE %s SET status="confirm_queue",error=NULL,updated=? WHERE id=?'%T,(time.time(),qid))
        _journal_cur(cur,qid,'confirm')
        return _row(_get_cur(cur,qid))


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
    now=time.time(); init()
    with _tx() as cur:
        cur.execute('UPDATE %s SET lease_until=0,lease_owner=NULL WHERE lease_until<? AND lease_until>0 AND status NOT IN ("active","released","failed")'%T,(now,))
        return cur.rowcount


def list_all():
    rows=[]
    init()
    if runtime_db.backend('quarantine') == 'sqlite':
        cn=_sqlite(); cn.row_factory=sqlite3.Row
        try: rows=cn.execute('SELECT * FROM %s ORDER BY updated DESC'%T).fetchall()
        finally: cn.close()
    else:
        with runtime_db.connect('quarantine') as cn, cn.cursor() as cur:
            cur.execute(runtime_db.params('SELECT * FROM %s ORDER BY updated DESC'%T)); rows=cur.fetchall()
    return [_row(r) for r in rows]
