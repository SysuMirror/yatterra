import copy, os, sys, tempfile, unittest
from unittest import mock
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import siteconf
_tmp=tempfile.TemporaryDirectory()
siteconf.path=lambda p: os.path.join(_tmp.name,p)
import runtime_db
os.environ['YATTERRA_QUARANTINE_BACKEND']='sqlite'
import quarantine_store, quarantine, req_estimate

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
        r=quarantine.create_draft('b',{'cpu':'10m'},'g')
        self.assertEqual(r['target']['type'],'gpu'); self.assertEqual(r['target']['gpus'],[0])
        self.assertEqual(r['original']['cpu'],'4')
    def test_guard_and_member(self):
        self.row(); self.assertFalse(quarantine.member_status('a')['quarantined'])
        q=quarantine.confirm(self.row()['id'])
        with self.assertRaises(PermissionError): quarantine.assert_mutable('a')
        self.assertEqual(quarantine.member_status('a')['reason'],'test')
        quarantine.release(q['id']); self.assertEqual(quarantine.member_status('a')['status'],'releasing')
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
        self.assertEqual(quarantine_store.retry_expired(),[])
    def test_release_returns_row(self):
        q=self.row(); quarantine.confirm(q['id']); self.assertIsInstance(quarantine.release(q['id']),dict)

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
        apply.assert_called_once(); self.s.update.assert_any_call(self.q,status='active')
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
        self.s.update.assert_any_call(self.q,status='failed',error='bad')
        self.s.release_lease.assert_called_once_with(self.q)
