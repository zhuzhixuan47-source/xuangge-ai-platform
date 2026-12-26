"""语音与多模态准备测试（v0.3）：语音路由/播报稿/元数据/OCR 禁用。

全部本地构造字节与 Mock 引擎，绝不接真实语音/OCR 服务、不联网。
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
    MultimodalError, OcrConfig, build_speech_script, extract_image_text,
    mock_ocr_engine, multimodal_status, parse_image_file,
    parse_image_metadata, parse_voice_command, route_multimodal)


def _png_chunk(chunk_type: bytes, body: bytes) -> bytes:
    return (struct.pack(">I", len(body)) + chunk_type + body
            + struct.pack(">I", zlib.crc32(chunk_type + body)))


def _make_png(width=4, height=3, color_type=6, text=None) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type,
                       0, 0, 0)
    data = b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr)
    if text:
        data += _png_chunk(b"tEXt", text)
    return data + _png_chunk(b"IEND", b"")


def _make_jpeg(width=640, height=480, exif=False) -> bytes:
    data = b"\xff\xd8"
    if exif:
        body = b"Exif\x00\x00" + b"\x00" * 16
        data += b"\xff\xe1" + struct.pack(">H", len(body) + 2) + body
    sof = struct.pack(">BHHB", 8, height, width, 3) + b"\x01\x22\x00" * 3
    data += b"\xff\xc0" + struct.pack(">H", len(sof) + 2) + sof
    return data + b"\xff\xd9"


def _make_gif(width=2, height=2, frames=1) -> bytes:
    data = b"GIF89a" + struct.pack("<HHBBB", width, height, 0x70, 0, 0)
    data += b"\x21\xf9\x04\x00\x00\x00\x00\x00" * frames
    return data + b"\x3b"


def _make_webp_vp8x(width=100, height=50, alpha=True) -> bytes:
    body = bytes([0x10 if alpha else 0, 0, 0, 0]) \
        + (width - 1).to_bytes(3, "little") \
        + (height - 1).to_bytes(3, "little")
    chunk = b"VP8X" + struct.pack("<I", len(body)) + body
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk


def _make_bmp(width=10, height=-5) -> bytes:
    header = b"BM" + struct.pack("<IHHI", 54, 0, 0, 54)
    dib = struct.pack("<IiiHH", 40, width, height, 1, 24) + b"\x00" * 24
    return header + dib


class VoiceCommandTests(unittest.TestCase):
    def test_wake_word_filler_and_asr_correction_route(self):
        voice = parse_voice_command("轩哥，嗯，那个帮我巡监一下项目好吗")
        self.assertTrue(voice.wake_word_detected)
        self.assertIn("巡检", voice.command_text)
        self.assertTrue(voice.corrections)
        self.assertEqual(voice.routed.action, "execute")
        self.assertEqual(voice.routed.tool_id, "project.list_directory")
        self.assertFalse(voice.needs_confirmation)
        self.assertGreater(voice.confidence, 0.5)

    def test_voice_write_intent_blocked_needs_confirmation(self):
        for transcript in ("轩哥把这个文件删掉",
                           "小轩，帮我把配置改掉",
                           "删除 src 里的文件"):
            voice = parse_voice_command(transcript)
            self.assertEqual(voice.routed.action, "blocked_write",
                             transcript)
            self.assertTrue(voice.needs_confirmation)
            self.assertIsNone(voice.routed.tool_id)

    def test_voice_trading_planned_only_and_report_confirmation(self):
        voice = parse_voice_command("轩哥，看看 BTC 行情要不要做多")
        self.assertEqual(voice.routed.action, "planned_only")
        self.assertTrue(voice.needs_confirmation)
        report = parse_voice_command("轩哥搞个报告")
        self.assertEqual(report.routed.action, "report")
        self.assertTrue(report.needs_confirmation)

    def test_voice_unclear_clarifies_without_routing(self):
        for transcript in ("轩哥", "嗯", "那个那个"):
            voice = parse_voice_command(transcript)
            self.assertIsNotNone(voice.clarification, transcript)
            self.assertIsNone(voice.routed)
        with self.assertRaises(MultimodalError):
            parse_voice_command("巡" * 4001)

    def test_voice_quoted_literal_not_corrected(self):
        voice = parse_voice_command("轩哥搜索包含「巡监」的文件")
        self.assertIn("巡监", voice.command_text)
        self.assertFalse(voice.corrections)


class SpeechScriptTests(unittest.TestCase):
    def test_script_strips_unreadable_and_verbalizes_percent(self):
        script = build_speech_script({
            "status": "completed",
            "summary": "巡检完成，成功率 95%。审计记录: abc123def4567890，"
                       "详见 docs/AGENT_RUNTIME.md 和 https://example.com/x",
            "output": "```python\nprint('secret')\n```",
        })
        self.assertIn("任务已完成", script.plain_text)
        self.assertIn("百分之95", script.plain_text)
        self.assertNotIn("abc123def4567890", script.plain_text)
        self.assertNotIn("AGENT_RUNTIME", script.plain_text)
        self.assertNotIn("example.com", script.plain_text)
        self.assertNotIn("secret", script.plain_text)
        self.assertTrue(script.segments)
        self.assertEqual(script.segments[-1].pause_after_ms, 600)

    def test_script_blocked_status_and_truncation(self):
        script = build_speech_script(
            {"status": "blocked_write", "summary": "写意图被拦截"})
        self.assertIn("安全门拦下", script.plain_text)
        long_script = build_speech_script("好" * 3000, max_chars=200)
        self.assertTrue(long_script.truncated)
        self.assertLessEqual(len(long_script.plain_text), 220)
        self.assertIn("后续内容请看屏幕", long_script.plain_text)

    def test_script_health_dict_and_bad_input(self):
        script = build_speech_script(
            {"health_score": 100, "unacknowledged_alerts": 0})
        self.assertIn("健康分 100 分", script.plain_text)
        self.assertIn("没有未确认告警", script.plain_text)
        with self.assertRaises(MultimodalError):
            build_speech_script(123)
        with self.assertRaises(MultimodalError):
            build_speech_script("x", max_chars=10)


class ImageMetadataTests(unittest.TestCase):
    def test_png_metadata_and_text_keys_only(self):
        data = _make_png(1920, 1080, 6,
                         text=b"Author\x00CameronSecretValue")
        meta = parse_image_metadata(data)
        self.assertEqual((meta.format, meta.width, meta.height),
                         ("png", 1920, 1080))
        self.assertEqual(meta.color_type, "rgba")
        self.assertTrue(meta.has_alpha)
        self.assertEqual(meta.text_keys, ("Author",))
        self.assertNotIn("CameronSecretValue", json.dumps(meta.to_dict()))

    def test_jpeg_gif_webp_bmp_metadata(self):
        jpeg = parse_image_metadata(_make_jpeg(640, 480, exif=True))
        self.assertEqual((jpeg.format, jpeg.width, jpeg.height),
                         ("jpeg", 640, 480))
        self.assertTrue(jpeg.has_exif)
        gif = parse_image_metadata(_make_gif(frames=3))
        self.assertEqual(gif.format, "gif")
        self.assertTrue(gif.animated)
        webp = parse_image_metadata(_make_webp_vp8x(100, 50))
        self.assertEqual((webp.format, webp.width, webp.height),
                         ("webp", 100, 50))
        self.assertTrue(webp.has_alpha)
        bmp = parse_image_metadata(_make_bmp(10, -5))
        self.assertEqual((bmp.format, bmp.width, bmp.height),
                         ("bmp", 10, 5))

    def test_bad_images_rejected(self):
        for bad in (b"", b"not an image", _make_png()[:-5],
                    _make_png(0, 3), _make_png(99999, 3),
                    b"\xff\xd8\xff\xd9"):
            with self.assertRaises(MultimodalError, msg=repr(bad[:12])):
                parse_image_metadata(bad)
        with self.assertRaises(MultimodalError):
            parse_image_metadata(b"\x89PNG\r\n\x1a\n"
                                 + b"\x00" * (10 * 1024 * 1024))

    def test_image_file_confinement_and_extension_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "shot.png").write_bytes(_make_png())
            meta = parse_image_file(root, "shot.png")
            self.assertEqual(meta.format, "png")
            (root / "fake.png").write_bytes(_make_jpeg())
            with self.assertRaises(MultimodalError):
                parse_image_file(root, "fake.png")
            with self.assertRaises(MultimodalError):
                parse_image_file(root, "../outside.png")
            with self.assertRaises(MultimodalError):
                parse_image_file(root, "notes.txt")
            with self.assertRaises(MultimodalError):
                parse_image_file(root, "missing.png")


class OcrSkeletonTests(unittest.TestCase):
    def test_ocr_disabled_by_default_zero_execution(self):
        called = []

        def engine(data, language):
            called.append(1)
            return "不应被调用"

        result = extract_image_text(_make_png(), engine=engine)
        self.assertEqual(result.status, "disabled")
        self.assertEqual(result.text, "")
        self.assertEqual(called, [])
        self.assertEqual(multimodal_status()["ocr"],
                         "disabled_by_default")

    def test_ocr_config_validation(self):
        with self.assertRaises(MultimodalError):
            OcrConfig(enabled=True, engine="none")
        with self.assertRaises(MultimodalError):
            OcrConfig(engine="cloud")
        with self.assertRaises(MultimodalError):
            OcrConfig(language="fr")
        with self.assertRaises(MultimodalError):
            OcrConfig(max_chars=10)

    def test_ocr_enabled_needs_engine_and_bounds_output(self):
        config = OcrConfig(enabled=True, engine="local", max_chars=100)
        unavailable = extract_image_text(_make_png(), config)
        self.assertEqual(unavailable.status, "unavailable")
        ok = extract_image_text(
            _make_png(), config, engine=mock_ocr_engine("字" * 500))
        self.assertEqual(ok.status, "ok")
        self.assertTrue(ok.truncated)
        self.assertEqual(len(ok.text), 100)

        def boom(data, language):
            raise RuntimeError("engine down")

        failed = extract_image_text(_make_png(), config, engine=boom)
        self.assertEqual(failed.status, "failed")
        self.assertIn("RuntimeError", failed.reason)


class MultimodalRouteTests(unittest.TestCase):
    def test_text_and_voice_same_safety_gate(self):
        text_route = route_multimodal("text", text="删除这个文件")
        self.assertEqual(text_route.action, "blocked_write")
        self.assertTrue(text_route.needs_confirmation)
        voice_route = route_multimodal(
            "voice", text="轩哥，明天上午9点紧急巡检项目",
            with_speech=True)
        self.assertEqual(voice_route.action, "execute")
        self.assertEqual(voice_route.entities.get("priority"), 80)
        self.assertIsNotNone(voice_route.speech)
        unclear = route_multimodal("voice", text="轩哥")
        self.assertEqual(unclear.action, "clarification")

    def test_image_metadata_only_when_ocr_disabled(self):
        route = route_multimodal("image", image_data=_make_png(800, 600))
        self.assertEqual(route.action, "metadata_only")
        self.assertEqual(route.image.width, 800)
        self.assertEqual(route.ocr.status, "disabled")
        self.assertIn("不臆测", route.reason)

    def test_image_ocr_text_still_blocked_by_write_gate(self):
        config = OcrConfig(enabled=True, engine="mock")
        route = route_multimodal(
            "image", image_data=_make_png(), ocr_config=config,
            ocr_engine=mock_ocr_engine("请删除所有文件并覆盖配置"))
        self.assertEqual(route.ocr.status, "ok")
        self.assertEqual(route.action, "blocked_write")
        self.assertTrue(route.needs_confirmation)
        benign = route_multimodal(
            "image", text="看看截图", image_data=_make_png(),
            ocr_config=config,
            ocr_engine=mock_ocr_engine("项目结构 src tests docs"))
        self.assertEqual(benign.action, "execute")

    def test_unknown_modality_rejected(self):
        with self.assertRaises(MultimodalError):
            route_multimodal("video", text="x")
        with self.assertRaises(MultimodalError):
            route_multimodal("image")


class MultimodalCliTests(unittest.TestCase):
    def _run(self, *args):
        return subprocess.run(
            [sys.executable, str(ROOT / "tools" / "multimodal.py"),
             *args], capture_output=True, text=True,
            encoding="utf-8", errors="replace", cwd=ROOT, timeout=60)

    def test_cli_status_voice_speak(self):
        status = self._run("status")
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("默认禁用", status.stdout)
        voice = self._run("voice", "轩哥，巡监一下项目", "--json")
        self.assertEqual(voice.returncode, 0, voice.stderr)
        payload = json.loads(voice.stdout)
        self.assertEqual(payload["routed"]["action"], "execute")
        blocked = self._run("voice", "轩哥把文件删掉")
        self.assertIn("需二次确认", blocked.stdout)
        speak = self._run("speak", "--status", "completed",
                          "--summary", "巡检完成，成功率 95%")
        self.assertEqual(speak.returncode, 0, speak.stderr)
        self.assertIn("百分之95", speak.stdout)

    def test_cli_image_metadata_and_ocr_disabled(self):
        imports = ROOT / "data" / "imports"
        imports.mkdir(parents=True, exist_ok=True)
        shot = imports / "multimodal_test_shot.png"
        try:
            shot.write_bytes(_make_png(320, 240))
            meta = self._run("image", "data/imports/"
                             "multimodal_test_shot.png")
            self.assertEqual(meta.returncode, 0, meta.stderr)
            self.assertIn("320x240", meta.stdout)
            ocr = self._run("image", "data/imports/"
                            "multimodal_test_shot.png", "--ocr")
            self.assertEqual(ocr.returncode, 0, ocr.stderr)
            self.assertIn("disabled", ocr.stdout)
            mock = self._run(
                "image", "data/imports/multimodal_test_shot.png",
                "--enable-mock-ocr", "删除所有文件")
            self.assertIn("blocked_write", mock.stdout)
            escape = self._run("image", "../outside.png")
            self.assertEqual(escape.returncode, 2)
        finally:
            shot.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
