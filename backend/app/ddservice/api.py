"""Authenticated, single-operator capability API. Full diligence tasks come later."""
import asyncio
import fcntl
from contextlib import asynccontextmanager
import hmac
import json
import os
from pathlib import Path
from urllib.parse import quote
import uuid

from fastapi import FastAPI, File, Header, HTTPException, Request, UploadFile
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import Response
from .config import load
from .clients import Clients
from .contracts import CapabilityError
from .parsers import Parser, capabilities
from .reports import generate_legacy_report
from .workflow import Workflow, SUPPORTED_UPLOAD_EXTENSIONS, ensure_disk_space


def create_app(settings=None, transport=None):
    s = settings or load(Path(os.environ["DD_CONFIG_FILE"]) if os.environ.get("DD_CONFIG_FILE") else None)
    running = {}
    gate = asyncio.Semaphore(1)
    jobs = s.data_dir / "jobs"
    clients = Clients(s, transport)
    parser = Parser(s, clients)
    workflow = Workflow(s, clients, parser)

    def save(job_id, data):
        target = jobs / job_id / "status.json"
        temp = target.with_suffix(".tmp")
        temp.write_text(json.dumps(data, ensure_ascii=False))
        temp.replace(target)

    @asynccontextmanager
    async def lifespan(_app):
        # Recovery mutates persisted tasks. A second instance must never mark
        # the live owner's work interrupted before failing to bind its port.
        s.data_dir.mkdir(parents=True, exist_ok=True)
        lock = (s.data_dir / 'service.lock').open('a+')
        try:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError('data_directory_already_in_use') from None
            jobs.mkdir(parents=True, exist_ok=True)
            for old in jobs.glob('*/status.json'):
                record = json.loads(old.read_text())
                if record.get('status') in {'queued', 'running'}:
                    save(old.parent.name, {'status': 'interrupted', 'error': 'restart_requires_resubmit'})
            workflow.recover()
            try:
                yield
            finally:
                await workflow.close()
                for t in list(running.values()):t.cancel()
                await asyncio.gather(*list(running.values()), return_exceptions=True)
        finally:
            lock.close()
            await clients.close()

    app = FastAPI(title="赣州银行一键尽调服务", lifespan=lifespan)
    app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=5)

    def auth(value):
        if not s.service_key:
            raise HTTPException(503, "DD_SERVICE_KEY not configured")
        if not value or not hmac.compare_digest(value, "Bearer " + s.service_key):
            raise HTTPException(401, "unauthorized")

    @app.get("/health")
    async def health():
        return {"ok": True, "profile": s.profile, "scope": "parallel_review_and_report", "version": "report-quality-20260919.2"}

    @app.get("/api/v2/capabilities")
    async def get_capabilities(authorization: str | None = Header(None)):
        auth(authorization)
        return capabilities(s)

    @app.get('/api/v2/runtime')
    async def runtime(authorization: str | None = Header(None)):
        auth(authorization)
        counts = {'parse_jobs': len(running), 'tasks': len(workflow.running),
                  'uploads': len(workflow.pending_uploads),
                  'reports': sum(t.get('status') == 'generating' for t in workflow.states.values())}
        return {'pid': os.getpid(), 'busy': any(counts.values()), 'active': counts}

    async def legacy_report(request: Request, template_code: str):
        try:
            payload = await request.json()
            content, filename, _mode = generate_legacy_report(template_code, payload)
        except json.JSONDecodeError:
            raise HTTPException(400, "request_body_must_be_json")
        except ValueError as exc:
            detail = str(exc)
            status = 501 if detail == "embedded_ftp_not_configured_for_local_profile" else 400
            raise HTTPException(status, detail)
        return Response(
            content=content,
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
        )

    @app.post("/api/v1/generate-word-puhui")
    async def generate_word_puhui(request: Request):
        return await legacy_report(request, "puhui")

    @app.post("/api/v1/generate-word-template2")
    async def generate_word_template2(request: Request):
        return await legacy_report(request, "template2")

    @app.post("/api/v1/generate-word-template3")
    async def generate_word_template3(request: Request):
        return await legacy_report(request, "template3")

    async def process(job_id, path, engine):
        try:
            async with gate:
                save(job_id, {"status": "running"})
                result = await parser.parse(path, engine=engine)
                (jobs / job_id / "result.json").write_text(json.dumps(result.to_dict(), ensure_ascii=False))
                save(job_id, {"status": result.status, "elapsed_ms": result.elapsed_ms})
        except asyncio.CancelledError:
            save(job_id, {"status": "interrupted"})
            raise
        except (CapabilityError, ValueError, OSError):
            save(job_id, {"status": "failed", "error": "parse_failed"})
        except Exception:
            save(job_id, {"status": "failed", "error": "unexpected_parse_error"})
        finally:
            running.pop(job_id, None)

    @app.post("/api/v2/parse-jobs", status_code=202)
    async def submit(file: UploadFile = File(...), engine: str = "auto", authorization: str | None = Header(None)):
        auth(authorization)
        if engine not in {"auto", "native", "ocr", "mineru"}:
            raise HTTPException(422, "invalid_engine")
        if len(running) >= 50:
            raise HTTPException(429, "queue_full")
        name = Path(file.filename or "file").name
        ext = Path(name).suffix.lower()
        if ext not in SUPPORTED_UPLOAD_EXTENSIONS:
            raise HTTPException(415, "unsupported_extension")
        job_id = uuid.uuid4().hex
        folder = jobs / job_id
        folder.mkdir(parents=True)
        ensure_disk_space(folder, file.size or 0, s.min_free_bytes)
        target = folder / ("upload" + ext)
        size = 0
        with target.open("wb") as out:
            while chunk := await file.read(256 * 1024):
                size += len(chunk)
                if s.max_bytes and size > s.max_bytes:
                    save(job_id, {"status": "rejected", "error": "file_too_large"})
                    raise HTTPException(413, "file_too_large")
                ensure_disk_space(folder, len(chunk), s.min_free_bytes)
                out.write(chunk)
        if not size:
            save(job_id, {"status": "rejected", "error": "empty_file"})
            raise HTTPException(422, "empty_file")
        save(job_id, {"status": "queued"})
        running[job_id] = asyncio.create_task(process(job_id, target, engine))
        return {"job_id": job_id, "status_url": f"/api/v2/parse-jobs/{job_id}"}

    @app.get("/api/v2/parse-jobs/{job_id}")
    async def status(job_id: str, authorization: str | None = Header(None)):
        auth(authorization)
        if len(job_id) != 32 or any(c not in "0123456789abcdef" for c in job_id):
            raise HTTPException(404)
        f = jobs / job_id / "status.json"
        if not f.exists():
            raise HTTPException(404)
        record = json.loads(f.read_text())
        result = f.with_name("result.json")
        if result.exists():
            record["result"] = json.loads(result.read_text())
        return record

    app.include_router(workflow.router())
    if s.web_dir:
        from .web import mount_web
        mount_web(app, s.web_dir)
    return app
