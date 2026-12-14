"""Public quarantine service. API layers call these functions; no Flask coupling."""
import copy, hashlib, json, re, secrets, threading
import groups, network_policy, quarantine_store

_local=threading.local()
ALLOWED_STATUSES={'draft','confirm_queue','applying','active','releasing','released','failed'}
# Server-owned policy. Legacy options are accepted for compatibility but ignored.
POLICY={'cpu':'10m','deny_egress':True,'disable_gpu':True,'preserve_files':True}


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


def _save_quarantine_state(row):
    state,current=_load(row['group_name'])
    current['_quarantined']=True
    current['_quarantine']=copy.deepcopy(row['target'].get('_quarantine') or {})
    state['groups'][row['group_name']]=current
    _local.bypass=True
    try: groups.quarantine_save_state(state)
    finally: _local.bypass=False


def _clean_text(value,limit=500):
    text=str(value or '').strip()
    # Redact common credential material from operator-entered reasons/errors.
    text=re.sub(r'-----BEGIN[^-]*-----.*?-----END[^-]*-----','[REDACTED KEY]',text,flags=re.S)
    text=re.sub(r'(?i)(api[_-]?key|token|password|secret)(\s*[:=]\s*)\S+',r'\1\2[REDACTED]',text)
    text=re.sub(r'\b(?:sk|ghp|gho|xox[baprs])[-_][A-Za-z0-9_-]{12,}\b','[REDACTED]',text)
    return text[:limit]


def _snapshot(group,exposure_ids=(),location_ids=(),options=None):
    """Immutable allow-listed evidence, independent of unfinished credential APIs.

    Only evidence IDs are accepted from callers; raw findings/files are never
    copied. If credential_events later provides evidence, it is projected here.
    """
    ids=[str(x)[:128] for x in (exposure_ids or [])[:100] if str(x)]
    locs=[str(x)[:128] for x in (location_ids or [])[:100] if str(x)]
    out={'schema':1,'group':group,'exposure_ids':ids,'location_ids':locs,
         'policy':copy.deepcopy(POLICY),'items':[]}
    try:
        import credential_events
        # Optional adapter; deliberately no dependency on a particular API.
        fetch=getattr(credential_events,'evidence_snapshot',None)
        if fetch:
            raw=fetch(group=group,exposure_ids=ids,location_ids=locs)
            for item in (raw.get('items') if isinstance(raw,dict) else raw) or []:
                if not isinstance(item,dict): continue
                out['items'].append({
                    'exposure_id':str(item.get('exposure_id') or item.get('identity') or '')[:128],
                    'location_id':str(item.get('location_id') or item.get('file') or '')[:128],
                    'kind':str(item.get('kind') or 'credential')[:40],
                    'status':str(item.get('status') or 'open')[:40]})
    except (ImportError,AttributeError,TypeError,ValueError):
        pass
    out['items'].sort(key=lambda x:(x['exposure_id'],x['location_id']))
    return out


evidence_snapshot = _snapshot


def projection(target,current):
    merged=copy.deepcopy(current)
    for k in ('cpu','mem','storage'):
        if k in (target or {}): merged[k]=target[k]
    merged['_quarantined']=True
    return {'allowed':True,'group':merged.get('name'),'cpu':POLICY['cpu'],
            'cpu_request':POLICY['cpu'],'deny_egress':True,'disable_gpu':True,
            'preserve_files':True,'policy':copy.deepcopy(POLICY),
            'options_accepted_but_ignored':True,
            'current':copy.deepcopy(current),'merged':merged}


def create(name,target,idempotency_key=None,actor=None,reason=None,options=None,exposure_ids=None,location_ids=None):
    _guard(name)
    key=idempotency_key or secrets.token_hex(16)
    old=quarantine_store.by_idem(key)
    if old: return old
    state,original=_load(name)
    if not _clean_text(reason): raise ValueError('封禁原因不能为空')
    meta={'reason':_clean_text(reason),'options':dict(options or {}),'actor':_clean_text(actor,100)}
    desired=copy.deepcopy(original)
    desired.update({k:copy.deepcopy(target[k]) for k in ('cpu','mem','storage') if k in (target or {})})
    desired['_quarantine']=meta
    active=quarantine_store.active(name)
    gen=max([r['generation'] for r in active]+[0])+1
    ids=exposure_ids if exposure_ids is not None else (target or {}).get('exposure_ids',[])
    locs=location_ids if location_ids is not None else (target or {}).get('location_ids',[])
    row={'id':secrets.token_hex(16),'idem':key,'group_name':name,'generation':gen,
         'status':'draft','target':desired,'original':copy.deepcopy(original),
         'evidence':_snapshot(name,ids,locs),'error':None}
    try:
        quarantine_store.insert(row)
        with quarantine_store._tx() as cur: quarantine_store._journal_cur(cur,row['id'],'draft',_clean_text(actor,100))
    except Exception:
        old=quarantine_store.by_idem(key)
        if old: return old
        raise
    return quarantine_store.get(row['id'])


def reject(qid,reason=''):
    row=quarantine_store.get(qid)
    if not row: raise ValueError('隔离记录不存在')
    if row['status'] not in ('draft','confirm_queue'): raise ValueError('当前状态不可拒绝')
    reason=_clean_text(reason) or '未填写'
    quarantine_store.update(qid,status='released',error=reason,lease_until=0,lease_owner=None)
    quarantine_store.journal(qid,'reject',reason)
    return quarantine_store.get(qid)


def release(qid,reason='',expected_generation=None):
    row=quarantine_store.get(qid)
    if not row: raise ValueError('隔离记录不存在')
    reason=_clean_text(reason)
    if not reason: raise ValueError('解除原因不能为空')
    if expected_generation is not None and int(expected_generation)!=row['generation']:
        raise ValueError('generation mismatch')
    if row['status']=='draft': raise ValueError('草稿尚未确认，不能执行解除')
    if row['status'] in ('released','failed'): return row
    quarantine_store.update(qid,status='releasing',error=reason)
    quarantine_store.journal(qid,'release',reason)
    return quarantine_store.get(qid)


def get(qid,include_steps=True):
    row=quarantine_store.get(qid)
    if row and include_steps: row['steps']=quarantine_store.steps(qid)
    return row


def list_for(group=None):
    rows=quarantine_store.active(group) if group else quarantine_store.list_all()
    return [get(r['id']) for r in rows]


def latest(name):
    rows=quarantine_store.active(name)
    return rows[0] if rows else None


create_draft=create


def dto(row):
    """Public projection: never expose original configs, raw targets or evidence."""
    if not row: return None
    target=row.get('target') or {}; meta=target.get('_quarantine') or {}
    c=containment(row)
    return {'id':row['id'],'generation':row['generation'],'status':row['status'],
            'snapshot_hash':_evidence_hash(row),
            'group':row['group_name'],'target':row['group_name'],
            'reason':_clean_text(meta.get('reason')),
            'options':copy.deepcopy(POLICY),'options_accepted_but_ignored':True,
            'policy':copy.deepcopy(POLICY),'evidence':copy.deepcopy(row.get('evidence') or {}),
            'containment':c,'safe':c['safe'],'partial':c['partial'],
            'error':_clean_text(row.get('error')),'created_at':row.get('updated'),
            'steps':[{'step':s.get('step'),'detail':_clean_text(s.get('detail')),'ts':s.get('ts')}
                     for s in row.get('steps') or []]}


def _evidence_hash(row):
    payload={'evidence':row.get('evidence') or {},'policy':POLICY}
    return hashlib.sha256(json.dumps(payload,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def preview(name,target=None,evidence=None):
    _state,g=_load(name)
    p=projection(target or {},g)
    merged=p['merged']
    p.pop('current',None); p.pop('merged',None)
    p.update(current={'cpu':g.get('cpu'),'mem':g.get('mem'),'storage':g.get('storage'),
                      'type':g.get('type'),'gpu_count':len(g.get('gpus') or [])},
             effective={'cpu':POLICY['cpu'],'deny_egress':True,'disable_gpu':True,
                        'mem':merged.get('mem'),'storage':merged.get('storage')},
             warnings=['策略由服务端固定；提交的旧选项不会生效','原始文件与配置保留'],
             blockers=[])
    evidence=evidence or {'group':name,'exposure_ids':[],'location_ids':[]}
    p['snapshot_hash']=_evidence_hash({'evidence':evidence})
    p['policy']=copy.deepcopy(POLICY)
    return p


def retry(qid,reason=''):
    row=quarantine_store.get(qid)
    if not row: raise ValueError('隔离记录不存在')
    reason=_clean_text(reason)
    if not reason: raise ValueError('重试原因不能为空')
    if row['status']!='failed': raise ValueError('仅 failed 可重试')
    quarantine_store.update(qid,status='confirm_queue',error=reason,lease_until=0,lease_owner=None)
    quarantine_store.journal(qid,'retry',reason)
    return quarantine_store.get(qid)


def containment(row):
    """Truthful controls: no control is safe merely because it was queued."""
    steps={s.get('step') for s in quarantine_store.steps(row['id'])}
    status=row['status']
    return {'status':status,
            'egress_denied':status=='active' and 'verified' in steps,
            'cpu_limited':status=='active' and 'verified' in steps,
            'gpu_disabled':status=='active' and 'verified' in steps,
            'safe':status=='active' and 'verified' in steps,
            'partial':bool({'egress_denied','rollout'} & steps) and status!='active',
            'pending':status not in ('draft','released','failed')}


def member_status(group):
    row=latest(group)
    if not row: return {'quarantined':False,'status':'none'}
    c=containment(row)
    return {'quarantined':c['pending'],'contained':c['safe'],'partial':c['partial'],
            'id':row['id'],'status':row['status'],'generation':row['generation'],
            'error':_clean_text(row.get('error')),
            'reason':(row.get('target') or {}).get('_quarantine',{}).get('reason',''),
            'since':row.get('updated')}


def pod_security(group):
    row=latest(group); c=containment(row) if row else {'safe':False}
    return {'quarantined':bool(c['pending']),'contained':bool(c['safe']),
            'partial':bool(c['partial']),'egress':'denied' if c['safe'] else 'unverified'}


def by_idempotency(key): return quarantine_store.by_idem(key)


def update_draft(qid,target,reason=None,exposure_ids=None):
    row=quarantine_store.get(qid)
    if not row: raise ValueError('隔离记录不存在')
    if row['status']!='draft': raise ValueError('仅 draft 可编辑')
    _state,current=_load(row['group_name'])
    merged=copy.deepcopy(current)
    for k in ('cpu','mem','storage'):
        if k in (target or {}): merged[k]=target[k]
    meta=copy.deepcopy(row['target'].get('_quarantine') or {})
    if reason is not None:
        reason=_clean_text(reason)
        if not reason: raise ValueError('封禁原因不能为空')
        meta['reason']=reason
    if target.get('_quarantine'):
        meta['options']=copy.deepcopy(target['_quarantine'].get('options') or {})
    merged['_quarantine']=meta
    quarantine_store.update(qid,target=merged)
    quarantine_store.journal(qid,'update_draft')
    return quarantine_store.get(qid)


def confirm(qid,idempotency_key=None,expected_generation=None,snapshot_hash=None):
    row=quarantine_store.get(qid)
    if not row: raise ValueError('隔离记录不存在')
    if snapshot_hash and snapshot_hash!=_evidence_hash(row):
        raise ValueError('snapshot changed; refresh draft')
    key=str(idempotency_key or '').strip()
    if key and len(key)<8: raise ValueError('缺少幂等键')
    # Replays with the original draft key are valid and never rewrite idem.
    key=key or row['idem']
    return quarantine_store.confirm(qid,key,expected_generation)
