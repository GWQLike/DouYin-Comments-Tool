"""Local identity and both PowerShell reuse paths must reject other bundles."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import uuid

import pytest

from backend import build_info, launch_check, service_identity, version
from backend.upstream import ENGINE_VERSION
from test_build_info import project


ROOT = Path(__file__).resolve().parents[1]
POWERSHELL = shutil.which('powershell.exe')
WINDOWS_ONLY = pytest.mark.skipif(POWERSHELL is None, reason='Windows PowerShell is required')


def expected_fixture():
    return dict(status='ok', app='douyin-comments', app_version='0.1.0',
                build_id='a' * 64, engine_version=ENGINE_VERSION, project_id='b' * 64)


def literal(path):
    return "'" + str(path).replace("'", "''") + "'"


def powershell(tmp_path, source):
    path = tmp_path / 'check.ps1'
    path.write_text("$ErrorActionPreference = 'Stop'\nSet-StrictMode -Version Latest\n"
                    "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)\n" + source,
                    encoding='utf-8-sig')
    return subprocess.run([POWERSHELL, '-NoLogo', '-NoProfile', '-NonInteractive',
                           '-ExecutionPolicy', 'Bypass', '-File', str(path)], cwd=tmp_path,
                          capture_output=True, text=True, encoding='utf-8', timeout=20,
                          env={**os.environ, 'PYTHONUTF8': '1'})


@pytest.mark.parametrize('source', ['explicit', 'environment', 'default'])
def test_expected_identity_uses_verified_bundle_and_effective_data(project, monkeypatch, source):
    root, _ = project
    built = build_info.write_build_info(root)
    monkeypatch.setenv('DOUYIN_DATA_DIR', str(root / 'env-data'))
    if source == 'default':
        monkeypatch.delenv('DOUYIN_DATA_DIR')
    explicit = root / 'explicit-data' if source == 'explicit' else None
    directory = explicit or root / ('env-data' if source == 'environment' else 'data')
    expected = launch_check.expected_service(root, explicit)
    assert expected == dict(status='ok', app='douyin-comments', app_version='0.1.0',
                           build_id=built.build_id, engine_version=ENGINE_VERSION,
                           project_id=service_identity.project_id(root, directory))
    assert not directory.exists() and 'instance_id' not in expected
    assert str(root) not in json.dumps(expected)


def test_missing_or_stale_bundle_cannot_supply_a_reuse_identity(project):
    root, _ = project
    with pytest.raises(build_info.BuildError, match='缺少构建信息'):
        launch_check.expected_service(root)
    build_info.write_build_info(root)
    (root / 'start.ps1').write_text('changed launcher', encoding='utf-8')
    with pytest.raises(build_info.BuildError, match='不一致'):
        launch_check.expected_service(root)


def test_real_identity_cli_has_safe_json_and_errors_without_git(project, tmp_path):
    root, _ = project
    for module in (build_info, launch_check, service_identity, version):
        shutil.copyfile(module.__file__, root / 'backend' / Path(module.__file__).name)
    shutil.copyfile(ROOT / 'backend/upstream.py', root / 'backend/upstream.py')
    built = build_info.write_build_info(root)
    env = {**os.environ, 'PYTHONUTF8': '1', 'PYTHONPATH': str(root), 'DOUYIN_DATA_DIR': str(root / 'runtime')}
    def invoke():
        return subprocess.run([sys.executable, '-m', 'backend.launch_check'], cwd=tmp_path, env=env,
                              capture_output=True, text=True, encoding='utf-8', timeout=15)
    valid = invoke()
    assert valid.returncode == 0 and not valid.stderr
    expected = json.loads(valid.stdout)
    assert expected['build_id'] == built.build_id
    assert expected['project_id'] == service_identity.project_id(root, root / 'runtime')
    assert str(root) not in valid.stdout and not (root / 'runtime').exists()
    (root / build_info.METADATA).write_text('fixture-private-value', encoding='utf-8')
    invalid = invoke()
    assert invalid.returncode == 1 and not invalid.stdout and '构建信息无效' in invalid.stderr
    assert 'fixture-private' not in invalid.stderr and 'Traceback' not in invalid.stderr


@WINDOWS_ONLY
def test_powershell_matcher_checks_all_fields_types_and_instance(tmp_path):
    expected = expected_fixture()
    valid = dict(expected, instance_id=uuid.uuid4().hex)
    cases = [valid, dict(valid, extra='accepted additive field')]
    answers = [True, True]
    for name in valid:
        missing = valid.copy()
        missing.pop(name)
        cases.extend([missing, dict(valid, **{name: 'different'}), dict(valid, **{name: None}),
                      dict(valid, **{name: [valid[name]]})])
        answers.extend([False] * 4)
    cases.extend([None, [valid], 'not JSON object', dict(valid, instance_id='0' * 32),
                  dict(valid, instance_id=str(uuid.uuid4()))])
    answers.extend([False] * 5)
    data = tmp_path / 'cases.json'
    data.write_text(json.dumps(dict(expected=expected, cases=cases)), encoding='utf-8')
    result = powershell(tmp_path, f"""
. {literal(ROOT / 'startup-check.ps1')}
$inputData = Get-Content -LiteralPath {literal(data)} -Raw | ConvertFrom-Json
$answers = @($inputData.cases | ForEach-Object {{ Test-ServiceMatch -Health $_ -Expected $inputData.expected }})
ConvertTo-Json -InputObject $answers -Compress
""")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == answers


@WINDOWS_ONLY
@pytest.mark.parametrize('change,no_browser', [(None, False), (None, True), ('project_id', False),
                                              ('build_id', False), ('app', False), ('instance_id', False)])
def test_start_script_reuses_only_matching_service_without_starting_server(tmp_path, change, no_browser):
    expected = expected_fixture()
    health = dict(expected, instance_id=uuid.uuid4().hex)
    if change:
        health[change] = 'mismatch'
    bundle = tmp_path / "bundle's copy"
    bundle.mkdir()
    shutil.copyfile(ROOT / 'start.ps1', bundle / 'start.ps1')
    for name in ('.venv/Scripts/python.exe', 'frontend/dist/index.html'):
        path = bundle / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    expected_file = tmp_path / 'expected.json'
    expected_file.write_text(json.dumps(expected), encoding='utf-8')
    (bundle / 'startup-check.ps1').write_text(
        f". {literal(ROOT / 'startup-check.ps1')}\n"
        f"function Get-ExpectedService {{ param($Python) return (Get-Content -LiteralPath {literal(expected_file)} -Raw | ConvertFrom-Json) }}\n",
        encoding='utf-8-sig')
    health_file = tmp_path / 'health.json'
    health_file.write_text(json.dumps(health), encoding='utf-8')
    marker = tmp_path / 'opened.txt'
    result = powershell(tmp_path, f"""
function Invoke-WebRequest {{
    [CmdletBinding()] param($Uri, [switch]$UseBasicParsing, $TimeoutSec, $MaximumRedirection)
    return [PSCustomObject]@{{ StatusCode = 200; Content = (Get-Content -LiteralPath {literal(health_file)} -Raw) }}
}}
function Start-Process {{ param($FilePath) Set-Content -LiteralPath {literal(marker)} -Value $FilePath -Encoding UTF8 }}
. {literal(bundle / 'start.ps1')} {'-NoBrowser' if no_browser else ''}
exit $LASTEXITCODE
""")
    assert result.returncode == (1 if change else 0), result.stdout + result.stderr
    assert marker.exists() == (not change and not no_browser)
    if marker.exists():
        assert marker.read_text(encoding='utf-8-sig').strip() == 'http://127.0.0.1:8765'
    if change:
        assert ('其他程序' if change == 'app' else '版本或实例信息无效') in result.stdout
    else:
        assert '工具已经运行' in result.stdout


@WINDOWS_ONLY
@pytest.mark.parametrize('kind', ['match', 'other_project', 'other_build', 'old_service', 'array', 'warming'])
def test_generated_helper_uses_same_matcher_before_opening(tmp_path, kind):
    expected = expected_fixture()
    health = dict(expected, instance_id=uuid.uuid4().hex)
    if kind == 'other_project':
        health['project_id'] = 'c' * 64
    if kind == 'other_build':
        health['build_id'] = 'c' * 64
    if kind == 'old_service':
        health = dict(status='ok', app='douyin-comments')
    if kind == 'array':
        health = [health]
    data = tmp_path / 'fixture.json'
    data.write_text(json.dumps(dict(expected=expected, health=health)), encoding='utf-8')
    marker = tmp_path / 'opened.txt'
    # A quoted path exercises the generated command's literal escaping.
    check_script = tmp_path / "helper's check.ps1"
    shutil.copyfile(ROOT / 'startup-check.ps1', check_script)
    result = powershell(tmp_path, f"""
. {literal(check_script)}
$fixtureData = Get-Content -LiteralPath {literal(data)} -Raw | ConvertFrom-Json
$global:healthAttempts = 0
function Invoke-WebRequest {{
    [CmdletBinding()] param($Uri, [switch]$UseBasicParsing, $TimeoutSec, $MaximumRedirection)
    $global:healthAttempts++
    if ('{kind}' -eq 'warming' -and $global:healthAttempts -lt 3) {{ throw 'not ready' }}
    return [PSCustomObject]@{{ StatusCode = 200; Content = (ConvertTo-Json -InputObject $fixtureData.health -Compress -Depth 5) }}
}}
function Start-Sleep {{ param($Seconds) }}
function Start-Process {{ param($FilePath) Set-Content -LiteralPath {literal(marker)} -Value $FilePath -Encoding UTF8 }}
$source = New-BrowserHelperSource -CheckScript {literal(check_script)} -Expected $fixtureData.expected -BaseUrl 'http://127.0.0.1:8765'
& ([scriptblock]::Create($source))
""")
    accepted = kind in ('match', 'warming')
    assert result.returncode == (0 if accepted else 1), result.stdout + result.stderr
    assert marker.exists() == accepted
