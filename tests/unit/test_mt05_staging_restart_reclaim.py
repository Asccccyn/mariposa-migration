"""MT-05（复审 20261106，MA-04 后半）：stage 生命周期的启动收尾消费者。

真实进程见证（复审原法）：正式 ASGI 入口 prepare→stage 真实落盘 → SIGKILL
（字节已暂存、无任何清理出口执行）→ 新进程经正式 lifespan 启动 → **无需任何
新上传动作**，失主字节已被启动消费者回收。旧实现唯一消费者是下一次
upload_prepare：不再上传时孤立暂存字节无人收口（复审 probe 留 orphan 1）。
正常 finalize 路径的清理不受影响（既有 test_p7_staging_disk_sweep 覆盖）。
"""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path


def _env(tmp_path: Path) -> dict:
    repo = Path(__file__).resolve().parents[2]
    env = {k: os.environ[k] for k in ('PATH', 'HOME', 'TMPDIR', 'LANG') if k in os.environ}
    env.update(MARIPOSA_ROOT=str(tmp_path / 'data'),
               MARIPOSA_ALLOW_CREATE='1',
               MARIPOSA_SEMANTIC_PROVIDER='',
               MARIPOSA_RECALL_JUDGE_PROVIDER='disabled',
               PYTHONPATH=str(repo / 'backend'), PYTHONDONTWRITEBYTECODE='1')
    return env


def test_staged_media_reclaimed_by_restart_lifecycle_without_new_upload(tmp_path):
    repo = Path(__file__).resolve().parents[2]
    marker = tmp_path / 'staged.json'
    env = _env(tmp_path)
    env['AUDIT_STAGE_MARKER'] = str(marker)
    setup = '''
import json, os, time
from pathlib import Path
from fastapi.testclient import TestClient
from mariposa import schema
from mariposa.identity import service as identity
schema.migrate(); schema.migrate_runtime()
identity.seed({'qiaosheng':'synthetic-media-owner'})
from mariposa.app import app
headers={'Authorization':'Bearer synthetic-media-owner'}
'''
    stage = setup + '''
with TestClient(app) as c:
    prepared=c.post('/api/capability/media.upload.prepare',headers=headers,json={'arguments':{'mime':'image/png','size':9}})
    assert prepared.status_code==200, prepared.text
    token=prepared.json()['data']['upload_token']
    staged=c.put('/api/media/stage/'+token,headers=headers,content=b'synthetic')
    assert staged.status_code==200, staged.text
    assert staged.json()['data']['staged'] is True
    Path(os.environ['AUDIT_STAGE_MARKER']).write_text(json.dumps({'token':token}))
    time.sleep(90)
'''
    child = subprocess.Popen([sys.executable, '-B', '-c', stage], env=env,
                             cwd=repo, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        for _ in range(100):
            if marker.exists():
                break
            if child.poll() is not None:
                raise AssertionError(child.communicate()[0])
            time.sleep(0.05)
        assert marker.exists(), 'valid staging precondition was not reached'
        staging_dir = env['MARIPOSA_ROOT'] + '/runtime/staging'
        assert len(list(Path(staging_dir).iterdir())) == 1, '真实暂存字节已落盘'
        os.kill(child.pid, signal.SIGKILL)
        child.wait(timeout=5)
        assert child.returncode == -signal.SIGKILL, '真实进程中断'
    finally:
        if child.poll() is None:
            child.kill()
        child.communicate(timeout=5)
    # 新进程经正式 lifespan 启动（TestClient 上下文进入即触发 startup 出口）
    restart = setup + '''
with TestClient(app) as c:
    token=json.loads(Path(os.environ['AUDIT_STAGE_MARKER']).read_text())['token']
    finalized=c.post('/api/capability/media.upload.finalize',headers=headers,json={'arguments':{'upload_token':token}})
    files=list((Path(os.environ['MARIPOSA_ROOT'])/'runtime/staging').iterdir())
    print(json.dumps({'finalize_status':finalized.status_code,'orphan_media_files':len(files)}))
'''
    booted = subprocess.run([sys.executable, '-B', '-c', restart], env=env,
                            cwd=repo, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, timeout=60)
    assert booted.returncode == 0, booted.stdout
    report = json.loads(booted.stdout.strip().splitlines()[-1])
    print(json.dumps(report))
    assert report['finalize_status'] == 404, '旧 token 已随重启失效'
    assert report['orphan_media_files'] == 0, 'MT-05：重启生命周期出口回收失主字节——无需新上传动作'
