from __future__ import annotations

from contextlib import asynccontextmanager, contextmanager
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import uuid
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .db import Database, TaskNotFound
from .exports import ExportCancelled, ExportResponse, ExportStore, write_batches
from .preflight import PreflightRejected, check_task_conditions
from .search import Filters, COMMENT_FIELDS, VIDEO_FIELDS, date_bound
from .search_cache import KeywordMatchCache
from .task_state import ACTIVE
from .runtime_control import ProcessLease, OwnershipError, owner_alive, POLL_SECONDS
from .urls import parse_input
from .version import read_app_version
from .build_info import BuildError, read_build_info
from .service_identity import HealthInfo, project_id
from .upstream import ENGINE_VERSION, verify_patch

ROOT = Path(__file__).resolve().parent.parent


def allowed_origin(origin):
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in origin):
        return False
    try:
        parsed = urlparse(origin)
        return (parsed.scheme == 'http' and parsed.hostname in ('127.0.0.1', 'localhost')
                and parsed.port in (8765, 5173) and parsed.username is None and parsed.password is None
                and not parsed.path and not parsed.params and not parsed.query and not parsed.fragment)
    except ValueError:
        return False


def check_collection_conditions(task, *, verify_only=False):
    try:
        check_task_conditions(task, verify_only=verify_only)
    except PreflightRejected as exc:
        raise HTTPException(400, str(exc)) from None


class WorkerManager:
    def __init__(self, db, data_dir):
        self.db, self.data_dir = db, Path(data_dir)
        self.process = None
        self.task_id = None
        self.lock = threading.RLock()
        self.log = None
        self.owner = None
        self._monitor_stop = threading.Event()
        self._monitor = None
        from .browser_session import DedicatedBrowser
        self.browser = DedicatedBrowser(self.data_dir)

    def start_monitor(self, owner):
        self.owner = owner
        self._monitor_stop.clear()
        def monitor():
            while not self._monitor_stop.wait(POLL_SECONDS):
                try:
                    self.check()
                except Exception:
                    # Retry the local observation; never start a replacement
                    # worker or rewrite a task after an observation failure.
                    continue
        self._monitor = threading.Thread(target=monitor, name='worker-monitor', daemon=True)
        self._monitor.start()

    def stop_monitor(self):
        self._monitor_stop.set()
        if self._monitor:
            self._monitor.join(timeout=2)
            self._monitor = None

    def check(self):
        with self.lock:
            if self.process is not None and self.process.poll() is not None:
                if getattr(self.process, 'stdin', None):
                    self.process.stdin.close()
                if self.task_id:
                    self.db.transition_task(self.task_id, 'worker_exit', message='采集进程已退出，已保留结果，可继续采集')
                elif self.db.session_get()['status'] == 'waiting':
                    self.db.session_set('error', '登录窗口已退出，请重新打开')
                if self.log:
                    self.log.close()
                    self.log = None
                self.process, self.task_id = None, None
            if self.browser.launcher and not self.browser.is_alive():
                if self.db.session_get()['status'] != 'logged_out':
                    self.db.session_set('logged_out', '专用浏览器已关闭，请重新打开登录窗口。')
            return self.process is not None

    def start(self, task_id=None, verify=False, *, validation=None):
        with self.lock:
            if self.check():
                raise HTTPException(409, '已有采集或登录窗口正在运行，请先停止当前操作')
            if task_id:
                check_collection_conditions(self.db.get_task(task_id), verify_only=verify)
            from .stable_policy import StableRequestPolicy
            control = StableRequestPolicy.public_state(self.data_dir / 'collection-control.json')
            import time
            if task_id and (control['control_status'] == 'error' or (control['control_status'] == 'paused' and control.get('cooldown_until', 0) > time.time())):
                raise HTTPException(409, control['control_reason'] or '采集正在冷却，请稍后手动继续')
            if self.owner is None or not owner_alive(self.data_dir, self.owner.token):
                raise HTTPException(503, '服务未取得数据目录所有权，请重新启动工具。')
            try:
                with ProcessLease(self.data_dir, 'worker'):
                    pass
            except OwnershipError as exc:
                raise HTTPException(409, str(exc)) from None
            try:
                endpoint = self.browser.ensure()
            except Exception as exc:
                from .errors import PageFailure
                raise HTTPException(503, str(exc) if isinstance(exc, PageFailure) else '专用 Chrome 未能启动') from None
            if task_id:
                self.db.transition_task(task_id, 'start', verify_only=verify, stop_requested=False)
            else:
                self.db.session_set('waiting')
            command = [sys.executable, '-m', 'backend.worker', '--db', self.db.path, '--profile', str(self.data_dir / 'chrome-profile')]
            command += ['--service-token', self.owner.token, '--stop-pipe']
            if task_id:
                command += ['--task', task_id]
            if verify:
                command += ['--verify-only']
            if validation:
                command += ['--max-requests', str(validation['requests']), '--max-seconds', str(validation['seconds']), '--stop-on-challenge']
            env = os.environ.copy()
            env['PYTHONUTF8'] = '1'
            env['DOUYIN_CDP_URL'] = endpoint
            env.setdefault('PLAYWRIGHT_BROWSERS_PATH', str(ROOT / 'data' / 'playwright-browsers'))
            self.log = open(os.devnull, 'w', encoding='utf-8')
            try:
                self.process = subprocess.Popen(command, cwd=ROOT, env=env, stdin=subprocess.PIPE, stdout=self.log, stderr=self.log,
                                                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
                self.task_id = task_id
            except Exception:
                self.log.close()
                self.log = None
                if task_id:
                    self.db.transition_task(task_id, 'launch_failed', verify_only=verify,
                                            message='采集进程无法启动，请检查项目环境')
                else:
                    self.db.session_set('error', '登录进程无法启动，请检查项目环境')
                raise HTTPException(500, '采集进程无法启动，请重新初始化环境') from None

    def stop(self):
        with self.lock:
            if self.check():
                if self.task_id:
                    self.db.transition_task(self.task_id, 'request_stop')
                else:
                    self.db.session_set('logged_out')
                if getattr(self.process, 'stdin', None):
                    # A separate stop channel cannot be overwritten by a late
                    # login-success callback updating the session row.
                    self.process.stdin.close()
                try:
                    self.process.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    if os.name == 'nt':
                        # Only the process tree we launched; avoid orphaned browser/driver processes.
                        subprocess.run(['taskkill', '/PID', str(self.process.pid), '/T', '/F'],
                                       capture_output=True, timeout=10,
                                       creationflags=subprocess.CREATE_NO_WINDOW)
                    else:
                        self.process.terminate()
                    try:
                        self.process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        self.process.kill()
                        self.process.wait(timeout=3)
                if self.task_id:
                    # The worker may have completed, found a private list or
                    # recorded a protection pause while we waited for it.
                    self.db.transition_task(self.task_id, 'stop_settled')
                self.check()

    def close_browser(self):
        self.browser.close()
        self.db.session_set('logged_out')


class NewTask(BaseModel):
    url: str = Field(min_length=1, max_length=4096)
    verify_authors: bool = Field(default=False, strict=True)


class NewLikesTask(BaseModel):
    account: str = Field(min_length=1, max_length=129)
    max_videos: int = Field(default=0, ge=0, le=100000, strict=True)
    start: str = Field(default='', max_length=64)
    end: str = Field(default='', max_length=64)
    verify_authors: bool = Field(default=False, strict=True)


class TaskOptions(BaseModel):
    verify_authors: bool = Field(strict=True)


def query_filters(account: str = Query('', max_length=128), keyword: str = Query('', max_length=1000),
                  mode: str = 'contains', threshold: float = 85, start: str = '', end: str = ''):
    try:
        return Filters(account, keyword, mode, threshold, start, end)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None


def create_app(data_dir=None, manager_factory=WorkerManager, *, build_loader=None):
    """Create an API instance with an optional deployment metadata loader."""
    app_version = read_app_version()
    data_dir = Path(data_dir or os.environ.get('DOUYIN_DATA_DIR', ROOT / 'data')).resolve()
    db = manager = None
    health_info = None

    @asynccontextmanager
    async def lifespan(app):
        nonlocal db, manager, health_info
        health_info = None
        build_info = None
        if build_loader is not None:
            build_info = build_loader(ROOT)
            if build_info.app_version != app_version:
                raise BuildError('应用版本在启动前发生变化，请正常重启工具。')
            app.state.build_info = build_info
            # A lifespan may restart in the same process after files change.
            verify_patch.cache_clear()
            verify_patch()
        with ProcessLease(data_dir, 'service') as owner:
            owner.identify()
            # Old workers must release their OS lock before migrations or
            # recovery write to this database, regardless of saved task status.
            worker_guard = ProcessLease(data_dir, 'worker').acquire(timeout=4)
            try:
                db = Database(data_dir / 'comments.sqlite3', keyword_cache=KeywordMatchCache())
                db.recover_interrupted()
                db.session_set('logged_out')
                manager = manager_factory(db, data_dir)
                app.state.db, app.state.manager = db, manager
                app.state.exports = ExportStore(data_dir / 'export-temp')
                app.state.exports.recover()
            finally:
                worker_guard.release()
            try:
                if hasattr(manager, 'start_monitor'):
                    manager.start_monitor(owner)
                health_info = HealthInfo(
                    app_version=app_version, build_id=build_info.build_id if build_info else None,
                    engine_version=ENGINE_VERSION, project_id=project_id(ROOT, data_dir),
                    instance_id=uuid.uuid4().hex,
                )
                yield
            finally:
                health_info = None
                if hasattr(manager, 'stop_monitor'):
                    manager.stop_monitor()
                try:
                    manager.stop()
                finally:
                    try:
                        if hasattr(manager, 'close_browser'):
                            manager.close_browser()
                    finally:
                        db.keyword_cache.clear()

    app = FastAPI(title='抖音评论检索工作台', version=app_version, lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=['127.0.0.1', 'localhost', 'testserver'])

    @app.middleware('http')
    async def local_origin(request: Request, call_next):
        origins = request.headers.getlist('origin')
        if request.method not in ('GET', 'HEAD', 'OPTIONS') and origins:
            if len(origins) != 1 or not allowed_origin(origins[0]):
                return JSONResponse({'detail':'仅允许从本机工具页面操作'}, status_code=403)
        return await call_next(request)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        return JSONResponse({'detail':'输入参数无效，请检查链接、筛选条件或页码'}, status_code=400)

    def task_or_404(task_id):
        manager.check()
        try:
            return db.get_task(task_id)
        except KeyError:
            raise HTTPException(404, '任务不存在或已删除') from None

    @contextmanager
    def result_snapshot(task_id):
        manager.check()
        try:
            with db.task_snapshot(task_id) as snapshot:
                yield snapshot
        except TaskNotFound:
            raise HTTPException(404, '任务不存在或已删除') from None

    @app.get('/api/health')
    def health(response: Response) -> HealthInfo:
        response.headers['Cache-Control'] = 'no-store'
        if health_info is None:
            raise HTTPException(503, '服务尚未就绪，请等待启动完成。', headers={'Cache-Control': 'no-store'})
        return health_info

    @app.get('/api/session')
    def session():
        manager.check()
        from .stable_policy import StableRequestPolicy
        return {**db.session_get(), **StableRequestPolicy.public_state(data_dir / 'collection-control.json')}

    @app.post('/api/session/login')
    def login():
        with manager.lock:
            manager.start()
            return db.session_get()

    @app.post('/api/session/close')
    def close():
        with manager.lock:
            manager.stop()
            if hasattr(manager, 'close_browser'):
                manager.close_browser()
            db.session_set('logged_out')
            return db.session_get()

    @app.get('/api/tasks')
    def tasks():
        manager.check()
        return db.list_tasks()

    @app.post('/api/tasks')
    def create(body: NewTask):
        try:
            url, video_id = parse_input(body.url)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return db.create_task(url, video_id, verify_authors=body.verify_authors)

    def create_account_list(body: NewLikesTask, kind: str):
        account = body.account.strip().removeprefix('@')
        if not account or len(account) > 128 or any(c.isspace() or c in '/\\:?#@' or ord(c) < 32 for c in account):
            raise HTTPException(400, '请输入有效的公开抖音号，不要输入用户名或主页链接')
        try:
            start_time, end_time = date_bound(body.start), date_bound(body.end, True)
            if start_time is not None and end_time is not None and start_time > end_time:
                raise ValueError('开始时间不能晚于结束时间')
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        check_collection_conditions({'kind': kind, 'start_time': start_time, 'end_time': end_time})
        return db.create_task('', kind=kind, target_account=account, max_videos=body.max_videos,
                              start_time=start_time, end_time=end_time, list_order='activity', verify_authors=body.verify_authors)

    @app.post('/api/likes/tasks')
    def create_likes(body: NewLikesTask):
        return create_account_list(body, 'likes')

    @app.post('/api/recommendations/tasks')
    def create_recommendations(body: NewLikesTask):
        return create_account_list(body, 'recommendations')

    @app.get('/api/tasks/{task_id}')
    def task_status(task_id: str):
        return task_or_404(task_id)

    @app.post('/api/tasks/{task_id}/start')
    def start_task(task_id: str):
        with manager.lock:
            check_collection_conditions(task_or_404(task_id))
            manager.start(task_id)
            return db.get_task(task_id)

    @app.patch('/api/tasks/{task_id}')
    def task_options(task_id: str, body: TaskOptions):
        with manager.lock:
            task = task_or_404(task_id)
            if task['status'] in ACTIVE or (manager.task_id == task_id and manager.check()):
                raise HTTPException(409, '请先停止任务，再修改作者核实选项')
            db.update_task(task_id, verify_authors=body.verify_authors)
            return db.get_task(task_id)

    @app.post('/api/tasks/{task_id}/stop')
    def stop_task(task_id: str):
        with manager.lock:
            task_or_404(task_id)
            if manager.task_id == task_id:
                manager.stop()
            else:
                db.transition_task(task_id, 'request_stop')
            return db.get_task(task_id)

    @app.post('/api/tasks/{task_id}/refresh')
    def refresh(task_id: str):
        old = task_or_404(task_id)
        check_collection_conditions(old)
        return db.create_task(old['source_url'], old['video_id'], kind=old['kind'], target_account=old['target_account'],
                              max_videos=old['max_videos'], start_time=old['start_time'], end_time=old['end_time'], list_order=old['list_order'], verify_authors=old['verify_authors'])

    @app.post('/api/tasks/{task_id}/verify')
    def verify(task_id: str):
        with manager.lock:
            task = task_or_404(task_id)
            if task['status'] in ACTIVE or manager.check():
                raise HTTPException(409, '请先停止当前操作，再核实作者')
            if not task['unknown_authors']:
                return task
            manager.start(task_id, verify=True)
            return db.get_task(task_id)

    @app.delete('/api/tasks/{task_id}')
    def delete(task_id: str):
        with manager.lock:
            task_or_404(task_id)
            if manager.task_id == task_id and manager.check():
                raise HTTPException(409, '请先停止该任务，再删除本地数据')
            db.delete_task(task_id)
            return {'ok':True}

    @app.get('/api/tasks/{task_id}/comments')
    def comments(task_id: str, filters: Filters = Depends(query_filters), page: int = Query(1, ge=1), page_size: int = Query(50, ge=1, le=200)):
        with result_snapshot(task_id) as snapshot:
            task = snapshot.task
            if task['kind'] != 'comments':
                raise HTTPException(400, '该任务是视频列表，请切换到视频结果')
            items, total, missing = snapshot.comments(filters, limit=page_size, offset=(page-1)*page_size)
        return {'items':items, 'total':total, 'page':page, 'page_size':page_size,
                'unknown_authors':task['unknown_authors'], 'missing_times':missing,
                'result_version':task['result_version'],
                'collection_complete':task['collection_complete'], 'verification_complete':task['verification_complete']}

    @app.get('/api/tasks/{task_id}/videos')
    def liked_videos(task_id: str, page: int = Query(1, ge=1), page_size: int = Query(50, ge=1, le=200)):
        with result_snapshot(task_id) as snapshot:
            task = snapshot.task
            if task['kind'] not in ('likes', 'recommendations'):
                raise HTTPException(400, '该任务是评论采集，请切换到评论结果')
            rows, total = snapshot.videos(limit=page_size, offset=(page-1)*page_size)
        fields = ('video_id', 'title', 'author_name', 'author_douyin_id', 'created_at', 'time_text', 'video_url')
        return {'items':[{key: row[key] for key in fields} for row in rows],
                'total':total, 'page':page, 'page_size':page_size,
                'result_version':task['result_version'],
                'collection_complete':task['collection_complete'], 'visibility':task['visibility'],
                'unknown_authors':task['unknown_authors'], 'verification_complete':task['verification_complete']}

    @app.get('/api/tasks/{task_id}/export.txt')
    def export(task_id: str, filters: Filters = Depends(query_filters)):
        def generate(job):
            with result_snapshot(task_id) as snapshot:
                task = snapshot.task
                if task['kind'] in ('likes', 'recommendations'):
                    if task['visibility'] == 'private' and not task['video_count']:
                        label = '推荐' if task['kind'] == 'recommendations' else '喜欢'
                        raise HTTPException(409, f'该账号未公开{label}列表，没有可导出的记录')
                    batches, fields = snapshot.video_batches(job.check_cancel), VIDEO_FIELDS
                    filename = f"douyin-{task['kind']}-{task_id[:12]}.txt"
                else:
                    batches, fields = snapshot.comment_batches(filters, job.check_cancel), COMMENT_FIELDS
                    filename = f"douyin-comments-{task['video_id'] or task_id[:12]}.txt"
                snapshot.con.set_progress_handler(lambda: int(job.cancelled.is_set()), 1000)
                try:
                    write_batches(job.path, batches, fields, task['collection_complete'], job.check_cancel)
                except sqlite3.OperationalError:
                    job.check_cancel()
                    raise
                finally:
                    snapshot.con.set_progress_handler(None, 0)
            return filename
        return ExportResponse(app.state.exports, generate)

    dist = ROOT / 'frontend' / 'dist'
    if (dist / 'assets').is_dir():
        app.mount('/assets', StaticFiles(directory=dist / 'assets'), name='assets')

    @app.get('/')
    def index():
        if not (dist / 'index.html').is_file():
            return JSONResponse({'detail':'前端尚未构建，请运行初始化环境.cmd'}, status_code=503)
        return FileResponse(dist / 'index.html')

    @app.get('/favicon.svg')
    def favicon():
        icon = dist / 'favicon.svg'
        return FileResponse(icon) if icon.is_file() else Response(status_code=204)

    return app


# The deployed instance requires a validated bundle. The factory also supports
# API tests and embedded callers that inject their own startup dependencies.
app = create_app(build_loader=read_build_info)

if __name__ == '__main__':
    import uvicorn
    uvicorn.run(app, host='127.0.0.1', port=8765, log_level='info')
