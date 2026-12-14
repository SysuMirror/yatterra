"""Namespace-scoped deny-all egress quarantine policy."""
import json, time
import groups

LABEL = 'yatterra.io/quarantine'


def apply(group):
    name = groups.NS
    current = get(group)
    if current:
        labels = (current.get('metadata') or {}).get('labels') or {}
        if labels.get(LABEL) != group:
            raise RuntimeError('conflicting NetworkPolicy exists; refusing overwrite')
    manifest = {'apiVersion':'networking.k8s.io/v1','kind':'NetworkPolicy',
      'metadata':{'name':'quarantine-'+group,'namespace':name,'labels':{LABEL:group}},
      'spec':{'podSelector':{'matchLabels':{'app':'group-'+group}},
              'policyTypes':['Egress'],'egress':[]}}
    return groups.kubectl('apply','-f','-',input=json.dumps(manifest))


def get(group):
    r=groups.kubectl('get','networkpolicy','quarantine-'+group,'-o','json',check=False)
    return json.loads(r.stdout) if r.returncode==0 else None


def remove(group):
    return groups.kubectl('delete','networkpolicy','quarantine-'+group,
                          '--ignore-not-found=true',check=False)


def restore(group, previous):
    """Restore a pre-existing same-name policy, otherwise remove ours."""
    current=get(group)
    if previous:
        prev_managed=(previous.get('metadata',{}).get('labels') or {}).get(LABEL)==group
        if prev_managed:
            return remove(group)
        if not current:
            return groups.kubectl('apply','-f','-',input=json.dumps(previous))
        raise RuntimeError('quarantine policy ownership changed; refusing overwrite')
    if current:
        labels=current.get('metadata',{}).get('labels') or {}
        if labels.get(LABEL)!=group:
            raise RuntimeError('quarantine policy ownership changed; refusing removal')
    return remove(group)
