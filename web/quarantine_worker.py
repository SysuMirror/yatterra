"""Replayable, lease-fenced quarantine worker.

Policy -> deny egress -> rollout -> verify -> active. Failed/partial work remains
visible and never reports containment as verified.
"""
import copy, json, threading, time, uuid
import groups, network_policy, req_estimate, quarantine, quarantine_store
_started=False
_start_lock=threading.Lock()


def _done(qid,step): return any(s['step']==step for s in quarantine_store.steps(qid))


def _record(qid,step,detail='',owner=None):
    if not _done(qid,step):
        quarantine_store.journal(qid,step,detail)


def _update(qid,owner,**fields):
    if not quarantine_store.update(qid,expected_owner=owner,**fields):
        raise RuntimeError('lease lost')


def _apply(qid,row,owner=None):
    if _done(qid,'rollout'): return
    state=groups.load_state(); g=state['groups'][row['group_name']]
    q=copy.deepcopy(g); q['_quarantined']=True; q['cpu']=quarantine.POLICY['cpu']
    q['_quarantine']=copy.deepcopy(row['target'].get('_quarantine') or {})
    quarantine._local.bypass=True
    try:
        groups.apply_group(q)
        groups.kubectl('rollout','restart','deployment/group-'+q['name'])
    finally: quarantine._local.bypass=False
    _record(qid,'rollout')


def _manifest(name):
    r=groups.kubectl('get','deployment','group-'+name,'-o','json')
    return json.loads(r.stdout)


def _verify(row,released=False):
    dep=_manifest(row['group_name']); name=row['group_name']
    spec=dep['spec']['template']['spec']; cs=spec['containers'][0]
    res=cs.get('resources') or {}; limits=res.get('limits') or {}; requests=res.get('requests') or {}
    state=groups.load_state(); g=state['groups'][name]; original=row['original']
    expected_cpu=g.get('cpu','0') if released else quarantine.POLICY['cpu']
    if req_estimate.parse_cpu(limits.get('cpu','0'))!=req_estimate.parse_cpu(expected_cpu):
        raise RuntimeError('CPU limit does not match expected quarantine state')
    if not released and req_estimate.parse_cpu(requests.get('cpu','0'))!=0.01:
        raise RuntimeError('quarantine CPU request is not 10m')
    if released and req_estimate.parse_cpu(requests.get('cpu','0'))>req_estimate.parse_cpu(expected_cpu):
        raise RuntimeError('release CPU request exceeds configured limit')
    if not released:
        policy=network_policy.get(name)
        if (not policy or (policy.get('spec') or {}).get('policyTypes')!=['Egress']
                or (policy.get('spec') or {}).get('egress') not in (None,[])):
            raise RuntimeError('egress denial policy missing or drifted')
    if g.get('type')!=original.get('type') or g.get('gpus')!=original.get('gpus'):
        raise RuntimeError('GPU metadata preservation violated')
    else:
        for k in ('NVIDIA_VISIBLE_DEVICES','NVIDIA_DRIVER_CAPABILITIES'):
            if any(e.get('name')==k for e in cs.get('env') or []): raise RuntimeError('GPU env remains: '+k)
        if spec.get('runtimeClassName')=='nvidia': raise RuntimeError('GPU runtime remains')
        if spec.get('affinity'): raise RuntimeError('GPU affinity remains')
        vols={v.get('name') for v in spec.get('volumes') or []}
        if {'mps-pipe','mps-log','host-cuda'} & vols: raise RuntimeError('GPU mounts remain')
    mounts={m.get('mountPath') for m in cs.get('volumeMounts') or []}
    if not {'/shared','/home/cloud'} <= mounts: raise RuntimeError('required mounts missing')
    n,phase,ready,detail=groups._group_pods(name)
    if n!=1 or not ready: raise RuntimeError('pod not ready: %s %s'%(phase,detail))
    return {'ready':True,'cpu_request':requests.get('cpu'),'cpu_limit':limits.get('cpu')}


def _run_owned(qid,owner,fn):
    row=quarantine_store.get(qid)
    try:
        fn(row)
        return row
    except Exception as ex:
        # Fenced failure write: a stale worker must not overwrite its successor.
        try:
            quarantine_store.update(qid,expected_owner=owner,status='failed',error=quarantine._clean_text(ex))
            quarantine_store.journal(qid,'failed',quarantine._clean_text(ex))
        except Exception: pass
        return quarantine_store.get(qid)
    finally:
        quarantine_store.release_lease(qid,owner)


def _release_owned(qid,row,owner):
    meta=row['target'].get('_quarantine') or {}
    if not _done(qid,'policy_restored'):
        network_policy.restore(row['group_name'],meta.get('previous_policy'))
        _record(qid,'policy_restored')
        _update(qid,owner,error=quarantine._clean_text(meta.get('release_reason')))
    if not _done(qid,'release_rollout'):
        state=groups.load_state(); g=copy.deepcopy(state['groups'][row['group_name']])
        g.pop('_quarantined',None); g.pop('_quarantine',None)
        quarantine._local.bypass=True
        try:
            groups.apply_group(g); groups.kubectl('rollout','restart','deployment/group-'+g['name'])
        finally: quarantine._local.bypass=False
        _record(qid,'release_rollout')
    _verify(row,released=True)
    _update(qid,owner,status='released')
    _record(qid,'release_verified'); _record(qid,'released')


def run_one(qid,lease_seconds=180,force=False):
    row=quarantine_store.get(qid)
    if not row or row['status'] not in ('confirm_queue','applying'): return row
    owner=uuid.uuid4().hex
    if not quarantine_store.claim(qid,owner,lease_seconds): return quarantine_store.get(qid)
    row=quarantine_store.get(qid)
    if not quarantine_store.renew(qid,owner,lease_seconds): return quarantine_store.get(qid)

    def work(row):
        if force or not _done(qid,'egress_denied'):
            meta=copy.deepcopy(row['target'].get('_quarantine') or {})
            if 'previous_policy' not in meta: meta['previous_policy']=network_policy.get(row['group_name'])
            target=copy.deepcopy(row['target']); target['_quarantine']=meta
            _update(qid,owner,target=target)
            if meta.get('previous_policy') and not force:
                labels=(meta['previous_policy'].get('metadata') or {}).get('labels') or {}
                if labels.get(network_policy.LABEL)!=row['group_name']:
                    raise RuntimeError('conflicting quarantine NetworkPolicy')
            network_policy.apply(row['group_name']); _record(qid,'egress_denied')
        _update(qid,owner,status='applying',error=None)
        _apply(qid,row,owner)
        result=_verify(row); _record(qid,'verified',json.dumps(result))
        _update(qid,owner,status='active')
        _record(qid,'active')
    return _run_owned(qid,owner,work)


def reconcile(limit=20):
    quarantine_store.retry_expired()
    for row in quarantine_store.list_all():
        if row['status']=='confirm_queue' and limit>0:
            run_one(row['id']); limit-=1
        elif row['status'] in ('releasing','applying'):
            if row['status']=='applying':
                # Expired/restarted rollout must resume, not be treated as failed forever.
                run_one(row['id']); continue
            owner=uuid.uuid4().hex
            if not quarantine_store.claim(row['id'],owner): continue
            _run_owned(row['id'],owner,lambda r:_release_owned(row['id'],r,owner))
        elif row['status']=='active':
            try: _verify(row)
            except Exception as ex:
                quarantine_store.update(row['id'],status='confirm_queue',error='drift: '+str(ex))
                quarantine_store.journal(row['id'],'drift',str(ex))
                run_one(row['id'],force=True)
    return True


def start(interval=5):
    import logutil,siteconf
    while True:
        try: reconcile()
        except Exception as ex: logutil.write(siteconf.path('quarantine_worker.log'),'%r\n'%ex)
        time.sleep(interval)


def start_background(interval=5):
    global _started
    with _start_lock:
        if _started: return
        threading.Thread(target=start,args=(interval,),name='quarantine-worker',daemon=True).start()
        _started=True


if __name__=='__main__': start()
