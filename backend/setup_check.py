"""Dependency-free initialization checks; never install packages or launch Chrome."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib

from .browser_paths import find_chrome
from .version import VersionError, read_app_version


ROOT = Path(__file__).resolve().parents[1]
MIN_NODE_MAJOR = 22


class SetupError(RuntimeError):
    pass


def read_manifest(path, *, toml=False):
    try:
        with path.open('rb') as stream:
            value = tomllib.load(stream) if toml else json.load(stream)
        if not isinstance(value, dict):
            raise ValueError()
        return value
    except FileNotFoundError:
        raise SetupError(f'缺少 {path.name}，请使用完整项目目录。') from None
    except (ValueError, UnicodeError, OSError):
        raise SetupError(f'{path.name} 无效或无法读取，请检查该文件后重试。') from None


def check_manifests(root):
    read_app_version(root / 'pyproject.toml')
    read_manifest(root / 'uv.lock', toml=True)
    package = read_manifest(root / 'frontend/package.json')
    lock = read_manifest(root / 'frontend/package-lock.json')
    packages = lock.get('packages')
    locked_root = packages.get('') if isinstance(packages, dict) else None
    if (type(lock.get('lockfileVersion')) is not int or lock['lockfileVersion'] < 2
            or not isinstance(locked_root, dict)):
        raise SetupError('package-lock.json 缺少有效的根包信息，请重新生成并提交锁文件。')
    for field in ('name', 'version'):
        if not isinstance(package.get(field), str) or not package[field] or package[field] != locked_root.get(field):
            raise SetupError('package.json 与 package-lock.json 的项目名称或版本不一致，请同步锁文件。')
    for field in ('dependencies', 'devDependencies', 'optionalDependencies', 'peerDependencies'):
        declared, locked = package.get(field, {}), locked_root.get(field, {})
        if (not isinstance(declared, dict) or not isinstance(locked, dict)
                or any(not isinstance(key, str) or not isinstance(value, str) for key, value in declared.items())
                or declared != locked):
            raise SetupError('package.json 与 package-lock.json 的依赖声明不一致，请同步锁文件。')


def run_check(command, *, stage, cwd, env=None, shell=False):
    try:
        process = subprocess.Popen(command, cwd=cwd, env=env, shell=shell,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
    except OSError:
        raise SetupError(f'{stage} 无法执行，请检查对应运行环境并重新打开终端。') from None
    try:
        stdout, _ = process.communicate(timeout=30)
    except subprocess.TimeoutExpired:
        if process.poll() is None:
            if os.name == 'nt':
                try:
                    subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'],
                                   capture_output=True, timeout=5, creationflags=subprocess.CREATE_NO_WINDOW)
                except (OSError, subprocess.TimeoutExpired):
                    process.kill()
            else:
                process.kill()
        try:
            process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        raise SetupError(f'{stage} 超时，检查已停止，请确认对应工具可以正常运行。') from None
    if process.returncode != 0:
        raise SetupError(f'{stage} 未通过，请检查工具安装及清单与锁文件是否同步。')
    return stdout.decode('utf-8', errors='replace').strip()


def check_environment(root=None):
    root = Path(ROOT if root is None else root).resolve()
    if sys.version_info[:2] != (3, 12):
        raise SetupError('需要 Python 3.12，请安装后重新打开初始化脚本；不会自动下载 Python。')
    check_manifests(root)
    tools = {}
    for name in ('uv', 'node', 'npm'):
        command = name + ('.cmd' if name == 'npm' else '.exe') if os.name == 'nt' else name
        tools[name] = shutil.which(command)
        if tools[name] is None:
            raise SetupError(f'未找到 {name}，请安装并确认终端可用后重试。')
    node_version = run_check([tools['node'], '--version'], stage='Node.js 版本检查', cwd=root)
    match = re.fullmatch(r'v(\d+)\.(\d+)\.(\d+)', node_version)
    if match is None or int(match[1]) < MIN_NODE_MAJOR:
        raise SetupError('需要 Node.js 22 或更高的正式版本，请升级后重新打开初始化脚本。')
    if find_chrome() is None:
        raise SetupError('未找到 Google Chrome，请安装 Chrome 后重新运行初始化脚本。')
    cache_parent = root / 'data/setup-check-cache'
    if not cache_parent.resolve().is_relative_to(root):
        raise SetupError('预检查缓存目录不在项目内，检查已停止。')
    cache_parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='check-', dir=cache_parent) as cache:
        if not Path(cache).resolve().is_relative_to(cache_parent.resolve()):
            raise SetupError('预检查缓存目录异常，检查已停止。')
        env = {**os.environ, 'UV_PYTHON_DOWNLOADS': 'never', 'UV_OFFLINE': '1',
               'UV_CACHE_DIR': str(Path(cache) / 'uv'), 'NPM_CONFIG_CACHE': str(Path(cache) / 'npm')}
        env.pop('npm_config_cache', None)
        run_check([tools['uv'], 'lock', '--check', '--offline', '--no-python-downloads', '--python', sys.executable],
                  stage='uv.lock 离线一致性检查', cwd=root, env=env)
        # npm dry-run may still write node_modules metadata. Check an owned copy.
        npm_project = Path(cache) / 'frontend'
        npm_project.mkdir()
        for name in ('package.json', 'package-lock.json'):
            shutil.copyfile(root / 'frontend' / name, npm_project / name)
        # All shell tokens are fixed. Paths and user settings are passed through cwd/env.
        npm_command = ('npm.cmd ci --dry-run --ignore-scripts --offline --no-audit --no-fund' if os.name == 'nt'
                       else [tools['npm'], 'ci', '--dry-run', '--ignore-scripts', '--offline', '--no-audit', '--no-fund'])
        run_check(npm_command, stage='package-lock.json 离线一致性检查', cwd=npm_project,
                  env=env, shell=os.name == 'nt')
    return {'python': '.'.join(map(str, sys.version_info[:3])), 'node': node_version, 'chrome': 'available'}


def main():
    try:
        result = check_environment()
    except (SetupError, VersionError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except OSError:
        print('环境预检查无法完成，请检查项目文件及本地缓存目录的读写权限。', file=sys.stderr)
        return 1
    print(f"环境与锁文件检查通过：Python {result['python']}，Node.js {result['node']}，Google Chrome 已找到。")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
