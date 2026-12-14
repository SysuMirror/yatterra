"""Public quarantine service. API layers call these functions; no Flask coupling."""
import copy, json, secrets, threading, time
import groups, network_policy, quarantine_store

_local=threading.local()
ALLOWED_STATUSES={'draft','confirm_queue','applying','active','releasing','released','failed'}


def _bypass(): return bool(getattr(_local,'bypass',False))


def _guard(name):
    if _bypass(): return
    rows=quarantine_store.active(name)
    if any(r['status'] not in ('draft','released','failed') for r in rows):
        raise PermissionError('组 %s 已隔离，禁止资源/部署/GPU 变更' % name)


def assert_mutable(name): _guard(name)


def _load(name):
    state=groups.load_state(); g=(state.get('groups') or {}).get(name)
    if not g: raise ValueError('组不存在: '+name)
    return state,g


def _cpu_req(g):
    import req_estimate
    if g.get('type')=='gpu': return None
    return '10m'


def create(name, target, idempotency_key=None, actor=None, reason=None, options=None):
    """Draft a generation. target is a partial group resource config; no mutation."""
    _guard(name)
    key=idempotency_key or secrets.token_hex(16)
    old=quarantine_store.by_idem(key)
    if old: return old
    state,original=_load(name)
    desired=copy.deepcopy(original)
    desired['_quarantine']={'reason':reason or '', 'options':options or {}, 'actor':actor or ''}
    desired['_quarantine']={'reason':reason or '', 'options':options or {}, 'actor':actor or ''}
    for k in ('cpu','mem','storage'):
        if k in (target or {}): desired[k]=target[k]
    cpu=desired.get('cpu')
    if cpu is not None:
        import req_estimate
        if req_estimate.parse_cpu(cpu)<0.01: raise ValueError('CPU 上限至少 10m')
    active=quarantine_store.active(name)
    gen=max([r['generation'] for r in active]+[0])+1
    row={'id':secrets.token_hex(16),'idem':key,'group_name':name,'generation':gen,
         'status':'draft','target':desired,'original':original,'error':None}
    try: quarantine_store.insert(row)
    except Exception:
        old=quarantine_store.by_idem(key)
        if old: return old
        raise
    quarantine_store.journal(row['id'],'draft',actor or '')
    return quarantine_store.get(row['id'])


def reject(qid, reason=''):
    row=quarantine_store.get(qid)
    if not row: raise ValueError('隔离记录不存在')
    if row['status'] not in ('draft','confirm_queue'): raise ValueError('当前状态不可拒绝')
    quarantine_store.update(qid,status='released',error=reason); quarantine_store.journal(qid,'reject',reason)
    return quarantine_store.get(qid)


def release(qid, reason=''):
    """Release flag/policy using current config; never rolls back user data/config."""
    row=quarantine_store.get(qid)
    if not row: raise ValueError('隔离记录不存在')
    if row['status']=='draft':
        raise ValueError('草稿尚未确认，不能执行解除')
    if row['status'] in ('released','failed'): return row
    quarantine_store.update(qid,status='releasing'); quarantine_store.journal(qid,'release',reason)
    return quarantine_store.get(qid)


def get(qid, include_steps=True):
    row=quarantine_store.get(qid)
    if row and include_steps: row['steps']=quarantine_store.steps(qid)
    return row


def list_for(group=None):
    rows=quarantine_store.active(group) if group else quarantine_store.list_all()
    return [get(r['id']) for r in rows]


def latest(name): return quarantine_store.active(name)[0] if quarantine_store.active(name) else None


create_draft = create


def preview(name, target=None):
    """Merge target over current group without persisting or taking a lease."""
    _state,g=_load(name)
    merged=copy.deepcopy(g); merged.update(target or {})
    if merged.get('type')=='gpu':
        return {'allowed':True,'gpu_disabled':True,'reason':'GPU 使用将被禁用，原始 type/gpus/cpu 保留','current':g,'merged':merged}
    return {'allowed':True,'group':name,'current':g,'merged':merged,
            'cpu_request':_cpu_req(merged),'memory_limit':merged.get('mem'),
            'storage_limit':merged.get('storage')}


def retry(qid):
    row=quarantine_store.get(qid)
    if not row: raise ValueError('隔离记录不存在')
    if row['status']!='failed': raise ValueError('仅 failed 可重试')
    quarantine_store.update(qid,status='confirm_queue',error=None)
    quarantine_store.journal(qid,'retry')
    return quarantine_store.get(qid)


def member_status(group):
    rows=quarantine_store.active(group)
    if not rows: return {'quarantined':False,'status':'none'}
    row=rows[0]
    return {'quarantined':row['status'] not in ('draft','released','failed'),
            'id':row['id'],'status':row['status'],'generation':row['generation'],
            'error':row.get('error'),'reason':(row.get('target') or {}).get('_quarantine',{}).get('reason',''),'since':row.get('updated')}


def pod_security(group):
    row=latest(group)
    denied=bool(row and row['status'] not in ('draft','released','failed'))
    return {'quarantined':denied,'egress':'denied' if denied else 'unchanged'}


def by_idempotency(key):
    return quarantine_store.by_idem(key)


def update_draft(qid, target):
    row=quarantine_store.get(qid)
    if not row: raise ValueError('隔离记录不存在')
    if row['status']!='draft': raise ValueError('仅 draft 可编辑')
    _state,current=_load(row['group_name'])
    merged=copy.deepcopy(current)
    for k in ('cpu','mem','storage'):
        if k in (target or {}): merged[k]=target[k]
    merged['_quarantine']=row['target'].get('_quarantine',{})
    quarantine_store.update(qid,target=merged)
    quarantine_store.journal(qid,'update_draft')
    return quarantine_store.get(qid)


def confirm(qid, idempotency_key=None, expected_generation=None):
    row=quarantine_store.get(qid)
    if not row: raise ValueError('隔离记录不存在')
    if idempotency_key:
        other=quarantine_store.by_idem(idempotency_key)
        if other and other['id']!=qid:
            raise ValueError('idempotency key mismatch')
        if row['status']=='draft' and idempotency_key!=row['idem']:
            quarantine_store.update(qid,idem=idempotency_key)
    if expected_generation is not None and int(expected_generation)!=row['generation']:
        raise ValueError('generation mismatch')
    if row['status']=='draft':
        quarantine_store.update(qid,status='confirm_queue'); quarantine_store.journal(qid,'confirm')
        state,current=_load(row['group_name'])
        current['_quarantined']=True
        current['_quarantine']=copy.deepcopy(row['target'].get('_quarantine') or {})
        state['groups'][row['group_name']]=current
        _local.bypass=True
        try: groups.quarantine_save_state(state)
        finally: _local.bypass=False
    return quarantine_store.get(qid)
