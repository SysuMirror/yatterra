import os, tempfile, unittest
from contextlib import contextmanager
from unittest.mock import patch
import json, re, sqlite3, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pwa_alerts

class Alerts(unittest.TestCase):
 def setUp(self):
  self.env=patch.dict(os.environ,{'YATTERRA_PWA_ALERTS_BACKEND':'sqlite'}); self.env.start()
  self.t=tempfile.TemporaryDirectory(); self.db=os.path.join(self.t.name,'a.db')
  self.old=pwa_alerts.DB_PATH; pwa_alerts.DB_PATH=self.db; pwa_alerts.BAD_CONFIRMATIONS=2; pwa_alerts.init_db()
  self.sent=[]
  self.patch=patch.object(pwa_alerts,'_send',side_effect=lambda *a,**k:self.sent.append(a) or {'sent':1}); self.patch.start()
  self.state={'ok':True,'replicas':1,'readyReplicas':1,'phase':'Running'}
 def tearDown(self): self.patch.stop(); self.env.stop(); pwa_alerts.DB_PATH=self.old; self.t.cleanup()
 def test_startup_bad_quiet_then_edge_and_recovery(self):
  # 冻结时钟: pod-down event_key 含 int(updated) 秒级时间戳, 同秒内重复告警会
  # 命中同一 key 而被去重。不冻结时跨秒会额外触发一次, 测试随机变红。
  bad={'ok':True,'replicas':1,'readyReplicas':0,'phase':'CrashLoopBackOff'}
  with patch.object(pwa_alerts.time,'time',return_value=1000.0):
   self.assertFalse(pwa_alerts.observe_group('x',bad)); self.assertFalse(pwa_alerts.observe_group('x',bad)); self.assertEqual(len(self.sent),0)
   pwa_alerts.observe_group('x',self.state); pwa_alerts.observe_group('x',bad); self.assertFalse(self.sent)
   self.assertTrue(pwa_alerts.observe_group('x',bad)); self.assertEqual(len(self.sent),1)
   pwa_alerts.observe_group('x',self.state); pwa_alerts.observe_group('x',bad); pwa_alerts.observe_group('x',bad); self.assertEqual(len(self.sent),2)
 def test_unknown_and_intent_suppressed(self):
  self.assertFalse(pwa_alerts.observe_group('x',{'ok':False,'phase':'Unknown'}))
  pwa_alerts.set_intent('x',True)
  self.assertFalse(pwa_alerts.observe_group('x',{'ok':True,'replicas':1,'readyReplicas':0,'phase':'CrashLoopBackOff'})); self.assertFalse(self.sent)
 def test_recipients_policy(self):
  with patch.object(pwa_alerts.groups, 'load_state', return_value={'groups': {'g': {}}}), patch('users.list_users',return_value=[{'username':'a','role':'user'},{'username':'z','role':'admin'}]), patch('users.can_pod',side_effect=lambda u,p,l:u['username'] in ('a','z')):
   self.assertEqual(pwa_alerts._recipients('g'),{'a','z'})
 def test_webhook_claim_and_queue(self):
  payload={'_delivery_id':'d1','commits':[{'message':'fix'}]}
  self.assertTrue(pwa_alerts.enqueue_webhook('g',{'name':'d'},'r','main',payload)); self.assertFalse(pwa_alerts.enqueue_webhook('g',{'name':'d'},'r','main',payload))
  self.assertEqual(pwa_alerts.process_webhook_queue_once(),1); self.assertEqual(pwa_alerts.process_webhook_queue_once(),0)

 def _claim(self, key, kind, group, recipients):
  self.assertTrue(pwa_alerts._claim_alert(key, kind, group, {'title': key}, recipients))

 def test_events_are_scoped_to_recipients(self):
  # pod 事件只对成员可见; 显式广播(recipients=None/NULL 且 kind=broadcast)人人可见
  self._claim('pod-down:g:1', 'pod-down', 'g', ['alice','bob'])
  self._claim('broadcast:1', 'broadcast', '*', None)
  keys_alice = {e['event_key'] for e in pwa_alerts.list_events('alice')[0]}
  keys_carol = {e['event_key'] for e in pwa_alerts.list_events('carol')[0]}
  self.assertEqual(keys_alice, {'pod-down:g:1','broadcast:1'})
  self.assertEqual(keys_carol, {'broadcast:1'})

 def test_admin_only_and_single_user_events(self):
  self._claim('cert:1', 'cert-expiry', 'platform', ['admin1'])
  self._claim('quota:1', 'quota-warn', 'alice', ['alice'])
  self._claim('pod-down:g:2', 'pod-down', 'g', ['alice','bob'])
  # admin 看得到 cert; 普通 a 看不到
  self.assertIn('cert:1', {e['event_key'] for e in pwa_alerts.list_events('admin1')[0]})
  self.assertNotIn('cert:1', {e['event_key'] for e in pwa_alerts.list_events('alice')[0]})
  # 单用户配额预警只有本人可见
  self.assertIn('quota:1', {e['event_key'] for e in pwa_alerts.list_events('alice')[0]})
  self.assertNotIn('quota:1', {e['event_key'] for e in pwa_alerts.list_events('bob')[0]})

 def test_per_user_read_state(self):
  self._claim('pod-down:g:3', 'pod-down', 'g', ['alice','bob'])
  self._claim('broadcast:2', 'broadcast', '*', None)
  # alice 读掉 pod 事件 → 她的未读=1(广播), bob 未读仍=2
  self.assertEqual(pwa_alerts.mark_read('alice', event_keys=['pod-down:g:3']), 1)
  self.assertEqual(pwa_alerts.list_events('alice')[2], 1)
  self.assertEqual(pwa_alerts.list_events('bob')[2], 2)
  alice = {e['event_key']: e['read'] for e in pwa_alerts.list_events('alice')[0]}
  self.assertTrue(alice['pod-down:g:3']); self.assertFalse(alice['broadcast:2'])
  # 幂等: 重复标记不再计数
  self.assertEqual(pwa_alerts.mark_read('alice', event_keys=['pod-down:g:3']), 0)

 def test_mark_all_only_touches_visible(self):
  self._claim('pod-down:g:4', 'pod-down', 'g', ['alice','bob'])
  self._claim('cert:2', 'cert-expiry', 'platform', ['admin1'])
  # carol 什么都看不到 → 全部已读不产生任何行
  self.assertEqual(pwa_alerts.mark_read('carol', all=True), 0)
  # alice 只能标记到自己可见的那条
  self.assertEqual(pwa_alerts.mark_read('alice', all=True), 1)
  self.assertEqual(pwa_alerts.list_events('alice')[2], 0)
  self.assertEqual(pwa_alerts.list_events('bob')[2], 1)
  self.assertEqual(pwa_alerts.list_events('admin1')[2], 1)

 def test_kind_filter_and_unread_are_user_scoped(self):
  self._claim('pod-down:g:5', 'pod-down', 'g', ['alice'])
  self._claim('deploy:g:5', 'deploy-webhook', 'g', ['alice'])
  evs, total, unread = pwa_alerts.list_events('alice', kind='pod-down')
  self.assertEqual([e['event_key'] for e in evs], ['pod-down:g:5'])
  self.assertEqual(total, 1)      # kind 过滤后的可见条数
  self.assertEqual(unread, 2)     # 未读角标不看 kind

 def test_legacy_null_rows_hidden_except_explicit_broadcast(self):
  # 旧版 recipients NULL 的非广播行不再人人可见
  self._claim('legacy:pod:null', 'pod-down', 'g', None)
  self._claim('legacy:billing:null', 'billing-low', 'g', None)
  # 显式广播仍全员可见
  self._claim('broadcast:legacy', 'broadcast', '*', None)
  # 空收件人列表 "[]" 对任何人不可见(含广播 kind)
  self._claim('empty:pod', 'pod-down', 'g', [])
  self._claim('empty:broadcast', 'broadcast', '*', [])
  keys_alice = {e['event_key'] for e in pwa_alerts.list_events('alice')[0]}
  keys_carol = {e['event_key'] for e in pwa_alerts.list_events('carol')[0]}
  self.assertEqual(keys_alice, {'broadcast:legacy'})
  self.assertEqual(keys_carol, {'broadcast:legacy'})
  # 直接校验标记语义: NULL/空字符串仅广播可见, '[]' 谁都不可见
  self.assertFalse(pwa_alerts._visible_to(
      {'kind': 'pod-down', 'recipients': None}, 'alice'))
  self.assertFalse(pwa_alerts._visible_to(
      {'kind': 'pod-down', 'recipients': ''}, 'alice'))
  self.assertTrue(pwa_alerts._visible_to(
      {'kind': 'broadcast', 'recipients': None}, 'alice'))
  self.assertTrue(pwa_alerts._visible_to(
      {'kind': 'broadcast', 'recipients': ''}, 'carol'))
  self.assertFalse(pwa_alerts._visible_to(
      {'kind': 'pod-down', 'recipients': '[]'}, 'alice'))
  self.assertFalse(pwa_alerts._visible_to(
      {'kind': 'broadcast', 'recipients': '[]'}, 'alice'))

 def test_backfill_legacy_recipients_group_user_admins(self):
  # 先以 recipients=None 写入旧版行(模拟迁移前遗留数据)
  for key, kind, group in (
      ('legacy:pod:1', 'pod-down', 'g'),
      ('legacy:pod:2', 'pod-recovery', 'g'),
      ('legacy:agent:1', 'agent-done', 'alice'),
      ('legacy:quota:1', 'quota-warn', 'bob'),
      ('legacy:agent-missing:1', 'agent-done', 'deleted-user'),
      ('legacy:cert:1', 'cert-expiry', 'platform'),
      ('legacy:empty:1', 'pod-down', 'emptygrp'),
      ('legacy:broadcast:1', 'broadcast', '*'),
  ):
   self._claim(key, kind, group, None)
  calls = []
  def fake_recipients(group):
   calls.append(group)
   return {'alice', 'bob'} if group == 'g' else set()
  users = [
      {'username': 'alice', 'role': 'user'},
      {'username': 'bob', 'role': 'user'},
      {'username': 'admin1', 'role': 'admin'},
      {'username': 'super1', 'role': 'super'},
      {'username': 'carol', 'role': 'user'},
  ]
  def fake_get_user(name):
   return next((u for u in users if u['username'] == name), None)
  with patch.object(pwa_alerts.groups, 'load_state',
                    return_value={'groups': {'g': {}, 'emptygrp': {}}}), \
       patch.object(pwa_alerts, '_recipients', side_effect=fake_recipients), \
       patch('users.list_users', return_value=users), \
       patch('users.get_user', side_effect=fake_get_user):
   res = pwa_alerts.backfill_legacy_recipients()
   res2 = pwa_alerts.backfill_legacy_recipients()
  self.assertEqual(res, {'scanned': 7, 'updated': 7, 'groups': 2,
                         'personal': 2, 'admins': 2, 'empty': 1, 'errors': 0})
  self.assertEqual(res2['scanned'], 0); self.assertEqual(res2['updated'], 0)
  self.assertEqual(sorted(calls), ['emptygrp', 'g'])  # 同组多行只解析一次
  with pwa_alerts._db() as db:
   rows = {r['event_key']: r['recipients'] for r in db.execute(
       'SELECT event_key, recipients FROM alert_event').fetchall()}
  self.assertEqual(json.loads(rows['legacy:pod:1']), ['alice', 'bob'])
  self.assertEqual(json.loads(rows['legacy:pod:2']), ['alice', 'bob'])
  self.assertEqual(json.loads(rows['legacy:agent:1']), ['alice'])
  self.assertEqual(json.loads(rows['legacy:quota:1']), ['bob'])
  self.assertEqual(json.loads(rows['legacy:cert:1']), ['admin1', 'super1'])
  self.assertEqual(json.loads(rows['legacy:agent-missing:1']),
                   ['admin1', 'super1'])
  self.assertEqual(rows['legacy:empty:1'], '[]')       # 空集合存 '[]' 非 NULL
  self.assertIsNone(rows['legacy:broadcast:1'])        # 显式广播保持 NULL
  def keys(user):
   return {e['event_key'] for e in pwa_alerts.list_events(user)[0]}
  self.assertEqual(keys('alice'), {'legacy:pod:1', 'legacy:pod:2',
                                   'legacy:agent:1', 'legacy:broadcast:1'})
  self.assertEqual(keys('bob'), {'legacy:pod:1', 'legacy:pod:2',
                                 'legacy:quota:1', 'legacy:broadcast:1'})
  self.assertEqual(keys('admin1'), {'legacy:cert:1', 'legacy:agent-missing:1',
                                    'legacy:broadcast:1'})
  self.assertEqual(keys('super1'), {'legacy:cert:1', 'legacy:agent-missing:1',
                                    'legacy:broadcast:1'})
  self.assertEqual(keys('carol'), {'legacy:broadcast:1'})

 def test_backfill_legacy_recipients_continues_on_row_failure(self):
  self._claim('legacy:bad-user:1', 'agent-done', 'ghost', None)
  self._claim('legacy:good-cert:1', 'cert-expiry', 'platform', None)
  self._claim('legacy:good-pod:1', 'pod-down', 'g', None)
  def flaky_get_user(name):
   if name == 'ghost':
    raise RuntimeError('users backend unavailable')
   return {'username': name, 'role': 'user'}
  with patch.object(pwa_alerts.groups, 'load_state',
                    return_value={'groups': {'g': {}}}), \
       patch.object(pwa_alerts, '_recipients', return_value={'alice'}), \
       patch('users.list_users',
             return_value=[{'username': 'admin1', 'role': 'admin'}]), \
       patch('users.get_user', side_effect=flaky_get_user):
   res = pwa_alerts.backfill_legacy_recipients()
  self.assertEqual(res, {'scanned': 3, 'updated': 2, 'groups': 1,
                         'personal': 0, 'admins': 1, 'empty': 0, 'errors': 1})
  with pwa_alerts._db() as db:
   rows = {r['event_key']: r['recipients'] for r in db.execute(
       'SELECT event_key, recipients FROM alert_event').fetchall()}
  self.assertIsNone(rows['legacy:bad-user:1'])  # 失败行保持 NULL 可重试
  self.assertEqual(json.loads(rows['legacy:good-pod:1']), ['alice'])
  self.assertEqual(json.loads(rows['legacy:good-cert:1']), ['admin1'])
class _DictCursor:
 """Execute emitted MySQL against SQLite after reversing the dialect adapter."""
 def __init__(self, cn): self.cur=cn.cursor(); self.rowcount=0
 def execute(self, sql, values):
  sql=sql.replace('%s','?')
  for name in pwa_alerts.MYSQL_TABLES:
   sql=re.sub(r'\brt_%s\b'%name,name,sql,flags=re.I)
  sql=re.sub(r'INSERT\s+IGNORE\s+INTO','INSERT OR IGNORE INTO',sql,flags=re.I)
  conflict={'pod_alert_state':'group_name','probe_state':'target','pod_restart_state':'pod_key'}
  for logical,key in conflict.items():
   if re.search(r'\b%s\b'%logical,sql):
    sql=sql.replace('ON DUPLICATE KEY UPDATE','ON CONFLICT(%s) DO UPDATE SET'%key)
  sql=re.sub(r'VALUES\((\w+)\)',r'excluded.\1',sql)
  self.cur.execute(sql,values); self.rowcount=self.cur.rowcount
 def executemany(self, sql, values):
  for value in values: self.execute(sql, value)
 def fetchall(self): return [dict(r) for r in self.cur.fetchall()]
 def fetchone(self):
  r=self.cur.fetchone(); return dict(r) if r is not None else None

class _Conn:
 def __init__(self,path): self.cn=sqlite3.connect(path); self.cn.row_factory=sqlite3.Row
 def cursor(self): return _DictCursor(self.cn)

class MySQLAlerts(Alerts):
 """Run the same behavioral contract against the MySQL SQL/transaction path."""
 def setUp(self):
  super().setUp()
  self.env=patch.dict(os.environ,{'YATTERRA_PWA_ALERTS_BACKEND':'mysql'}); self.env.start()
  @contextmanager
  def tx(name):
   cn=_Conn(self.db)
   try: yield cn,cn.cursor(); cn.cn.commit()
   except BaseException: cn.cn.rollback(); raise
   finally: cn.cn.close()
  self.tx=patch.object(pwa_alerts.runtime_db,'tx',side_effect=tx); self.tx.start()
  self.ddl=patch.object(pwa_alerts.runtime_db,'execute_ddl'); self.ddl_mock=self.ddl.start()
 def tearDown(self):
  self.ddl.stop(); self.tx.stop(); self.env.stop(); super().tearDown()
 def test_init_uses_mysql_schema_without_sqlite_file(self):
  pwa_alerts.init_db(); self.ddl_mock.assert_called_with('pwa_alerts',pwa_alerts.MYSQL_DDL)
  self.assertEqual(pwa_alerts.MYSQL_TABLES,('pod_alert_state','alert_event','webhook_queue','probe_state','pod_restart_state','alert_read'))
  for ddl in pwa_alerts.MYSQL_DDL: self.assertIn('ENGINE=InnoDB',ddl)
 def test_failed_webhook_send_retains_claimed_row(self):
  payload={'_delivery_id':'failed'}
  self.assertTrue(pwa_alerts.enqueue_webhook('g',{'name':'d'},'r','main',payload))
  with patch.object(pwa_alerts,'_send',side_effect=RuntimeError('send failed')):
   self.assertEqual(pwa_alerts.process_webhook_queue_once(),0)
  with pwa_alerts._db() as db:
   row=db.execute('SELECT * FROM webhook_queue').fetchone()
  self.assertIsNotNone(row); self.assertIsNotNone(row['claimed'])
  self.assertEqual(pwa_alerts.process_webhook_queue_once(),0)

class BackendSelection(unittest.TestCase):
 def test_default_and_override(self):
  with patch.dict(os.environ,{},clear=True):
   self.assertEqual(pwa_alerts.runtime_db.backend('pwa_alerts'),'sqlite')
   os.environ['YATTERRA_DB_BACKEND']='mysql'
   self.assertTrue(pwa_alerts._mysql())
   os.environ['YATTERRA_PWA_ALERTS_BACKEND']='sqlite'
   self.assertFalse(pwa_alerts._mysql())

if __name__=='__main__': unittest.main()
