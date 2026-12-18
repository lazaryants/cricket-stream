"""Admin-only node maintenance. No paths or arbitrary filenames are accepted."""
import asyncio
import logging
import shutil
from time import monotonic
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, StrictInt
from sqlalchemy import func, select

from app.core.auth_dependencies import require_admin
from app.core.database import AsyncSessionLocal
from app.core.config import release_version
from app.engine.lifecycle import restart_count
from app.engine.log_archive import MIB
from app.engine.maintenance import LogPolicy, StreamPolicy, policies
from app.engine.manager import stream_manager
from app.engine.session_logger import session_logger
from app.models.enums import StreamStatus
from app.models.stream import Stream
from app.models.stream_session import StreamSession

router = APIRouter(prefix="/maintenance", tags=["maintenance"],
                   dependencies=[Depends(require_admin)])
archive = session_logger.archive
lock = asyncio.Lock()
logger = logging.getLogger(__name__)


async def inspect_logs(apply=False, expected=None):
    async with AsyncSessionLocal() as db:
        active = {str(uid) for uid in await db.scalars(
            select(StreamSession.uuid).where(StreamSession.status.in_([
                StreamStatus.STARTING, StreamStatus.RUNNING, StreamStatus.RESTARTING,
                StreamStatus.STOPPING,
            ]))
        )}
    active.update(str(p.session_uuid) for p in stream_manager.processes.values() if p.running())
    return await asyncio.to_thread(archive.inspect, policies.current.logs, active,
                                   apply=apply, expected=expected)


@router.get("")
async def status():
    async with lock:
        async with AsyncSessionLocal() as db:
            db_size = await db.scalar(select(func.pg_database_size(func.current_database())))
            sessions = await db.scalar(select(func.count()).select_from(StreamSession))
            streams = (await db.execute(
                select(Stream.id, Stream.uuid, Stream.name, Stream.status).order_by(Stream.id)
            )).all()
        archive.directory.mkdir(parents=True, exist_ok=True)
        disk = shutil.disk_usage(archive.directory)
        policies.ids.update({row.id: row.uuid for row in streams})
        return {
            "version": release_version,
            "disk": {"total": disk.total, "free": disk.free, "used": disk.used},
            "database": db_size, "sessions": sessions, "logs": await inspect_logs(),
            "policy": policies.current.logs,
            "streams": [
                {"id": row.id, "uuid": row.uuid, "name": row.name, "status": row.status,
                 "retries": restart_count(row.id), "policy": policies.for_stream(row.id)}
                for row in streams
            ],
        }


@router.put("/logs")
async def update_logs(data: LogPolicy):
    async with lock:
        policies.save(policies.current.model_copy(update={"logs": data}))
    return data


@router.put("/streams/{uid}")
async def update_stream(uid: UUID, data: StreamPolicy):
    async with lock:
        async with AsyncSessionLocal() as db:
            sid = await db.scalar(select(Stream.id).where(Stream.uuid == uid))
        if sid is None:
            raise HTTPException(404, "Stream not found")
        policies.ids[sid] = uid
        updated = {**policies.current.streams, uid: data}
        policies.save(policies.current.model_copy(update={"streams": updated}))
    return data


class Confirmation(BaseModel):
    selected: StrictInt
    selected_bytes: StrictInt
    token: str


@router.post("/cleanup")
async def cleanup(data: Confirmation):
    async with lock:
        try:
            return await inspect_logs(apply=True, expected=data.model_dump())
        except RuntimeError as exc:
            raise HTTPException(409, "Cleanup selection changed. Refresh first.") from exc


async def maintenance_loop():
    # Allow operators to review retention before the first scheduled pass.
    next_run = monotonic() + 86400
    while True:
        await asyncio.sleep(5)
        try:
            session_logger.flush()
            if monotonic() >= next_run or archive.written >= MIB:
                async with lock:
                    result = await inspect_logs(apply=True)
                if result["selected"]:
                    logger.info("Removed %d inactive session logs", result["selected"])
                if monotonic() >= next_run:
                    next_run = monotonic() + 86400
        except Exception:
            logger.exception("Session maintenance failed")
            await asyncio.sleep(55)
