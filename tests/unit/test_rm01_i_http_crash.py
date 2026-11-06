"""RM01（复审 20261106，MT-02）：I 领域唯一 payload 规范化——崩溃恢复不再误 409。

两个层级：
1. 快速单元：transport 恢复比较的 payload 构造与领域 atomic_write 载荷同一实现
   （合法首尾空白正文两侧一致；异参仍判冲突）。
2. 真实进程见证（复审原法）：真实 HTTP 提交合法首尾空白正文，在领域已提交、
   外层完成回执前 SIGKILL；重启后等待真实 60 秒 stale 门，原请求/key 重试必须
   恢复原成功（同 item_id），条目仍恰 1 条。trace 钩子只暴露提交缝，不替换
   handler、不改业务行、不缩短既有 stale 阈值。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'backend'))

from mariposa.capabilities.transport import _DOMAIN_PAYLOAD_BUILDERS  # noqa: E402
from mariposa.identity_i import service as identity_i  # noqa: E402


def test_rm01_transport_and_domain_share_single_payload_normalization():
    """transport 恢复比较与领域写入共用唯一载荷实现——首尾空白正文不再分裂。"""
    args = {'content': '  synthetic valid I content  ',
            'change_reason': 'synthetic', 'operation_id': 'rm01-op'}
    domain = identity_i.create_payload_from_request(args)
    transport = _DOMAIN_PAYLOAD_BUILDERS['i.item.create'](args)
    assert domain == transport
    assert domain['content'] == 'synthetic valid I content'

    revise_args = {'item_id': 'i_x', 'content': '  revised  ',
                   'expected_revision': 1, 'operation_id': 'rm01-op2'}
    assert (identity_i.revise_payload_from_request(revise_args)
            == _DOMAIN_PAYLOAD_BUILDERS['i.item.revise'](revise_args))
    restore_args = {'item_id': 'i_x', 'restore_revision': 1,
                    'expected_revision': 2, 'operation_id': 'rm01-op3'}
    assert (identity_i.restore_payload_from_request(restore_args)
            == _DOMAIN_PAYLOAD_BUILDERS['i.item.restore'](restore_args))
    # 异参仍是不同身份（不因共享实现放松冲突判定）
    assert domain != identity_i.create_payload_from_request(
        {**args, 'content': 'different content'})


def test_rm01_i_http_crash_recovery_preserves_valid_whitespace_identity(tmp_path):
    """真实提交缝 SIGKILL → 真实 60 秒 stale 门 → 同请求重试恢复原成功（复审反例）。"""
    import concurrent.futures
    import os
    import signal
    import socket
    import subprocess
    import time
    import urllib.error
    import urllib.request

    repo = Path(__file__).resolve().parents[2]
    data = tmp_path / 'data'
    marker = tmp_path / 'domain-committed.json'
    with socket.socket() as reserve:
        reserve.bind(('127.0.0.1', 0))
        port = reserve.getsockname()[1]
    base = f'http://127.0.0.1:{port}'
    env = {k: os.environ[k] for k in ('PATH', 'HOME', 'TMPDIR', 'LANG') if k in os.environ}
    env.update(MARIPOSA_ROOT=str(data), MARIPOSA_ALLOW_CREATE='1',
               MARIPOSA_SEMANTIC_PROVIDER='', MARIPOSA_RECALL_JUDGE_PROVIDER='disabled',
               PYTHONPATH=str(repo / 'backend'), PYTHONDONTWRITEBYTECODE='1',
               AUDIT_CRASH_MARKER=str(marker), AUDIT_CRASH_PORT=str(port))
    program = '''
import json, linecache, os, threading, time
from pathlib import Path
from mariposa import schema
from mariposa.identity import service as identity
schema.migrate(); schema.migrate_runtime()
identity.seed({'jiaming':'synthetic-i-crash'})
if os.environ['AUDIT_CRASH_PAUSE']=='1':
    def checkpoint(frame,event,arg):
        if (event=='line' and frame.f_code.co_name=='_idempotent_invoke'
            and frame.f_code.co_filename.endswith('/capabilities/transport.py')
            and 'result' in frame.f_locals
            and frame.f_locals.get('cap').name=='i.item.create'
            and linecache.getline(frame.f_code.co_filename,frame.f_lineno).strip()=='with db.formal() as conn:'):
            Path(os.environ['AUDIT_CRASH_MARKER']).write_text(json.dumps({'item_id':frame.f_locals['result']['item_id'],'domain_committed':True}))
            time.sleep(100)
        return checkpoint
    threading.settrace(checkpoint)
import uvicorn
uvicorn.run('mariposa.app:app',host='127.0.0.1',port=int(os.environ['AUDIT_CRASH_PORT']),log_level='error',access_log=False)
'''

    def http(cap, args, key=None):
        headers = {'Authorization': 'Bearer synthetic-i-crash', 'Content-Type': 'application/json'}
        if key:
            headers['Idempotency-Key'] = key
        request = urllib.request.Request(base + '/api/capability/' + cap,
                                         data=json.dumps({'arguments': args}).encode(),
                                         headers=headers, method='POST')
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as error:
            return error.code, json.load(error)

    def start(paused):
        child = subprocess.Popen([sys.executable, '-B', '-c', program], cwd=repo,
                                 env={**env, 'AUDIT_CRASH_PAUSE': '1' if paused else '0'},
                                 stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        for _ in range(100):
            if child.poll() is not None:
                raise AssertionError(child.communicate()[1])
            try:
                with urllib.request.urlopen(base + '/health', timeout=.2) as response:
                    if response.status == 200:
                        return child
            except OSError:
                time.sleep(.05)
        child.kill(); child.wait()
        raise AssertionError('isolated M did not start')

    child = start(True)
    started = time.monotonic()
    args = {'content': '  synthetic valid I content  ', 'operation_id': 'audit-i-crash-op'}
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            request = pool.submit(http, 'i.item.create', args, 'audit-i-crash-op')
            for _ in range(100):
                if marker.exists():
                    break
                if request.done():
                    raise AssertionError(f'create exited before checkpoint: {request.result()}')
                time.sleep(.05)
            assert marker.exists(), 'actual domain commit checkpoint was not reached'
            receipt = json.loads(marker.read_text())
            status, listed = http('i.items.list', {})
            assert status == 200
            assert [x['item_id'] for x in listed['data']['items']] == [receipt['item_id']]
            child.kill(); child.wait(timeout=5)
            assert child.returncode == -signal.SIGKILL
            try:
                request.result(timeout=5)
            except (OSError, TimeoutError):
                pass
            except Exception as error:
                assert type(error).__name__ in ('RemoteDisconnected', 'IncompleteRead'), str(error)
        child = start(False)
        # 真实 60 秒 stale 门（不调阈值、不虚拟时钟）
        while time.monotonic() - started < 61:
            time.sleep(min(1, 61 - (time.monotonic() - started)))
        status, replay = http('i.item.create', args, 'audit-i-crash-op')
        list_status, listed = http('i.items.list', {})
        assert list_status == 200
        print(json.dumps({'domain_committed': receipt['domain_committed'],
                          'actual_sigkill': True, 'retry_http_status': status,
                          'retry_error': replay.get('error'),
                          'items_after': len(listed['data']['items'])}, ensure_ascii=False))
        assert status == 200, 'same valid request must recover its committed domain receipt'
        assert replay['data']['item_id'] == receipt['item_id']
        assert len(listed['data']['items']) == 1
    finally:
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill(); child.wait()
        child.communicate(timeout=5)
