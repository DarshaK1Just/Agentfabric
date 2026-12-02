"""Author integration tests: actual API process, Unix runner and real Docker."""
import importlib.util
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
import httpx
from .test_runner_protocol import RunnerCase, SECRET, ex
from .test_dispatch import actions
from agentfabric.studio.auth import Principal

class GoBridgeTests(RunnerCase):
    def test_real_execution_registers_artifact_and_exact_retry_does_not_dispatch(self):
        self.assertIsNotNone(importlib.util.find_spec('agentfabric.studio.go_bridge'), 'protocol bridge is missing')
        from agentfabric.studio.go_bridge import GoBridge, BridgeUncertain, PublicationIncomplete, AuthorityRejected
        image=os.environ.get('AF_SANDBOX_IMAGE')
        binary=os.environ.get('AF_GO_BINARY')
        if not image or not binary:self.skipTest('AF_SANDBOX_IMAGE and AF_GO_BINARY required')
        with tempfile.TemporaryDirectory(prefix='af-bridge-') as tmp:
            sock=str(Path(tmp)/'runner.sock')
            # Never give the supervisor the Python master execution secret.
            env={k:v for k,v in os.environ.items() if k!='AGENTFABRIC_EXECUTION_SECRET'}
            runner=subprocess.Popen([binary,'-initialize','-state',tmp,'-socket',sock,'-workspace',self.workspace,'-enable-docker'],env=env,stderr=subprocess.DEVNULL)
            self.addCleanup(lambda:runner.poll() is None and (runner.terminate(),runner.wait(timeout=27)))
            from agentfabric.studio._go.client import Runner
            local=Runner(sock)
            for _ in range(100):
                try:health=local.call('GET','/v1/health');break
                except OSError:time.sleep(.02)
            with socket.socket() as s:s.bind(('127.0.0.1',0));port=s.getsockname()[1]
            server=subprocess.Popen([sys.executable,'-m','agentfabric.studio','serve','--port',str(port),'--data-dir',str(self.data_dir)],env={**self.server_env(),'AGENTFABRIC_EXECUTION_SECRET':SECRET},stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            self.addCleanup(lambda:server.poll() is None and (server.terminate(),server.wait(timeout=10)))
            url=f'http://127.0.0.1:{port}'
            for _ in range(100):
                try:
                    if httpx.get(url+'/v1/health').status_code==200:break
                except httpx.HTTPError:pass
                time.sleep(.03)
            bridge=GoBridge(url,self.op_key,self.token(),self.workspace,self.claim_body(),sock,health['instance_id'],image)
            code='def run(ctx):\n    return {"answer": 42}\n'
            args=bridge.workload_identity(code,{})
            policy,_=actions.register_policy(self.conn,self.workspace,'go-execution',{'policy_version':1,'rules':[{'id':'harness','tool':'execute_harness','environments':['staging'],'decision':'allow'}]})
            auth,_=actions.create_request(self.conn,Principal(self.workspace,'bridge-test','operator'),policy,'execute_harness','staging',args,self.claim1['id'],uuid.uuid4().hex,'go_runner')
            operation=dict(op_id='go-bridge-test',tool='execute_harness',provider='go_runner',environment='staging',args=args,authorization_id=auth['id'])
            result=bridge.execute(code,{},operation,deadline_seconds=60)
            self.assertEqual(result['sandbox'].payload['outcome']['result'],{'answer':42})
            self.assertTrue(result['artifact']['integrity_verified'])
            self.assertFalse(result['artifact']['business_outcome_verified'])
            download=self.get('/v1/artifacts/'+result['artifact']['id']+'/content')
            self.assertEqual(download.status_code,200,download.text[:200])
            import hashlib
            self.assertEqual(hashlib.sha256(download.content).hexdigest(),result['artifact']['sha256'])
            again=bridge.execute(code,{},operation,deadline_seconds=60)
            self.assertEqual(again['artifact']['id'],result['artifact']['id'])
            self.assertEqual(again['execution_id'],result['execution_id'])
            self.assertEqual(self.conn.execute('SELECT attempts FROM effect_intents WHERE op_id=?',('go-bridge-test',)).fetchone()[0],1)
            self.assertEqual(len(self.get('/v1/artifacts').json()['items']),1)

            # Lost registration response: real server commits, caller loses acknowledgement.
            original=bridge.call
            lost=[False]
            def lose_registration(method,path,*a,**kw):
                value=original(method,path,*a,**kw)
                if path.endswith('/register') and not lost[0]:
                    lost[0]=True
                    raise BridgeUncertain('injected lost registration response')
                return value
            bridge.call=lose_registration
            with self.assertRaises(PublicationIncomplete):
                bridge.execute(code,{},operation,deadline_seconds=60)
            bridge.call=original
            resumed=bridge.execute(code,{},operation,deadline_seconds=60)
            self.assertEqual(resumed['artifact']['id'],result['artifact']['id'])
            self.assertEqual(self.conn.execute('SELECT attempts FROM effect_intents WHERE op_id=?',('go-bridge-test',)).fetchone()[0],1)
            # Expected incarnation is external authority, never learned anew on restart.
            bad=GoBridge(url,self.op_key,self.token(),self.workspace,self.claim_body(),sock,'a'*64,image)
            with self.assertRaises(BridgeUncertain):bad.execute(code,{},operation)
            with self.assertRaises(ValueError):bridge.execute(code+'# changed',{},operation)
            # A valid token for job1 cannot admit another claimed job.
            job2,claim2=self.new_job('w2')
            foreign=GoBridge(url,self.op_key,self.token(),self.workspace,
                {'job_id':claim2['id'],'worker_id':'w2','lease_epoch':claim2['lease_epoch']},sock,health['instance_id'],image)
            with self.assertRaises(AuthorityRejected):foreign.execute(code,{},operation)
            # Download is workspace-scoped and rechecks actual stored bytes.
            _,other_key,_=self.make_workspace('other-download')
            self.assertEqual(self.get('/v1/artifacts/'+result['artifact']['id']+'/content',key=other_key).status_code,404)
            from agentfabric.studio.artifacts import LocalStore
            if isinstance(self.conn.files.store,LocalStore):
                stored=self.conn.files.store._path(self.workspace,result['artifact']['sha256'])
                original_bytes=stored.read_bytes()
                stored.write_bytes(b'corrupt')
                self.assertEqual(self.get('/v1/artifacts/'+result['artifact']['id']+'/content').status_code,422)
                stored.write_bytes(original_bytes)
            # No deadline extension to salvage late evidence publication.
            self.conn.execute('UPDATE jobs SET deadline_ts=0 WHERE id=?',(self.claim1['id'],))
            record=local.get(result['execution_id'])['record']
            with self.assertRaises(PublicationIncomplete):bridge.publish(result['execution_id'],record)
            self.assertEqual(self.conn.execute('SELECT deadline_ts FROM jobs WHERE id=?',(self.claim1['id'],)).fetchone()[0],0)
