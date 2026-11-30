#!/usr/bin/env python3
"""
社媒发布工具的公共模块（被 export_social / make_cover / tts_voiceover /
youtube_meta / audio_mix 复用，不单独运行）。

包含：
  - 平台预设（尺寸、安全区、时长上限、响度目标）
  - 中日韩字体查找
  - 文本分词 / 换行 / 逐字着色绘制（Pillow，RGBA）
  - 字幕样式渲染（paper / classic / box / bold / karaoke）
  - 纸张底色取样、SRT 读取与偏移、WAV 读写
"""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
import wave
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

_SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(_SCRIPT_DIR))
from parse_srt import parse_srt  # noqa: E402

# ──────────────────────────────────────────────────────────────
# 视觉规范中的颜色（与线稿统一：深灰线条 + 红/橙/蓝点缀）
# ──────────────────────────────────────────────────────────────
PAPER = (245, 235, 215)          # #F5EBD7
INK = (51, 51, 51)               # 深灰
ACCENTS = {
    "red": (214, 69, 65),
    "orange": (232, 131, 58),
    "blue": (58, 123, 213),
    "yellow": (255, 214, 10),     # 仅用于 bold 字幕高亮（短视频常见做法）
    "white": (255, 255, 255),
    "ink": INK,
}


def parse_color(value: str | tuple | None, default=(255, 255, 255)) -> tuple[int, int, int]:
    if value is None:
        return default
    if isinstance(value, tuple):
        return value
    v = value.strip().lower()
    if v in ACCENTS:
        return ACCENTS[v]
    v = v.lstrip("#")
    if len(v) == 3:
        v = "".join(c * 2 for c in v)
    if len(v) != 6 or not re.fullmatch(r"[0-9a-f]{6}", v):
        raise ValueError(f"无法识别的颜色: {value}")
    return tuple(int(v[i:i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]


# ──────────────────────────────────────────────────────────────
# 平台预设
# safe = (上, 右, 下, 左) 像素：平台界面（标题、按钮、进度条）会遮挡的边距
# ──────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Preset:
    name: str
    label: str
    width: int
    height: int
    safe: tuple[int, int, int, int]
    max_sec: float | None
    lufs: float = -14.0
    cover: tuple[int, int] | None = None   # 封面/缩略图尺寸
    notes: str = ""

    @property
    def vertical(self) -> bool:
        return self.height > self.width

    def safe_box(self) -> tuple[int, int, int, int]:
        """返回安全区矩形 (x0, y0, x1, y1)。"""
        t, r, b, l = self.safe
        return l, t, self.width - r, self.height - b


PRESETS: dict[str, Preset] = {
    "youtube": Preset("youtube", "YouTube 横屏 16:9", 1920, 1080, (60, 80, 140, 80), None,
                      cover=(1280, 720), notes="底部留给进度条与字幕按钮"),
    "shorts": Preset("shorts", "YouTube Shorts 9:16", 1080, 1920, (240, 190, 430, 60), 180,
                     cover=(1080, 1920), notes="右侧按钮列、底部标题/频道名"),
    "reels": Preset("reels", "Instagram Reels 9:16", 1080, 1920, (220, 150, 450, 60), 180,
                    cover=(1080, 1920), notes="封面在主页网格中按 3:4 居中裁切"),
    "tiktok": Preset("tiktok", "TikTok 9:16", 1080, 1920, (160, 160, 480, 60), 600,
                     cover=(1080, 1920), notes="右侧按钮列较宽、底部文案区较高"),
    "square": Preset("square", "方形 1:1（Instagram 信息流）", 1080, 1080, (60, 60, 60, 60), 60 * 60,
                     cover=(1080, 1080)),
    "feed45": Preset("feed45", "竖版 4:5（Instagram 信息流）", 1080, 1350, (60, 60, 90, 60), 60 * 60,
                     cover=(1080, 1350)),
}


def get_preset(name: str) -> Preset:
    try:
        return PRESETS[name]
    except KeyError:
        raise SystemExit(f"[err] 未知平台预设 {name!r}，可选: {', '.join(PRESETS)}")


# ──────────────────────────────────────────────────────────────
# 字体
# ──────────────────────────────────────────────────────────────
_FONT_CANDIDATES = [
    # Linux
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    # macOS
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/AppleSDGothicNeo.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/Library/Fonts/Arial Unicode.ttf",
    # Windows
    "C:/Windows/Fonts/msyhbd.ttc",
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/malgunbd.ttf",
    "C:/Windows/Fonts/malgun.ttf",
    "C:/Windows/Fonts/simhei.ttf",
]


def find_font(explicit: str | None = None) -> str:
    """优先用 --font；否则在常见路径里找覆盖中日韩字符的字体；最后问 fc-match。"""
    if explicit:
        if not Path(explicit).exists():
            raise SystemExit(f"[err] 字体不存在: {explicit}")
        return explicit
    for cand in _FONT_CANDIDATES:
        if Path(cand).exists():
            return cand
    if shutil.which("fc-match"):
        for pattern in ("sans-serif:lang=zh", "sans-serif:lang=ko", "sans-serif:lang=ja"):
            res = subprocess.run(["fc-match", "-f", "%{file}", pattern], capture_output=True, text=True)
            if res.returncode == 0 and res.stdout.strip() and Path(res.stdout.strip()).exists():
                return res.stdout.strip()
    raise SystemExit("[err] 找不到可显示中文/韩文的字体，请用 --font 指定 .ttf/.ttc/.otf 文件")


_font_cache: dict[tuple[str, int], ImageFont.FreeTypeFont] = {}


def load_font(path: str, size: int) -> ImageFont.FreeTypeFont:
    key = (path, size)
    if key not in _font_cache:
        _font_cache[key] = ImageFont.truetype(path, size)
    return _font_cache[key]


# ──────────────────────────────────────────────────────────────
# 分词与换行（中日韩逐字可断；拉丁文按单词断）
# ──────────────────────────────────────────────────────────────
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af\u1100-\u11ff\u3130-\u318f]")
_NO_LINE_START = set("，。、！？；：,.!?;:）)」』】》”’…%")


def is_cjk(ch: str) -> bool:
    return bool(_CJK.match(ch))


def tokenize(text: str) -> list[str]:
    """把文本切成可换行的最小单元：每个中日韩字符一个单元；拉丁单词连同其后空格一个单元。
    韩文按空格分词（韩语本身用空格分词，逐字断行不自然）。"""
    tokens: list[str] = []
    buf = ""
    for ch in text:
        if is_cjk(ch) and not ("\uac00" <= ch <= "\ud7af"):
            if buf:
                tokens.append(buf)
                buf = ""
            tokens.append(ch)
        elif ch == " ":
            buf += ch
            tokens.append(buf)
            buf = ""
        elif ch in _NO_LINE_START and tokens and not buf:
            tokens[-1] += ch
        else:
            buf += ch
    if buf:
        tokens.append(buf)
    return [t for t in tokens if t != ""]


def wrap_text(text: str, font: ImageFont.FreeTypeFont, max_width: int, max_lines: int | None = None) -> list[str]:
    lines: list[str] = []
    cur = ""
    for tok in tokenize(text):
        trial = cur + tok
        if cur and font.getlength(trial.rstrip()) > max_width:
            lines.append(cur.rstrip())
            cur = tok.lstrip()
        else:
            cur = trial
    if cur.strip():
        lines.append(cur.rstrip())
    if max_lines and len(lines) > max_lines:
        head = lines[: max_lines - 1]
        tail = "".join(lines[max_lines - 1:])
        lines = head + [tail]
    return lines


def balance_lines(text: str, font: ImageFont.FreeTypeFont, max_width: int, max_lines: int = 2) -> list[str]:
    """在不超过 max_width 的前提下让多行长度尽量均衡（字幕更好看）。"""
    lines = wrap_text(text, font, max_width)
    if len(lines) <= 1:
        return lines
    total = font.getlength(text)
    n = min(max(len(lines), 1), max_lines) if max_lines else len(lines)
    target = total / n
    lo, hi = int(target), max_width
    best = lines
    while lo <= hi:
        mid = (lo + hi) // 2
        trial = wrap_text(text, font, mid)
        if len(trial) <= len(lines):
            best = trial
            hi = mid - 1
        else:
            lo = mid + 1
    return best


def fit_font_size(text: str, font_path: str, max_width: int, max_height: int,
                  start: int, minimum: int = 18, max_lines: int = 3, line_gap: float = 0.18) -> tuple[int, list[str]]:
    """从 start 开始缩小字号，直到文本在 max_lines 行内放进 max_width × max_height。"""
    size = start
    while size >= minimum:
        font = load_font(font_path, size)
        lines = balance_lines(text, font, max_width, max_lines)
        h = len(lines) * size * (1 + line_gap)
        if len(lines) <= max_lines and h <= max_height and all(font.getlength(l) <= max_width for l in lines):
            return size, lines
        size -= 2
    font = load_font(font_path, minimum)
    return minimum, wrap_text(text, font, max_width, max_lines)


# ──────────────────────────────────────────────────────────────
# 逐字着色文本块绘制
# ──────────────────────────────────────────────────────────────
@dataclass
class TextStyle:
    size: int
    fill: tuple[int, int, int] = (255, 255, 255)
    stroke: int = 0
    stroke_fill: tuple[int, int, int] = (0, 0, 0)
    box: tuple[int, int, int, int] | None = None   # RGBA 背景框
    box_pad: tuple[int, int] = (24, 14)
    box_radius: int = 18
    shadow: int = 0                                 # 投影偏移（像素）
    line_gap: float = 0.18
    align: str = "center"


def render_text_block(lines: list[str], font_path: str, style: TextStyle,
                      colors: list[list[tuple[int, int, int] | None]] | None = None) -> Image.Image:
    """把多行文本绘制成紧贴内容的 RGBA 图。colors[i][j] 给第 i 行第 j 个字符单独上色（None=默认）。"""
    font = load_font(font_path, style.size)
    line_h = int(style.size * (1 + style.line_gap))
    widths = [int(font.getlength(l)) for l in lines] or [0]
    pad_x, pad_y = style.box_pad if style.box else (0, 0)
    margin = style.stroke + style.shadow + 2
    w = max(widths) + 2 * (pad_x + margin)
    h = line_h * max(len(lines), 1) + 2 * (pad_y + margin) + int(style.size * 0.15)
    img = Image.new("RGBA", (max(w, 1), max(h, 1)), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    if style.box:
        draw.rounded_rectangle([margin, margin, w - margin, h - margin], radius=style.box_radius, fill=style.box)
    for i, line in enumerate(lines):
        lw = widths[i]
        if style.align == "left":
            x = margin + pad_x
        else:
            x = (w - lw) / 2
        y = margin + pad_y + i * line_h
        row_colors = colors[i] if colors and i < len(colors) else None
        # 先画投影
        if style.shadow:
            draw.text((x + style.shadow, y + style.shadow), line, font=font, fill=(0, 0, 0, 140),
                      stroke_width=style.stroke, stroke_fill=(0, 0, 0, 140))
        if not row_colors or all(c is None for c in row_colors):
            draw.text((x, y), line, font=font, fill=style.fill,
                      stroke_width=style.stroke, stroke_fill=style.stroke_fill)
            continue
        # 先整行描边，再按颜色段填充，避免段与段之间描边互相压盖
        if style.stroke:
            draw.text((x, y), line, font=font, fill=style.stroke_fill,
                      stroke_width=style.stroke, stroke_fill=style.stroke_fill)
        seg_start = 0
        for j in range(1, len(line) + 1):
            cur = row_colors[seg_start] if seg_start < len(row_colors) else None
            nxt = row_colors[j] if j < len(row_colors) else object()
            if j == len(line) or nxt != cur:
                seg = line[seg_start:j]
                prefix_w = font.getlength(line[:seg_start])
                draw.text((x + prefix_w, y), seg, font=font, fill=cur or style.fill)
                seg_start = j
    return img


def emphasis_colors(lines: list[str], keywords: list[str], color: tuple[int, int, int]) -> list[list]:
    """把 keywords 出现的位置标成强调色。"""
    out = []
    for line in lines:
        row: list = [None] * len(line)
        for kw in keywords:
            if not kw:
                continue
            start = 0
            while True:
                idx = line.find(kw, start)
                if idx < 0:
                    break
                for k in range(idx, idx + len(kw)):
                    row[k] = color
                start = idx + len(kw)
        out.append(row)
    return out


# ──────────────────────────────────────────────────────────────
# 字幕样式
# ──────────────────────────────────────────────────────────────
CAPTION_STYLES = ("paper", "classic", "box", "bold", "karaoke", "none")


@dataclass
class CaptionConfig:
    style: str = "paper"
    font: str = ""
    size: int = 0                 # 0 = 按画面自动
    max_lines: int = 2
    accent: tuple[int, int, int] = ACCENTS["orange"]
    emphasis: list[str] = field(default_factory=list)
    chunk_chars: int = 8          # bold：每块最多中日韩字数
    chunk_words: int = 3          # bold：每块最多拉丁单词数


def chunk_cue(text: str, chunk_chars: int, chunk_words: int) -> list[str]:
    """bold 样式：把一条字幕切成 2-4 个词 / 6-8 个汉字的小块，逐块弹出。"""
    toks = tokenize(text)
    chunks: list[str] = []
    cur: list[str] = []
    cjk_count = 0
    word_count = 0
    for tok in toks:
        tok_is_cjk = len(tok.strip(" ，。、！？；：,.!?;:")) == 1 and is_cjk(tok[0])
        cur.append(tok)
        if tok_is_cjk:
            cjk_count += 1
        else:
            word_count += 1
        punct_break = tok.rstrip()[-1:] in "，。！？；,.!?;"
        if punct_break or cjk_count >= chunk_chars or word_count >= chunk_words:
            chunks.append("".join(cur).strip())
            cur, cjk_count, word_count = [], 0, 0
    if cur:
        chunks.append("".join(cur).strip())
    return [c for c in chunks if c]


def caption_style_for(cfg: CaptionConfig, frame_w: int) -> TextStyle:
    base = cfg.size or max(28, int(frame_w * (0.052 if frame_w < 1300 else 0.03)))
    s = cfg.style
    if s == "paper":
        return TextStyle(size=base, fill=INK, stroke=max(2, base // 14), stroke_fill=PAPER)
    if s == "classic":
        return TextStyle(size=base, fill=(255, 255, 255), stroke=max(3, base // 10), stroke_fill=(0, 0, 0))
    if s == "box":
        return TextStyle(size=base, fill=(255, 255, 255), box=(20, 20, 20, 190))
    if s == "bold":
        big = int(base * 1.45)
        return TextStyle(size=big, fill=(255, 255, 255), stroke=max(5, big // 8), stroke_fill=(0, 0, 0), shadow=4)
    if s == "karaoke":
        return TextStyle(size=base, fill=(255, 255, 255), stroke=max(3, base // 10), stroke_fill=(0, 0, 0))
    raise ValueError(s)


class CaptionRenderer:
    """给定时间 t（毫秒）返回该时刻的字幕 RGBA 图（带缓存）。"""

    def __init__(self, cues: list[dict], cfg: CaptionConfig, max_width: int, frame_w: int):
        self.cues = cues
        self.cfg = cfg
        self.max_width = max_width
        self.style = caption_style_for(cfg, frame_w) if cfg.style != "none" else None
        self._cache: dict = {}
        self._layout: dict[int, list[str]] = {}
        self._chunks: dict[int, list[tuple[int, int, str]]] = {}

    def _cue_at(self, t: float) -> dict | None:
        for c in self.cues:
            if c["startMs"] <= t < c["endMs"]:
                return c
        return None

    def _lines(self, text: str) -> list[str]:
        font = load_font(self.cfg.font, self.style.size)
        return balance_lines(text, font, self.max_width, self.cfg.max_lines)

    def _bold_chunks(self, cue: dict) -> list[tuple[int, int, str]]:
        key = cue["index"]
        if key not in self._chunks:
            parts = chunk_cue(cue["text"], self.cfg.chunk_chars, self.cfg.chunk_words) or [cue["text"]]
            weights = [max(1, len(p)) for p in parts]
            total = sum(weights)
            out, acc = [], cue["startMs"]
            for p, wgt in zip(parts, weights):
                dur = cue["durMs"] * wgt / total
                out.append((int(acc), int(acc + dur), p))
                acc += dur
            self._chunks[key] = out
        return self._chunks[key]

    def frame(self, t: float) -> tuple[Image.Image | None, float]:
        """返回 (图像, 缩放系数)。缩放系数用于 bold 的弹出动画。"""
        if self.style is None:
            return None, 1.0
        cue = self._cue_at(t)
        if cue is None:
            return None, 1.0
        s = self.cfg.style
        if s == "bold":
            for (a, b, text) in self._bold_chunks(cue):
                if a <= t < b:
                    key = ("bold", cue["index"], a)
                    if key not in self._cache:
                        font = load_font(self.cfg.font, self.style.size)
                        lines = balance_lines(text, font, self.max_width, 2)
                        colors = emphasis_colors(lines, self.cfg.emphasis, ACCENTS["yellow"]) \
                            if self.cfg.emphasis else None
                        if colors is None and len(lines) == 1 and len(tokenize(lines[0])) >= 2:
                            # 未指定强调词时，高亮最长的一个词，模拟常见的“关键词变色”
                            toks = tokenize(lines[0])
                            longest = max(toks, key=lambda x: len(x.strip()))
                            colors = emphasis_colors(lines, [longest.strip()], ACCENTS["yellow"])
                        self._cache[key] = render_text_block(lines, self.cfg.font, self.style, colors)
                    age = t - a
                    scale = 0.86 + 0.14 * min(1.0, age / 120.0)
                    return self._cache[key], scale
            return None, 1.0
        if cue["index"] not in self._layout:
            self._layout[cue["index"]] = self._lines(cue["text"])
        lines = self._layout[cue["index"]]
        if s == "karaoke":
            total_chars = sum(len(l) for l in lines)
            progress = (t - cue["startMs"]) / max(1, cue["durMs"])
            lit = int(round(min(1.0, progress * 1.08) * total_chars))   # 稍微提前，跟读更自然
            key = ("karaoke", cue["index"], lit)
            if key not in self._cache:
                colors, n = [], 0
                for l in lines:
                    row = [self.cfg.accent if n + k < lit else None for k in range(len(l))]
                    n += len(l)
                    colors.append(row)
                self._cache[key] = render_text_block(lines, self.cfg.font, self.style, colors)
            return self._cache[key], 1.0
        key = (s, cue["index"])
        if key not in self._cache:
            colors = emphasis_colors(lines, self.cfg.emphasis, self.cfg.accent) if self.cfg.emphasis else None
            self._cache[key] = render_text_block(lines, self.cfg.font, self.style, colors)
        return self._cache[key], 1.0


# ──────────────────────────────────────────────────────────────
# 图像合成小工具（numpy RGB 画布上叠 RGBA）
# ──────────────────────────────────────────────────────────────
def pil_to_rgba_array(img: Image.Image) -> np.ndarray:
    return np.asarray(img.convert("RGBA"))


def alpha_blit(canvas: np.ndarray, rgba: np.ndarray, x: int, y: int, opacity: float = 1.0) -> None:
    """把 rgba (h,w,4) 叠到 canvas (H,W,3, uint8) 的 (x,y)，自动裁到画布内。"""
    H, W = canvas.shape[:2]
    h, w = rgba.shape[:2]
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(W, x + w), min(H, y + h)
    if x0 >= x1 or y0 >= y1:
        return
    src = rgba[y0 - y:y1 - y, x0 - x:x1 - x]
    a = (src[..., 3:4].astype(np.float32) / 255.0) * opacity
    dst = canvas[y0:y1, x0:x1].astype(np.float32)
    canvas[y0:y1, x0:x1] = (src[..., :3] * a + dst * (1 - a)).astype(np.uint8)


def scale_rgba(img: Image.Image, scale: float) -> Image.Image:
    if abs(scale - 1.0) < 1e-3:
        return img
    w, h = img.size
    return img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)


def sample_paper_color(frame_rgb: np.ndarray, inset_frac: float = 0.03) -> tuple[int, int, int]:
    """与渲染器一致：从距四角内缩处取样，作为扩展画布的底色。"""
    h, w = frame_rgb.shape[:2]
    dx, dy = max(2, int(w * inset_frac)), max(2, int(h * inset_frac))
    k = max(2, min(w, h) // 60)
    pts = [(dx, dy), (w - dx - k, dy), (dx, h - dy - k), (w - dx - k, h - dy - k)]
    patches = [frame_rgb[y:y + k, x:x + k].reshape(-1, 3) for x, y in pts]
    med = np.median(np.concatenate(patches), axis=0)
    return tuple(int(v) for v in med)  # type: ignore[return-value]


def draw_safe_zone_debug(canvas: np.ndarray, preset: Preset) -> None:
    """QA 用：把平台界面会遮挡的边距涂成半透明红色。"""
    t, r, b, l = preset.safe
    H, W = canvas.shape[:2]
    overlay = canvas.copy()
    red = np.array([230, 40, 40], dtype=np.uint8)
    overlay[:t, :] = red
    overlay[H - b:, :] = red
    overlay[:, :l] = red
    overlay[:, W - r:] = red
    canvas[:] = (canvas.astype(np.float32) * 0.65 + overlay.astype(np.float32) * 0.35).astype(np.uint8)


# ──────────────────────────────────────────────────────────────
# SRT
# ──────────────────────────────────────────────────────────────
def load_cues(srt_path: str | Path, offset_ms: int = 0) -> list[dict]:
    raw = Path(srt_path).read_text(encoding="utf-8-sig")
    cues = parse_srt(raw)
    if offset_ms:
        for c in cues:
            c["startMs"] = max(0, c["startMs"] + offset_ms)
            c["endMs"] = max(0, c["endMs"] + offset_ms)
    return cues


def ms_to_srt(ms: int) -> str:
    ms = max(0, int(ms))
    h, rem = divmod(ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def write_srt(cues: list[dict], path: str | Path) -> None:
    out = []
    for i, c in enumerate(cues, 1):
        out.append(f"{i}\n{ms_to_srt(c['startMs'])} --> {ms_to_srt(c['endMs'])}\n{c['text']}\n")
    Path(path).write_text("\n".join(out), encoding="utf-8")


def ms_to_clock(ms: int) -> str:
    """YouTube 章节时间戳：m:ss 或 h:mm:ss。"""
    s = max(0, int(ms // 1000))
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


# ──────────────────────────────────────────────────────────────
# 音频读写（48 kHz 立体声 float32）
# ──────────────────────────────────────────────────────────────
SAMPLE_RATE = 48000


def load_audio(path: str | Path, sr: int = SAMPLE_RATE) -> np.ndarray:
    """用 PyAV 解码任意音频/视频文件的音轨 → (n, 2) float32，范围约 [-1, 1]。"""
    import av
    chunks = []
    with av.open(str(path)) as cont:
        if not cont.streams.audio:
            raise SystemExit(f"[err] 文件没有音轨: {path}")
        resampler = av.AudioResampler(format="flt", layout="stereo", rate=sr)
        for frame in cont.decode(audio=0):
            for out in resampler.resample(frame):
                chunks.append(out.to_ndarray().reshape(-1, 2))
        for out in resampler.resample(None):
            chunks.append(out.to_ndarray().reshape(-1, 2))
    if not chunks:
        return np.zeros((0, 2), dtype=np.float32)
    return np.concatenate(chunks).astype(np.float32)


def write_wav(path: str | Path, audio: np.ndarray, sr: int = SAMPLE_RATE) -> None:
    pcm = (np.clip(audio, -1.0, 1.0) * 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setnchannels(pcm.shape[1] if pcm.ndim == 2 else 1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())
