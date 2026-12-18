import asyncio
import logging
from datetime import datetime, timezone
from app.engine.maintenance import policies
from app.engine.session_logger import session_logger
from time import monotonic

from sqlalchemy import select

from app.core.database import AsyncSessionLocal

from app.models.stream_session import StreamSession
from app.models.stream import Stream

from app.models.enums import (
    StreamStatus,
    StreamSessionStatus,
)

from app.engine.manager import stream_manager
from app.engine.logs import log_buffer
from app.engine.metrics import metrics_store
from app.engine.progress_watchdog import (
    MediaProgressWatchdog,
)
from app.core.config import settings



logger = logging.getLogger("lifecycle")

# Состояние хранится только в памяти backend.
# После перезапуска backend счётчики начинаются заново.
_restart_attempts: dict[int, int] = {}
_healthy_since: dict[int, float] = {}

# Одна отложенная задача автоперезапуска на один stream_id.
_restart_tasks: dict[int, asyncio.Task] = {}

_media_watchdog = MediaProgressWatchdog(
    startup_grace_seconds=(
        settings.media_startup_grace_seconds
    ),
    stall_timeout_seconds=(
        settings.media_stall_timeout_seconds
    ),
)


def restart_count(stream_id: int) -> int:
    return _restart_attempts.get(stream_id, 0)


async def _finish_if_exhausted(db, session, stream):
    policy = policies.for_stream(stream.id)
    attempts = restart_count(stream.id)
    if policy.allows(attempts):
        return False

    # A manual stop or another session may have taken over since the poll.
    await db.refresh(session, with_for_update=True)
    if session.status != StreamStatus.RUNNING:
        return True
    if session.process_id and stream_manager.pid_alive(session.process_id):
        return True
    reason = (f"Automatic restart limit reached ({attempts})" if policy.enabled
              else "Automatic restart disabled")
    session.process_id = None
    session.stopped_at = datetime.now(timezone.utc)
    session.error_message = reason
    session.status = StreamStatus.ERROR
    stream.status = StreamStatus.ERROR
    await db.commit()
    session_logger.add(stream.id, session.uuid, reason, source="supervisor", level="error")
    return True


def _mark_healthy(
    stream_id: int,
) -> None:
    """
    После длительной стабильной работы сбрасывает backoff.
    """
    now = monotonic()

    started = _healthy_since.setdefault(
        stream_id,
        now,
    )

    if (
        now - started
        >= policies.for_stream(stream_id).reset_seconds
    ):
        if _restart_attempts.get(
            stream_id,
            0,
        ):
            print(
                f"[SUPERVISOR] "
                f"stable stream={stream_id}; "
                f"restart backoff reset",
                flush=True,
            )

        _restart_attempts.pop(
            stream_id,
            None,
        )

        # Начинаем новый стабильный интервал.
        _healthy_since[
            stream_id
        ] = now


def _mark_unhealthy(
    stream_id: int,
) -> None:
    _healthy_since.pop(
        stream_id,
        None,
    )


async def restore_streams():

    logger.info("[LIFECYCLE] Restoring streams")

    async with AsyncSessionLocal() as db:

        result = await db.execute(
            select(StreamSession)
            .where(
                StreamSession.status ==
                StreamSessionStatus.running
            )
        )

        sessions = result.scalars().all()


        if not sessions:

            logger.info(
                "[LIFECYCLE] No streams to restore"
            )

            return


        for session in sessions:

            stream_result = await db.execute(
                select(Stream)
                .where(
                    Stream.id ==
                    session.stream_id
                )
            )

            stream = (
                stream_result.scalar_one_or_none()
            )


            if not stream:
                continue


            try:

                pid = await stream_manager.start(
                    stream,
                    session_uuid=session.uuid,
                )


                session.process_id = str(pid)

                session.status = (
                    StreamSessionStatus.running
                )

                stream.status = (
                    StreamStatus.RUNNING
                )


                logger.info(
                    f"[LIFECYCLE] restored "
                    f"stream={stream.id} pid={pid}"
                )


            except Exception as e:

                session.status = (
                    StreamSessionStatus.error
                )

                stream.status = (
                    StreamStatus.ERROR
                )

                session.error_message = str(e)


                logger.error(
                    f"[LIFECYCLE] restore failed "
                    f"stream={stream.id}: {e}"
                )


        await db.commit()


def cancel_restart(
    stream_id: int,
    *,
    reset_backoff: bool = True,
) -> bool:
    """
    Отменяет запланированный автоматический рестарт.

    Функцию можно безопасно вызывать из ручного start/stop.
    """
    task = _restart_tasks.pop(
        stream_id,
        None,
    )

    cancelled = False

    if task is not None and not task.done():
        task.cancel()
        cancelled = True

        print(
            f"[SUPERVISOR] "
            f"pending restart cancelled "
            f"stream={stream_id}",
            flush=True,
        )

    if reset_backoff:
        _restart_attempts.pop(
            stream_id,
            None,
        )
        _healthy_since.pop(
            stream_id,
            None,
        )

    return cancelled


def _restart_task_finished(
    stream_id: int,
    task: asyncio.Task,
) -> None:
    """
    Удаляет завершённую задачу из реестра.

    Проверка identity не позволяет старой задаче удалить
    новую задачу того же потока.
    """
    current = _restart_tasks.get(
        stream_id
    )

    if current is task:
        _restart_tasks.pop(
            stream_id,
            None,
        )

    if task.cancelled():
        return

    try:
        exception = task.exception()
    except asyncio.CancelledError:
        return

    if exception is not None:
        print(
            f"[SUPERVISOR] "
            f"restart task exception "
            f"stream={stream_id}: "
            f"{exception}",
            flush=True,
        )


def _schedule_restart(
    *,
    session_id: int,
    stream_id: int,
    expected_pid: str | None,
) -> None:
    """
    Создаёт не более одной restart-задачи для stream_id.
    """
    existing = _restart_tasks.get(
        stream_id
    )

    if existing is not None and not existing.done():
        return

    task = asyncio.create_task(
        _restart_stream(
            session_id=session_id,
            stream_id=stream_id,
            expected_pid=expected_pid,
        ),
        name=(
            f"stream-restart-{stream_id}"
        ),
    )

    _restart_tasks[stream_id] = task

    task.add_done_callback(
        lambda completed_task: (
            _restart_task_finished(
                stream_id,
                completed_task,
            )
        )
    )


async def _restart_stream(
    *,
    session_id: int,
    stream_id: int,
    expected_pid: str | None,
) -> None:
    """
    Ожидает backoff и перезапускает конкретный поток.

    Каждый поток ждёт в собственной asyncio.Task, поэтому
    Kick с задержкой 60 секунд не блокирует Twitch/YouTube.
    """
    completed = restart_count(stream_id)
    attempt = completed + 1
    delay = policies.for_stream(stream_id).delay(completed)

    print(
        f"[SUPERVISOR] "
        f"restart scheduled "
        f"stream={stream_id} "
        f"attempt={attempt} "
        f"delay={delay}s",
        flush=True,
    )

    log_buffer.add(
        stream_id,
        (
            "Automatic restart scheduled "
            f"attempt={attempt} "
            f"delay={delay}s"
        ),
    )

    try:
        await asyncio.sleep(
            delay
        )

        async with AsyncSessionLocal() as db:
            session_result = await db.execute(
                select(StreamSession)
                .where(
                    StreamSession.id
                    == session_id
                )
            )

            session = (
                session_result
                .scalar_one_or_none()
            )

            if session is None:
                print(
                    f"[SUPERVISOR] "
                    f"restart cancelled "
                    f"stream={stream_id}; "
                    f"session not found",
                    flush=True,
                )
                return

            # В текущей модели поле StreamSession.status
            # отображается через StreamStatus.
            #
            # Поэтому после чтения из БД ожидаем
            # StreamStatus.RUNNING.
            if (
                session.status
                != StreamStatus.RUNNING
            ):
                print(
                    f"[SUPERVISOR] "
                    f"restart cancelled "
                    f"stream={stream_id}; "
                    f"session status="
                    f"{session.status}",
                    flush=True,
                )
                return

            current_pid = (
                str(session.process_id)
                if session.process_id
                else None
            )

            normalized_expected_pid = (
                str(expected_pid)
                if expected_pid
                else None
            )

            # Если PID изменился, значит поток уже был
            # вручную или другим механизмом перезапущен.
            if (
                current_pid
                != normalized_expected_pid
            ):
                print(
                    f"[SUPERVISOR] "
                    f"restart cancelled "
                    f"stream={stream_id}; "
                    f"PID changed "
                    f"old={normalized_expected_pid} "
                    f"current={current_pid}",
                    flush=True,
                )
                return

            stream_result = await db.execute(
                select(Stream)
                .where(
                    Stream.id
                    == stream_id
                )
            )

            stream = (
                stream_result
                .scalar_one_or_none()
            )

            if stream is None:
                print(
                    f"[SUPERVISOR] "
                    f"restart cancelled "
                    f"stream={stream_id}; "
                    f"stream not found",
                    flush=True,
                )
                return

            # Recheck after the sleep in case an admin changed the policy.
            if await _finish_if_exhausted(db, session, stream):
                return

            stream.status = (
                StreamStatus.RESTARTING
            )

            session.error_message = (
                "Automatic restart "
                f"attempt={attempt}"
            )

            await db.commit()

            _restart_attempts[stream_id] = attempt
            try:
                new_pid = (
                    await stream_manager.start(
                        stream,
                        session_uuid=session.uuid,
                    )
                )

            except Exception as exc:
                # Оставляем session running, поскольку
                # пользователь всё ещё хочет держать
                # этот поток включённым.
                session.status = (
                    StreamStatus.RUNNING
                )
                session.process_id = None
                session.error_message = (
                    "Automatic restart "
                    f"attempt={attempt} "
                    f"failed: {exc}"
                )

                stream.status = (
                    StreamStatus.RESTARTING
                )

                await db.commit()

                log_buffer.add(
                    stream_id,
                    (
                        "Automatic restart failed "
                        f"attempt={attempt}: {exc}"
                    ),
                )

                print(
                    f"[SUPERVISOR] "
                    f"restart failed "
                    f"stream={stream_id} "
                    f"attempt={attempt}: "
                    f"{exc}",
                    flush=True,
                )

                return

            # Повторно блокируем и читаем сессию:
            # за время stream_manager.start() пользователь
            # мог нажать Stop.
            await db.refresh(
                session
            )

            if (
                session.status
                != StreamStatus.RUNNING
            ):
                await stream_manager.stop(
                    stream_id,
                    new_pid,
                )

                print(
                    f"[SUPERVISOR] "
                    f"new process stopped because "
                    f"session changed "
                    f"stream={stream_id} "
                    f"status={session.status}",
                    flush=True,
                )
                return

            session.process_id = str(
                new_pid
            )
            session.error_message = None

            stream.status = (
                StreamStatus.RUNNING
            )

            await db.commit()

            _mark_unhealthy(stream_id)

            log_buffer.add(
                stream_id,
                (
                    "Automatic restart succeeded "
                    f"attempt={attempt} "
                    f"PID={new_pid}"
                ),
            )

            print(
                f"[SUPERVISOR] "
                f"restart OK "
                f"stream={stream_id} "
                f"attempt={attempt} "
                f"pid={new_pid}",
                flush=True,
            )

    except asyncio.CancelledError:
        print(
            f"[SUPERVISOR] "
            f"restart task cancelled "
            f"stream={stream_id}",
            flush=True,
        )
        raise


async def monitor_streams():
    print(
        "[SUPERVISOR] Monitor started",
        flush=True,
    )

    while True:
        try:
            async with AsyncSessionLocal() as db:
                result = await db.execute(
                    select(StreamSession)
                    .where(
                        StreamSession.status
                        == StreamStatus.RUNNING
                    )
                    .order_by(
                        StreamSession.created_at.desc(),
                        StreamSession.id.desc(),
                    )
                )

                sessions = list(
                    result.scalars().all()
                )

                # Защита от старых дублирующихся running
                # сессий: для каждого stream_id проверяем
                # только самую новую.
                seen_stream_ids: set[int] = set()

                for session in sessions:
                    stream_id = (
                        session.stream_id
                    )

                    if stream_id in seen_stream_ids:
                        continue

                    seen_stream_ids.add(
                        stream_id
                    )

                    pid = (
                        str(session.process_id)
                        if session.process_id
                        else None
                    )

                    alive = bool(
                        pid
                    ) and stream_manager.pid_alive(
                        pid
                    )

                    stalled = False
                    stall_seconds = 0.0

                    if alive:
                        observation = (
                            _media_watchdog.observe(
                                stream_id,
                                pid,
                                metrics_store.get(
                                    stream_id
                                ),
                            )
                        )

                        if not observation.stalled:
                            if observation.progress_seen and observation.silence_seconds < 10:
                                _mark_healthy(stream_id)
                            else:
                                _mark_unhealthy(stream_id)
                            continue

                        stalled = True
                        stall_seconds = (
                            observation.silence_seconds
                        )

                        print(
                            f"[SUPERVISOR] "
                            f"media stalled "
                            f"pid={pid} "
                            f"stream={stream_id} "
                            f"silence={stall_seconds:.1f}s",
                            flush=True,
                        )

                        log_buffer.add(
                            stream_id,
                            (
                                "FFmpeg media progress "
                                "stalled for "
                                f"{stall_seconds:.1f}s"
                            ),
                        )

                        stopped = (
                            await stream_manager.stop(
                                stream_id,
                                pid,
                            )
                        )

                        if not stopped:
                            print(
                                f"[SUPERVISOR] "
                                f"stalled process could not "
                                f"be stopped "
                                f"pid={pid} "
                                f"stream={stream_id}",
                                flush=True,
                            )
                            continue

                    _media_watchdog.remove(
                        stream_id
                    )

                    _mark_unhealthy(
                        stream_id
                    )

                    existing_task = (
                        _restart_tasks.get(
                            stream_id
                        )
                    )

                    if (
                        existing_task is not None
                        and not existing_task.done()
                    ):
                        continue

                    if not stalled:
                        print(
                            f"[SUPERVISOR] "
                            f"dead or missing ffmpeg "
                            f"pid={pid} "
                            f"stream={stream_id}",
                            flush=True,
                        )

                    stream_result = await db.execute(
                        select(Stream)
                        .where(
                            Stream.id
                            == stream_id
                        )
                    )

                    stream = (
                        stream_result
                        .scalar_one_or_none()
                    )

                    if stream is None:
                        continue

                    policies.ids[stream_id] = stream.uuid
                    if await _finish_if_exhausted(db, session, stream):
                        continue

                    stream.status = (
                        StreamStatus.RESTARTING
                    )

                    if stalled:
                        session.error_message = (
                            "FFmpeg process is alive but "
                            "media progress stalled for "
                            f"{stall_seconds:.1f}s; "
                            "automatic restart scheduled"
                        )
                    else:
                        session.error_message = (
                            "FFmpeg process stopped "
                            "unexpectedly; automatic "
                            "restart scheduled"
                        )

                    await db.commit()

                    _schedule_restart(
                        session_id=session.id,
                        stream_id=stream_id,
                        expected_pid=pid,
                    )

        except asyncio.CancelledError:
            print(
                "[SUPERVISOR] Monitor stopping",
                flush=True,
            )

            tasks = list(
                _restart_tasks.values()
            )

            for task in tasks:
                if not task.done():
                    task.cancel()

            if tasks:
                await asyncio.gather(
                    *tasks,
                    return_exceptions=True,
                )

            _restart_tasks.clear()
            _media_watchdog.clear()

            print(
                "[SUPERVISOR] Monitor stopped",
                flush=True,
            )
            raise

        except Exception as exc:
            print(
                "[SUPERVISOR ERROR]",
                exc,
                flush=True,
            )

        await asyncio.sleep(10)


async def shutdown_streams():

    logger.info(
        "[LIFECYCLE] Stopping streams..."
    )


    await stream_manager.stop_all()


    logger.info(
        "[LIFECYCLE] Streams stopped"
    )
