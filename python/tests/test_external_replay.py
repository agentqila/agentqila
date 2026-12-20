"""Real, disposable pinned containers over the generic adapter protocol."""
import json
import shutil
import subprocess
import uuid

import pytest
from context_compiler.assurance import Refused,native
from context_compiler.external_replay import DockerRunner
from _scratch_pg import requires_postgres
from test_assurance_pg import pool, keys  # noqa: F401 - disposable DB and isolated encryption keys


@pytest.fixture(scope="module")
def image(tmp_path_factory):
    if not shutil.which("docker"):
        pytest.skip("Docker required for actual isolation verification")
    info=subprocess.run(["docker","info"],capture_output=True,timeout=20)
    if info.returncode:
        pytest.skip("Docker daemon unavailable")
    # A preinstalled base only; tests never pull an image or reach the network.
    base="contextcompiler-demo:latest"
    inspected=subprocess.run(["docker","image","inspect",base],capture_output=True,timeout=15)
    if inspected.returncode:
        pytest.skip("preinstalled Python test base contextcompiler-demo required")
    directory=tmp_path_factory.mktemp("cc-replay-image")
    (directory/"Dockerfile").write_text('FROM '+base+'\nCOPY adapter.py /cc-test-adapter.py\nENTRYPOINT ["python","-I","-u","/cc-test-adapter.py"]\n',encoding="utf-8")
    (directory/"adapter.py").write_text('''import json,sys,time,os,socket
start=json.loads(sys.stdin.readline())
value=start['input']
if value.get('sleep'): time.sleep(10)
if value.get('bad'): print('{"kind":"unmediated_side_effect"}',flush=True);sys.exit(0)
assert os.getuid()==65532
assert not os.path.exists('/var/run/docker.sock')
try:
    socket.create_connection(('1.1.1.1',80),timeout=.2)
except OSError: pass
else: raise RuntimeError('network available')
print(json.dumps({'kind':'model_request','request':{'prompt':value['prompt']}}),flush=True)
reply=json.loads(sys.stdin.readline())
print(json.dumps({'kind':'final_result','result':reply['response']}),flush=True)
assert json.loads(sys.stdin.readline())['kind']=='replay_complete'
''',encoding="utf-8")
    tag="cc-federation-replay-test:"+uuid.uuid4().hex
    built=subprocess.run(["docker","build","--pull=false","--network=none","-q","-t",tag,str(directory)],capture_output=True,text=True,timeout=120)
    assert built.returncode==0,built.stderr
    image_id=subprocess.check_output(["docker","image","inspect",tag,"--format","{{.Id}}"],text=True,timeout=15).strip()
    try:
        yield image_id
    finally:
        subprocess.run(["docker","image","rm",tag],capture_output=True,timeout=30)


def tape():
    return [{"kind":"model_request","request":{"prompt":"REPLAY-PRIVATE-CANARY"}},
            {"kind":"model_response","response":"owned-fixture"},
            {"kind":"final_result","result":"owned-fixture"}]


def test_actual_isolation_and_brokered_replay(image):
    result=DockerRunner().execute({"image":image,"timeout_s":5},{"prompt":"REPLAY-PRIVATE-CANARY"},tape())
    assert result["verification"]["verified"] and result["sandbox"]["verified"]
    assert result["sandbox"]["network"]=="none" and result["promotion_allowed"] is False
    inspected=subprocess.run(["docker","inspect",result["execution_id"]],capture_output=True,timeout=15)
    assert inspected.returncode!=0  # successful containers are removed too


@pytest.mark.parametrize("input_document,code",[
    ({"prompt":"different"},"replay_agent_diverged"),
    ({"bad":True},"replay_agent_diverged"),
    ({"sleep":True},"replay_timeout"),
])
def test_divergence_side_effects_and_timeout_refuse(image,input_document,code):
    with pytest.raises(Refused,match=code):
        DockerRunner().execute({"image":image,"timeout_s":1},input_document,tape())


def test_incomplete_tape_and_mutable_images_refuse_before_launch():
    with pytest.raises(Refused):
        native("replay_tape_validate",events=[{"kind":"model_request"},{"kind":"final_result"}])
    with pytest.raises(Refused,match="digest"):
        DockerRunner().execute({"image":"arbitrary:latest","timeout_s":1},{},tape())


def test_changed_sandbox_settings_are_not_evidence(image):
    runner=DockerRunner()
    plan=native("replay_plan",image=image,timeout_s=1,execution_id=str(uuid.uuid4()))
    container=runner._control(plan["argv"],limit=256).decode().strip()
    try:
        inspected=json.loads(runner._control(["inspect",container]))[0]
        assert native("replay_sandbox_check",image=image,inspection=inspected)["verified"]
        for field,value in (("Privileged",True),("NetworkMode","host"),("ReadonlyRootfs",False),("Binds",["/:/host"])):
            original=inspected["HostConfig"][field]
            inspected["HostConfig"][field]=value
            with pytest.raises(Refused): native("replay_sandbox_check",image=image,inspection=inspected)
            inspected["HostConfig"][field]=original
    finally:
        runner._control(["rm","--force",container])


@requires_postgres
def test_reviewed_workflow_replay_is_encrypted_and_profile_bound(pool,image):
    from context_compiler.assurance_service import Service
    with pool.connection() as conn,conn.transaction():
        s=Service(conn,"ws_default")
        profile=s.propose("replay_profile",{"origin":"owned-adapter","image":image,"timeout_s":5},"author")
        profile=s.registry_action("replay_profile",profile["object_id"],profile["revision"],"approve","reviewer")
        workflow=str(uuid.uuid4())
        snapshot={"schema":1,"messages":[{"role":"user","content":"REPLAY-PRIVATE-CANARY"}],"events":[],"case":None,
            "configuration":{"external_replay":{"schema":1,"profile_id":profile["object_id"],
                "initial_input":{"prompt":"REPLAY-PRIVATE-CANARY"},"events":tape()}}}
        version=s.workflows.append(workflow,None,snapshot,"author",capture_content=True)
        s.workflows.approve(workflow,version["version_id"],"reviewer")
        result=s.replay(workflow,version["version_id"],profile["object_id"],"operator")
        assert result["verified"] and result["promotion_allowed"] is False
        retained=s.store.get("replay_execution",result["execution_id"])
        assert retained["data"]["digest"]==version["digest"]
        assert retained["data"]["profile_revision"]==profile["revision"]
        assert retained["data"]["result"]["transcript"]["events"]==tape()
        raw=conn.execute("SELECT to_jsonb(r)::text FROM cc_assurance_records r WHERE object_id=%s",(result["execution_id"],)).fetchall()
        assert "REPLAY-PRIVATE-CANARY" not in repr(raw)
        s.registry_action("replay_profile",profile["object_id"],profile["revision"],"revoke","admin")
        with pytest.raises(Refused,match="registry_not_active"):
            s.replay(workflow,version["version_id"],profile["object_id"],"operator")
