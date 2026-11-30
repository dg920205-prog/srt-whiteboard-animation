#!/usr/bin/env python3
"""
上传文案包：YouTube 章节 + 标题/描述/标签/话题标签校验 + Instagram 文案 + 上传用字幕。

章节直接来自分镜（parse_srt.py 的 scenes），并按 YouTube 规则校验，保证能显示：
  - 第一个章节必须是 0:00；至少 3 个章节；每章 ≥ 10 秒；时间递增
  - 不足 10 秒的章节自动并入前一章

文案由智能体（或你）写进 --meta JSON，本脚本只负责拼装与“体检”：
  {
    "titles":   ["候选标题1", "候选标题2", "候选标题3"],
    "description": "开头两行（会显示在“展开”之前）……",
    "tags":     ["白板动画", "..."],
    "hashtags": ["#白板动画", "#知识科普"],
    "chapterTitles": ["开场：猴子山", "大猴抢香蕉", "围观的孩子"],
    "igCaption": "Instagram 文案（可选，缺省用 description 的前两行）",
    "cta": "订阅看下一集"
  }

检查项：标题 ≤ 100 字（> 60 字在手机上会被截断）、描述 ≤ 5000、标签合计 ≤ 500 字符、
话题标签 > 15 个时 YouTube 会忽略全部、Instagram 文案 ≤ 2200 字、IG 话题标签数量（--ig-max-hashtags）。

用法：
  python youtube_meta.py <字幕.srt> --meta meta.json --out-dir upload/ \
      [--offset-ms 2500] [--target-sec 30 --min-sec 25 --max-sec 35] [--scenes scenes.json]
  --offset-ms：成片前面加了 preroll 钩子时填它的时长，章节与字幕会一起后移。
输出：upload.md（可直接复制粘贴）、upload.json、chapters.txt、captions-upload.srt（YouTube CC 字幕）。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(_SCRIPT_DIR))
from parse_srt import group_scenes  # noqa: E402
from social_common import load_cues, ms_to_clock, write_srt  # noqa: E402

MIN_CHAPTER_MS = 10_000


def build_chapters(scenes: list[dict], titles: list[str] | None, offset_ms: int,
                   total_ms: int) -> tuple[list[dict], list[str]]:
    notes: list[str] = []
    chapters = []
    for i, s in enumerate(scenes):
        title = (titles[i] if titles and i < len(titles) else "") or s.get("title") or ""
        if not title:
            text = s.get("text", "").strip()
            title = text[:18] + ("…" if len(text) > 18 else "")
            notes.append(f"第 {i + 1} 章没有标题，暂用字幕开头「{title}」，建议在 meta.chapterTitles 中补写")
        chapters.append({"startMs": s["startMs"] + offset_ms, "title": title})
    if not chapters:
        return [], ["没有场景，无法生成章节"]
    chapters.sort(key=lambda c: c["startMs"])
    if offset_ms > 0:
        notes.append(f"开头 {offset_ms/1000:.1f}s 为钩子预告，归入第一章")
    chapters[0]["startMs"] = 0

    def length(i: int) -> int:
        end = chapters[i + 1]["startMs"] if i + 1 < len(chapters) else total_ms
        return end - chapters[i]["startMs"]

    # 反复合并不足 10 秒的章节：一般并入前一章；第一章过短则吞并下一章
    while len(chapters) > 1:
        short = next((i for i in range(len(chapters)) if length(i) < MIN_CHAPTER_MS), None)
        if short is None:
            break
        if short == 0:
            gone = chapters.pop(1)
            notes.append(f"第一章不足 10 秒，并入「{gone['title']}」的内容")
        else:
            gone = chapters.pop(short)
            notes.append(f"「{gone['title']}」不足 10 秒，并入「{chapters[short - 1]['title']}」")
    return chapters, notes


def lint(meta: dict, chapters: list[dict], total_ms: int, ig_max_hashtags: int) -> list[str]:
    w: list[str] = []
    for t in meta.get("titles", []):
        n = len(t)
        if n > 100:
            w.append(f"标题超过 100 字，无法上传：{t}")
        elif n > 60:
            w.append(f"标题 {n} 字，手机上会被截断（建议 ≤ 60，核心词放前面）：{t}")
    titles = meta.get("titles", [])
    if len(set(titles)) != len(titles):
        w.append("候选标题有重复")
    desc = meta.get("description", "")
    if len(desc) > 5000:
        w.append(f"描述 {len(desc)} 字，超过 5000 上限")
    tags = meta.get("tags", [])
    tag_chars = sum(len(t) for t in tags) + max(0, len(tags) - 1)
    if tag_chars > 500:
        w.append(f"标签合计 {tag_chars} 字符，超过 500 上限")
    hashtags = meta.get("hashtags", [])
    bad = [h for h in hashtags if not h.startswith("#") or " " in h]
    if bad:
        w.append(f"话题标签需以 # 开头且不含空格：{', '.join(bad)}")
    if len(hashtags) > 15:
        w.append(f"YouTube 话题标签 {len(hashtags)} 个 > 15，YouTube 会忽略全部话题标签")
    if len(chapters) < 3:
        w.append(f"章节只有 {len(chapters)} 个，YouTube 至少需要 3 个才会显示章节（视频较短时可忽略）")
    ig = meta.get("igCaption") or ""
    if len(ig) > 2200:
        w.append(f"Instagram 文案 {len(ig)} 字，超过 2200 上限")
    ig_tags = [x for x in (ig.split() + meta.get("igHashtags", [])) if x.startswith("#")]
    if len(ig_tags) > ig_max_hashtags:
        w.append(f"Instagram 话题标签 {len(ig_tags)} 个，超过设定上限 {ig_max_hashtags}")
    return w


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="YouTube / Instagram 上传文案包")
    p.add_argument("srt")
    p.add_argument("--meta", default=None, help="文案 JSON（见文件头说明）")
    p.add_argument("--scenes", default=None, help="parse_srt.py 的输出 JSON（缺省按时长参数重新分组）")
    p.add_argument("--target-sec", type=float, default=30.0)
    p.add_argument("--min-sec", type=float, default=25.0)
    p.add_argument("--max-sec", type=float, default=35.0)
    p.add_argument("--offset-ms", type=int, default=0, help="成片开头 preroll 钩子时长")
    p.add_argument("--total-ms", type=int, default=None, help="成片总时长（缺省=最后一条字幕结束+offset）")
    p.add_argument("--ig-max-hashtags", type=int, default=5, help="Instagram 话题标签上限（按平台最新规则调整）")
    p.add_argument("--out-dir", default="upload")
    args = p.parse_args(argv)

    cues = load_cues(args.srt)
    if not cues:
        print("[err] 字幕为空", file=sys.stderr)
        return 1
    if args.scenes:
        data = json.loads(Path(args.scenes).read_text(encoding="utf-8"))
        scenes = data["scenes"] if isinstance(data, dict) else data
    else:
        scenes = group_scenes(cues, args.target_sec, args.min_sec, args.max_sec)
    meta = json.loads(Path(args.meta).read_text(encoding="utf-8")) if args.meta else {}
    total_ms = args.total_ms or (cues[-1]["endMs"] + args.offset_ms)

    chapters, notes = build_chapters(scenes, meta.get("chapterTitles"), args.offset_ms, total_ms)
    warnings = lint(meta, chapters, total_ms, args.ig_max_hashtags)

    chapter_lines = [f"{ms_to_clock(c['startMs'])} {c['title']}" for c in chapters]
    hashtags = meta.get("hashtags", [])
    desc = meta.get("description", "").strip()
    cta = meta.get("cta", "").strip()
    full_desc = "\n\n".join(x for x in [
        desc,
        "章节\n" + "\n".join(chapter_lines) if chapter_lines else "",
        cta,
        " ".join(hashtags[:15]),
    ] if x)
    ig_caption = meta.get("igCaption") or "\n".join(desc.splitlines()[:2])
    ig_tags = meta.get("igHashtags") or hashtags[: args.ig_max_hashtags]
    if ig_tags and not any(t in ig_caption for t in ig_tags):
        ig_caption = ig_caption + "\n\n" + " ".join(ig_tags)

    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "chapters.txt").write_text("\n".join(chapter_lines) + "\n", encoding="utf-8")
    shifted = [{**c, "startMs": c["startMs"] + args.offset_ms, "endMs": c["endMs"] + args.offset_ms} for c in cues]
    write_srt(shifted, out / "captions-upload.srt")

    md = ["# 上传文案包", ""]
    if meta.get("titles"):
        md += ["## 候选标题", ""] + [f"{i}. {t}（{len(t)} 字）" for i, t in enumerate(meta["titles"], 1)] + [""]
    md += ["## YouTube 描述（含章节）", "", "```text", full_desc or "(未提供描述)", "```", ""]
    if meta.get("tags"):
        md += ["## 标签", "", "```text", ", ".join(meta["tags"]), "```", ""]
    md += ["## Instagram / TikTok 文案", "", "```text", ig_caption, "```", ""]
    md += ["## 上传字幕", "", f"`captions-upload.srt`（已平移 {args.offset_ms} ms，可上传为 YouTube CC 字幕）", ""]
    if notes or warnings:
        md += ["## 检查结果", ""] + [f"- 提示：{n}" for n in notes] + [f"- ⚠ {w}" for w in warnings] + [""]
    else:
        md += ["## 检查结果", "", "- 全部通过", ""]
    (out / "upload.md").write_text("\n".join(md), encoding="utf-8")
    (out / "upload.json").write_text(json.dumps({
        "titles": meta.get("titles", []), "description": full_desc, "tags": meta.get("tags", []),
        "hashtags": hashtags, "chapters": chapters, "igCaption": ig_caption, "totalMs": total_ms,
        "notes": notes, "warnings": warnings,
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"  章节 {len(chapters)} 个：")
    for line in chapter_lines:
        print(f"    {line}")
    for n in notes:
        print(f"  [note] {n}")
    for w in warnings:
        print(f"  [warn] {w}")
    print(f"OUTPUT={(out / 'upload.md').resolve()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
