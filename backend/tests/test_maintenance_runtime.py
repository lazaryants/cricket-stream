"""Supervisor and access tests. No network or production database required."""
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from fastapi import HTTPException

from app.engine.maintenance import StreamPolicy, policies


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        with patch.dict(os.environ, {
            "APP_NAME": "test", "APP_VERSION": "test", "DEBUG": "false",
            "HOST": "localhost", "PORT": "8000", "DATABASE_URL": "postgresql+asyncpg://localhost/test",
            "FFMPEG_PATH": "ffmpeg", "STREAMLINK_PATH": "streamlink", "YT_DLP_PATH": "yt-dlp",
            "MAX_STREAMS": "16", "PREVIEW_INTERVAL": "4", "LOG_LEVEL": "info",
            "JWT_SECRET_KEY": os.urandom(64).hex(),
        }):
            from app.engine import lifecycle
            from app.api.v1 import maintenance
        cls.supervisor = lifecycle
        cls.routes = maintenance

    def setUp(self):
        from app.models.enums import StreamStatus
        self.status = StreamStatus
        self.stream = SimpleNamespace(id=42, uuid=uuid4(), status=StreamStatus.RESTARTING)
        self.session = SimpleNamespace(uuid=uuid4(), status=StreamStatus.RUNNING, process_id=None)
        self.db = AsyncMock()
        self.addCleanup(self.supervisor.cancel_restart, 42)

    async def test_roles(self):
        from app.models.enums import UserRole
        for route in self.routes.router.routes:
            self.assertIn(self.routes.require_admin, [d.call for d in route.dependant.dependencies])
        for role in (UserRole.OPERATOR, UserRole.VIEWER):
            with self.assertRaises(HTTPException) as exc:
                await self.routes.require_admin(SimpleNamespace(role=role, is_superuser=False))
            self.assertEqual(exc.exception.status_code, 403)

    async def test_limit_reached_and_manual_reset(self):
        sup = self.supervisor
        sup._restart_attempts[42] = 15
        with patch.object(sup.session_logger, "add") as record:
            self.assertTrue(await sup._finish_if_exhausted(self.db, self.session, self.stream))
            record.assert_called_once()
        self.assertEqual(self.session.status, self.status.ERROR)
        self.assertEqual(self.stream.status, self.status.ERROR)
        self.assertIsNotNone(self.session.stopped_at)
        self.db.commit.assert_awaited_once()
        sup.cancel_restart(42)
        self.assertEqual(sup.restart_count(42), 0)

    async def test_manual_stop_wins(self):
        self.session.status = self.status.STOPPED
        with patch.object(policies, "for_stream", return_value=StreamPolicy(enabled=False)):
            self.assertTrue(await self.supervisor._finish_if_exhausted(self.db, self.session, self.stream))
        self.db.commit.assert_not_awaited()
        self.assertEqual(self.session.status, self.status.STOPPED)

    async def test_only_sustained_health_resets_counter(self):
        sup = self.supervisor
        sup._restart_attempts[42] = 4
        with patch.object(sup, "monotonic", side_effect=[0, 119, 130, 250]):
            sup._mark_healthy(42)
            sup._mark_healthy(42)
            sup._mark_unhealthy(42)
            sup._mark_healthy(42)
            self.assertEqual(sup.restart_count(42), 4)
            sup._mark_healthy(42)
            self.assertEqual(sup.restart_count(42), 0)
