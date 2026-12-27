"""R7 审计 B 路回归：播报脱敏绕过/会话与队列状态机/截图门。

全部离线：转写文本与 Mock OCR 注入，不录音、不合成语音、
不接真实 OCR 服务、不联网。语音/OCR 永不构成授权。
"""
from __future__ import annotations

import json
import struct
import subprocess
import sys
import unittest
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.multimodal import (  # noqa: E402
    MultimodalError, OcrConfig, SpeechQueue, VoiceSession,
    build_speech_script, mock_ocr_engine, parse_voice_command,
    route_multimodal, run_screenshot_pipeline, sanitize_echo_text)


def _png_chunk(chunk_type: bytes, body: bytes) -> bytes:
    return (struct.pack(">I", len(body)) + chunk_type + body
            + struct.pack(">I", zlib.crc32(chunk_type + body)))


def _make_png(width=4, height=3) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr)
            + _png_chunk(b"IDAT", zlib.compress(b"\x00" * 16))
            + _png_chunk(b"IEND", b""))


class SpeechRedactionBypassTests(unittest.TestCase):
    """H1：播报稿脱敏绕过形态。"""

    def assert_redacted(self, source, *leaked):
        script = build_speech_script(source, greeting="")
        for secret in leaked:
            self.assertNotIn(secret, script.plain_text, source)
        return script

    def test_is_forms_and_authorization_basic(self):
        self.assert_redacted("password is Hunter2secret ok",
                             "Hunter2secret")
        self.assert_redacted("api key is abcdef123456 ok",
                             "abcdef123456")
        self.assert_redacted(
            "Authorization: Basic dXNlcjpwYXNzd29yZA== end",
            "dXNlcjpwYXNzd29yZA")
        self.assert_redacted("Authorization Basic dXNlcjpwYXNz end",
                             "dXNlcjpwYXNz")
        self.assert_redacted("Bearer: abcdef1234567890 end",
                             "abcdef1234567890")
        self.assert_redacted("Bearer=abcdef1234567890 end",
                             "abcdef1234567890")

    def test_fullwidth_and_homoglyph(self):
        self.assert_redacted("ｐａｓｓｗｏｒｄ：ｈｕｎｔｅｒ２ｘ",
                             "hunter2x")
        self.assert_redacted("pаssword is hunter2x", "hunter2x")
        self.assert_redacted("ѕk-abcdefgh12345678", "abcdefgh12345678")
        self.assert_redacted("手机 １３８１２３４５６７８ 请回电",
                             "13812345678")
        self.assert_redacted("ｓｋ－abcdefgh12345678",
                             "abcdefgh12345678")

    def test_private_key_lower_and_pgp(self):
        self.assert_redacted(
            "-----begin private key----- abc123secret "
            "-----end private key----- done", "abc123secret")
        self.assert_redacted(
            "-----BEGIN PGP PRIVATE KEY BLOCK----- abc123secret "
            "-----END PGP PRIVATE KEY BLOCK----- done", "abc123secret")

    def test_spaced_forms(self):
        self.assert_redacted("key sk - abcdefgh12345678 end",
                             "abcdefgh12345678")
        self.assert_redacted(
            "token eyJhbGciOiJIUzI1NiJ9 . eyJzdWIiOiIxIn0 . "
            "signaturepart end", "eyJhbGci", "signaturepart")
        self.assert_redacted("身份证 110101 19900101 1234 end",
                             "110101", "19900101")
        self.assert_redacted("手机 138 1234 5678 end", "138", "5678")

    def test_at_email_and_otp(self):
        self.assert_redacted("邮箱 someone [at] example [dot] com end",
                             "someone", "example")
        self.assert_redacted("mail someone(at)example.com end",
                             "someone")
        self.assert_redacted("mail someone at example dot com end",
                             "someone")
        self.assert_redacted("验证码 123456 请勿泄露", "123456")
        self.assert_redacted("OTP is 654321 now", "654321")
        self.assert_redacted("your code is 112233 ok", "112233")
        self.assert_redacted("校验码为998877", "998877")

    def test_normal_text_not_over_redacted(self):
        script = build_speech_script(
            "巡检完成，成功率 95%，任务 3 个，password is required",
            greeting="")
        self.assertIn("巡检完成", script.plain_text)
        self.assertIn("百分之95", script.plain_text)
        self.assertIn("required", script.plain_text)


class DispatchWhitelistTests(unittest.TestCase):
    """M1：dispatch_ready 仅白名单无参只读；确认词无对象澄清。"""

    def test_sensitive_tools_need_confirmation(self):
        for transcript, tool in (
                ("查看系统信息", "project.system_info"),
                ("git状态", "project.git_status"),
                ("查看目录 src", "project.list_directory")):
            voice = parse_voice_command(transcript)
            self.assertEqual(voice.routed.tool_id, tool, transcript)
            self.assertTrue(voice.needs_confirmation, transcript)
        benign = parse_voice_command("轩哥巡检一下项目")
        self.assertFalse(benign.needs_confirmation)

    def test_dispatch_ready_only_whitelist(self):
        session = VoiceSession()
        session.start(now=0)
        turn = session.feed("轩哥巡检一下项目", now=1)
        self.assertTrue(turn.dispatch_ready)
        turn = session.feed("查看系统信息", now=2)
        self.assertEqual(turn.outcome, "needs_confirmation")
        self.assertFalse(turn.dispatch_ready)
        self.assertTrue(turn.requires_external_approval)
        self.assertIn("project.system_info", turn.pending_summary)
        turn = session.feed("确认", now=3)
        self.assertEqual(turn.outcome, "confirmed_pending_external")
        self.assertFalse(turn.dispatch_ready)
        self.assertTrue(turn.requires_external_approval)
        self.assertIn("查看系统信息", turn.pending_summary)
        self.assertTrue(turn.to_dict()["requires_external_approval"])

    def test_confirm_cancel_without_pending_clarifies(self):
        session = VoiceSession()
        session.start(now=0)
        for index, word in enumerate(("确认", "取消")):
            turn = session.feed(word, now=1 + index * 2)
            self.assertEqual(turn.outcome, "clarification", word)
            self.assertFalse(turn.dispatch_ready)
            session.feed("轩哥巡检一下项目", now=2 + index * 2)


class SpeechQueueStateTests(unittest.TestCase):
    """M2/M4/M6/M7：注入队列、满员回队、时钟毒化、dedupe。"""

    def test_injected_empty_queue_kept(self):
        queue = SpeechQueue(max_items=5)
        session = VoiceSession(speech_queue=queue)
        self.assertIs(session.speech_queue, queue)

    def test_interrupt_requeue_full_keeps_item(self):
        queue = SpeechQueue(max_items=1)
        queue.enqueue("第一条", now=0)
        current = queue.start_next(now=0)
        queue.enqueue("第二条", now=1)
        with self.assertRaises(MultimodalError):
            queue.interrupt_current(requeue=True)
        self.assertIsNotNone(queue.current)
        self.assertEqual(queue.current.item_id, current.item_id)
        self.assertTrue(queue.current.playing)
        queue.finish_current()
        self.assertEqual(queue.start_next(now=2).script.plain_text,
                         "第二条。")

    def test_failed_call_does_not_poison_clock(self):
        queue = SpeechQueue()
        with self.assertRaises(MultimodalError):
            queue.enqueue("x", priority="urgent", now=100)
        with self.assertRaises(MultimodalError):
            queue.enqueue("", now=100)
        self.assertEqual(queue.enqueue("正常播报", now=1).item_id,
                         "speech-1")
        with self.assertRaises(MultimodalError):
            queue.enqueue("y", now=10 ** 400)
        with self.assertRaises(MultimodalError):
            VoiceSession(listening_timeout_seconds=10 ** 400)

    def test_dedupe_urgent_upgrade_replaces(self):
        queue = SpeechQueue()
        first = queue.enqueue("低告警", priority="low",
                              dedupe_key="disk", now=0)
        upgraded = queue.enqueue("紧急告警", priority="critical",
                                 dedupe_key="disk", now=1)
        self.assertEqual(first.item_id, upgraded.item_id)
        self.assertEqual(upgraded.priority_label, "critical")
        self.assertIn("紧急告警", upgraded.script.plain_text)
        self.assertEqual(len(queue), 1)
        self.assertEqual(queue.peek(now=1).priority_label, "critical")

    def test_current_ttl_releases_dedupe(self):
        queue = SpeechQueue()
        first = queue.enqueue("第一条", dedupe_key="k",
                              ttl_seconds=5, now=0)
        queue.start_next(now=0)
        second = queue.enqueue("第二条", dedupe_key="k", now=10)
        self.assertNotEqual(first.item_id, second.item_id)
        self.assertEqual(len(queue), 1)
        self.assertEqual(queue.current.item_id, first.item_id)


class VoiceSessionSpeechStateTests(unittest.TestCase):
    """M3/M5：finish/interrupt 校验、enqueue 开播标注、超时。"""

    def test_finish_interrupt_require_speaking(self):
        session = VoiceSession()
        session.start(now=0)
        with self.assertRaises(MultimodalError):
            session.finish_speech(now=1)
        with self.assertRaises(MultimodalError):
            session.interrupt_speech(now=1)
        self.assertEqual(session.state, "listening")
        # 失败不毒化时钟
        item = session.enqueue_speech("播报一条", now=2)
        self.assertTrue(item.playing)
        self.assertEqual(session.state, "speaking")
        session.finish_speech(now=3)
        self.assertEqual(session.state, "listening")
        with self.assertRaises(MultimodalError):
            session.finish_speech(now=4)

    def test_enqueue_playing_annotation_actual_item(self):
        queue = SpeechQueue()
        queue.enqueue("既有紧急", priority="critical", now=0)
        session = VoiceSession(speech_queue=queue)
        session.start(now=0)
        item = session.enqueue_speech("普通一条", now=1)
        # 实际开播的是既有紧急条目，返回条目如实标注未开播。
        self.assertFalse(item.playing)
        self.assertEqual(session.state, "speaking")
        self.assertIn("既有紧急", queue.current.script.plain_text)
        self.assertTrue(queue.current.playing)

    def test_enqueue_finish_interrupt_tick_timeout(self):
        session = VoiceSession(listening_timeout_seconds=10)
        session.start(now=0)
        with self.assertRaises(MultimodalError):
            session.enqueue_speech("迟到播报", now=20)
        self.assertEqual(session.state, "idle")

        session = VoiceSession(speaking_timeout_seconds=10)
        session.start(now=0)
        session.enqueue_speech("播报一条", now=1)
        with self.assertRaises(MultimodalError):
            session.finish_speech(now=20)
        self.assertEqual(session.state, "idle")
        self.assertIsNone(session.speech_queue.current)

        session = VoiceSession(speaking_timeout_seconds=10)
        session.start(now=0)
        session.enqueue_speech("播报一条", now=1)
        with self.assertRaises(MultimodalError):
            session.interrupt_speech(now=20)
        self.assertEqual(session.state, "idle")

    def test_speaking_tick_timeout_not_stuck(self):
        session = VoiceSession(speaking_timeout_seconds=10)
        session.start(now=0)
        session.enqueue_speech("播报一条", now=1)
        self.assertTrue(session.tick(now=20))
        self.assertEqual(session.state, "idle")
        self.assertIsNone(session.speech_queue.current)

    def test_interrupt_requeue_full_session_consistent(self):
        queue = SpeechQueue(max_items=1)
        session = VoiceSession(speech_queue=queue)
        session.start(now=0)
        session.enqueue_speech("第一条", now=1)
        queue.enqueue("第二条", now=2)
        with self.assertRaises(MultimodalError):
            session.interrupt_speech(now=3, requeue=True)
        # 条目保留、状态一致，不卡死：finish 后可继续。
        self.assertEqual(session.state, "speaking")
        self.assertIsNotNone(queue.current)
        session.finish_speech(now=4)
        self.assertEqual(session.state, "speaking")
        session.finish_speech(now=5)
        self.assertEqual(session.state, "listening")

    def test_feed_prevalidation_preserves_pending_and_clock(self):
        session = VoiceSession()
        session.start(now=0)
        session.feed("轩哥把文件删掉", now=1)
        with self.assertRaises(MultimodalError):
            session.feed(123, now=100)  # type: ignore[arg-type]
        with self.assertRaises(MultimodalError):
            session.feed("巡" * 4001, now=100)
        self.assertIsNotNone(session.pending)
        turn = session.feed("确认", now=2)
        self.assertEqual(turn.outcome, "confirmed_pending_external")

    def test_max_turns_per_activation_restart(self):
        session = VoiceSession(max_turns=1,
                               listening_timeout_seconds=10)
        session.start(now=0)
        session.feed("轩哥巡检一下项目", now=1)
        with self.assertRaises(MultimodalError):
            session.feed("轩哥巡检一下项目", now=2)
        self.assertTrue(session.tick(now=20))
        session.start(now=21)
        turn = session.feed("轩哥巡检一下项目", now=22)
        self.assertEqual(turn.outcome, "ready")
        self.assertEqual(session.snapshot()["turns_scope"],
                         "per_activation")

    def test_snapshot_deep_copy(self):
        session = VoiceSession()
        session.start(now=0)
        session.feed("轩哥巡检一下项目", now=1)
        snap = session.snapshot()
        snap["history"][0]["outcome"] = "tampered"
        snap["speech_queue"]["pending"].append({"x": 1})
        fresh = session.snapshot()
        self.assertNotEqual(fresh["history"][0]["outcome"], "tampered")
        self.assertEqual(fresh["speech_queue"]["pending"], [])

    def test_sanitize_echo_strips_bidi_zero_width(self):
        cleaned = sanitize_echo_text("a\u202eb\u200bc\ufeffd\u2066e")
        self.assertEqual(cleaned, "abcde")


class ScreenshotGateTests(unittest.TestCase):
    """M8/低危：截断空文本、交易问题、mock 标注、--ocr 请求。"""

    def test_ocr_truncated_empty_needs_confirmation(self):
        config = OcrConfig(enabled=True, engine="mock", max_chars=100)
        result = run_screenshot_pipeline(
            _make_png(), ocr_config=config,
            ocr_engine=mock_ocr_engine(" " * 500))
        self.assertTrue(result.route.ocr.truncated)
        self.assertEqual(result.route.ocr.text, "")
        self.assertTrue(result.needs_confirmation)
        self.assertEqual(result.gate, "needs_confirmation")
        self.assertFalse(result.dispatch_ready)

    def test_question_trading_intent_not_masked(self):
        result = run_screenshot_pipeline(
            _make_png(), question="买入BTC做多")
        self.assertEqual(result.action, "planned_only")
        self.assertEqual(result.gate, "needs_confirmation")
        self.assertTrue(result.needs_confirmation)
        route = route_multimodal("image", text="卖出ETH",
                                 image_data=_make_png())
        self.assertEqual(route.action, "planned_only")
        self.assertTrue(route.needs_confirmation)

    def test_mock_ocr_demo_annotation(self):
        config = OcrConfig(enabled=True, engine="mock")
        result = run_screenshot_pipeline(
            _make_png(), ocr_config=config,
            ocr_engine=mock_ocr_engine("项目结构 src"))
        self.assertTrue(result.route.ocr.is_mock)
        self.assertTrue(result.route.ocr.to_dict()["demo"])
        self.assertIn("演示", result.stages[1].detail)
        self.assertIn("演示", result.route.reason)

    def test_ocr_requested_not_ignored(self):
        result = run_screenshot_pipeline(_make_png(),
                                         ocr_requested=True)
        self.assertEqual(result.gate, "metadata_only")
        self.assertIn("已请求 OCR", result.stages[1].detail)
        self.assertIn("默认禁用", result.stages[1].detail)


class CliTests(unittest.TestCase):
    def _run(self, *args):
        return subprocess.run(
            [sys.executable, str(ROOT / "tools" / "multimodal.py"),
             *args], capture_output=True, text=True,
            encoding="utf-8", errors="replace", cwd=ROOT, timeout=60)

    def test_cli_input_cap(self):
        proc = self._run("voice", "巡" * 4001)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("exceeds", proc.stderr)

    def test_cli_session_error_outputs_completed_turns(self):
        proc = self._run(
            "session", "轩哥巡检一下项目", "轩哥", "轩哥", "轩哥",
            "轩哥", "轩哥巡检一下项目", "--json")
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertGreaterEqual(payload["completed_turns"], 1)
        self.assertEqual(len(payload["turns"]),
                         payload["completed_turns"])
        self.assertIn("error", payload)

    def test_cli_screenshot_ocr_flag_and_mock_annotation(self):
        imports = ROOT / "data" / "imports"
        imports.mkdir(parents=True, exist_ok=True)
        shot = imports / "multimodal_r7b_shot.png"
        try:
            shot.write_bytes(_make_png(320, 240))
            proc = self._run(
                "screenshot", "data/imports/multimodal_r7b_shot.png",
                "--ocr")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("已请求 OCR", proc.stdout)
            proc = self._run(
                "screenshot", "data/imports/multimodal_r7b_shot.png",
                "--ocr", "--enable-mock-ocr", "项目结构 src")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("演示", proc.stdout)
        finally:
            shot.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
