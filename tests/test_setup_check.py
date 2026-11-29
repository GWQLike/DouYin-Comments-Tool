"""Initialization must fail before installation when tools or locks are invalid."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from unittest.mock import Mock

import pytest

from backend import browser_paths, setup_check
from backend.browser_session import DedicatedBrowser
from backend.errors import PageFailure
from test_launch_check import ROOT, WINDOWS_ONLY, literal, powershell


NATIVE_TOOLS = all(shutil.which(name) for name in (('uv.exe', 'node.exe', 'npm.cmd') if os.name == 'nt' else ('uv', 'node', 'npm')))


@pytest.fixture
def setup_project(tmp_path, monkeypatch):
    root = tmp_path / 'project'
    for relative in ('pyproject.toml', 'uv.lock', 'frontend/package.json', 'frontend/package-lock.json'):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / relative, path)
    monkeypatch.setattr(setup_check, 'find_chrome', lambda: root / 'chrome.exe')
    monkeypatch.setattr(setup_check.shutil, 'which', lambda name: name)
    return root


@pytest.fixture
def checks(monkeypatch):
    runner = Mock(side_effect=lambda command, **kwargs: 'v24.16.0' if command[-1] == '--version' else '')
    monkeypatch.setattr(setup_check, 'run_check', runner)
    return runner


def test_preflight_checks_tools_offline_and_cleans_only_its_cache(setup_project, checks):
    root = setup_project
    before = {str(p.relative_to(root)): p.read_bytes() for p in root.rglob('*') if p.is_file()}
    result = setup_check.check_environment(root)
    assert result['node'] == 'v24.16.0' and result['chrome'] == 'available'
    assert checks.call_count == 3
    uv, npm = checks.call_args_list[1:]
    assert '--check' in uv.args[0] and '--offline' in uv.args[0] and '--no-python-downloads' in uv.args[0]
    npm_tokens = npm.args[0].split() if isinstance(npm.args[0], str) else npm.args[0]
    assert {'--dry-run', '--ignore-scripts', '--offline', '--no-audit', '--no-fund'} <= set(npm_tokens)
    assert npm.kwargs['env']['UV_PYTHON_DOWNLOADS'] == 'never'
    assert npm.kwargs['cwd'].is_relative_to(root / 'data/setup-check-cache')
    assert npm.kwargs['cwd'] != root / 'frontend'
    assert not list((root / 'data/setup-check-cache').iterdir())
    assert not (root / '.venv').exists() and not (root / 'frontend/node_modules').exists()
    for relative, content in before.items():
        assert (root / relative).read_bytes() == content


@pytest.mark.parametrize('series', [(3, 11, 9), (3, 13, 0)])
def test_python_version_rejected_before_any_command(setup_project, checks, monkeypatch, series):
    monkeypatch.setattr(setup_check.sys, 'version_info', series)
    with pytest.raises(setup_check.SetupError, match='Python 3.12'):
        setup_check.check_environment(setup_project)
    checks.assert_not_called()


@pytest.mark.parametrize('name', ['uv', 'node', 'npm'])
def test_missing_tool_is_identified_before_install(setup_project, checks, monkeypatch, name):
    monkeypatch.setattr(setup_check.shutil, 'which', lambda command: None if command.startswith(name) else command)
    with pytest.raises(setup_check.SetupError, match=f'未找到 {name}'):
        setup_check.check_environment(setup_project)
    checks.assert_not_called()


@pytest.mark.parametrize('node', ['v20.19.0', 'v21.7.0', 'unknown', 'v22.0.0-nightly'])
def test_unsupported_node_stops_before_chrome_and_lock_commands(setup_project, checks, node):
    checks.side_effect = None
    checks.return_value = node
    with pytest.raises(setup_check.SetupError, match='Node.js 22'):
        setup_check.check_environment(setup_project)
    assert checks.call_count == 1


def test_missing_chrome_stops_before_lock_commands(setup_project, checks, monkeypatch):
    monkeypatch.setattr(setup_check, 'find_chrome', lambda: None)
    with pytest.raises(setup_check.SetupError, match='未找到 Google Chrome'):
        setup_check.check_environment(setup_project)
    assert checks.call_count == 1


@pytest.mark.parametrize('relative', ['uv.lock', 'frontend/package.json', 'frontend/package-lock.json'])
@pytest.mark.parametrize('missing', [True, False])
def test_missing_or_damaged_file_is_named(setup_project, checks, relative, missing):
    path = setup_project / relative
    if missing:
        path.unlink()
    else:
        path.write_bytes(b'fixture-private-invalid-content')
    with pytest.raises(setup_check.SetupError) as error:
        setup_check.check_environment(setup_project)
    assert path.name in str(error.value) and 'fixture-private' not in str(error.value)
    checks.assert_not_called()


@pytest.mark.parametrize('field,value', [('name', 'other'), ('version', '2.0.0'),
                                        ('dependencies', {'react': '^17'}), ('devDependencies', {})])
def test_frontend_root_lock_drift_is_rejected(setup_project, checks, field, value):
    path = setup_project / 'frontend/package.json'
    data = json.loads(path.read_text())
    data[field] = value
    path.write_text(json.dumps(data), encoding='utf-8')
    with pytest.raises(setup_check.SetupError, match='不一致'):
        setup_check.check_environment(setup_project)
    checks.assert_not_called()


@pytest.mark.parametrize('failure', ['uv.lock', 'package-lock.json'])
def test_native_lock_failure_cannot_continue(setup_project, checks, failure):
    def run(command, **kwargs):
        if kwargs['stage'].startswith(failure):
            raise setup_check.SetupError(f'{failure} 离线一致性检查未通过')
        return 'v24.16.0' if command[-1] == '--version' else ''
    checks.side_effect = run
    with pytest.raises(setup_check.SetupError, match=failure):
        setup_check.check_environment(setup_project)
    assert checks.call_count == (2 if failure == 'uv.lock' else 3)
    assert not list((setup_project / 'data/setup-check-cache').iterdir())


@pytest.mark.skipif(not NATIVE_TOOLS, reason='Native uv, node and npm are required')
@pytest.mark.parametrize('change', [None, 'python_dependency', 'npm_package'])
def test_real_native_checks_with_empty_cache_preserve_files_and_installed_packages(setup_project, change):
    root = setup_project
    package = root / 'frontend/package.json'
    data = json.loads(package.read_text())
    data.setdefault('scripts', {})['preinstall'] = 'node -e "require(\'fs\').writeFileSync(\'unexpected.txt\',\'bad\')"'
    package.write_text(json.dumps(data), encoding='utf-8')
    if change == 'python_dependency':
        manifest = root / 'pyproject.toml'
        text = manifest.read_text(encoding='utf-8')
        assert 'httpx==0.28.1' in text
        manifest.write_text(text.replace('httpx==0.28.1', 'httpx==0.27.0'), encoding='utf-8')
    if change == 'npm_package':
        lock = root / 'frontend/package-lock.json'
        data = json.loads(lock.read_text())
        del data['packages']['node_modules/react']
        lock.write_text(json.dumps(data), encoding='utf-8')
    sentinel = root / 'frontend/node_modules/existing.txt'
    sentinel.parent.mkdir(parents=True)
    sentinel.write_text('keep existing installation', encoding='utf-8')
    files = [root / name for name in ('pyproject.toml', 'uv.lock', 'frontend/package.json', 'frontend/package-lock.json')]
    before = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in files}
    if change:
        with pytest.raises(setup_check.SetupError, match='uv.lock' if change == 'python_dependency' else 'package-lock.json'):
            setup_check.check_environment(root)
    else:
        assert setup_check.check_environment(root)['chrome'] == 'available'
    assert {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in files} == before
    assert sentinel.read_text() == 'keep existing installation'
    assert not (root / 'frontend/unexpected.txt').exists() and not (root / '.venv').exists()
    assert list(sentinel.parent.iterdir()) == [sentinel]


def test_command_errors_and_timeout_do_not_expose_native_output(tmp_path, monkeypatch):
    child = Mock(returncode=1)
    child.communicate.return_value = (b'fixture-private-output', b'fixture-private-error')
    monkeypatch.setattr(setup_check.subprocess, 'Popen', Mock(return_value=child))
    with pytest.raises(setup_check.SetupError) as error:
        setup_check.run_check(['tool'], stage='uv.lock 检查', cwd=tmp_path)
    assert 'uv.lock' in str(error.value) and 'fixture-private' not in str(error.value)
    child.communicate.side_effect = [subprocess.TimeoutExpired(['tool'], 30), (b'', b'')]
    child.poll.return_value = None
    cleanup = Mock()
    monkeypatch.setattr(setup_check.subprocess, 'run', cleanup)
    with pytest.raises(setup_check.SetupError, match='超时'):
        setup_check.run_check(['tool'], stage='Node.js 检查', cwd=tmp_path)
    if os.name == 'nt':
        assert cleanup.call_args.args[0] == ['taskkill', '/PID', str(child.pid), '/T', '/F']
    else:
        child.kill.assert_called_once()


def test_chrome_finder_preserves_windows_priority_and_ignores_edge(tmp_path, monkeypatch):
    monkeypatch.setattr(browser_paths.platform, 'system', lambda: 'Windows')
    for name in ('PROGRAMFILES', 'PROGRAMFILES(X86)', 'LOCALAPPDATA'):
        monkeypatch.setenv(name, str(tmp_path / name))
    monkeypatch.setattr(browser_paths.os, 'access', lambda *args: True)
    edge = tmp_path / 'PROGRAMFILES/Microsoft/Edge/Application/msedge.exe'
    edge.parent.mkdir(parents=True)
    edge.touch()
    assert browser_paths.find_chrome() is None
    per_user = tmp_path / 'LOCALAPPDATA/Google/Chrome/Application/chrome.exe'
    per_user.parent.mkdir(parents=True)
    per_user.touch()
    assert browser_paths.find_chrome() == per_user
    system = tmp_path / 'PROGRAMFILES/Google/Chrome/Application/chrome.exe'
    system.parent.mkdir(parents=True)
    system.touch()
    assert browser_paths.find_chrome() == system


def test_runtime_chrome_lookup_uses_the_same_lightweight_finder(tmp_path, monkeypatch):
    path = tmp_path / 'chrome.exe'
    monkeypatch.setattr('backend.browser_session.find_chrome', lambda: path)
    assert DedicatedBrowser.chrome_path() == path
    monkeypatch.setattr('backend.browser_session.find_chrome', lambda: None)
    with pytest.raises(PageFailure, match='未找到 Google Chrome'):
        DedicatedBrowser.chrome_path()


def test_bootstrap_imports_without_installed_application_dependencies(tmp_path):
    code = '''
import importlib.abc, sys
class BlockDependencies(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in {'fastapi','playwright','httpx','packaging','media_platform'}:
            raise AssertionError('bootstrap imported application dependency')
sys.meta_path.insert(0, BlockDependencies())
import backend.setup_check
assert 'backend.app' not in sys.modules and 'backend.upstream' not in sys.modules
'''
    result = subprocess.run([sys.executable, '-c', code], cwd=tmp_path,
        env={**os.environ, 'PYTHONPATH': str(ROOT), 'PYTHONUTF8': '1'},
        capture_output=True, text=True, encoding='utf-8', timeout=15)
    assert result.returncode == 0, result.stderr


@WINDOWS_ONLY
def test_setup_preflight_failure_prevents_uv_sync_and_frontend_install(tmp_path):
    bundle = tmp_path / 'bundle'
    bundle.mkdir()
    shutil.copyfile(ROOT / 'setup.ps1', bundle / 'setup.ps1')
    for name in ('uv.lock', 'frontend/package-lock.json'):
        path = bundle / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    bootstrap = tmp_path / 'fake-python.ps1'
    bootstrap.write_text("[Console]::Error.WriteLine('预检查失败'); exit 1\n", encoding='utf-8-sig')
    marker = tmp_path / 'installed.txt'
    result = powershell(tmp_path, f"""
function node.exe {{ }}
function npm.cmd {{ Set-Content -LiteralPath {literal(marker)} -Value 'unexpected' }}
function uv.exe {{
    if ($args[0] -eq 'python') {{ Write-Output {literal(bootstrap)}; $global:LASTEXITCODE = 0; return }}
    Set-Content -LiteralPath {literal(marker)} -Value 'unexpected'
}}
. {literal(bundle / 'setup.ps1')}
exit $LASTEXITCODE
""")
    assert result.returncode == 1 and '预检查失败' in result.stdout + result.stderr
    assert not marker.exists()
