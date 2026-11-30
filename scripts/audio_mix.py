#!/usr/bin/env python3
"""
音频混音：配音 + 背景音乐 → 自动闪避（ducking）→ 响度标准化 → 峰值限制 → WAV。

纯 numpy + PyAV 实现，不依赖系统 ffmpeg：
  - 响度按 ITU-R BS.1770-4 计算积分响度（K 加权 + 400ms 块 + 绝对/相对门限）
  - 闪避：配音有声时把背景音乐压低 --duck-db，起落用 attack/release 平滑
  - 峰值：限制在 --ceiling-db（默认 -1 dBFS）以内

既可被 export_social.py 调用，也可单独使用：
  <ENV_PY> audio_mix.py --voice voice.wav --bgm music.mp3 --output mix.wav \
      [--offset-ms 0] [--duration-ms 60000] [--bgm-db -20] [--duck-db -10] [--lufs -14]
  <ENV_PY> audio_mix.py --measure some.wav      # 只测响度
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np

_SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(_SCRIPT_DIR))
from social_common import SAMPLE_RATE, load_audio, write_wav  # noqa: E402


# ──────────────────────────────────────────────────────────────
# BS.1770-4 响度
# ──────────────────────────────────────────────────────────────
def _k_weight_response(freqs: np.ndarray, sr: int) -> np.ndarray:
    """K 加权两级双二阶滤波器（高架 + 高通）在给定频率处的幅度响应。"""
    # 系数取自 BS.1770 对 48 kHz 的定义；其它采样率按双线性变换重新计算
    def biquad_mag(b, a, w):
        z = np.exp(-1j * w)
        num = b[0] + b[1] * z + b[2] * z * z
        den = a[0] + a[1] * z + a[2] * z * z
        return np.abs(num / den)

    import math
    # Stage 1: high shelf
    f0, G, Q = 1681.974450955533, 3.999843853973347, 0.7071752369554196
    K = math.tan(math.pi * f0 / sr)
    Vh = 10 ** (G / 20)
    Vb = Vh ** 0.4996667741545416
    a0 = 1 + K / Q + K * K
    b1 = [(Vh + Vb * K / Q + K * K) / a0, 2 * (K * K - Vh) / a0, (Vh - Vb * K / Q + K * K) / a0]
    a1 = [1.0, 2 * (K * K - 1) / a0, (1 - K / Q + K * K) / a0]
    # Stage 2: high pass
    f0, Q = 38.13547087602444, 0.5003270373238773
    K = math.tan(math.pi * f0 / sr)
    a0 = 1 + K / Q + K * K
    b2 = [1.0, -2.0, 1.0]
    a2 = [1.0, 2 * (K * K - 1) / a0, (1 - K / Q + K * K) / a0]
    w = 2 * np.pi * freqs / sr
    return biquad_mag(b1, a1, w) * biquad_mag(b2, a2, w)


def integrated_lufs(audio: np.ndarray, sr: int = SAMPLE_RATE) -> float:
    """返回积分响度（LUFS）；静音返回 -inf。"""
    if audio.size == 0:
        return float("-inf")
    n = audio.shape[0]
    spec = np.fft.rfft(audio, axis=0)
    mag = _k_weight_response(np.fft.rfftfreq(n, 1 / sr), sr)
    weighted = np.fft.irfft(spec * mag[:, None], n=n, axis=0)
    block, hop = int(0.4 * sr), int(0.1 * sr)
    if n < block:
        ms = np.mean(weighted ** 2, axis=0).sum()
        return -0.691 + 10 * np.log10(ms) if ms > 0 else float("-inf")
    sq = weighted ** 2
    csum = np.concatenate([np.zeros((1, sq.shape[1])), np.cumsum(sq, axis=0)])
    starts = np.arange(0, n - block + 1, hop)
    z = (csum[starts + block] - csum[starts]) / block      # (blocks, ch)
    zs = z.sum(axis=1)
    with np.errstate(divide="ignore"):
        loud = -0.691 + 10 * np.log10(np.maximum(zs, 1e-12))
    gated = zs[loud > -70]
    if gated.size == 0:
        return float("-inf")
    rel = -0.691 + 10 * np.log10(gated.mean()) - 10
    gated2 = zs[(loud > -70) & (loud > rel)]
    if gated2.size == 0:
        return float("-inf")
    return float(-0.691 + 10 * np.log10(gated2.mean()))


def peak_dbfs(audio: np.ndarray) -> float:
    p = float(np.max(np.abs(audio))) if audio.size else 0.0
    return 20 * np.log10(p) if p > 0 else float("-inf")


# ──────────────────────────────────────────────────────────────
# 包络 / 闪避 / 限制
# ──────────────────────────────────────────────────────────────
def _envelope_db(audio: np.ndarray, sr: int, win_ms: float = 20.0) -> tuple[np.ndarray, int]:
    win = max(1, int(sr * win_ms / 1000))
    mono = audio.mean(axis=1) if audio.ndim == 2 else audio
    nwin = int(np.ceil(len(mono) / win))
    pad = np.zeros(nwin * win, dtype=np.float32)
    pad[: len(mono)] = mono
    rms = np.sqrt(np.mean(pad.reshape(nwin, win) ** 2, axis=1))
    with np.errstate(divide="ignore"):
        return 20 * np.log10(np.maximum(rms, 1e-9)), win


def _smooth(target: np.ndarray, step_ms: float, attack_ms: float, release_ms: float) -> np.ndarray:
    """一阶平滑：值下降（压低）用 attack，回升用 release。"""
    a_att = np.exp(-step_ms / max(attack_ms, 1e-3))
    a_rel = np.exp(-step_ms / max(release_ms, 1e-3))
    out = np.empty_like(target)
    cur = target[0] if len(target) else 1.0
    for i, v in enumerate(target):
        coef = a_att if v < cur else a_rel
        cur = coef * cur + (1 - coef) * v
        out[i] = cur
    return out


def duck_gain(voice: np.ndarray, sr: int, duck_db: float, threshold_db: float = -45.0,
              attack_ms: float = 80.0, release_ms: float = 450.0, hold_ms: float = 250.0) -> np.ndarray:
    """根据配音包络算出背景音乐每个采样的增益（线性）。"""
    env, win = _envelope_db(voice, sr)
    active = env > threshold_db
    # hold：语音停顿很短时不立刻回升，避免音乐“抽动”
    hold = int(hold_ms / (1000 * win / sr))
    if hold > 0 and active.any():
        idx = np.flatnonzero(active)
        held = np.zeros_like(active)
        for i in idx:
            held[i:i + hold + 1] = True
        active = held[: len(active)]
    target = np.where(active, 10 ** (duck_db / 20), 1.0).astype(np.float32)
    step_ms = 1000 * win / sr
    smooth = _smooth(target, step_ms, attack_ms, release_ms)
    per_sample = np.repeat(smooth, win)[: voice.shape[0]]
    return per_sample.astype(np.float32)


def limit_peaks(audio: np.ndarray, sr: int, ceiling_db: float = -1.0, release_ms: float = 60.0) -> np.ndarray:
    ceiling = 10 ** (ceiling_db / 20)
    peak = np.max(np.abs(audio), axis=1) if audio.ndim == 2 else np.abs(audio)
    if peak.size == 0 or peak.max() <= ceiling:
        return audio
    blk = max(1, int(sr * 0.002))
    nblk = int(np.ceil(len(peak) / blk))
    pad = np.zeros(nblk * blk, dtype=np.float32)
    pad[: len(peak)] = peak
    bpeak = pad.reshape(nblk, blk).max(axis=1)
    need = np.minimum(1.0, ceiling / np.maximum(bpeak, 1e-9))
    # 前瞻一块，保证增益在峰值到来前已经降下来
    need = np.minimum(need, np.concatenate([need[1:], need[-1:]]))
    g = _smooth(need, 1000 * blk / sr, 0.01, release_ms)
    g = np.minimum(g, need)
    gs = np.repeat(g, blk)[: len(peak)]
    out = audio * gs[:, None]
    return np.clip(out, -ceiling, ceiling)


def _fit_length(audio: np.ndarray, n: int, loop: bool) -> np.ndarray:
    if audio.shape[0] == 0:
        return np.zeros((n, 2), dtype=np.float32)
    if audio.shape[0] >= n:
        return audio[:n]
    if not loop:
        out = np.zeros((n, 2), dtype=np.float32)
        out[: audio.shape[0]] = audio
        return out
    reps = int(np.ceil(n / audio.shape[0]))
    return np.tile(audio, (reps, 1))[:n]


def _fade(audio: np.ndarray, sr: int, fade_in_ms: float, fade_out_ms: float) -> np.ndarray:
    out = audio.copy()
    fi, fo = int(sr * fade_in_ms / 1000), int(sr * fade_out_ms / 1000)
    if fi > 0:
        out[:fi] *= np.linspace(0, 1, min(fi, len(out)), dtype=np.float32)[:, None]
    if fo > 0:
        k = min(fo, len(out))
        out[len(out) - k:] *= np.linspace(1, 0, k, dtype=np.float32)[:, None]
    return out


def mix(voice_path: str | None, bgm_path: str | None, duration_ms: int | None = None,
        offset_ms: int = 0, bgm_db: float = -20.0, duck_db: float = -10.0, lufs: float | None = -14.0,
        ceiling_db: float = -1.0, sr: int = SAMPLE_RATE, verbose: bool = True) -> tuple[np.ndarray, dict]:
    """返回 (混音, 报告)。duration_ms 为 None 时取配音结束（或音乐长度）。"""
    voice = load_audio(voice_path, sr) if voice_path else None
    bgm = load_audio(bgm_path, sr) if bgm_path else None
    off = int(sr * offset_ms / 1000)
    if duration_ms is None:
        if voice is not None:
            duration_ms = int((voice.shape[0] + off) * 1000 / sr)
        elif bgm is not None:
            duration_ms = int(bgm.shape[0] * 1000 / sr)
        else:
            raise ValueError("至少需要 --voice 或 --bgm")
    n = int(sr * duration_ms / 1000)
    out = np.zeros((n, 2), dtype=np.float32)
    report: dict = {"durationMs": duration_ms}

    v_full = np.zeros((n, 2), dtype=np.float32)
    if voice is not None:
        seg = voice[: max(0, n - off)]
        v_full[off: off + seg.shape[0]] = seg
        out += v_full
        report["voiceLufs"] = round(integrated_lufs(voice, sr), 2)
        if voice.shape[0] + off > n:
            report["voiceTruncatedMs"] = int((voice.shape[0] + off - n) * 1000 / sr)
    if bgm is not None:
        b = _fade(_fit_length(bgm, n, loop=True), sr, 800, 2000)
        b_lufs = integrated_lufs(b, sr)
        # 先把音乐统一到 -14 LUFS，再按 bgm_db 相对配音压低，避免不同曲目音量差异
        if np.isfinite(b_lufs):
            b = b * (10 ** ((-14.0 - b_lufs) / 20))
        b = b * (10 ** (bgm_db / 20))
        if voice is not None and duck_db < 0:
            b = b * duck_gain(v_full, sr, duck_db)[:, None]
        out += b
        report["bgmDb"] = bgm_db
        report["duckDb"] = duck_db if voice is not None else None

    before = integrated_lufs(out, sr)
    if lufs is not None and np.isfinite(before):
        out = out * (10 ** ((lufs - before) / 20))
    out = limit_peaks(out, sr, ceiling_db)
    report["lufs"] = round(integrated_lufs(out, sr), 2)
    report["peakDbfs"] = round(peak_dbfs(out), 2)
    report["targetLufs"] = lufs
    if verbose:
        print(f"  混音: {duration_ms/1000:.1f}s  响度 {report['lufs']} LUFS（目标 {lufs}）  峰值 {report['peakDbfs']} dBFS")
    return out, report


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="配音 + 背景音乐混音（闪避、响度标准化、限峰）")
    p.add_argument("--voice", help="配音（wav/mp3/m4a，或带音轨的视频）")
    p.add_argument("--bgm", help="背景音乐，长度不足自动循环，结尾淡出")
    p.add_argument("--output", help="输出 WAV")
    p.add_argument("--offset-ms", type=int, default=0, help="配音整体延后（例如前置钩子时长）")
    p.add_argument("--duration-ms", type=int, default=None, help="输出总时长；缺省=配音结束")
    p.add_argument("--bgm-db", type=float, default=-20.0, help="音乐相对 -14 LUFS 的电平（默认 -20 dB）")
    p.add_argument("--duck-db", type=float, default=-10.0, help="配音时音乐再压低多少 dB（0=不闪避）")
    p.add_argument("--lufs", type=float, default=-14.0, help="整体响度目标（YouTube/Instagram -14，播客 -16）")
    p.add_argument("--ceiling-db", type=float, default=-1.0, help="峰值上限 dBFS")
    p.add_argument("--measure", help="只测量该文件的响度与峰值")
    args = p.parse_args(argv)

    if args.measure:
        a = load_audio(args.measure)
        print(f"响度: {integrated_lufs(a):.2f} LUFS  峰值: {peak_dbfs(a):.2f} dBFS  时长: {len(a)/SAMPLE_RATE:.2f}s")
        return 0
    if not (args.voice or args.bgm) or not args.output:
        p.error("需要 --output，以及 --voice 和/或 --bgm")
    audio, report = mix(args.voice, args.bgm, args.duration_ms, args.offset_ms, args.bgm_db,
                        args.duck_db, args.lufs, args.ceiling_db)
    Path(args.output).parent.mkdir(parents=True, exist_ok=True)
    write_wav(args.output, audio)
    print(f"OUTPUT={Path(args.output).resolve()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
