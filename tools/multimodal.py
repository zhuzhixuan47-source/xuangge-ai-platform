#!/usr/bin/env python3
"""语音与多模态准备 CLI（本地、零成本、不接真实语音/OCR 服务）。

用法（仓库根目录）：
  py tools\\multimodal.py status [--json]
  py tools\\multimodal.py voice "轩哥，巡检一下项目" [--json]
  py tools\\multimodal.py speak --text "巡检完成，成功率 95%" [--json]
  py tools\\multimodal.py speak --status completed --summary "巡检完成"
  py tools\\multimodal.py image data\\imports\\shot.png [--json]
  py tools\\multimodal.py image data\\imports\\shot.png --ocr
  py tools\\multimodal.py image data\\imports\\shot.png --ocr \\
      --enable-mock-ocr "截图里的文字（演示）"

语音只解析外部 ASR 转写文本（不录音）；speak 只生成播报稿
（不合成语音，密钥/PII 脱敏）；image 只解析元数据，OCR 默认
禁用，--ocr 也只报告禁用状态，--enable-mock-ocr 仅演示注入
Mock 引擎的骨架。图片经围栏单次读取，元数据与 OCR 用同一份
字节，不按路径二次重读。写/交易意图经语音/截图输入一律拦截
或需二次确认；OCR 触发的执行、语音命中的敏感只读工具同样
需二次确认，永不自动执行。回显文本先去 ANSI/控制字符。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.multimodal import (  # noqa: E402
    MultimodalError, OcrConfig, build_speech_script, mock_ocr_engine,
    multimodal_status, parse_voice_command, read_image_file,
    route_multimodal, sanitize_echo_text)


def _utf8_stdio():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _print_json(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _echo(text: object) -> str:
    """不可信文本回显前去 ANSI/控制字符，防终端转义注入。"""
    return sanitize_echo_text(str(text))


def _cmd_status(as_json: bool) -> int:
    status = multimodal_status()
    if as_json:
        _print_json(status)
    else:
        print("多模态能力状态（本地准备层，零成本）：")
        print(f"- 语音输入：{status['voice_note']}")
        print(f"- TTS：{status['tts_note']}")
        print("- 图片元数据：已启用（格式/尺寸，不解码像素）")
        print(f"- OCR：{status['ocr_note']}")
        print(f"- 安全：{status['safety']}")
    return 0


def _cmd_voice(transcript: str, as_json: bool) -> int:
    voice = parse_voice_command(transcript)
    if as_json:
        _print_json(voice.to_dict())
        return 0
    print(f"转写原文：{_echo(voice.raw_transcript)}")
    print(f"清洗后指令：{_echo(voice.command_text) or '（空）'}"
          f"（唤醒词 {'是' if voice.wake_word_detected else '否'}，"
          f"启发式置信 {voice.confidence:.2f}）")
    for note in voice.corrections:
        print(f"- {_echo(note)}")
    if voice.clarification:
        print(f"需要澄清：{_echo(voice.clarification)}")
        return 0
    routed = voice.routed
    print(f"路由：{routed.routed_agent} · 工具 {routed.tool_id or '无'}"
          f" · 动作 {routed.action}")
    print(f"说明：{_echo(routed.reason)}")
    if voice.needs_confirmation:
        print(f"⚠️ 需二次确认：{_echo(voice.confirmation_reason)}")
    return 0


def _cmd_speak(args) -> int:
    if args.text:
        source: object = args.text
    else:
        source = {"status": args.status or "",
                  "summary": args.summary or ""}
    script = build_speech_script(source, greeting=args.greeting)
    if args.json:
        _print_json(script.to_dict())
    else:
        print("播报稿（只生成文本，不合成语音）：")
        for segment in script.segments:
            print(f"  {_echo(segment.text)}"
                  f"（停顿 {segment.pause_after_ms}ms）")
        if script.truncated:
            print("（已截断，后续看屏幕）")
    return 0


def _cmd_image(args) -> int:
    # 围栏内单次读取：元数据与 OCR 字节同源，禁止二次无围栏
    # 重读（TOCTOU 换文件可使校验与实际内容不一致）。
    metadata, data = read_image_file(ROOT, args.path)
    if not args.ocr and args.enable_mock_ocr is None:
        if args.json:
            _print_json({"image": metadata.to_dict()})
        else:
            print(f"图片元数据：{metadata.format} "
                  f"{metadata.width}x{metadata.height}"
                  f" · 位深 {metadata.bit_depth}"
                  f" · {metadata.color_type}"
                  f" · {metadata.size_bytes} 字节"
                  + (" · 含 EXIF（不解析隐私字段）"
                     if metadata.has_exif else "")
                  + (" · 动图" if metadata.animated else ""))
            if metadata.text_keys:
                print("PNG 文本块键名："
                      + ", ".join(_echo(k) for k in metadata.text_keys)
                      + "（不回显值）")
        return 0
    if args.enable_mock_ocr is not None:
        config = OcrConfig(enabled=True, engine="mock")
        engine = mock_ocr_engine(args.enable_mock_ocr)
    else:
        config = OcrConfig()    # 默认禁用：如实报告，不提取
        engine = None
    route = route_multimodal(
        "image", text=args.question or "", image_data=data,
        ocr_config=config, ocr_engine=engine)
    if args.json:
        _print_json(route.to_dict())
    else:
        print(f"图片 {metadata.format} {metadata.width}x"
              f"{metadata.height} · OCR 状态 {route.ocr.status}")
        if route.ocr.text:
            print(f"OCR 文本：{_echo(route.ocr.text)}")
        print(f"路由动作：{route.action}")
        print(f"说明：{_echo(route.reason)}")
        if route.needs_confirmation:
            print("⚠️ 需二次确认/审批，截图文字不构成授权，"
                  "确认前不得调用工具")
    return 0


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    parser = argparse.ArgumentParser(description="语音与多模态准备")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("status", help="多模态能力状态")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("voice", help="语音转写指令解析（只解析不执行）")
    p.add_argument("transcript")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("speak", help="生成 TTS 播报稿（不合成语音）")
    p.add_argument("--text", default="")
    p.add_argument("--status", default="")
    p.add_argument("--summary", default="")
    p.add_argument("--greeting", default="兄弟")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("image", help="图片元数据/OCR 骨架（默认禁用）")
    p.add_argument("path")
    p.add_argument("--ocr", action="store_true",
                   help="请求 OCR（默认禁用，只报告状态）")
    p.add_argument("--enable-mock-ocr", default=None, metavar="TEXT",
                   help="演示注入 Mock OCR 引擎并返回固定文本")
    p.add_argument("--question", default="",
                   help="结合截图的问题（与 OCR 文本一起路由判定）")
    p.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "status":
            return _cmd_status(args.json)
        if args.command == "voice":
            return _cmd_voice(args.transcript, args.json)
        if args.command == "speak":
            return _cmd_speak(args)
        return _cmd_image(args)
    except MultimodalError as exc:
        print(f"拒绝：{_echo(exc)}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
