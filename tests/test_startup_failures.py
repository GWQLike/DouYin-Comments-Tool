"""Startup failures are classified without reusing or stopping an unknown service."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
import threading
import time
import uuid

import pytest

from test_launch_check import ROOT, WINDOWS_ONLY, expected_fixture, literal, powershell


@WINDOWS_ONLY
def test_service_decisions_distinguish_legacy_invalid_other_and_outdated(tmp_path):
    expected = expected_fixture()
    valid = dict(expected, instance_id=uuid.uuid4().hex)
    cases = [(valid, 'match'), ({'status': 'ok', 'app': 'douyin-comments'}, 'legacy_service'),
             (dict(valid, app='another-program'), 'other_service'),
             (dict(valid, project_id='c' * 64), 'different_project'),
             (dict(valid, build_id='c' * 64), 'outdated_service'),
             (dict(valid, app_version='0.0.1'), 'outdated_service'),
             (dict(valid, engine_version='old-engine'), 'outdated_service')]
    for field in ('app_version', 'build_id', 'engine_version', 'project_id', 'instance_id'):
        missing = valid.copy()
        missing.pop(field)
        cases.append((missing, 'legacy_service'))
        cases.append((dict(valid, **{field: None}), 'invalid_response'))
    cases += [(None, 'invalid_response'), ([valid], 'invalid_response'),
              (dict(valid, status='unknown'), 'invalid_response'),
              (dict(valid, build_id='not-a-hash'), 'invalid_response')]
    path = tmp_path / 'cases.json'
    path.write_text(json.dumps({'expected': expected, 'cases': [case for case, _ in cases]}), encoding='utf-8')
    result = powershell(tmp_path, f"""
. {literal(ROOT / 'startup-check.ps1')}
$fixtureData = Get-Content -LiteralPath {literal(path)} -Raw | ConvertFrom-Json
$results = @($fixtureData.cases | ForEach-Object {{ Get-ServiceDecision -Health $_ -Expected $fixtureData.expected }})
ConvertTo-Json -InputObject $results -Depth 5 -Compress
""")
    assert result.returncode == 0, result.stderr
    results = json.loads(result.stdout)
    assert [row['Code'] for row in results] == [code for _, code in cases]
    assert [row['Reusable'] for row in results] == [code == 'match' for _, code in cases]
    assert all('正常退出' in row['Message'] for row in results if row['Code'] in ('legacy_service', 'outdated_service'))


@contextmanager
def health_server():
    seen = []
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            kind = self.path.split('/')[1]
            status = {'not_ready': 503, 'http_error': 403, 'redirect': 302}.get(kind, 200)
            body = {'invalid': b'<html>fixture-private-response</html>',
                    'array': b'[{"status":"ok"}]', 'large': b'{' + b'x' * 17000}.get(kind, b'{"status":"ok"}')
            if kind == 'slow':
                time.sleep(1.5)
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            if status == 302:
                self.send_header('Location', '/followed/api/health')
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
        def log_message(self, *_):
            pass
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .02}, daemon=True)
    thread.start()
    try:
        yield server.server_address[1], seen
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


@WINDOWS_ONLY
def test_real_http_probe_preserves_failure_categories_and_never_follows_redirect(tmp_path):
    with health_server() as (port, seen):
        result = powershell(tmp_path, f"""
. {literal(ROOT / 'startup-check.ps1')}
$results = @('response','invalid','array','large','not_ready','http_error','redirect','slow' | ForEach-Object {{
    Get-ServiceHealth -BaseUrl "http://127.0.0.1:{port}/$_" -TimeoutSec 1
}})
ConvertTo-Json -InputObject $results -Depth 4 -Compress
""")
        assert result.returncode == 0, result.stderr
        results = json.loads(result.stdout)
        assert [row['Code'] for row in results] == [
            'response', 'invalid_response', 'invalid_response', 'invalid_response',
            'not_ready', 'http_error', 'redirect', 'request_timeout',
        ]
        assert 'fixture-private-response' not in result.stdout + result.stderr
        assert not any(path.startswith('/followed') for path in seen)


@WINDOWS_ONLY
def test_real_port_probe_distinguishes_listening_and_refused(tmp_path):
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    port = listener.getsockname()[1]
    listener.listen(5)
    try:
        opened = powershell(tmp_path, f". {literal(ROOT / 'startup-check.ps1')}\nGet-ServicePortState -Port {port}\n")
        assert opened.returncode == 0 and opened.stdout.strip() == 'open', opened.stderr
    finally:
        listener.close()
    closed = powershell(tmp_path, f". {literal(ROOT / 'startup-check.ps1')}\nGet-ServicePortState -Port {port}\n")
    assert closed.returncode == 0 and closed.stdout.strip() == 'closed', closed.stderr


@WINDOWS_ONLY
@pytest.mark.parametrize('kind,fragment', [
    ('legacy', '缺少版本或实例信息'), ('outdated', '当前构建不一致'),
    ('other_project', '另一份项目或数据目录'), ('invalid', '内容无效'),
    ('timeout', '请求超时'), ('connection', '无法连接'), ('unknown_port', '无法确认空闲'),
])
def test_main_reports_reason_and_preserves_existing_task_and_process(tmp_path, kind, fragment):
    expected = expected_fixture()
    health = dict(expected, instance_id=uuid.uuid4().hex)
    if kind == 'legacy':
        health = dict(status='ok', app='douyin-comments')
    if kind == 'outdated':
        health['build_id'] = 'c' * 64
    if kind == 'other_project':
        health['project_id'] = 'c' * 64
    body = '<html>fixture-private-response</html>' if kind == 'invalid' else json.dumps(health)
    bundle = tmp_path / 'bundle'
    bundle.mkdir()
    (bundle / 'start.ps1').write_bytes((ROOT / 'start.ps1').read_bytes().replace(b'8765', b'54321'))
    for name in ('.venv/Scripts/python.exe', 'frontend/dist/index.html'):
        path = bundle / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    expected_file = tmp_path / 'expected.json'
    expected_file.write_text(json.dumps(expected), encoding='utf-8')
    body_file = tmp_path / 'body.txt'
    body_file.write_text(body, encoding='utf-8')
    (bundle / 'startup-check.ps1').write_text(
        f". {literal(ROOT / 'startup-check.ps1')}\n"
        f"function Get-ExpectedService {{ param($Python) return (Get-Content -LiteralPath {literal(expected_file)} -Raw | ConvertFrom-Json) }}\n"
        f"function Get-ServicePortState {{ param([int]$Port) if ($Port -ne 54321) {{ throw 'Wrong probe port' }}; return '{'unknown' if kind == 'unknown_port' else 'open'}' }}\n",
        encoding='utf-8-sig')
    sentinel = bundle / 'saved-task.txt'
    sentinel.write_text('paused-task-checkpoint', encoding='utf-8')
    marker = tmp_path / 'opened.txt'
    result = powershell(tmp_path, f"""
function Invoke-WebRequest {{
    [CmdletBinding()] param($Uri, [switch]$UseBasicParsing, $TimeoutSec, $MaximumRedirection)
    if ('{kind}' -eq 'timeout') {{ throw [Net.WebException]::new('fixture-private-error', [Net.WebExceptionStatus]::Timeout) }}
    if ('{kind}' -in @('connection', 'unknown_port')) {{ throw 'fixture-private-error' }}
    return [PSCustomObject]@{{ StatusCode = 200; Content = (Get-Content -LiteralPath {literal(body_file)} -Raw) }}
}}
function Start-Process {{ param($FilePath) Set-Content -LiteralPath {literal(marker)} -Value 'unexpected' }}
function Stop-Process {{ throw 'unrelated process was stopped' }}
. {literal(bundle / 'start.ps1')}
exit $LASTEXITCODE
""")
    assert result.returncode == 1 and fragment in result.stdout, result.stdout + result.stderr
    assert 'fixture-private' not in result.stdout + result.stderr
    assert not marker.exists() and sentinel.read_text(encoding='utf-8') == 'paused-task-checkpoint'


@WINDOWS_ONLY
def test_helper_reports_bounded_timeout_and_does_not_open_browser(tmp_path):
    expected = expected_fixture()
    data = tmp_path / 'expected.json'
    data.write_text(json.dumps(expected), encoding='utf-8')
    marker = tmp_path / 'opened.txt'
    result = powershell(tmp_path, f"""
. {literal(ROOT / 'startup-check.ps1')}
$expected = Get-Content -LiteralPath {literal(data)} -Raw | ConvertFrom-Json
$global:attempts = 0
function Invoke-WebRequest {{
    [CmdletBinding()] param($Uri, [switch]$UseBasicParsing, $TimeoutSec, $MaximumRedirection)
    $global:attempts++
    if ($global:attempts -gt 60) {{ throw 'request limit exceeded' }}
    throw [Net.WebException]::new('fixture-private-error', [Net.WebExceptionStatus]::Timeout)
}}
function Start-Sleep {{ param($Seconds) }}
function Start-Process {{ param($FilePath) Set-Content -LiteralPath {literal(marker)} -Value 'unexpected' }}
$source = New-BrowserHelperSource -CheckScript {literal(ROOT / 'startup-check.ps1')} -Expected $expected -BaseUrl 'http://127.0.0.1:8765'
& ([scriptblock]::Create($source))
""")
    assert result.returncode == 1 and '等待服务就绪超时' in result.stderr
    assert 'fixture-private' not in result.stdout + result.stderr and not marker.exists()
