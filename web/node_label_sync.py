"""node_label_sync — 把 fleet 探测到的 GPU 库存同步为 k8s 节点标签 +
nodes.py profile(nVIDIA_VISIBLE_DEVICES 注入用的 gpu_ids)。


数据流:fleet_probe.collect(每 15s,SSH 远端/本地同一探针)→ fleet_metrics.db
→ 本模块(定时)→ `kubectl label node`。补上了文档一直声称、但从未有代码
实现的"node probe 写入 yatterra/gpu.count":

- 节点匹配:k8s 节点上 `yatterra/node=<名字>` 标签的值 == fleet 主机名
  (local 样本 == 平台节点,即 DEFAULT_NODE)。
- 探测 online 且 GPU 数 > 0 → 置 `yatterra/gpu.count=N` +
  `yatterra/gpu.models=型号去重`(空格转 -)。
- 探测 online 且 GPU 数 == 0 → 抹掉这两个标签(CPU-only 节点不持有
  gpu.count;GPU 组的 nodeAffinity 用的是 Exists,不能给无卡节点发标签)。
- 探测 offline / 采集失败 → 不动标签:探针死了不等于卡没了,避免误清库存。
- 幂等:标签已一致时不调 kubectl。掉卡自愈(PCI rescan)后下一轮自动改回。

用法:python3 node_label_sync.py [--once];systemd timer 每 5 分钟跑一次。
日志 /opt/yatterra/node_label_sync.log。
"""
import json
import logging
import os
import subprocess
import sys
import time

import fleet_monitor
import nodes
import locks
import logutil

LOG_PATH = os.environ.get('YATTERRA_NODE_LABEL_LOG',
                          '/opt/yatterra/node_label_sync.log')
KUBE_TIMEOUT = 20

log = logging.getLogger('node_label_sync')


def _run(cmd, timeout=KUBE_TIMEOUT):
    """subprocess.run 封装:返回 (ok, stdout)。"""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode == 0, (r.stdout or '').strip()
    except (OSError, subprocess.TimeoutExpired):
        return False, ''


def _k8s_nodes():
    """{k8s 节点名: {yatterra/node 值, yatterra/gpu.count, yatterra/gpu.models}}。"""
    ok, out = _run(['kubectl', 'get', 'nodes', '-o', 'json'])
    if not ok:
        return {}
    try:
        items = json.loads(out).get('items', [])
    except ValueError:
        return {}
    result = {}
    for item in items:
        name = (item.get('metadata') or {}).get('name') or ''
        labels = (item.get('metadata') or {}).get('labels') or {}
        if name:
            result[name] = {
                'placement': labels.get('yatterra/node', ''),
                'gpu.count': labels.get('yatterra/gpu.count'),
                'gpu.models': labels.get('yatterra/gpu.models'),
            }
    return result


def _fleet_gpu_inventory():
    """{fleet 主机名: {count, models, online}} — 取 Store 里每个主机最新样本。"""
    store = fleet_monitor.Store()
    try:
        inventory = fleet_monitor.inventory()
    except Exception as exc:
        log.warning('fleet inventory 读取失败: %s', exc)
        return {}
    out = {}
    for cfg in inventory:
        name = cfg['id']
        sample = store.latest(name)
        if not sample:
            continue
        data = sample.get('data') or {}
        gpus = data.get('gpus') or []
        models = sorted({str(g.get('name') or '').replace(' ', '-') for g in gpus if g.get('name')})
        out[name] = {
            'count': len(gpus),
            'models': '-'.join(models) if models else '',
            'online': sample.get('status') in ('online', 'partial'),
        }
    return out


def _desired_labels(fleet_name, inv):
    """该 fleet 主机应有的 (gpu.count, gpu.models);None 表示不动。"""
    rec = inv.get(fleet_name)
    if not rec or not rec['online']:
        return None
    if rec['count'] > 0:
        return str(rec['count']), rec['models']
    return '', ''


def tick():
    """一轮同步。返回变更的节点数。"""
    with locks.try_lock("node_label_sync") as acquired:
        if not acquired:
            log.info('node_label_sync: 另一个实例正在运行,跳过本轮')
            return 0
        return _tick_locked()


def _tick_locked():
    k8s = _k8s_nodes()
    if not k8s:
        log.warning('kubectl 节点列表不可用,跳过本轮')
        return 0
    inv = _fleet_gpu_inventory()
    changed = 0
    for node_name, info in k8s.items():
        # fleet 样本名:平台节点用 local 样本,agent 用 yatterra/node 值
        placement = info['placement']
        if not placement:
            # 未打 yatterra/node 标签的节点不在平台注册表里,跳过
            log.debug('节点 %s 无 yatterra/node 标签,跳过', node_name)
            continue
        fleet_name = 'local' if placement == nodes.DEFAULT_NODE else placement
        desired = _desired_labels(fleet_name, inv)
        if desired is None:
            log.info('%s: fleet 样本 %s 不可用/离线,标签保持不变', node_name, fleet_name)
            continue
        want_count, want_models = desired
        have_count = info['gpu.count']
        have_models = info.get('gpu.models')
        if want_count and (have_count != want_count or have_models != want_models):
            ok, _ = _run(['kubectl', 'label', 'node', node_name,
                          f'yatterra/gpu.count={want_count}',
                          f'yatterra/gpu.models={want_models}',
                          '--overwrite'])
            if ok:
                log.info('%s: gpu.count %s → %s, models %r → %r', node_name,
                         have_count, want_count, have_models, want_models)
                changed += 1
            else:
                log.error('%s: 打标签失败', node_name)
        elif not want_count and have_count is not None:
            ok, _ = _run(['kubectl', 'label', 'node', node_name,
                          'yatterra/gpu.count-', 'yatterra/gpu.models-'])
            if ok:
                log.info('%s: 探测无 GPU,清除 gpu.count 标签(原 %s)', node_name, have_count)
                changed += 1
            else:
                log.error('%s: 清标签失败', node_name)
    changed += _sync_profiles(inv)
    return changed


def _sync_profiles(inv):
    """把 online 主机的 GPU 数写进 nodes.json 的 gpu_ids(调库存→调度注入)。

    与标签同语义:online 且有卡 → gpu_ids=[0..N-1];online 且无卡 → []
    (防止调度器把 pod 注到已掉卡/已移除的索引上);offline 不动 —— 探针
    死了不等于卡没了。只更新已注册的 profile 键,不凭探测数据新增节点
    (新节点走 node_join)。gpu_ids 有变化才写,幂等。返回变更条数。
    """
    updates = {}
    profiles = nodes._load()
    for key, prof in profiles.items():
        if prof.get("k8s_node"):
            continue  # 放置别名(如 npu)不是机器,不参与库存对账
        # 远端节点按 ssh_host 对 fleet 样本;平台节点用 local 样本。
        fleet_name = prof.get("ssh_host") or ("local" if key == nodes.DEFAULT_NODE else None)
        if not fleet_name or fleet_name not in inv or not inv[fleet_name]["online"]:
            continue
        want = list(range(inv[fleet_name]["count"]))
        if "gpu_ids" in prof and list(prof["gpu_ids"]) == want:
            continue
        updates[key] = {"gpu_ids": want}
    if not updates:
        return 0
    ok, path = nodes.update_profiles(updates)
    if not ok:
        log.error("nodes.json 写入失败: %s", path)
        return 0
    for key, patch in updates.items():
        log.info("profile %s: gpu_ids -> %s", key, patch["gpu_ids"])
    return len(updates)


class _LogutilHandler(logging.Handler):
    """Write records through logutil so timer runs rotate safely across procs."""

    def emit(self, record):
        try:
            logutil.write(LOG_PATH, self.format(record) + '\n')
        except Exception:
            pass


def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--once', action='store_true', help='只跑一轮')
    parser.add_argument('--interval', type=int, default=300)
    args = parser.parse_args()
    root_logger = logging.getLogger()
    if not root_logger.handlers:
        root_logger.setLevel(logging.INFO)
        fmt = logging.Formatter('%(asctime)s %(levelname)s %(message)s')
        file_handler = _LogutilHandler()
        file_handler.setFormatter(fmt)
        stream_handler = logging.StreamHandler(sys.stdout)
        stream_handler.setFormatter(fmt)
        root_logger.addHandler(file_handler)
        root_logger.addHandler(stream_handler)
    while True:
        started = time.monotonic()
        try:
            tick()
        except Exception:
            log.exception('同步失败')
            if args.once:
                raise
        if args.once:
            break
        time.sleep(max(30, args.interval - (time.monotonic() - started)))


if __name__ == '__main__':
    main()
