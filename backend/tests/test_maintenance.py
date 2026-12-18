import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from app.engine.log_archive import MIB, LogArchive, reverse_lines
from app.engine.maintenance import LogPolicy, Policies, PolicyStore, StreamPolicy, policies
from app.engine.session_logger import SessionLogger


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.archive = LogArchive(self.root)
        self.uid = uuid4()
        self.current, self.previous = self.archive.paths(self.uid)
        self.policy = LogPolicy(days=14, file_mib=1, total_mib=2)

    def test_expired_active_symlinks_and_unrelated_files(self):
        self.current.touch()
        self.previous.touch()
        target = self.root / "other.jsonl"
        target.write_text("test")
        link = self.archive.paths(uuid4())[0]
        link.symlink_to(target)
        for path in (self.current, self.previous, target):
            os.utime(path, (1, 1))
        plan = self.archive.inspect(self.policy, {str(self.uid)}, apply=True)
        self.assertEqual((plan["protected"], plan["selected"]), (2, 0))
        self.assertTrue(self.current.exists() and self.previous.exists())
        self.archive.inspect(self.policy, set(), apply=True)
        self.assertEqual(set(self.root.iterdir()), {target, link})

    def test_quota_and_stale_confirmation(self):
        self.current.write_bytes(b"a" * MIB)
        another = self.archive.paths(uuid4())[0]
        another.write_bytes(b"b" * (MIB + 5))
        plan = self.archive.inspect(self.policy, {str(self.uid)})
        self.assertEqual(plan["selected"], 1)
        self.assertTrue(another.exists())
        keys = ("selected", "selected_bytes", "token")
        expected = {key: plan[key] for key in keys}
        another.write_bytes(b"new")
        with self.assertRaises(RuntimeError):
            self.archive.inspect(self.policy, set(), apply=True, expected=expected)
        another.write_bytes(b"c" * (MIB + 1))
        self.archive.inspect(self.policy, {str(self.uid)}, apply=True)
        self.assertTrue(self.current.exists())
        self.assertFalse(another.exists())

    def test_rotation_and_filtered_tail(self):
        self.current.write_bytes(b" " * MIB + b'\n{"message":"old","level":"error"}\n')
        item = {"session_uuid": str(self.uid), "message": "new", "level": "info"}
        self.archive.append(item, self.policy)
        with self.current.open("ab") as f:
            f.write(b'{"message":')
        self.assertTrue(self.previous.is_file())
        tail = self.archive.tail(self.uid, 2, None, None)
        self.assertEqual([x["message"] for x in tail], ["old", "new"])
        self.assertEqual(self.archive.tail(self.uid, 1, None, "error"), tail[:1])
        self.assertEqual(self.archive.tail(self.uid, 1, None, None), [item])

    def test_tail_does_not_scan_large_file(self):
        with self.current.open("wb") as file:
            file.seek(14 * 1024 * MIB)
            file.write(b"\nlast\n")
        with self.current.open("rb") as file:
            lines = reverse_lines(file, MIB)
            self.assertEqual(next(lines), b"")
            self.assertEqual(next(lines), b"last")
            self.assertGreater(file.tell(), 13 * 1024 * MIB)

    def test_ffmpeg_storm_retains_first_and_summary(self):
        logger = SessionLogger(self.root)
        output = io.StringIO()
        with redirect_stdout(output):
            for i in range(9000):
                logger.process_line(10, self.uid, "ffmpeg", f"Non-monotonous DTS {i}")
            logger.flush(force=True)
        self.assertEqual(len(output.getvalue().splitlines()), 2)
        rows = logger.get(self.uid, level="warning")
        self.assertEqual(len(rows), 2)
        self.assertIn("8999", rows[-1]["message"])

    def test_filters_and_diagnostics(self):
        logger = SessionLogger(self.root)
        msg = "[hls @ 0xab] Opening '/tmp/segment_000123.ts' for writing"
        with redirect_stdout(io.StringIO()):
            logger.process_line(10, self.uid, "ffmpeg", msg)
            self.assertFalse(self.current.exists())
            for _ in range(5):
                logger.process_line(10, self.uid, "ffmpeg", "Error opening rtmp://example/key")
            with patch.object(policies, "for_stream", return_value=StreamPolicy(verbose=True)):
                logger.process_line(10, self.uid, "ffmpeg", msg)
            logger.flush(force=True)
        self.assertEqual(len(logger.get(self.uid)), 3)
        self.assertNotIn("example/key", self.current.read_text())
        self.assertIn(msg, self.current.read_text())

    def test_backoff_and_limits(self):
        policy = StreamPolicy()
        self.assertEqual([policy.delay(i) for i in range(6)], [5, 10, 20, 40, 60, 60])
        self.assertTrue(policy.allows(14))
        self.assertFalse(policy.allows(15))
        self.assertTrue(StreamPolicy(unlimited=True).allows(10000))
        self.assertFalse(StreamPolicy(enabled=False, unlimited=True).allows(0))
        self.assertEqual(StreamPolicy(delay_seconds=30).delay(30), 30)
        with self.assertRaises(ValueError):
            LogPolicy(total_mib=32)

    def test_persistence_by_uuid(self):
        store = PolicyStore(self.root / "maintenance.json")
        store.save(Policies(streams={self.uid: StreamPolicy(verbose=True)}, logs=self.policy))
        loaded = PolicyStore(store.path)
        loaded.load()
        loaded.ids[10] = self.uid
        self.assertTrue(loaded.for_stream(10).verbose)
        self.assertFalse(loaded.for_stream(11).verbose)
        self.assertEqual(loaded.current.logs, self.policy)
