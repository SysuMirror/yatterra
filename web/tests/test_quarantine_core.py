import copy, os, sys, tempfile, unittest
from unittest import mock
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import siteconf
_tmp=tempfile.TemporaryDirectory()
_ORIG_PATH = siteconf.path
import runtime_db
os.environ['YATTERRA_QUARANTINE_BACKEND']='sqlite'
import quarantine_store, quarantine, req_estimate


def setUpModule():
    # Scope the path redirect to *this module's* tests. Patching siteconf.path at
    # import time leaks into every other test module (discovery imports them all
    # before running any), so an earlier `<MagicMock>`-style clobber would break
    # unrelated modules that call siteconf.path/acquire_file_lock afterwards.
    siteconf.path = lambda *p: os.path.join(_tmp.name, *p)


def tearDownModule():
    siteconf.path = _ORIG_PATH

class QuarantineTest(unittest.TestCase):
    def setUp(self):
        try: os.unlink(siteconf.path('runtime.sqlite3'))
        except OSError: pass
        quarantine_store._ready=False
        self.state={'groups':{'a':{'name':'a','type':'cpu','cpu':'2','mem':'4Gi','storage':'10Gi'},
                              'b':{'name':'b','type':'gpu','cpu':'4','mem':'16Gi','gpus':[0]}}}
        self.p=mock.patch('groups.load_state',return_value=copy.deepcopy(self.state)); self.p.start()
    def tearDown(self): self.p.stop()
    def row(self): return quarantine.create_draft('a',{'cpu':'500m','mem':'2Gi'},'key',reason='test')
    def test_idempotency_draft_confirm(self):
        a=self.row(); b=quarantine.by_idempotency('key'); self.assertEqual(a['id'],b['id'])
        self.assertEqual(a['idem'],'key')
        with self.assertRaises(ValueError): quarantine.confirm(a['id'],expected_generation=2)
        self.assertEqual(quarantine.confirm(a['id'],expected_generation=1)['status'],'confirm_queue')
    def test_gpu_metadata_preserved(self):
        r=quarantine.create_draft('b',{'cpu':'10m'},'g',reason='test')
        self.assertEqual(r['target']['type'],'gpu'); self.assertEqual(r['target']['gpus'],[0])
        self.assertEqual(r['original']['cpu'],'4')
    def test_guard_and_member(self):
        self.row(); self.assertFalse(quarantine.member_status('a')['quarantined'])
        q=quarantine.confirm(self.row()['id'])
        with self.assertRaises(PermissionError): quarantine.assert_mutable('a')
        self.assertEqual(quarantine.member_status('a')['reason'],'test')
        quarantine.release(q['id'],'test release'); self.assertEqual(quarantine.member_status('a')['status'],'releasing')
    def test_cpu_deterministic_memory_preserved(self):
        g=dict(self.state['groups']['a'], _quarantined=True)
        cpu,mem,storage=req_estimate.request_for(g)
        self.assertEqual(cpu,'10m'); self.assertEqual(mem,'2Gi'); self.assertEqual(storage,'64Mi')
    def test_manifest_projection_cpu_gpu_and_normal_compat(self):
        import groups
        g=dict(self.state['groups']['a'], password='x', node='auto')
        normal=groups.deployment_yaml(g)
        self.assertNotIn('cpu: "10m"', normal)
        q=groups.deployment_yaml(dict(g,_quarantined=True))
        self.assertIn('cpu: "10m"', q)
        self.assertEqual(q.count('cpu: "10m"'),2)
        gpu=dict(self.state['groups']['b'],password='x',node='auto',storage='10Gi',_quarantined=True)
        text=groups.deployment_yaml(gpu)
        self.assertNotIn('runtimeClassName: nvidia',text)
        self.assertNotIn('NVIDIA_VISIBLE_DEVICES',text)
        self.assertNotIn('yatterra/gpu.count',text)
        self.assertIn('cpu: "10m"',text)

    def test_lease(self):
        q=self.row(); quarantine.confirm(q['id'])
        self.assertTrue(quarantine_store.claim(q['id'],'one'))
        self.assertFalse(quarantine_store.claim(q['id'],'two'))
        quarantine_store.update(q['id'],lease_until=0)
        self.assertEqual(quarantine_store.retry_expired(),0)
    def test_release_returns_row(self):
        q=self.row(); quarantine.confirm(q['id']); self.assertIsInstance(quarantine.release(q['id'],'test release'),dict)

    def test_concurrent_confirm_and_idem_immutable(self):
        from concurrent.futures import ThreadPoolExecutor
        q=self.row()
        def one(i):
            try: return quarantine.confirm(q['id'],'confirm-key',1)['status']
            except ValueError: return 'conflict'
        with ThreadPoolExecutor(max_workers=8) as ex:
            self.assertEqual(set(ex.map(one,range(16))),{'confirm_queue'})
        self.assertEqual(quarantine.confirm(q['id'],'confirm-key',1)['status'],'confirm_queue')
        self.assertEqual(quarantine_store.by_idem('confirm-key')['idem'],'confirm-key')
        self.assertEqual([s['step'] for s in quarantine_store.steps(q['id'])].count('confirm'),1)
        with self.assertRaises(ValueError): quarantine.confirm(q['id'],'different-key',1)
    def test_lease_owner_fencing_and_atomic_journal(self):
        from concurrent.futures import ThreadPoolExecutor
        q=self.row(); quarantine.confirm(q['id'])
        self.assertTrue(quarantine_store.claim(q['id'],'one'))
        self.assertFalse(quarantine_store.claim(q['id'],'two'))
        self.assertFalse(quarantine_store.renew(q['id'],'two'))
        self.assertEqual(quarantine_store.update(q['id'],expected_owner='two',status='active'),0)
        with ThreadPoolExecutor(max_workers=8) as ex:
            list(ex.map(lambda i: quarantine_store.journal(q['id'],'event',str(i)),range(30)))
        seqs=[s for s in quarantine_store.steps(q['id']) if s['step']=='event']
        self.assertEqual(len(seqs),30)
        quarantine_store.release_lease(q['id'],'two')
        self.assertTrue(quarantine_store.renew(q['id'],'one'))
        quarantine_store.release_lease(q['id'],'one')
        self.assertTrue(quarantine_store.claim(q['id'],'two'))
    def test_sanitized_dto_and_truthful_containment(self):
        q=quarantine.create('a',{},'secret-key',reason='token=abcdefghijklmnop',
                            options={'cpu_minutes':999,'password':'raw-secret'},
                            exposure_ids=['e1'])
        dto=quarantine.dto(quarantine.get(q['id']))
        self.assertNotIn('raw-secret',str(dto)); self.assertNotIn('abcdefghijklmnop',str(dto))
        self.assertNotIn('original',dto); self.assertNotIn('target_config',dto)
        self.assertEqual(dto['policy']['cpu'],'10m'); self.assertTrue(dto['options_accepted_but_ignored'])
        self.assertFalse(dto['safe']); self.assertFalse(dto['partial'])
        quarantine.confirm(q['id'],'secret-key',1)
        quarantine_store.journal(q['id'],'egress_denied')
        c=quarantine.containment(quarantine.get(q['id']))
        self.assertTrue(c['partial']); self.assertFalse(c['safe'])
    def test_evidence_snapshot_immutable_and_projection_preview(self):
        q=quarantine.create('a',{},'ev',reason='test',exposure_ids=['e1'],location_ids=['l1'])
        ev=quarantine_store.get(q['id'])['evidence']
        self.assertEqual(ev['exposure_ids'],['e1']); self.assertEqual(ev['location_ids'],['l1'])
        self.assertEqual(ev['policy']['cpu'],'10m')
        q2=quarantine.create('b',{},'ev2',reason='test')
        self.assertEqual(quarantine_store.get(q2['id'])['evidence']['exposure_ids'],[])
        p=quarantine.preview('a',{'cpu':'99'})
        self.assertEqual(p['cpu'],'10m'); self.assertTrue(p['deny_egress']); self.assertTrue(p['disable_gpu'])
    def test_explicit_retry_release_reasons(self):
        q=self.row(); quarantine.confirm(q['id'])
        with self.assertRaises(ValueError): quarantine.release(q['id'],'')
        quarantine_store.update(q['id'],status='failed')
        with self.assertRaises(ValueError): quarantine.retry(q['id'],'')
        self.assertEqual(quarantine.retry(q['id'],'fixed')['status'],'confirm_queue')

if __name__=='__main__': unittest.main()

class WorkerTest(unittest.TestCase):
    def setUp(self):
        self.store=mock.patch('quarantine_worker.quarantine_store')
        self.s=self.store.start(); q='q'; self.q=q
        self.s.get.return_value={'id':q,'status':'confirm_queue','group_name':'a','original':{'type':'cpu','gpus':[]},'target':{}}
        self.s.steps.return_value=[]
        self.s.claim.return_value=True; self.s.renew.return_value=True
        self.net=mock.patch('quarantine_worker.network_policy').start()
        self.net.get.return_value=None
        self.addCleanup(mock.patch.stopall)
    def tearDown(self): self.store.stop()
    @mock.patch('quarantine_worker._verify',return_value={})
    @mock.patch('quarantine_worker._apply')
    def test_order_and_replay(self,apply,verify):
        import quarantine_worker
        quarantine_worker.run_one(self.q)
        self.assertEqual([c[0] for c in self.net.method_calls],['get','apply'])
        apply.assert_called_once(); self.assertTrue(any(c.kwargs.get('status')=='active' for c in self.s.update.call_args_list))
    @mock.patch('quarantine_worker.groups._group_pods',return_value=(1,'Running',True,''))
    @mock.patch('quarantine_worker.groups.load_state')
    def test_verify_accepts_api_omitted_empty_egress(self,state,pods):
        import quarantine_worker
        state.return_value={'groups':{'a':{'type':'cpu','cpu':'2','gpus':[]}}}
        row={'group_name':'a','original':{'type':'cpu','gpus':[]}}
        dep={'spec':{'template':{'spec':{'containers':[{'resources':{'requests':{'cpu':'10m'},'limits':{'cpu':'10m'}},'volumeMounts':[{'mountPath':'/home/cloud'},{'mountPath':'/shared'}]}]}}}}
        with mock.patch('quarantine_worker._manifest',return_value=dep), \
             mock.patch('quarantine_worker.network_policy.get',return_value={'spec':{'policyTypes':['Egress']}}):
            self.assertTrue(quarantine_worker._verify(row)['ready'])
            state.return_value={'groups':{'a':{'type':'cpu','cpu':'2','gpus':[]}}}
            dep['spec']['template']['spec']['containers'][0]['resources']={'requests':{'cpu':'2'},'limits':{'cpu':'2'}}
            self.assertEqual(quarantine_worker._verify(row,released=True)['cpu_limit'],'2')

    @mock.patch('quarantine_worker._verify',side_effect=RuntimeError('bad'))
    @mock.patch('quarantine_worker._apply')
    def test_failure_and_lease_cleanup(self,apply,verify):
        import quarantine_worker
        quarantine_worker.run_one(self.q)
        self.assertTrue(any(c.kwargs.get('status')=='failed' for c in self.s.update.call_args_list))
        self.s.release_lease.assert_called_once()
        self.assertEqual(self.s.release_lease.call_args.args[0],self.q)
