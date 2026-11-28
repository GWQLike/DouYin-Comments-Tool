"""Public health snapshots identify the running service without exposing ownership."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock
import uuid

from fastapi.testclient import TestClient
import pytest

from backend import app as app_module, build_info, version
from backend.service_identity import project_id
from backend import upstream
from backend.upstream import ENGINE_VERSION
from test_build_info import project


@pytest.fixture
def service(project, tmp_path, monkeypatch):
    root, _ = project
    monkeypatch.setattr(app_module, 'ROOT', root)
    monkeypatch.setattr(version, 'PROJECT_FILE', root / 'pyproject.toml')
    verified = Mock()
    monkeypatch.setattr(app_module, 'verify_patch', verified)
    built = build_info.write_build_info(root)
    loader = Mock(wraps=build_info.read_build_info)
    def create(directory=tmp_path / 'runtime', **kwargs):
        return app_module.create_app(directory, build_loader=loader,
            manager_factory=lambda *_: SimpleNamespace(stop=lambda: None), **kwargs)
    return SimpleNamespace(root=root, directory=tmp_path / 'runtime', built=built,
                           loader=loader, verified=verified, create=create)


def test_health_fields_schema_and_private_token_separation(service):
    app = service.create()
    with TestClient(app) as client:
        response = client.get('/api/health')
        health = response.json()
        assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
        assert health == {
            'status': 'ok', 'app': 'douyin-comments', 'app_version': '0.1.0',
            'build_id': service.built.build_id, 'engine_version': ENGINE_VERSION,
            'project_id': project_id(service.root, service.directory),
            'instance_id': health['instance_id'],
        }
        assert uuid.UUID(health['instance_id']).version == 4
        with (service.directory / '.service.lock').open('rb') as stream:
            stream.seek(1)
            private_token = stream.read(64).decode('ascii')
        assert private_token and private_token != health['instance_id']
        assert private_token not in response.text
        for private in (str(service.root), str(service.directory), '.service.lock', 'comments.sqlite3'):
            assert private not in response.text
        schema = client.get('/openapi.json').json()['components']['schemas']['HealthInfo']
        assert set(schema['properties']) == set(health)
        assert not schema.get('required')  # New health fields remain optional in the schema.
        service.loader.assert_called_once_with(service.root)
        service.verified.cache_clear.assert_called_once_with()
        service.verified.assert_called_once_with()


def test_health_reads_only_the_startup_snapshot_and_reloads_after_restart(service, monkeypatch):
    app = service.create()
    with TestClient(app) as client:
        before = client.get('/api/health').json()
        (service.root / 'frontend/dist/assets/main.js').write_text('updated bundle', encoding='utf-8')
        updated = build_info.write_build_info(service.root)
        assert updated.build_id != before['build_id']
        with monkeypatch.context() as changes:
            def forbidden(*_):
                raise AssertionError('Health must not read mutable runtime state')
            changes.setattr(app_module, 'project_id', forbidden)
            changes.setattr(app.state.db, 'session_get', forbidden)
            changes.setattr(app_module, 'ENGINE_VERSION', 'changed-on-disk')
            changes.setenv('DOUYIN_DATA_DIR', 'another-runtime-directory')
            for _ in range(3):
                response = client.get('/api/health', headers={'If-None-Match': 'old-health'})
                assert response.status_code == 200 and response.json() == before
        assert service.loader.call_count == service.verified.call_count == 1
    with TestClient(app) as client:
        after = client.get('/api/health').json()
        assert after['build_id'] == updated.build_id
        assert after['instance_id'] != before['instance_id']
        assert after['project_id'] == before['project_id']
        assert after['engine_version'] == before['engine_version']
        assert service.loader.call_count == service.verified.call_count == 2


def test_health_is_not_ready_before_start_after_shutdown_or_after_failed_restart(service):
    app = service.create()
    def not_ready():
        response = TestClient(app).get('/api/health')
        assert response.status_code == 503
        assert response.headers['cache-control'] == 'no-store'
        assert response.json() == {'detail': '服务尚未就绪，请等待启动完成。'}
    not_ready()
    with TestClient(app) as client:
        assert client.get('/api/health').status_code == 200
    not_ready()
    (service.root / build_info.METADATA).unlink()
    with pytest.raises(build_info.BuildError):
        with TestClient(app):
            pytest.fail('Restart with missing metadata must fail')
    not_ready()


def test_kernel_integrity_failure_prevents_ready_health_and_database_creation(service):
    service.verified.side_effect = RuntimeError('kernel integrity failure')
    app = service.create()
    with pytest.raises(RuntimeError, match='kernel integrity failure'):
        with TestClient(app):
            pytest.fail('Damaged kernel must not be reported healthy')
    assert not service.directory.exists()
    assert TestClient(app).get('/api/health').status_code == 503


def test_restart_rechecks_real_kernel_patch_after_an_earlier_success(service, monkeypatch):
    vendor = service.root / 'vendor/MediaCrawler'
    relative = 'media_platform/douyin/core.py'
    manifest = {
        'upstream_commit': ENGINE_VERSION.split('+')[0],
        'patch_version': ENGINE_VERSION.split('+')[1],
        'files': {relative: {'patched_sha256': hashlib.sha256((vendor / relative).read_bytes()).hexdigest()}},
    }
    (service.root / 'vendor/patches/manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
    monkeypatch.setattr(upstream, 'VENDOR_ROOT', vendor)
    monkeypatch.setattr(app_module, 'verify_patch', upstream.verify_patch)
    build_info.write_build_info(service.root)
    app = service.create()
    try:
        with TestClient(app) as client:
            assert client.get('/api/health').status_code == 200
        (vendor / relative).write_text('damaged kernel', encoding='utf-8')
        build_info.write_build_info(service.root)
        with pytest.raises(RuntimeError, match='patch integrity'):
            with TestClient(app):
                pytest.fail('Cached kernel validation survived a new startup')
        assert TestClient(app).get('/api/health').status_code == 503
    finally:
        upstream.verify_patch.cache_clear()


def test_health_preserves_host_origin_and_method_boundaries(service):
    with TestClient(service.create()) as client:
        hostile = client.get('/api/health', headers={'Host': 'external.invalid'})
        assert hostile.status_code == 400 and 'instance_id' not in hostile.text
        origin = client.get('/api/health', headers={'Origin': 'https://external.invalid'})
        assert origin.status_code == 200 and 'access-control-allow-origin' not in origin.headers
        assert client.post('/api/health').status_code == 405
        assert client.get('/api/health', headers={'Host': 'localhost'}).status_code == 200


@pytest.mark.parametrize('source', ['explicit', 'environment', 'default'])
def test_project_identity_uses_the_effective_data_directory(service, monkeypatch, source):
    explicit = service.root / 'explicit-data'
    environment = service.root / 'environment-data'
    monkeypatch.setenv('DOUYIN_DATA_DIR', str(environment))
    if source == 'default':
        monkeypatch.delenv('DOUYIN_DATA_DIR')
    directory = explicit if source == 'explicit' else None
    expected = explicit if source == 'explicit' else environment if source == 'environment' else service.root / 'data'
    with TestClient(service.create(directory)) as client:
        assert client.get('/api/health').json()['project_id'] == project_id(service.root, expected)
        assert Path(client.app.state.db.path).resolve() == (expected / 'comments.sqlite3').resolve()


def test_factory_without_bundle_does_not_invent_a_verified_build_id(tmp_path):
    app = app_module.create_app(tmp_path, manager_factory=lambda *_: SimpleNamespace(stop=lambda: None))
    with TestClient(app) as client:
        health = client.get('/api/health').json()
        assert health['build_id'] is None
        assert health['app_version'] == version.read_app_version()
        assert health['engine_version'] == ENGINE_VERSION
        assert len(health['project_id']) == 64 and uuid.UUID(health['instance_id']).version == 4


def test_project_id_has_an_independent_path_digest_and_no_raw_paths(tmp_path, monkeypatch):
    root = tmp_path / '项目'
    data = root / 'data'
    root.mkdir()
    expected = hashlib.sha256(json.dumps({
        'schema_version': 1, 'project_root': os.path.normcase(str(root.resolve())),
        'data_dir': os.path.normcase(str(data.resolve())),
    }, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode('ascii')).hexdigest()
    assert project_id(root, data) == expected
    monkeypatch.chdir(tmp_path)
    assert project_id(Path('项目') / 'unused' / '..', Path('项目/data')) == expected
    assert project_id(root, root / 'other-data') != expected
    assert project_id(tmp_path / 'another-project', data) != expected
    if os.name == 'nt':
        assert project_id(str(root).upper(), str(data).upper()) == expected


def test_project_id_import_does_not_load_application_or_kernel(tmp_path):
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run([sys.executable, '-c', '''
import sys
from backend.service_identity import project_id
assert not any(name in sys.modules for name in (
    'backend.app', 'backend.db', 'backend.engine', 'backend.upstream', 'fastapi'))
'''], cwd=tmp_path, env={**os.environ, 'PYTHONUTF8': '1', 'PYTHONPATH': str(root)},
        capture_output=True, text=True, encoding='utf-8', timeout=15)
    assert result.returncode == 0, result.stderr
