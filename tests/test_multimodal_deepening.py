"""v0.9 多模态深化测试：语音会话/截图流水线/播报队列。

全部离线模拟：转写文本与 Mock OCR 注入，不录音、不合成语音、
不接真实 OCR 服务、不联网。语音确认/OCR 永不构成授权。
"""
from __future__ import annotations

import json
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.multimodal import (  # noqa: E402
    MultimodalError, OcrConfig, SpeechQueue, VoiceSession,
    build_speech_script, mock_ocr_engine, multimodal_status,
    run_screenshot_file_pipeline, run_screenshot_pipeline)


def _png_chunk(chunk_type: bytes, body: bytes) -> bytes:
    return (struct.pack(">I", len(body)) + chunk_type + body
            + struct.pack(">I", zlib.crc32(chunk_type + body)))


def _make_png(width=800, height=600) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr)
            + _png_chunk(b"IDAT", zlib.compress(b"\x00\x00\x00\x00"))
            + _png_chunk(b"IEND", b""))


class VoiceSessionTests(unittest.TestCase):
    def test_ready_command_stays_listening_without_executing(self):
        session = VoiceSession()
        with self.assertRaises(MultimodalError):
            session.feed("轩哥巡检一下项目")
        session.start(now=0)
        turn = session.feed("轩哥巡检一下项目", now=1)
        self.assertEqual(turn.outcome, "ready")
        self.assertTrue(turn.dispatch_ready)
        self.assertEqual(session.state, "listening")
        self.assertFalse(turn.to_dict()["voice_is_authorization"])

    def test_write_voice_confirm_never_authorizes(self):
        session = VoiceSession()
        session.start(now=0)
        turn = session.feed("轩哥把文件删掉", now=1)
        self.assertEqual(turn.outcome, "needs_confirmation")
        self.assertEqual(session.state, "awaiting_confirmation")
        turn = session.feed("确认", now=2)
        self.assertEqual(turn.outcome, "confirmed_pending_external")
        self.assertFalse(turn.dispatch_ready)
        self.assertEqual(session.state, "listening")
        self.assertIsNone(session.pending)

    def test_cancel_and_supersede_discard_pending(self):
        session = VoiceSession()
        session.start(now=0)
        session.feed("轩哥把文件删掉", now=1)
        turn = session.feed("取消", now=2)
        self.assertEqual(turn.outcome, "cancelled")
        session.feed("轩哥把文件删掉", now=3)
        turn = session.feed("轩哥巡检一下项目", now=4)
        self.assertEqual(turn.outcome, "ready")
        self.assertIn("顶替", turn.message)
        self.assertIsNone(session.pending)

    def test_clarification_retries_bounded(self):
        session = VoiceSession(max_clarifications=2)
        session.start(now=0)
        self.assertEqual(session.feed("轩哥", now=1).outcome,
                         "clarification")
        self.assertEqual(session.state, "clarifying")
        turn = session.feed("轩哥巡检一下项目", now=2)
        self.assertEqual(turn.outcome, "ready")
        session.feed("轩哥", now=3)
        session.feed("轩哥", now=4)
        turn = session.feed("轩哥", now=5)
        self.assertEqual(turn.outcome, "clarification_exhausted")
        self.assertEqual(session.state, "idle")

    def test_confirmation_timeout_discards_pending(self):
        session = VoiceSession(confirmation_timeout_seconds=10)
        session.start(now=0)
        session.feed("轩哥把文件删掉", now=1)
        self.assertFalse(session.tick(now=5))
        self.assertTrue(session.tick(now=11))
        self.assertEqual(session.state, "idle")
        self.assertIsNone(session.pending)
        with self.assertRaises(MultimodalError):
            session.feed("确认", now=12)

    def test_speaking_barge_in_and_finish(self):
        session = VoiceSession()
        session.start(now=0)
        session.enqueue_speech("巡检完成", priority="normal", now=1)
        self.assertEqual(session.state, "speaking")
        turn = session.feed("轩哥巡检一下项目", now=2)
        self.assertEqual(turn.outcome, "barge_in_ready")
        self.assertEqual(turn.state_before, "speaking")
        session.enqueue_speech("第一条", now=3)
        session.enqueue_speech("第二条", priority="critical", now=4)
        finished = session.finish_speech(now=5)
        self.assertIn("第一条", finished.script.plain_text)
        self.assertEqual(session.state, "speaking")
        session.finish_speech(now=6)
        self.assertEqual(session.state, "listening")

    def test_session_validation_and_end(self):
        with self.assertRaises(MultimodalError):
            VoiceSession(max_clarifications=0)
        with self.assertRaises(MultimodalError):
            VoiceSession(confirmation_timeout_seconds=float("nan"))
        session = VoiceSession()
        session.start(now=10)
        with self.assertRaises(MultimodalError):
            session.feed("轩哥巡检一下项目", now=9)   # 时钟倒退
        session.end(now=11)
        with self.assertRaises(MultimodalError):
            session.start(now=12)
        self.assertEqual(session.snapshot()["execution"],
                         "never_in_session")


class ScreenshotPipelineTests(unittest.TestCase):
    def test_disabled_ocr_zero_engine_calls_metadata_only(self):
        calls = []

        def engine(data, language):
            calls.append(1)
            return "不应被调用"

        result = run_screenshot_pipeline(
            _make_png(), ocr_engine=engine, with_speech=True)
        self.assertEqual(calls, [])
        self.assertEqual(result.gate, "metadata_only")
        self.assertFalse(result.dispatch_ready)
        self.assertEqual([s.name for s in result.stages],
                         ["metadata", "ocr", "routing", "gate"])
        self.assertEqual(result.stages[1].status, "disabled")
        self.assertIsNotNone(result.speech)

    def test_mock_ocr_write_intent_blocked(self):
        result = run_screenshot_pipeline(
            _make_png(),
            ocr_config=OcrConfig(enabled=True, engine="mock"),
            ocr_engine=mock_ocr_engine("请删除所有文件并覆盖配置"))
        self.assertEqual(result.action, "blocked_write")
        self.assertEqual(result.gate, "blocked_write")
        self.assertTrue(result.needs_confirmation)
        self.assertFalse(result.dispatch_ready)

    def test_mock_ocr_execute_needs_confirmation(self):
        result = run_screenshot_pipeline(
            _make_png(),
            ocr_config=OcrConfig(enabled=True, engine="mock"),
            ocr_engine=mock_ocr_engine("项目结构 src tests docs"))
        self.assertEqual(result.action, "execute")
        self.assertEqual(result.gate, "needs_confirmation")
        self.assertTrue(result.needs_confirmation)
        self.assertFalse(result.dispatch_ready)
        self.assertFalse(result.to_dict()["ocr_is_authorization"])

    def test_question_write_intent_not_masked_by_disabled_ocr(self):
        result = run_screenshot_pipeline(
            _make_png(), question="帮我把截图里的文件删掉")
        self.assertEqual(result.action, "blocked_write")
        self.assertEqual(result.gate, "blocked_write")
        self.assertTrue(result.needs_confirmation)

    def test_file_pipeline_fenced_single_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "shot.png").write_bytes(_make_png(4, 3))
            result = run_screenshot_file_pipeline(root, "shot.png")
            self.assertEqual(result.gate, "metadata_only")
            with self.assertRaises(MultimodalError):
                run_screenshot_file_pipeline(root, "../shot.png")


class SpeechQueueTests(unittest.TestCase):
    def test_priority_order_fifo_within_level(self):
        queue = SpeechQueue()
        queue.enqueue("低优先级", priority="low", now=0)
        queue.enqueue("普通一", priority="normal", now=1)
        queue.enqueue("紧急告警", priority="critical", now=2)
        queue.enqueue("普通二", priority="normal", now=3)
        order = []
        while True:
            item = queue.start_next()
            if item is None:
                break
            order.append(item.script.plain_text)
            queue.finish_current()
        self.assertEqual(order, ["紧急告警。", "普通一。",
                                 "普通二。", "低优先级。"])

    def test_dedupe_ttl_and_cancel(self):
        queue = SpeechQueue()
        first = queue.enqueue("告警", priority="high",
                              dedupe_key="disk", ttl_seconds=10, now=0)
        again = queue.enqueue("告警重复", priority="high",
                              dedupe_key="disk", now=1)
        self.assertEqual(first.item_id, again.item_id)
        self.assertEqual(len(queue), 1)
        self.assertEqual(queue.deduped_count, 1)
        self.assertEqual(queue.expire(now=11), 1)
        self.assertEqual(len(queue), 0)
        item = queue.enqueue("周报", now=12)
        self.assertTrue(queue.cancel(item.item_id))
        self.assertFalse(queue.cancel("speech-999"))

    def test_overflow_evicts_lowest_only_for_more_urgent(self):
        queue = SpeechQueue(max_items=2)
        queue.enqueue("低一", priority="low", now=0)
        queue.enqueue("低二", priority="low", now=1)
        with self.assertRaises(MultimodalError):
            queue.enqueue("低三", priority="low", now=2)
        queue.enqueue("紧急", priority="critical", now=3)
        self.assertEqual(queue.evicted_count, 1)
        self.assertEqual(queue.peek().priority_label, "critical")
        self.assertEqual(len(queue), 2)

    def test_interrupt_requeue_and_redaction(self):
        queue = SpeechQueue()
        script = build_speech_script("密码是 hunter2secret 请注意")
        item = queue.enqueue(script, priority="high", now=0)
        self.assertNotIn("hunter2secret", item.script.plain_text)
        queue.start_next()
        with self.assertRaises(MultimodalError):
            queue.start_next()
        interrupted = queue.interrupt_current(requeue=True)
        self.assertEqual(interrupted.item_id, item.item_id)
        self.assertEqual(queue.peek().item_id, item.item_id)
        with self.assertRaises(MultimodalError):
            queue.enqueue("x", priority="urgent")
        with self.assertRaises(MultimodalError):
            SpeechQueue(max_items=0)

    def test_status_reports_deepening(self):
        status = multimodal_status()
        self.assertEqual(status["voice_session"],
                         "offline_state_machine")
        self.assertEqual(status["ocr"], "disabled_by_default")
        self.assertEqual(status["speech_queue"],
                         "priority_script_queue")


class CliTests(unittest.TestCase):
    def _run(self, *args):
        return subprocess.run(
            [sys.executable, str(ROOT / "tools" / "multimodal.py"),
             *args], capture_output=True, text=True,
            encoding="utf-8", timeout=60, cwd=ROOT)

    def test_cli_session_and_speech_queue(self):
        proc = self._run("session", "轩哥把文件删掉", "取消", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["turns"][0]["outcome"],
                         "needs_confirmation")
        self.assertEqual(payload["turns"][1]["outcome"], "cancelled")
        proc = self._run("speech-queue", "--item", "low:周报好了",
                         "--item", "critical:磁盘告警", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        order = json.loads(proc.stdout)["play_order"]
        self.assertEqual(order[0]["priority_label"], "critical")
        proc = self._run("speech-queue", "--item", "badformat")
        self.assertEqual(proc.returncode, 2)

    def test_cli_screenshot_pipeline(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
            shot = Path(tmp) / "shot.png"
            shot.write_bytes(_make_png(4, 3))
            relative = shot.relative_to(ROOT).as_posix()
            proc = self._run("screenshot", relative, "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["gate"], "metadata_only")
            self.assertEqual(len(payload["stages"]), 4)
            proc = self._run(
                "screenshot", relative, "--enable-mock-ocr",
                "请删除所有文件")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("blocked_write", proc.stdout)


if __name__ == "__main__":
    unittest.main()
