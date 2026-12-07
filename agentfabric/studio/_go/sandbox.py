"""Phase H sandbox-shaped adapter; authorization and lease renewal remain Python-owned."""
import base64
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
import time
import re
from .client import Runner

class ExecutionUncertain(RuntimeError): pass
class RunnerBusy(RuntimeError): pass
class RunnerUnavailable(RuntimeError): pass

def deadline_identity(value):
    match=re.fullmatch(r'(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?(Z|[+-]\d\d:\d\d)',value)
    if not match:raise ValueError('invalid_deadline')
    second=datetime.fromisoformat(match[1]+match[3].replace('Z','+00:00')).astimezone(timezone.utc)
    return second,(match[2] or '').ljust(9,'0')

@dataclass(frozen=True)
class Limits:
    memory_mb:int=128
    cpus:float=.5
    pids:int=32
    timeout_s:float=20
    tmpfs_mb:int=16
    output_bytes:int=65536

@dataclass
class SandboxResult:
    exit_code:int|None
    timed_out:bool
    oom_killed:bool
    output_truncated:bool
    stdout_tail:str
    stderr_tail:str
    payload:dict|None
    duration_ms:int
    isolation:dict=field(default_factory=dict)
    attestation:dict=field(default_factory=dict)

def artifact(path,content):
    return {'path':path,'sha256':hashlib.sha256(content).hexdigest(),'data':base64.b64encode(content).decode()}

class GoSandbox:
    mode='go-docker'
    def __init__(self,socket,image,*,workspace_id,execution_id,ownership_epoch,authorization_context,
                 deadline,check_ownership,entrypoint=('python','-I','/opt/af/entry.py')):
        self.client=Runner(socket);self.image=image;self.workspace=workspace_id;self.execution_id=execution_id
        self.epoch=ownership_epoch;self.authorization=authorization_context;self.deadline=deadline
        self.check=check_ownership;self.entrypoint=list(entrypoint)
    def available(self):
        try:
            h=self.client.call('GET','/v1/health');return bool(h['enabled'] and h['ready']),'runner_capacity_available' if h['active']<h['capacity'] else 'runner_busy'
        except (OSError,ValueError):return False,'runner_unavailable'
    def run(self,harness_code,fixtures,limits=Limits()):
        if limits.tmpfs_mb!=16:raise ValueError('unsupported_tmpfs_limit')
        self.check()  # Phase H's LeaseKeeper must continue on its own DB connection.
        inputs=[artifact('harness.py',harness_code.encode()),artifact('fixtures.json',json.dumps(fixtures,sort_keys=True).encode())]
        req={'version':1,'execution_id':self.execution_id,'workspace':self.workspace,'ownership_epoch':self.epoch,
             'authorization_context':self.authorization,'image':self.image,'argv':self.entrypoint,'deadline':self.deadline,
             'memory_bytes':limits.memory_mb*1024*1024,'cpus':limits.cpus,'pids':limits.pids,'output_bytes':limits.output_bytes,'inputs':inputs}
        req['timeout_seconds']=limits.timeout_s
        start=time.monotonic()
        try:
            try: response=self.client.submit(req)
            except OSError:response=self.client.get(self.execution_id) # lost submit response never creates a new ID
        except ValueError as e:
            if str(e)=='capacity_exhausted':raise RunnerBusy(str(e)) from e
            raise RunnerUnavailable(str(e)) from e
        while True:
            record=response['record'];identity=record['request']
            for key in ('execution_id','workspace','ownership_epoch','authorization_context','image','argv','memory_bytes','cpus','pids','output_bytes','inputs'):
                if identity.get(key)!=req.get(key):raise ValueError('response_identity_mismatch')
            if identity.get('timeout_seconds')!=limits.timeout_s or deadline_identity(identity['deadline'])!=deadline_identity(self.deadline):raise ValueError('response_identity_mismatch')
            try:self.check()
            except Exception as lost:
                try:self.client.cancel(self.execution_id,self.epoch)
                except (OSError,ValueError) as error:raise ExecutionUncertain('cancel_unconfirmed') from lost
                raise
            if record['status'] not in ('accepted','running'):break
            time.sleep(.02);response=self.client.get(self.execution_id)
        if record['status']=='uncertain':raise ExecutionUncertain(record.get('error','uncertain'))
        inspect=json.loads(record.get('host_inspect') and json.dumps(record['host_inspect']) or '[{}]')[0]
        output=record.get('stdout',record['output']);payload=None
        for line in reversed(output.splitlines()):
            if line.startswith('AF_RESULT:'):
                try:payload=json.loads(line[len('AF_RESULT:'):])
                except ValueError:pass
                break
        self.check()  # never publish authoritative business outcomes from here
        return SandboxResult(record['exit_code'],False,bool(inspect.get('State',{}).get('OOMKilled')),record['output_truncated'],output[-2000:],record.get('stderr','')[-2000:],payload,
                             int((time.monotonic()-start)*1000),{'backend':'go-docker','image':self.image,'memory_mb':limits.memory_mb,'cpus':limits.cpus,'pids':limits.pids,'timeout_s':limits.timeout_s},
                             {'attested':record['attested'],'request_digest':record['request_digest'],'checks':{'host_configuration':record['attested']}})
