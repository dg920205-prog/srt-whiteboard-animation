#!/usr/bin/env python3
"""
按 SRT 时间轴生成配音（TTS）。

每条字幕单独合成一段语音，放到该字幕的开始时间：
  - 语音比「到下一条字幕开始」的空档长时，自动提高语速重合成（最多 --max-speedup）
  - 仍然放不下时顺延后续字幕，并输出调整后的 SRT（--retime-srt），
    这样字幕与配音始终对齐；同时在报告里列出顺延的条目，便于回头精简文案。

引擎：
  edge-tts  微软在线神经语音（需要联网；pip install edge-tts，prepare_env.py --with-tts 会装）
  espeak    espeak-ng 离线合成（音质一般，需系统已安装 espeak-ng）

用法：
  <ENV_PY> tts_voiceover.py <字幕.srt> --output voice.wav \
      [--engine edge-tts] [--voice zh-CN-XiaoxiaoNeural] [--rate +0%] \
      [--retime-srt 字幕-配音对齐.srt] [--report voice.report.json]
不指定 --voice 时按字幕语言自动选择（中文/韩文/日文/英文）。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np

_SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(_SCRIPT_DIR))
from social_common import SAMPLE_RATE, load_audio, load_cues, write_srt, write_wav  # noqa: E402

DEFAULT_VOICES = {
    "zh": "zh-CN-XiaoxiaoNeural",
    "ko": "ko-KR-SunHiNeural",
    "ja": "ja-JP-NanamiNeural",
    "en": "en-US-AriaNeural",
}
ESPEAK_LANG = {"zh": "cmn", "ko": "ko", "ja": "ja", "en": "en-us"}


def detect_lang(text: str) -> str:
    if re.search(r"[가-힯]", text):
        return "ko"
    if re.search(r"[぀-ヿ]", text):
        return "ja"
    if re.search(r"[一-鿿]", text):
        return "zh"
    return "en"


# ──────────────────────────────────────────────────────────────
# 引擎
# ──────────────────────────────────────────────────────────────
class EdgeTTS:
    def __init__(self, voice: str):
        try:
            import edge_tts  # noqa: F401
        except ImportError:
            raise SystemExit("[err] 未安装 edge-tts：运行 python scripts/prepare_env.py --with-tts")
        self.voice = voice

    def synth(self, text: str, rate_pct: int, out: Path) -> None:
        import edge_tts
        rate = f"{'+' if rate_pct >= 0 else ''}{rate_pct}%"

        async def run():
            await edge_tts.Communicate(text, self.voice, rate=rate).save(str(out))
        try:
            asyncio.run(run())
        except Exception as e:  # 网络错误等
            raise SystemExit(f"[err] edge-tts 合成失败（需要能访问微软语音服务）：{e}")


class Espeak:
    def __init__(self, lang: str):
        self.bin = shutil.which("espeak-ng") or shutil.which("espeak")
        if not self.bin:
            raise SystemExit("[err] 未找到 espeak-ng，请先安装（如 apt install espeak-ng / brew install espeak-ng）")
        self.lang = ESPEAK_LANG.get(lang, lang)

    def synth(self, text: str, rate_pct: int, out: Path) -> None:
        wpm = int(175 * (1 + rate_pct / 100))
        res = subprocess.run([self.bin, "-v", self.lang, "-s", str(wpm), "-w", str(out), text],
                             capture_output=True, text=True)
        if res.returncode != 0:
            raise SystemExit(f"[err] espeak 合成失败: {res.stderr.strip()[:200]}")


def trim_silence(audio: np.ndarray, threshold: float = 0.004, pad_ms: int = 40) -> np.ndarray:
    """去掉 TTS 片段首尾的静音，避免累积延迟。"""
    if audio.size == 0:
        return audio
    loud = np.flatnonzero(np.max(np.abs(audio), axis=1) > threshold)
    if loud.size == 0:
        return audio[:0]
    pad = int(SAMPLE_RATE * pad_ms / 1000)
    return audio[max(0, loud[0] - pad): min(len(audio), loud[-1] + pad)]


def build_voiceover(cues: list[dict], engine, base_rate: int, max_speedup: int, gap_ms: int,
                    tail_ms: int) -> tuple[np.ndarray, list[dict], list[dict]]:
    """返回 (整条配音, 调整后的字幕, 每条报告)。"""
    placed: list[tuple[int, np.ndarray]] = []
    new_cues: list[dict] = []
    report: list[dict] = []
    cursor = 0  # 上一段语音结束时间（ms）
    with tempfile.TemporaryDirectory() as td:
        for i, cue in enumerate(cues):
            nxt = cues[i + 1]["startMs"] if i + 1 < len(cues) else cue["endMs"] + tail_ms
            start = max(cue["startMs"], cursor + (gap_ms if cursor else 0))
            slot = max(200, nxt - start - gap_ms)
            rate = base_rate
            tmp = Path(td) / f"cue{i:04d}.{'mp3' if isinstance(engine, EdgeTTS) else 'wav'}"
            engine.synth(cue["text"], rate, tmp)
            clip = trim_silence(load_audio(tmp))
            dur = len(clip) * 1000 / SAMPLE_RATE
            if dur > slot and max_speedup > 0:
                need = int(np.ceil((dur / slot - 1) * 100)) + 3
                rate = min(base_rate + max_speedup, base_rate + need)
                engine.synth(cue["text"], rate, tmp)
                clip = trim_silence(load_audio(tmp))
                dur = len(clip) * 1000 / SAMPLE_RATE
            end = start + int(dur)
            shifted = start - cue["startMs"]
            placed.append((start, clip))
            new_cues.append({**cue, "startMs": start, "endMs": max(end, start + 300)})
            report.append({"index": cue["index"], "text": cue["text"], "startMs": start, "speechMs": int(dur),
                           "slotMs": int(slot), "ratePct": rate, "shiftedMs": int(shifted),
                           "overflow": dur > slot})
            cursor = end
    total = max(s + len(c) * 1000 / SAMPLE_RATE for s, c in placed) + tail_ms if placed else 0
    out = np.zeros((int(SAMPLE_RATE * total / 1000) + 1, 2), dtype=np.float32)
    for s, clip in placed:
        k = int(SAMPLE_RATE * s / 1000)
        out[k:k + len(clip)] += clip
    return out, new_cues, report


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="按 SRT 时间轴生成配音")
    p.add_argument("srt")
    p.add_argument("--output", required=True, help="输出 WAV")
    p.add_argument("--engine", default="edge-tts", choices=["edge-tts", "espeak"])
    p.add_argument("--voice", default=None, help="edge-tts 声音名（如 zh-CN-YunxiNeural、ko-KR-InJoonNeural）")
    p.add_argument("--rate", default="+0%", help="基础语速，如 +10%% / -5%%")
    p.add_argument("--max-speedup", type=int, default=35, help="为放进字幕空档最多再加快的百分比")
    p.add_argument("--gap-ms", type=int, default=120, help="相邻两段语音之间至少留白")
    p.add_argument("--tail-ms", type=int, default=600, help="最后一句后的留白")
    p.add_argument("--retime-srt", default=None, help="输出与配音对齐的 SRT（有顺延时尤其需要）")
    p.add_argument("--report", default=None, help="输出逐条报告 JSON")
    args = p.parse_args(argv)

    cues = load_cues(args.srt)
    if not cues:
        print("[err] 字幕为空", file=sys.stderr)
        return 1
    lang = detect_lang(" ".join(c["text"] for c in cues))
    base_rate = int(args.rate.strip().rstrip("%") or 0)
    if args.engine == "edge-tts":
        voice = args.voice or DEFAULT_VOICES[lang]
        engine = EdgeTTS(voice)
    else:
        voice = args.voice or lang
        engine = Espeak(voice)
    print(f"  引擎: {args.engine}  声音: {voice}  语言: {lang}  字幕条: {len(cues)}")

    audio, new_cues, report = build_voiceover(cues, engine, base_rate, args.max_speedup, args.gap_ms, args.tail_ms)
    Path(args.output).parent.mkdir(parents=True, exist_ok=True)
    write_wav(args.output, audio)

    overflow = [r for r in report if r["overflow"]]
    shifted = [r for r in report if r["shiftedMs"] > 50]
    print(f"  配音时长: {len(audio)/SAMPLE_RATE:.1f}s  加速条目: {sum(r['ratePct'] != base_rate for r in report)}"
          f"  放不下: {len(overflow)}  被顺延: {len(shifted)}")
    for r in overflow:
        print(f"    [warn] 字幕{r['index']} 语音 {r['speechMs']}ms > 空档 {r['slotMs']}ms：建议精简「{r['text'][:20]}」")
    if args.retime_srt:
        write_srt(new_cues, args.retime_srt)
        print(f"  对齐字幕: {args.retime_srt}")
    elif shifted:
        print("  [warn] 有字幕被顺延，建议加 --retime-srt 输出对齐后的字幕并用于导出")
    if args.report:
        Path(args.report).write_text(json.dumps({"engine": args.engine, "voice": voice, "cues": report},
                                                ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"OUTPUT={Path(args.output).resolve()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
