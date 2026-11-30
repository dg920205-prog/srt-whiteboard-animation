#!/usr/bin/env python3
"""
社媒导出：把白板动画成片转成 YouTube / Shorts / Reels / TikTok / 信息流 版本。

一次完成：
  1. 画幅重构   竖屏 9:16、方形 1:1、4:5 或横屏 16:9；画面外扩部分用纸张底色延展
  2. 字幕烧录   直接用 SRT；样式 paper / classic / box / bold / karaoke，可指定强调词
  3. 开头钩子   --hook-text：overlay（前几秒叠大字）或 preroll（先展示完成图 + 大字再开始作画）
  4. 标题栏     --title：竖屏画面上方常驻标题
  5. 结尾 CTA   --cta-text：最后几秒提示关注/下一集
  6. 音频       --voice 配音、--bgm 音乐，自动闪避，-14 LUFS 响度标准化
  7. 变体       --preset 可逗号分隔多个平台；--hook-text 可重复给多个钩子 → 每个组合一条视频（A/B 测试）
  8. 质检       每条视频输出 .report.json，并（--qa-frames）导出带平台遮挡区标记的检查帧

所有文字都放在平台安全区内（避开按钮、标题、进度条）。

用法：
  <ENV_PY> export_social.py final.mp4 --srt 字幕.srt --preset shorts,reels,youtube \
      --out-dir exports/ --captions bold --title "猴子为什么抢香蕉" \
      --hook-text "最后一幕没人想到" --hook-mode preroll \
      --voice voice.wav --bgm music.mp3 --qa-frames
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image

_SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(_SCRIPT_DIR))
import social_common as sc  # noqa: E402
from audio_mix import mix as mix_audio  # noqa: E402

try:
    import cv2
except ImportError:  # 允许无 opencv 时用 Pillow 缩放（较慢）
    cv2 = None


# ──────────────────────────────────────────────────────────────
# 输入视频
# ──────────────────────────────────────────────────────────────
@dataclass
class VideoInfo:
    width: int
    height: int
    fps: float
    duration_ms: int
    first: np.ndarray
    last: np.ndarray


def probe_video(path: str, grab_ms: int | None) -> tuple[VideoInfo, np.ndarray]:
    """完整解码一遍：拿到尺寸、帧率、时长、首帧、尾帧以及 grab_ms 处的帧（钩子预告图）。"""
    import av
    first = last = grabbed = None
    last_ms = 0
    with av.open(path) as cont:
        vs = cont.streams.video[0]
        fps = float(vs.average_rate or 30)
        for frame in cont.decode(video=0):
            t = int(round(float(frame.time or 0) * 1000))
            arr = frame.to_ndarray(format="rgb24")
            if first is None:
                first = arr
            if grab_ms is not None and grabbed is None and t >= grab_ms:
                grabbed = arr
            last, last_ms = arr, t
    if first is None:
        raise SystemExit(f"[err] 无法解码视频: {path}")
    duration = int(last_ms + 1000 / fps)
    info = VideoInfo(first.shape[1], first.shape[0], fps, duration, first, last)
    return info, (grabbed if grabbed is not None else last)


def iter_frames(path: str):
    import av
    with av.open(path) as cont:
        for frame in cont.decode(video=0):
            yield int(round(float(frame.time or 0) * 1000)), frame.to_ndarray(format="rgb24")


def resize(arr: np.ndarray, w: int, h: int) -> np.ndarray:
    if arr.shape[1] == w and arr.shape[0] == h:
        return arr
    if cv2 is not None:
        interp = cv2.INTER_AREA if w < arr.shape[1] else cv2.INTER_CUBIC
        return cv2.resize(arr, (w, h), interpolation=interp)
    return np.asarray(Image.fromarray(arr).resize((w, h), Image.LANCZOS))


# ──────────────────────────────────────────────────────────────
# 版式
# ──────────────────────────────────────────────────────────────
@dataclass
class Layout:
    W: int
    H: int
    video: tuple[int, int, int, int]       # 视频在画布上的 x, y, w, h（可超出画布，超出部分裁掉）
    title: tuple[int, int, int, int]       # 标题/钩子/CTA 区域
    caption: tuple[int, int, int, int]     # 字幕区域
    caption_anchor: str                    # "center" | "bottom"
    safe: tuple[int, int, int, int]


def compute_layout(preset: sc.Preset, vw: int, vh: int, zoom: float, has_title: bool) -> Layout:
    W, H = preset.width, preset.height
    sx0, sy0, sx1, sy1 = preset.safe_box()
    aspect = vw / vh
    if abs(aspect - W / H) < 0.02 or not (preset.vertical or W == H or H > W * 0.9):
        # 横屏或同比例：铺满（cover），字幕叠在底部安全区
        scale = max(W / vw, H / vh) * zoom
        w, h = int(round(vw * scale)), int(round(vh * scale))
        video = ((W - w) // 2, (H - h) // 2, w, h)
        title = (sx0, sy0, sx1 - sx0, int((sy1 - sy0) * 0.28))
        cap_h = int((sy1 - sy0) * 0.26)
        caption = (sx0, sy1 - cap_h, sx1 - sx0, cap_h)
        return Layout(W, H, video, title, caption, "bottom", (sx0, sy0, sx1, sy1))

    # 竖屏 / 方形 / 4:5：视频按宽度放置（可放大裁边），上方标题、下方字幕
    w = int(round(W * zoom))
    h = int(round(w / aspect))
    safe_h = sy1 - sy0
    title_h = int(safe_h * (0.24 if preset.vertical else 0.16)) if has_title or preset.vertical else 0
    cap_h = int(safe_h * (0.22 if preset.vertical else 0.2))
    free = safe_h - title_h - cap_h - h
    if free >= 0:
        y = sy0 + title_h + free // 2
        title = (sx0, sy0 + max(0, free // 2 - 10), sx1 - sx0, title_h) if title_h else (sx0, sy0, sx1 - sx0, 0)
        caption = (sx0, y + h + 10, sx1 - sx0, cap_h)
        anchor = "center"
    else:
        # 放不下：视频居中，字幕叠在视频下沿、标题叠在上沿
        y = (H - h) // 2
        title = (sx0, sy0, sx1 - sx0, title_h)
        caption = (sx0, sy1 - cap_h, sx1 - sx0, cap_h)
        anchor = "bottom"
    video = ((W - w) // 2, y, w, h)
    return Layout(W, H, video, title, caption, anchor, (sx0, sy0, sx1, sy1))


# ──────────────────────────────────────────────────────────────
# 合成器
# ──────────────────────────────────────────────────────────────
class Composer:
    def __init__(self, preset: sc.Preset, layout: Layout, paper: tuple[int, int, int], args, font: str,
                 cues: list[dict], hook: str | None, preroll_ms: int, total_ms: int, focus_x: float):
        self.p, self.L, self.args, self.font = preset, layout, args, font
        self.hook, self.preroll_ms, self.total_ms = hook, preroll_ms, total_ms
        self.focus_x = focus_x
        self.bg = np.empty((layout.H, layout.W, 3), dtype=np.uint8)
        self.bg[:] = paper
        self.accent = sc.parse_color(args.accent, sc.ACCENTS["orange"])
        _, _, cw, _ = layout.caption
        cap_cfg = sc.CaptionConfig(style=args.captions, font=font, size=args.caption_size,
                                   max_lines=args.caption_lines, accent=self.accent,
                                   emphasis=[e for e in (args.emphasis or "").split(",") if e.strip()])
        self.captions = sc.CaptionRenderer(cues, cap_cfg, int(cw * 0.94), layout.W)
        self._title = self._text_img(args.title, layout.title, style="title") if args.title else None
        self._hook = self._text_img(hook, layout.title if preset.vertical or layout.title[3] else layout.caption,
                                    style="hook") if hook else None
        self._cta = self._text_img(args.cta_text, layout.title, style="cta") if args.cta_text else None
        self._handle = None
        if args.handle:
            st = sc.TextStyle(size=max(22, layout.W // 42), fill=sc.INK, stroke=2, stroke_fill=paper)
            self._handle = sc.pil_to_rgba_array(sc.render_text_block([args.handle], font, st))

    def _text_img(self, text: str, box: tuple[int, int, int, int], style: str) -> np.ndarray:
        x, y, w, h = box
        h = max(h, int(self.L.H * 0.12))
        maxw = int(w * 0.94)
        if style == "title":
            size, lines = sc.fit_font_size(text, self.font, maxw, int(h * 0.9), start=max(40, self.L.W // 14),
                                           max_lines=2)
            st = sc.TextStyle(size=size, fill=sc.INK, stroke=max(2, size // 16), stroke_fill=tuple(int(v) for v in self.bg[0, 0]))
            colors = sc.emphasis_colors(lines, [e for e in (self.args.emphasis or "").split(",") if e], self.accent)
            return sc.pil_to_rgba_array(sc.render_text_block(lines, self.font, st, colors))
        if style == "hook":
            size, lines = sc.fit_font_size(text, self.font, maxw, int(h * 0.95), start=max(56, self.L.W // 11),
                                           max_lines=3)
            st = sc.TextStyle(size=size, fill=(255, 255, 255), stroke=max(4, size // 9), stroke_fill=(0, 0, 0),
                              shadow=4)
            colors = sc.emphasis_colors(lines, [e for e in (self.args.emphasis or "").split(",") if e],
                                        sc.ACCENTS["yellow"])
            return sc.pil_to_rgba_array(sc.render_text_block(lines, self.font, st, colors))
        # cta
        size, lines = sc.fit_font_size(text, self.font, maxw, int(h * 0.6), start=max(40, self.L.W // 16),
                                       max_lines=2)
        st = sc.TextStyle(size=size, fill=(255, 255, 255), box=(*self.accent, 235), box_pad=(30, 16), box_radius=28)
        return sc.pil_to_rgba_array(sc.render_text_block(lines, self.font, st))

    def _place_center(self, canvas, img: np.ndarray, box, scale: float = 1.0, opacity: float = 1.0,
                      anchor: str = "center") -> None:
        if scale != 1.0:
            img = sc.pil_to_rgba_array(sc.scale_rgba(Image.fromarray(img, "RGBA"), scale))
        x, y, w, h = box
        ih, iw = img.shape[:2]
        px = x + (w - iw) // 2
        py = y + (h - ih) // 2 if anchor == "center" else y + h - ih
        # 保证不越出安全区
        sx0, sy0, sx1, sy1 = self.L.safe
        px = min(max(px, sx0), max(sx0, sx1 - iw))
        py = min(max(py, sy0), max(sy0, sy1 - ih))
        sc.alpha_blit(canvas, img, px, py, opacity)

    def compose(self, frame: np.ndarray, t_ms: float, preroll_zoom: float = 1.0) -> np.ndarray:
        L = self.L
        canvas = self.bg.copy()
        vx, vy, vw, vh = L.video
        if preroll_zoom != 1.0:
            nw, nh = int(vw * preroll_zoom), int(vh * preroll_zoom)
            vx, vy, vw, vh = vx - (nw - vw) // 2, vy - (nh - vh) // 2, nw, nh
        img = resize(frame, vw, vh)
        # 裁到画布内（放大时按 focus_x 选择保留的水平位置）
        if vw > L.W:
            off = int((vw - L.W) * self.focus_x)
            img = img[:, off:off + L.W]
            vx = 0
        x0, y0 = max(0, vx), max(0, vy)
        x1, y1 = min(L.W, vx + img.shape[1]), min(L.H, vy + img.shape[0])
        if x1 > x0 and y1 > y0:
            canvas[y0:y1, x0:x1] = img[y0 - vy:y1 - vy, x0 - vx:x1 - vx]

        in_hook = bool(self.hook) and t_ms < self.args.hook_sec * 1000
        in_cta = self._cta is not None and t_ms >= self.total_ms - self.args.cta_sec * 1000

        # 标题栏 / 钩子 / CTA 共用上方区域，按优先级显示一个
        if in_hook and self._hook is not None:
            age = t_ms
            pop = 0.82 + 0.18 * min(1.0, age / 160.0)
            fade_out = min(1.0, (self.args.hook_sec * 1000 - t_ms) / 250.0)
            box = L.title if L.title[3] else (L.safe[0], L.safe[1], L.safe[2] - L.safe[0], int(L.H * 0.3))
            if not self.p.vertical and self.p.width > self.p.height:
                box = (L.safe[0], L.safe[1], L.safe[2] - L.safe[0], int((L.safe[3] - L.safe[1]) * 0.55))
            self._place_center(canvas, self._hook, box, pop, max(0.0, fade_out))
        elif in_cta:
            age = t_ms - (self.total_ms - self.args.cta_sec * 1000)
            pop = 0.85 + 0.15 * min(1.0, age / 160.0)
            self._place_center(canvas, self._cta, L.title if L.title[3] else L.caption, pop)
        elif self._title is not None and L.title[3]:
            self._place_center(canvas, self._title, L.title)

        # 字幕（钩子大字出现时不叠字幕，避免两层文字抢注意力；preroll 期间没有字幕）
        cap_img, cap_scale = self.captions.frame(t_ms)
        if cap_img is not None and not (in_hook and not self.p.vertical):
            self._place_center(canvas, sc.pil_to_rgba_array(cap_img), L.caption, cap_scale,
                               anchor=L.caption_anchor)

        if self._handle is not None:
            sx0, sy0, sx1, sy1 = L.safe
            hh, hw = self._handle.shape[:2]
            if self.p.vertical:   # 竖屏：视频右下角下方
                hx, hy = sx1 - hw - 8, min(vy + vh + 6, sy1 - hh)
            else:                 # 横屏/方形：安全区左下角，避开居中的字幕与上方钩子
                hx, hy = sx0 + 4, sy1 - hh - 4
            sc.alpha_blit(canvas, self._handle, hx, hy, 0.8)

        if self.args.progress_bar and self.total_ms > 0:
            frac = min(1.0, t_ms / self.total_ms)
            bar_y = min(L.H - 8, max(0, vy + vh - 8)) if self.p.vertical else L.H - 8
            canvas[bar_y:bar_y + 8, : int(L.W * frac)] = self.accent

        if self.args.safe_zone_debug:
            sc.draw_safe_zone_debug(canvas, self.p)
        return canvas


# ──────────────────────────────────────────────────────────────
# 编码器：优先系统 ffmpeg（体积小、速度快），否则 PyAV
# ──────────────────────────────────────────────────────────────
class Encoder:
    def __init__(self, out: Path, W: int, H: int, fps: float, audio_wav: Path | None, total_ms: int, crf: int):
        self.out, self.W, self.H, self.fps = out, W, H, fps
        self.audio_wav, self.total_ms = audio_wav, total_ms
        ff = shutil.which("ffmpeg")
        self.proc = None
        self.container = None
        if ff:
            cmd = [ff, "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
                   "-s", f"{W}x{H}", "-r", f"{fps}", "-i", "-"]
            if audio_wav:
                cmd += ["-i", str(audio_wav)]
            cmd += ["-c:v", "libx264", "-preset", "medium", "-crf", str(crf), "-pix_fmt", "yuv420p",
                    "-r", f"{fps}"]
            if audio_wav:
                cmd += ["-c:a", "aac", "-b:a", "192k", "-ar", "48000"]
            cmd += ["-t", f"{total_ms/1000:.3f}", "-movflags", "+faststart", str(out)]
            self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
        else:
            import av
            from fractions import Fraction
            self.container = av.open(str(out), mode="w")
            self.vstream = self.container.add_stream("h264", rate=Fraction(fps).limit_denominator(1000))
            self.vstream.width, self.vstream.height = W, H
            self.vstream.pix_fmt = "yuv420p"
            self.vstream.options = {"crf": str(crf + 4), "preset": "medium"}
            self.astream = self.container.add_stream("aac", rate=48000) if audio_wav else None

    def write(self, frame: np.ndarray) -> None:
        if self.proc:
            self.proc.stdin.write(frame.tobytes())
        else:
            import av
            vf = av.VideoFrame.from_ndarray(frame, format="rgb24")
            for pkt in self.vstream.encode(vf):
                self.container.mux(pkt)

    def close(self) -> None:
        if self.proc:
            self.proc.stdin.close()
            if self.proc.wait() != 0:
                raise SystemExit("[err] ffmpeg 编码失败")
            return
        import av
        for pkt in self.vstream.encode(None):
            self.container.mux(pkt)
        if self.astream is not None:
            audio = sc.load_audio(self.audio_wav)[: int(48000 * self.total_ms / 1000)]
            pts = 0
            for i in range(0, len(audio), 1024):
                chunk = np.ascontiguousarray(audio[i:i + 1024].T)
                af = av.AudioFrame.from_ndarray(chunk, format="fltp", layout="stereo")
                af.sample_rate, af.pts = 48000, pts
                pts += chunk.shape[1]
                for pkt in self.astream.encode(af):
                    self.container.mux(pkt)
            for pkt in self.astream.encode(None):
                self.container.mux(pkt)
        self.container.close()


# ──────────────────────────────────────────────────────────────
# 主流程
# ──────────────────────────────────────────────────────────────
def export_one(args, preset: sc.Preset, info: VideoInfo, teaser: np.ndarray, cues_base: list[dict],
               hook: str | None, out: Path, audio_wav: Path | None, audio_ms: int, audio_report: dict | None,
               font: str) -> dict:
    preroll_ms = int(args.hook_sec * 1000) if (hook and args.hook_mode == "preroll") else 0
    if args.hook_mode == "preroll" and not hook:
        preroll_ms = 0
    shift = preroll_ms
    cues = [{**c, "startMs": c["startMs"] + shift, "endMs": c["endMs"] + shift} for c in cues_base]
    total_ms = max(preroll_ms + info.duration_ms, audio_ms)
    fps = args.fps or min(info.fps, 60)
    layout = compute_layout(preset, info.width, info.height, args.zoom, bool(args.title))
    paper = sc.sample_paper_color(info.first)
    comp = Composer(preset, layout, paper, args, font, cues, hook, preroll_ms, total_ms, args.focus_x)

    out.parent.mkdir(parents=True, exist_ok=True)
    enc = Encoder(out, preset.width, preset.height, fps, audio_wav, total_ms, args.crf)
    n_frames = int(np.ceil(total_ms * fps / 1000))
    frames = iter_frames(args.video)
    cur = info.first
    nxt = next(frames, None)
    qa_times = [min(total_ms - 1, max(0, preroll_ms // 2 if preroll_ms else 300)),
                total_ms // 2, max(0, total_ms - 300)]
    qa_out = []
    for i in range(n_frames):
        t = i * 1000.0 / fps
        if t < preroll_ms:
            zoom = 1.0 + 0.04 * (t / max(1, preroll_ms))
            frame = comp.compose(teaser, t, preroll_zoom=zoom)
        else:
            vt = t - preroll_ms
            while nxt is not None and nxt[0] <= vt:
                cur = nxt[1]
                nxt = next(frames, None)
            frame = comp.compose(cur, t)
        enc.write(frame)
        if args.qa_frames and qa_times and t >= qa_times[0]:
            qa_times.pop(0)
            dbg = frame.copy()
            if not args.safe_zone_debug:
                sc.draw_safe_zone_debug(dbg, preset)
            qp = out.with_name(f"{out.stem}.qa-{int(t):06d}ms.png")
            Image.fromarray(dbg).save(qp)
            qa_out.append(str(qp))
    enc.close()

    warnings = []
    if preset.max_sec and total_ms / 1000 > preset.max_sec:
        warnings.append(f"时长 {total_ms/1000:.1f}s 超过 {preset.label} 上限 {preset.max_sec}s")
    if not audio_wav:
        warnings.append("没有音轨：平台推荐流量时有声视频更有优势，可加 --voice / --bgm")
    if info.duration_ms + preroll_ms < audio_ms:
        warnings.append(f"音频比画面长 {(audio_ms - info.duration_ms - preroll_ms)/1000:.1f}s，已定格最后一帧补齐")
    report = {
        "output": str(out.resolve()), "preset": preset.name, "label": preset.label,
        "size": [preset.width, preset.height], "fps": fps, "durationMs": total_ms,
        "prerollMs": preroll_ms, "hook": hook, "title": args.title, "captions": args.captions,
        "captionCount": len(cues), "audio": audio_report, "safeZone": preset.safe,
        "qaFrames": qa_out, "warnings": warnings,
    }
    out.with_suffix(".report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def _parse_args(argv=None):
    p = argparse.ArgumentParser(description="白板动画 → YouTube / Shorts / Reels / TikTok 发布版")
    p.add_argument("video", help="白板动画成片（单幕或合并后的 MP4）")
    p.add_argument("--srt", help="字幕 SRT（烧录字幕用；配音顺延后请用 tts_voiceover 输出的对齐字幕）")
    p.add_argument("--srt-offset-ms", type=int, default=0, help="字幕整体平移（字幕不从 0 开始时使用）")
    p.add_argument("--preset", default="shorts", help=f"平台，可逗号分隔多个：{','.join(sc.PRESETS)}")
    p.add_argument("--out-dir", default=None, help="输出目录（默认与输入同目录）")
    p.add_argument("--output", default=None, help="只有一个平台且一个钩子时可直接指定输出文件")
    p.add_argument("--fps", type=float, default=None, help="输出帧率（默认同输入，最高 60）")
    p.add_argument("--zoom", type=float, default=1.0, help="竖屏时画面放大倍数（>1 会裁掉左右两侧）")
    p.add_argument("--focus-x", type=float, default=0.5, help="放大裁切时保留的水平位置 0=左 1=右")
    p.add_argument("--font", default=None, help="字体文件（默认自动找中日韩字体）")
    # 字幕
    p.add_argument("--captions", default="paper", choices=sc.CAPTION_STYLES)
    p.add_argument("--caption-size", type=int, default=0, help="字号（0=自动）")
    p.add_argument("--caption-lines", type=int, default=2)
    p.add_argument("--emphasis", default="", help="强调词，逗号分隔（字幕、标题、钩子中变色）")
    p.add_argument("--accent", default="orange", help="强调色：red/orange/blue/yellow 或 #RRGGBB")
    # 标题 / 钩子 / CTA
    p.add_argument("--title", default=None, help="常驻标题（竖屏显示在视频上方）")
    p.add_argument("--hook-text", action="append", default=None, help="开头钩子大字；可重复多次生成多个变体")
    p.add_argument("--hook-mode", default="overlay", choices=["overlay", "preroll"],
                   help="overlay=前几秒叠字；preroll=先展示完成画面+钩子，再开始作画")
    p.add_argument("--hook-sec", type=float, default=2.5)
    p.add_argument("--hook-frame-ms", type=int, default=None, help="preroll 预告图取自原片的时间（默认最后一帧）")
    p.add_argument("--cta-text", default=None, help="结尾行动号召，如「关注看下一集」")
    p.add_argument("--cta-sec", type=float, default=3.0)
    p.add_argument("--handle", default=None, help="账号水印，如 @yourname")
    p.add_argument("--progress-bar", action="store_true", help="画面内进度条（提高完播）")
    # 音频
    p.add_argument("--voice", default=None, help="配音（tts_voiceover.py 输出或自录音频）")
    p.add_argument("--bgm", default=None, help="背景音乐")
    p.add_argument("--bgm-db", type=float, default=-20.0)
    p.add_argument("--duck-db", type=float, default=-10.0)
    p.add_argument("--lufs", type=float, default=None, help="响度目标（默认按平台：-14）")
    # 质检
    p.add_argument("--safe-zone-debug", action="store_true", help="把平台遮挡区涂红（仅供检查，勿发布）")
    p.add_argument("--qa-frames", action="store_true", help="导出开头/中段/结尾三张检查帧（带遮挡区标记）")
    p.add_argument("--crf", type=int, default=20)
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(argv)
    presets = [sc.get_preset(x.strip()) for x in args.preset.split(",") if x.strip()]
    hooks: list[str | None] = args.hook_text or [None]
    if args.output and (len(presets) > 1 or len(hooks) > 1):
        print("[err] 多平台或多钩子时请用 --out-dir 而不是 --output", file=sys.stderr)
        return 1
    if not Path(args.video).exists():
        print(f"[err] 找不到视频: {args.video}", file=sys.stderr)
        return 1
    font = sc.find_font(args.font)
    print("=" * 56)
    print("社媒导出")
    print("=" * 56)
    info, teaser = probe_video(args.video, args.hook_frame_ms)
    print(f"  输入: {args.video}  {info.width}x{info.height}  {info.fps:.0f}fps  {info.duration_ms/1000:.2f}s")
    print(f"  字体: {font}")
    cues = sc.load_cues(args.srt, args.srt_offset_ms) if args.srt else []
    if args.srt and not cues:
        print("[warn] SRT 中没有字幕条")

    out_dir = Path(args.out_dir) if args.out_dir else Path(args.video).resolve().parent
    stem = Path(args.video).stem
    reports = []
    with tempfile.TemporaryDirectory() as td:
        audio_cache: dict[int, tuple[Path, int, dict]] = {}
        for preset in presets:
            for hi, hook in enumerate(hooks):
                preroll_ms = int(args.hook_sec * 1000) if (hook and args.hook_mode == "preroll") else 0
                audio_wav, audio_ms, audio_report = None, 0, None
                if args.voice or args.bgm:
                    key = preroll_ms
                    if key not in audio_cache:
                        lufs = args.lufs if args.lufs is not None else preset.lufs
                        voice_ms = None
                        if args.voice:
                            voice_ms = len(sc.load_audio(args.voice)) * 1000 // sc.SAMPLE_RATE + preroll_ms
                        dur = max(info.duration_ms + preroll_ms, voice_ms or 0)
                        audio, rep = mix_audio(args.voice, args.bgm, dur, preroll_ms, args.bgm_db,
                                               args.duck_db, lufs)
                        wav = Path(td) / f"mix-{key}.wav"
                        sc.write_wav(wav, audio)
                        audio_cache[key] = (wav, dur, rep)
                    audio_wav, audio_ms, audio_report = audio_cache[key]
                suffix = f"-hook{hi + 1}" if len(hooks) > 1 else ""
                out = Path(args.output) if args.output else out_dir / f"{stem}-{preset.name}{suffix}.mp4"
                print(f"\n▶ {preset.label}{'  钩子' + str(hi + 1) + '：' + hook if hook else ''}")
                rep = export_one(args, preset, info, teaser, cues, hook, out, audio_wav, audio_ms,
                                 audio_report, font)
                for w in rep["warnings"]:
                    print(f"  [warn] {w}")
                print(f"  完成: {out}  ({out.stat().st_size/1024/1024:.2f} MB, {rep['durationMs']/1000:.1f}s)")
                for q in rep["qaFrames"]:
                    print(f"  检查帧: {q}")
                reports.append(rep)
    print("=" * 56)
    for r in reports:
        print(f"OUTPUT={r['output']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
