# /// script
# dependencies = ["pillow>=11"]
# ///
"""Render and upload animated GIF profile cards for a featured item.

Composites frames from a video, GIF, or PNG sequence into the light/dark and
desktop/mobile card templates defined by `render_profile.py`, preserving the
exact Chrome-rendered borders, typography, and shadows.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import urllib.request
from fractions import Fraction
from pathlib import Path

from PIL import Image, ImageDraw, ImageOps

sys.path.insert(0, str(Path(__file__).resolve().parent))
import render_profile as rp

USER_AGENT = "fcakyon-profile/1.0 (+https://github.com/fcakyon/fcakyon)"
VARIANTS = ("desktop-light", "desktop-dark", "mobile-light", "mobile-dark")


def parse_fps(raw: str) -> float:
    """Parse a frame-rate flag accepting decimals or fractions like 25/3.

    Args:
        raw (str): Frame rate string.

    Returns:
        (float): Parsed positive frame rate.
    """
    value = float(Fraction(raw)) if "/" in raw else float(raw)
    if value <= 0:
        raise ValueError(f"Frame rate must be positive: {raw}")
    return value


def parse_crop(raw: str | None) -> tuple[int, int, int, int] | None:
    """Parse an optional x,y,w,h crop string into a PIL crop box.

    Args:
        raw (str | None): Crop rectangle as 'x,y,w,h'.

    Returns:
        (tuple[int, int, int, int] | None): PIL (left, top, right, bottom) box.
    """
    if not raw:
        return None
    parts = [int(part.strip()) for part in raw.split(",")]
    if len(parts) != 4 or parts[2] <= 0 or parts[3] <= 0:
        raise ValueError(f"Invalid --crop '{raw}' (expected x,y,w,h)")
    x, y, w, h = parts
    return (x, y, x + w, y + h)


def parse_position(raw: str) -> tuple[float, float]:
    """Parse centering fractions for cover/contain fitting.

    Args:
        raw (str): Position as 'cx,cy' in [0, 1].

    Returns:
        (tuple[float, float]): Normalized (cx, cy) centering coordinates.
    """
    parts = [float(part.strip()) for part in raw.split(",")]
    if len(parts) != 2 or not all(0.0 <= p <= 1.0 for p in parts):
        raise ValueError(f"Invalid --position '{raw}' (expected cx,cy in 0..1)")
    return (parts[0], parts[1])


def find_item(data: dict, section: str, name: str) -> dict:
    """Locate a featured entry in data[section] by name (case-insensitive).

    Args:
        data (dict): Loaded profile.json payload.
        section (str): Section key such as 'products'.
        name (str): Entry name to match.

    Returns:
        (dict): Matching item dictionary.
    """
    if section not in data or section not in rp.SECTIONS:
        raise ValueError(f"Unknown section '{section}'")
    needle = name.strip().lower()
    for item in data[section]:
        if item.get("name", "").strip().lower() == needle:
            return item
    raise ValueError(f"Item '{name}' not found in section '{section}'")


def load_source_frames(
    source: Path,
    source_fps: float,
    target_fps: float,
    max_frames: int | None,
    work_dir: Path,
) -> list[Path]:
    """Extract or sample PNG frames from a video, GIF, or frame directory.

    Args:
        source (Path): Path to .mp4/.gif file or directory of PNG frames.
        source_fps (float): Source rate when reading a directory of frames.
        target_fps (float): Desired GIF playback frame rate.
        max_frames (int | None): Optional cap on sampled frames.
        work_dir (Path): Scratch directory for extracted frames.

    Returns:
        (list[Path]): Ordered list of PNG frame paths.
    """
    if source.is_dir():
        frames = sorted(source.glob("*.png"))
        if not frames:
            raise FileNotFoundError(f"No PNG frames found in {source}")
        stride = max(1.0, source_fps / target_fps)
        sampled = []
        cursor = 0.0
        while round(cursor) < len(frames):
            sampled.append(frames[round(cursor)])
            cursor += stride
        frames = sampled
    else:
        extract_dir = work_dir / "source-frames"
        extract_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-i",
                str(source),
                "-vf",
                f"fps={target_fps:.6f}",
                str(extract_dir / "src_%04d.png"),
            ],
            check=True,
        )
        frames = sorted(extract_dir.glob("src_*.png"))
        if not frames:
            raise RuntimeError(f"ffmpeg extracted zero frames from {source}")

    if max_frames and len(frames) > max_frames:
        step = (len(frames) - 1) / max(1, max_frames - 1)
        frames = [frames[round(i * step)] for i in range(max_frames)]
    return frames


def build_media_mask(
    width: int, height: int, pad: int, media_height: int
) -> tuple[tuple[int, int, int, int], Image.Image]:
    """Build a 4x supersampled rounded-top mask matching .media inside .card.

    Args:
        width (int): Total card image width in pixels.
        height (int): Total card image height in pixels.
        pad (int): Body padding around the card.
        media_height (int): CSS --media-height including its 1px bottom border.

    Returns:
        (tuple[tuple[int, int, int, int], Image.Image]): Inner media box (x0, y0, x1, y1) and full-canvas anti-aliased
            alpha mask.
    """
    x0 = pad + 1
    y0 = pad + 1
    x1 = width - pad - 1
    y1 = pad + media_height
    scale = 4
    hi_mask = Image.new("L", (width * scale, height * scale), 0)
    draw = ImageDraw.Draw(hi_mask)
    draw.rounded_rectangle(
        (x0 * scale, y0 * scale, x1 * scale - 1, y1 * scale - 1),
        radius=12 * scale,
        fill=255,
        corners=(True, True, False, False),
    )
    mask = hi_mask.resize((width, height), Image.Resampling.LANCZOS)
    return (x0, y0, x1, y1), mask


def render_base_card(
    executable: str,
    section: str,
    item: dict,
    layout_name: str,
    theme: str,
    work_dir: Path,
) -> Path:
    """Render the static Chrome base PNG for one card layout and theme.

    Args:
        executable (str): Chrome executable path.
        section (str): Profile section key.
        item (dict): Card entry dictionary.
        layout_name (str): 'desktop' or 'mobile'.
        theme (str): 'light' or 'dark'.
        work_dir (Path): Temporary directory for intermediate HTML/PNG.

    Returns:
        (Path): Path to rendered base PNG screenshot.
    """
    config = rp.SECTIONS[section]
    layout = rp.LAYOUTS[layout_name]
    height = 2 * layout["padding"] + layout["media"] + layout["content"]
    values = {
        "theme": theme,
        "css": rp.CSS_PATH.read_text(),
        "width": str(layout["width"]),
        "height": str(height),
        "padding": str(layout["padding"]),
        "accent": config["accent"],
        "media_height": str(layout["media"]),
        "content_height": str(layout["content"]),
        "layout": layout_name,
        "card": rp.render_card(section, item),
    }
    page = rp.TEMPLATE_PATH.read_text()
    for key, value in values.items():
        page = page.replace(f"{{{{{key}}}}}", value)

    html_path = work_dir / f"base-{layout_name}-{theme}.html"
    html_path.write_text(page)
    rp.render_screenshot(executable, html_path, layout["width"], height)
    return html_path.with_suffix(".png")


def fit_media_frame(
    frame: Image.Image,
    target_size: tuple[int, int],
    fit: str,
    position: tuple[float, float],
    bg_color: tuple[int, int, int, int],
) -> Image.Image:
    """Resize and crop/contain one source frame into the card media area.

    Args:
        frame (Image.Image): Cropped RGBA source frame.
        target_size (tuple[int, int]): Inner media (width, height).
        fit (str): 'cover' or 'contain'.
        position (tuple[float, float]): Centering fraction (cx, cy).
        bg_color (tuple[int, int, int, int]): Background color for contain mode.

    Returns:
        (Image.Image): Fitted RGBA image of exact target_size.
    """
    if fit == "cover":
        return ImageOps.fit(frame, target_size, method=Image.Resampling.LANCZOS, centering=position)
    contained = ImageOps.contain(frame, target_size, method=Image.Resampling.LANCZOS)
    canvas = Image.new("RGBA", target_size, bg_color)
    offset = ((target_size[0] - contained.width) // 2, (target_size[1] - contained.height) // 2)
    canvas.paste(contained, offset, contained)
    return canvas


def encode_variant_gif(
    base_png: Path,
    frame_paths: list[Path],
    crop_box: tuple[int, int, int, int] | None,
    layout_name: str,
    fit: str,
    position: tuple[float, float],
    bg_color: tuple[int, int, int, int],
    fps: float,
    colors: int,
    output_gif: Path,
    work_dir: Path,
) -> dict:
    """Composite all frames into a base card PNG and encode an optimized GIF.

    Args:
        base_png (Path): Static Chrome card PNG.
        frame_paths (list[Path]): Sampled source frame PNG paths.
        crop_box (tuple[int, int, int, int] | None): Optional source crop.
        layout_name (str): 'desktop' or 'mobile'.
        fit (str): 'cover' or 'contain'.
        position (tuple[float, float]): Centering fraction (cx, cy).
        bg_color (tuple[int, int, int, int]): Background color for contain mode.
        fps (float): Output GIF frame rate.
        colors (int): Maximum GIF palette size.
        output_gif (Path): Destination GIF path.
        work_dir (Path): Temporary frame staging directory.

    Returns:
        (dict): Metadata summary for the generated GIF.
    """
    layout = rp.LAYOUTS[layout_name]
    width = layout["width"]
    height = 2 * layout["padding"] + layout["media"] + layout["content"]
    box, mask = build_media_mask(width, height, layout["padding"], layout["media"])
    media_size = (box[2] - box[0], box[3] - box[1])

    comp_dir = work_dir / output_gif.stem
    comp_dir.mkdir(parents=True, exist_ok=True)
    with Image.open(base_png) as base_img:
        base_rgba = base_img.convert("RGBA")

    for idx, src_path in enumerate(frame_paths):
        with Image.open(src_path) as raw:
            frame = raw.convert("RGBA")
            if crop_box:
                frame = frame.crop(crop_box)
            fitted = fit_media_frame(frame, media_size, fit, position, bg_color)
        overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        overlay.paste(fitted, (box[0], box[1]))
        composed = Image.composite(overlay, base_rgba, mask).convert("RGB")
        composed.save(comp_dir / f"card_{idx:04d}.png")

    output_gif.parent.mkdir(parents=True, exist_ok=True)
    vf = (
        f"split[s0][s1];"
        f"[s0]palettegen=max_colors={colors}:stats_mode=diff[p];"
        f"[s1][p]paletteuse=dither=bayer:bayer_scale=3:diff_mode=rectangle"
    )
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-framerate",
            f"{fps:.6f}",
            "-i",
            str(comp_dir / "card_%04d.png"),
            "-vf",
            vf,
            "-loop",
            "0",
            str(output_gif),
        ],
        check=True,
    )
    return {
        "path": str(output_gif),
        "width": width,
        "height": height,
        "frames": len(frame_paths),
        "bytes": output_gif.stat().st_size,
    }


def verify_url(url: str) -> None:
    """Confirm a published CDN asset responds HTTP 200.

    Args:
        url (str): Public CDN URL.
    """
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=30) as response:
        if response.status != 200:
            raise RuntimeError(f"Expected HTTP 200 for {url}, got {response.status}")


def main() -> None:
    """Parse arguments, build the four animated card GIFs, and update profile.json."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--section", default="products", help="Section key in data/profile.json")
    parser.add_argument("--name", required=True, help="Featured item name in data/profile.json")
    parser.add_argument("--source", required=True, help="Source .mp4, .gif, or PNG frame directory")
    parser.add_argument("--source-fps", type=float, default=24.0, help="FPS when --source is a PNG directory")
    parser.add_argument("--crop", default=None, help="Optional source crop x,y,w,h")
    parser.add_argument("--fit", choices=("cover", "contain"), default="cover", help="Media fit mode")
    parser.add_argument("--position", default="0.5,0.5", help="Centering cx,cy in 0..1")
    parser.add_argument("--fps", default="25/3", help="Output GIF frame rate")
    parser.add_argument("--max-frames", type=int, default=None, help="Cap sampled frame count")
    parser.add_argument("--colors", type=int, default=128, help="GIF palette size")
    parser.add_argument("--update-still", default=None, help="Local still image to upload into item['image']")
    parser.add_argument("--out-dir", default=None, help="Optional directory to keep generated GIF files")
    parser.add_argument(
        "--no-upload", action="store_true", help="Render locally without uploading or updating profile.json"
    )
    args = parser.parse_args()

    fps = parse_fps(args.fps)
    crop_box = parse_crop(args.crop)
    position = parse_position(args.position)
    source = Path(args.source).resolve()

    data = json.loads(rp.DATA_PATH.read_text())
    item = find_item(data, args.section, args.name)

    if args.update_still and not args.no_upload:
        still_url = rp.upload(Path(args.update_still).resolve())
        verify_url(still_url)
        item["image"] = still_url

    config = rp.SECTIONS[args.section]
    slug = rp.card_slug(item["name"])
    bg_color = (255, 255, 255, 255) if item.get("image_fit") == "zoom-out" else (238, 242, 247, 255)
    executable = rp.chrome_path()

    with tempfile.TemporaryDirectory(prefix="fcakyon-animated-card-") as tmp:
        work_dir = Path(tmp)
        frame_paths = load_source_frames(source, args.source_fps, fps, args.max_frames, work_dir)
        out_dir = Path(args.out_dir).resolve() if args.out_dir else work_dir / "gifs"
        out_dir.mkdir(parents=True, exist_ok=True)

        results = {}
        animated_urls = {}
        for variant in VARIANTS:
            layout_name, theme = variant.split("-")
            base_png = render_base_card(executable, args.section, item, layout_name, theme, work_dir)
            gif_path = out_dir / f"{config['output']}-{slug}-{variant}.gif"
            meta = encode_variant_gif(
                base_png,
                frame_paths,
                crop_box,
                layout_name,
                args.fit,
                position,
                bg_color,
                fps,
                args.colors,
                gif_path,
                work_dir,
            )
            if not args.no_upload:
                url = rp.upload(gif_path)
                verify_url(url)
                meta["url"] = url
                animated_urls[variant] = url
            results[variant] = meta

    if not args.no_upload:
        item["animated_cards"] = animated_urls
        rp.DATA_PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")

    print(json.dumps({"item": item["name"], "image": item.get("image"), "variants": results}, indent=2))


if __name__ == "__main__":
    main()
