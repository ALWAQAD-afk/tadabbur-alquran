#!/usr/bin/env python3
"""Render full MP4 videos (YouTube 1920x1080 & Shorts 1080x1920) from the live site."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from playwright.sync_api import Page, sync_playwright

BASE_DIR = Path(__file__).resolve().parent


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def format_timestamp(seconds: float) -> str:
    total = int(round(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def build_css(raw_css: Any) -> str:
    if isinstance(raw_css, list):
        return "\n".join(str(line) for line in raw_css)
    return str(raw_css or "")


def wait_settled(page: Page, delay_ms: int = 450) -> None:
    page.evaluate("() => document.fonts ? document.fonts.ready : Promise.resolve()")
    page.wait_for_timeout(delay_ms)


def apply_scene(page: Page, url: str, css_text: str, scene: dict[str, Any]) -> None:
    click_label = scene.get("click")
    hash_val = scene.get("hash")

    if click_label:
        chip = page.locator(".chip", has_text=click_label).first
        if chip.count() > 0:
            chip.dispatch_event("click")
        else:
            seg = page.locator(f'.seg.r1[aria-label="{click_label}"]').first
            if seg.count() == 0:
                raise RuntimeError(f"Could not find section to click: {click_label}")
            seg.dispatch_event("click")
        wait_settled(page, 450)
        return

    if hash_val:
        target = hash_val.lstrip("#")
        if target == "center":
            page.locator("#core").dispatch_event("click")
            wait_settled(page, 450)
            return

        match_key = re.fullmatch(r"k(\d+)", target)
        if match_key:
            num = match_key.group(1)
            seg = page.locator(f'.seg.r2[data-k="{num}"]').first
            if seg.count() == 0:
                raise RuntimeError(f"Could not find key segment for hash: {hash_val}")
            seg.dispatch_event("click")
            wait_settled(page, 450)
            return

        chip = page.locator(f'.chip[data-g="{target}"]').first
        if chip.count() > 0:
            chip.dispatch_event("click")
            wait_settled(page, 450)
            return

        # Fallback: full navigation to apply arbitrary hash via page init()
        page.goto("about:blank")
        page.goto(f"{url}{hash_val}", wait_until="networkidle")
        if css_text:
            page.add_style_tag(content=css_text)
        wait_settled(page, 1800)
        return

    wait_settled(page, 450)


def compute_scroll_stops(max_scroll: int, view_size: int) -> list[int]:
    if max_scroll <= 24 or view_size <= 0:
        return [0]
    step = max(100, int(view_size * 0.78))
    stops = [0]
    pos = step
    while pos < max_scroll:
        stops.append(pos)
        pos += step
    if max_scroll - stops[-1] < int(view_size * 0.12) and len(stops) > 1:
        stops[-1] = max_scroll
    elif stops[-1] != max_scroll:
        stops.append(max_scroll)
    return stops


def capture_scene_frames(page: Page, work_dir: Path, scene_idx: int) -> list[Path]:
    page.evaluate(
        """() => {
            window.scrollTo(0, 0);
            const p = document.getElementById('panel');
            if (p) p.scrollTop = 0;
        }"""
    )
    page.wait_for_timeout(120)

    metrics = page.evaluate(
        """() => {
            const p = document.getElementById('panel');
            const pOverflow = p ? (p.scrollHeight - p.clientHeight) : 0;
            const pStyle = p ? getComputedStyle(p).overflowY : 'visible';
            const pScrollable = p && pOverflow > 24 && (pStyle === 'auto' || pStyle === 'scroll');
            const docOverflow = document.documentElement.scrollHeight - window.innerHeight;
            return {
                panelScrollable: Boolean(pScrollable),
                panelMax: Math.max(0, Math.round(pOverflow)),
                panelClient: p ? Math.round(p.clientHeight) : 0,
                docMax: Math.max(0, Math.round(docOverflow)),
                winHeight: Math.round(window.innerHeight)
            };
        }"""
    )

    if metrics["panelScrollable"]:
        mode = "panel"
        stops = compute_scroll_stops(metrics["panelMax"], metrics["panelClient"])
    elif metrics["docMax"] > 24:
        mode = "window"
        stops = compute_scroll_stops(metrics["docMax"], metrics["winHeight"])
    else:
        mode = "none"
        stops = [0]

    frames: list[Path] = []
    for sub_idx, y in enumerate(stops):
        if mode == "panel":
            page.evaluate(
                "(pos) => { const p = document.getElementById('panel'); if (p) p.scrollTop = pos; }",
                y,
            )
            page.wait_for_timeout(140)
        elif mode == "window":
            page.evaluate("(pos) => window.scrollTo(0, pos)", y)
            page.wait_for_timeout(140)

        out_png = work_dir / f"scene_{scene_idx:03d}_p{sub_idx:02d}.png"
        page.screenshot(path=str(out_png), full_page=False)
        frames.append(out_png)

    return frames


def run_ffmpeg(args: list[str]) -> None:
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", *args]
    res = subprocess.run(cmd, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg failed with exit code {res.returncode}: {' '.join(cmd)}")


def encode_segment(
    png_path: Path,
    seg_path: Path,
    duration: float,
    width: int,
    height: int,
    fps: int,
    crf: int,
    fade_in: float,
    fade_out: float,
) -> None:
    filters = [f"scale={width}:{height}:flags=lanczos"]
    if fade_in > 0:
        filters.append(f"fade=t=in:st=0:d={fade_in:.3f}")
    if fade_out > 0:
        out_start = max(0.0, duration - fade_out)
        filters.append(f"fade=t=out:st={out_start:.3f}:d={fade_out:.3f}")

    run_ffmpeg(
        [
            "-y",
            "-loop",
            "1",
            "-framerate",
            str(fps),
            "-t",
            f"{duration:.3f}",
            "-i",
            str(png_path),
            "-vf",
            ",".join(filters),
            "-r",
            str(fps),
            "-video_track_timescale",
            "30000",
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            str(crf),
            "-pix_fmt",
            "yuv420p",
            str(seg_path),
        ]
    )


def render(fmt_name: str, out_dir: Path) -> None:
    config = load_json(BASE_DIR / "config.json")
    scenes: list[dict[str, Any]] = load_json(BASE_DIR / "scenes.json")

    formats = config["formats"]
    if fmt_name not in formats:
        raise SystemExit(f"Unknown format '{fmt_name}'. Available: {', '.join(formats)}")

    fmt = formats[fmt_name]
    width = int(fmt["width"])
    height = int(fmt["height"])
    css_text = build_css(fmt.get("css", ""))

    url = str(config["url"])
    default_seconds = float(config.get("default_seconds", 8))
    intro_seconds = float(config.get("intro_seconds", 10))
    fade_seconds = float(config.get("fade_seconds", 0.4))
    min_scroll_page_seconds = float(config.get("min_scroll_page_seconds", 4))
    fps = int(config.get("fps", 30))
    crf = int(config.get("crf", 18))
    dpr = float(config.get("device_scale_factor", 2))

    out_dir.mkdir(parents=True, exist_ok=True)
    work_dir = Path(tempfile.mkdtemp(prefix=f"render_{fmt_name}_"))

    try:
        clips: list[tuple[Path, float, float, float]] = []
        chapters: list[str] = []
        elapsed = 0.0

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(
                viewport={"width": width, "height": height},
                device_scale_factor=dpr,
                locale="ar-SA",
            )
            page = context.new_page()
            print(f"[{fmt_name}] Opening {url} ({width}x{height} @ {dpr}x)...", flush=True)
            page.goto(url, wait_until="networkidle")
            if css_text:
                page.add_style_tag(content=css_text)
            wait_settled(page, 1800)

            for idx, scene in enumerate(scenes):
                scene_id = str(scene["id"])
                title = str(scene["title"])
                print(f"[{fmt_name}] Scene {idx + 1}/{len(scenes)}: {scene_id} — {title}", flush=True)

                apply_scene(page, url, css_text, scene)
                frames = capture_scene_frames(page, work_dir, idx)

                if scene.get("seconds") is not None:
                    base_sec = float(scene["seconds"])
                elif scene_id == "intro":
                    base_sec = intro_seconds
                else:
                    base_sec = default_seconds

                scene_sec = max(base_sec, len(frames) * min_scroll_page_seconds)
                per_frame_sec = scene_sec / len(frames)

                chapters.append(f"{format_timestamp(elapsed)} {title}")
                elapsed += scene_sec

                for sub_idx, png_path in enumerate(frames):
                    is_first_sub = sub_idx == 0
                    is_last_sub = sub_idx == len(frames) - 1
                    f_in = min(fade_seconds if is_first_sub else fade_seconds * 0.45, per_frame_sec / 3.0)
                    f_out = min(fade_seconds if is_last_sub else fade_seconds * 0.45, per_frame_sec / 3.0)
                    clips.append((png_path, per_frame_sec, f_in, f_out))

            browser.close()

        print(f"[{fmt_name}] Encoding {len(clips)} clip(s) with ffmpeg...", flush=True)
        seg_paths: list[Path] = []
        for idx, (png_path, dur, f_in, f_out) in enumerate(clips):
            seg_path = work_dir / f"seg_{idx:04d}.mp4"
            encode_segment(png_path, seg_path, dur, width, height, fps, crf, f_in, f_out)
            seg_paths.append(seg_path)

        concat_file = work_dir / "concat.txt"
        concat_file.write_text(
            "\n".join(f"file '{seg.as_posix()}'" for seg in seg_paths) + "\n",
            encoding="utf-8",
        )

        out_mp4 = out_dir / f"{fmt_name}.mp4"
        run_ffmpeg(
            [
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_file),
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                str(out_mp4),
            ]
        )

        chapters_path = out_dir / "chapters.txt"
        chapters_path.write_text("\n".join(chapters) + "\n", encoding="utf-8")

        print(
            f"[{fmt_name}] Done! Video: {out_mp4} ({format_timestamp(elapsed)}), Chapters: {chapters_path}",
            flush=True,
        )
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Render tadabbur-alquran videos.")
    parser.add_argument("--format", required=True, choices=["youtube", "shorts"], help="Target video format")
    parser.add_argument("--out-dir", default=str(BASE_DIR / "out"), help="Output directory")
    args = parser.parse_args()
    render(args.format, Path(args.out_dir))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise
