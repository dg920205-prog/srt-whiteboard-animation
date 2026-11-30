#!/usr/bin/env python3
"""
封面 / 缩略图生成：从成片截取完成画面（默认最后一帧）或直接用线稿图，加大标题，输出多个 A/B 变体。

  YouTube 缩略图   1280×720，画面铺满，大标题 + 强调色
  Shorts/Reels/TikTok 封面  1080×1920，标题与主体都放在中间 3:4（1080×1440）区域内，
                   这样在 Instagram 主页网格（3:4 裁切）和 Shorts 架子里都不会被裁掉
  方形 / 4:5      信息流封面

变体（--variants 1-3）：
  A  标题在上，画面完整
  B  画面放大偏右，标题在左（横版）/ 标题压在画面上（竖版）
  C  画面放大居中，底部色带标题

用法：
  <ENV_PY> make_cover.py --video final.mp4 [--at-ms 8000] --title "猴子为什么抢香蕉？" \
      --preset youtube,reels --variants 3 --emphasis 香蕉 --out-dir covers/
  <ENV_PY> make_cover.py --image scene-01.png --title "..." --preset shorts
输出每个变体的 PNG（JPG 另存一份，YouTube 缩略图上限 2MB）以及对比总览图 covers-sheet.png。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

_SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(_SCRIPT_DIR))
import social_common as sc  # noqa: E402


def grab_frame(video: str, at_ms: int | None) -> Image.Image:
    import av
    chosen = None
    with av.open(video) as cont:
        for frame in cont.decode(video=0):
            t = float(frame.time or 0) * 1000
            chosen = frame
            if at_ms is not None and t >= at_ms:
                break
    if chosen is None:
        raise SystemExit(f"[err] 无法读取视频帧: {video}")
    return chosen.to_image().convert("RGB")


def cover_fit(img: Image.Image, w: int, h: int, zoom: float = 1.0, focus=(0.5, 0.5)) -> Image.Image:
    """铺满 w×h（等比放大后按 focus 裁切）。"""
    s = max(w / img.width, h / img.height) * zoom
    r = img.resize((int(img.width * s), int(img.height * s)), Image.LANCZOS)
    x = int((r.width - w) * focus[0])
    y = int((r.height - h) * focus[1])
    return r.crop((x, y, x + w, y + h))


def contain_fit(img: Image.Image, w: int, h: int) -> Image.Image:
    s = min(w / img.width, h / img.height)
    return img.resize((max(1, int(img.width * s)), max(1, int(img.height * s))), Image.LANCZOS)


def title_block(text: str, font: str, max_w: int, max_h: int, start: int, emphasis: list[str],
                accent, style: str, paper) -> Image.Image:
    size, lines = sc.fit_font_size(text, font, max_w, max_h, start=start, minimum=28, max_lines=3, line_gap=0.12)
    if style == "ink":       # 纸张底上的深灰大字（与白板风格一致）
        st = sc.TextStyle(size=size, fill=sc.INK, stroke=max(3, size // 12), stroke_fill=paper, line_gap=0.12)
        colors = sc.emphasis_colors(lines, emphasis, accent)
    elif style == "pop":     # 白字黑边 + 投影（缩略图里最醒目）
        st = sc.TextStyle(size=size, fill=(255, 255, 255), stroke=max(5, size // 8), stroke_fill=(0, 0, 0),
                          shadow=max(4, size // 14), line_gap=0.12)
        colors = sc.emphasis_colors(lines, emphasis, sc.ACCENTS["yellow"])
    else:                    # band：色带上的白字
        st = sc.TextStyle(size=size, fill=(255, 255, 255), line_gap=0.12)
        colors = sc.emphasis_colors(lines, emphasis, sc.ACCENTS["yellow"])
    return sc.render_text_block(lines, font, st, colors)


def paste_center(base: Image.Image, img: Image.Image, cx: int, cy: int) -> None:
    base.alpha_composite(img, (int(cx - img.width / 2), int(cy - img.height / 2)))


def make_variant(src: Image.Image, preset: sc.Preset, variant: str, title: str, font: str,
                 emphasis: list[str], accent, paper) -> Image.Image:
    W, H = preset.cover or (preset.width, preset.height)
    canvas = Image.new("RGBA", (W, H), (*paper, 255))
    landscape = W > H
    if landscape:
        if variant == "A":
            canvas.paste(cover_fit(src, W, H), (0, 0))
            tb = title_block(title, font, int(W * 0.9), int(H * 0.34), H // 6, emphasis, accent, "pop", paper)
            paste_center(canvas, tb, W // 2, int(H * 0.2))
        elif variant == "B":
            canvas.paste(cover_fit(src, W, H, zoom=1.45, focus=(0.75, 0.5)), (0, 0))
            shade = Image.new("RGBA", (W, H))
            sd = ImageDraw.Draw(shade)
            for x in range(int(W * 0.6)):   # 左侧渐变纸色，托住标题
                a = int(235 * (1 - x / (W * 0.6)) ** 0.8)
                sd.line([(x, 0), (x, H)], fill=(*paper, a))
            canvas.alpha_composite(shade)
            tb = title_block(title, font, int(W * 0.48), int(H * 0.8), H // 5, emphasis, accent, "ink", paper)
            canvas.alpha_composite(tb, (int(W * 0.04), int((H - tb.height) / 2)))
        else:
            canvas.paste(cover_fit(src, W, H, zoom=1.25), (0, 0))
            band_h = int(H * 0.3)
            ImageDraw.Draw(canvas).rectangle([0, H - band_h, W, H], fill=(*accent, 240))
            tb = title_block(title, font, int(W * 0.92), int(band_h * 0.85), H // 7, emphasis, accent, "band", paper)
            paste_center(canvas, tb, W // 2, H - band_h // 2)
        return canvas.convert("RGB")

    # 竖版 / 方形：所有关键内容放在中间 3:4 网格安全区内
    gh = min(H, int(W * 4 / 3))
    gy = (H - gh) // 2
    if variant == "A":
        pic = cover_fit(src, W, int(gh * 0.6), zoom=1.0)
        canvas.paste(pic, (0, gy + int(gh * 0.38)))
        tb = title_block(title, font, int(W * 0.9), int(gh * 0.32), W // 6, emphasis, accent, "ink", paper)
        paste_center(canvas, tb, W // 2, gy + int(gh * 0.18))
    elif variant == "B":
        pic = cover_fit(src, W, gh, zoom=1.0, focus=(0.5, 0.5))
        canvas.paste(pic, (0, gy))
        tb = title_block(title, font, int(W * 0.88), int(gh * 0.32), W // 7, emphasis, accent, "pop", paper)
        paste_center(canvas, tb, W // 2, gy + int(gh * 0.2))
    else:
        pic = cover_fit(src, W, int(gh * 0.62), zoom=1.05)
        canvas.paste(pic, (0, gy + int(gh * 0.04)))
        band_top = gy + int(gh * 0.68)
        ImageDraw.Draw(canvas).rounded_rectangle([int(W * 0.04), band_top, int(W * 0.96), gy + int(gh * 0.97)],
                                                 radius=32, fill=(*accent, 245))
        tb = title_block(title, font, int(W * 0.84), int(gh * 0.25), W // 9, emphasis, accent, "band", paper)
        paste_center(canvas, tb, W // 2, (band_top + gy + int(gh * 0.97)) // 2)
    return canvas.convert("RGB")


def draw_guides(img: Image.Image, preset: sc.Preset) -> Image.Image:
    """检查用：标出 3:4 网格裁切线与平台遮挡区。"""
    out = img.copy().convert("RGBA")
    W, H = out.size
    d = ImageDraw.Draw(out)
    if H > W:
        gh = min(H, int(W * 4 / 3))
        gy = (H - gh) // 2
        d.rectangle([0, gy, W - 1, gy + gh], outline=(58, 123, 213, 255), width=6)
        d.text((16, gy + 10), "3:4 grid", fill=(58, 123, 213, 255))
    arr = np.asarray(out.convert("RGB")).copy()
    if (W, H) == (preset.width, preset.height):
        sc.draw_safe_zone_debug(arr, preset)
    return Image.fromarray(arr)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="封面 / 缩略图生成（多变体）")
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--video", help="成片 MP4（截取完成画面）")
    src.add_argument("--image", help="直接使用线稿/完成图")
    p.add_argument("--at-ms", type=int, default=None, help="截取时间（默认最后一帧，即完整画面）")
    p.add_argument("--title", required=True, help="封面大标题（建议 ≤ 12 个汉字 / 5 个英文词）")
    p.add_argument("--preset", default="youtube", help="可逗号分隔：" + ",".join(sc.PRESETS))
    p.add_argument("--variants", type=int, default=3, choices=[1, 2, 3])
    p.add_argument("--emphasis", default="", help="标题中变色的强调词，逗号分隔")
    p.add_argument("--accent", default="red", help="强调色：red/orange/blue 或 #RRGGBB")
    p.add_argument("--font", default=None)
    p.add_argument("--out-dir", default=".")
    p.add_argument("--name", default="cover", help="输出文件名前缀")
    p.add_argument("--guides", action="store_true", help="另存一份带 3:4 网格线与遮挡区的检查图")
    args = p.parse_args(argv)

    font = sc.find_font(args.font)
    src_img = grab_frame(args.video, args.at_ms) if args.video else Image.open(args.image).convert("RGB")
    paper = sc.sample_paper_color(np.asarray(src_img))
    accent = sc.parse_color(args.accent)
    emphasis = [e for e in args.emphasis.split(",") if e.strip()]
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    if len(args.title) > 16 and " " not in args.title:
        print(f"  [warn] 标题 {len(args.title)} 字，缩略图上偏长，建议 ≤ 12 字")

    made: list[Path] = []
    for name in [x.strip() for x in args.preset.split(",") if x.strip()]:
        preset = sc.get_preset(name)
        for v in "ABC"[: args.variants]:
            img = make_variant(src_img, preset, v, args.title, font, emphasis, accent, paper)
            path = out_dir / f"{args.name}-{preset.name}-{v}.png"
            img.save(path)
            img.save(path.with_suffix(".jpg"), quality=90)
            made.append(path)
            if args.guides:
                draw_guides(img, preset).save(path.with_name(path.stem + ".guides.png"))
            kb = path.with_suffix(".jpg").stat().st_size / 1024
            print(f"  {preset.label} 变体{v}: {path}  ({img.width}x{img.height}, jpg {kb:.0f} KB)")
            if preset.name == "youtube" and kb > 2048:
                print("  [warn] YouTube 缩略图需小于 2MB，请降低 jpg 质量")

    # 总览图：便于一眼比较 A/B/C
    thumbs = [Image.open(m) for m in made]
    th = 360
    thumbs = [t.resize((int(t.width * th / t.height), th)) for t in thumbs]
    sheet = Image.new("RGB", (sum(t.width for t in thumbs) + 16 * (len(thumbs) + 1), th + 32), (255, 255, 255))
    x = 16
    for t in thumbs:
        sheet.paste(t, (x, 16))
        x += t.width + 16
    sheet_path = out_dir / f"{args.name}s-sheet.png"
    sheet.save(sheet_path)
    print(f"  总览: {sheet_path}")
    for m in made:
        print(f"OUTPUT={m.resolve()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
