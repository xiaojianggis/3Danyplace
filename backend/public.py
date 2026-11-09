"""Public-site session boundaries; local mode retains the original workflow."""
import hashlib
import hmac
import os
import secrets
import shutil
import threading
from urllib.parse import urlsplit

from fastapi.responses import JSONResponse
from . import config, jobs

PUBLIC = os.environ.get('LIDAR_PUBLIC_MODE') == '1'
_lock = threading.Lock()
_secret = os.environ.get('LIDAR_SESSION_SECRET', '')
if PUBLIC and len(_secret) < 32:
    raise RuntimeError('Public mode requires a persistent LIDAR_SESSION_SECRET (32+ characters)')


def owner(job_id):
    try:
        return jobs.read_json(jobs.job_dir(job_id) / config.F_JOB, {}).get('owner')
    except ValueError:
        return None


def install(app):
    if not PUBLIC:
        return

    @app.middleware('http')
    async def session_boundary(request, call_next):
        raw = request.cookies.get('lidar_session', '')
        session, _, signature = raw.partition('.')
        expected = hmac.new(_secret.encode(), session.encode(), hashlib.sha256).hexdigest()
        if len(session) != 48 or not hmac.compare_digest(signature, expected):
            session = secrets.token_hex(24)
        request.state.lidar_owner = session
        path = request.url.path
        # When mounted, Starlette includes the mount prefix in request.url.path.
        root = request.scope.get('root_path', '')
        if root and path.startswith(root):
            path = path[len(root):] or '/'
        parts = path.strip('/').split('/')
        job_id = parts[2] if len(parts) >= 3 and parts[:2] == ['api', 'jobs'] else None
        if len(parts) >= 2 and parts[0] == 'files':
            job_id = parts[1]
        if job_id and owner(job_id) != session:
            return JSONResponse({'detail': 'No such job in this browser session'}, status_code=404)
        if request.method not in ('GET', 'HEAD', 'OPTIONS'):
            origin = request.headers.get('origin')
            allowed = os.environ.get('LIDAR_PUBLIC_ORIGINS', '').split(',')
            same_origin = origin in allowed if any(allowed) else urlsplit(origin or '').netloc == request.headers.get('host')
            if origin and not same_origin:
                return JSONResponse({'detail': 'Cross-origin writes are not allowed'}, status_code=403)
        response = await call_next(request)
        signature = hmac.new(_secret.encode(), session.encode(), hashlib.sha256).hexdigest()
        response.set_cookie('lidar_session', session + '.' + signature, httponly=True,
                            secure=True, samesite='lax', max_age=604800,
                            path=root or '/')
        response.headers['X-Content-Type-Options'] = 'nosniff'
        return response


def create_request(request, payload):
    if not PUBLIC:
        return jobs.create(payload)
    from fastapi import HTTPException
    session = request.state.lidar_owner
    with _lock:
        existing = jobs.listing()
        active = [j for j in existing if j.get('state') in ('queued', 'running')]
        if len(active) >= 3 or any(owner(j['id']) == session for j in active):
            raise HTTPException(429, 'Processing queue is busy. Wait for the current job to finish.')
        if sum(owner(j['id']) == session for j in existing) >= 10:
            raise HTTPException(429, 'This browser has 10 saved jobs. Delete an old job before downloading.')
        if shutil.disk_usage(config.DATA_DIR).free < 5 * 1024**3:
            raise HTTPException(507, 'Storage is low. Please try again after space is available.')
        return jobs.create({**payload, 'owner': session})
