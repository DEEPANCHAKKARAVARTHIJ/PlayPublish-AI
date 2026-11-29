"""Deterministic, bounded local image processing for Play Store creative assets."""
from __future__ import annotations

import hashlib
import io
import warnings
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

TEMPLATES = {
    "minimal-arcade": ((17, 28, 47), (53, 212, 173)),
    "colorful-casual": ((255, 183, 77), (119, 85, 232)),
    "educational": ((20, 115, 118), (255, 217, 102)),
    "neon-arcade": ((13, 15, 30), (0, 245, 212)),
    "puzzle": ((58, 44, 84), (246, 112, 150)),
    "clean-gameplay-showcase": ((242, 245, 249), (39, 114, 204)),
}


def safe_hex(value: str) -> tuple[int, int, int]:
    if len(value) != 7 or value[0] != "#":
        raise ValueError("Colors must use #RRGGBB format")
    try:
        return tuple(int(value[index:index + 2], 16) for index in (1, 3, 5))
    except ValueError as exc:
        raise ValueError("Colors must use #RRGGBB format") from exc


def load_image(data: bytes) -> Image.Image:
    if len(data) > 12 * 1024 * 1024:
        raise ValueError("Source image exceeds 12 MiB")
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        image = Image.open(io.BytesIO(data))
        if image.format not in {"PNG", "JPEG", "WEBP"}:
            raise ValueError("Only PNG, JPEG and WebP images are accepted")
        if image.width * image.height > 40_000_000:
            raise ValueError("Source image dimensions are too large")
        image.load()
        return ImageOps.exif_transpose(image).convert("RGBA")


def _font(size: int, font_path: str | None = None) -> ImageFont.ImageFont:
    # Font files are operator-configured; the application does not redistribute font assets.
    if font_path:
        path = Path(font_path)
        if path.suffix.lower() not in {".ttf", ".otf"} or not path.is_file() or path.stat().st_size > 20 * 1024 * 1024:
            raise ValueError("Configured font must be an existing bounded TTF or OTF file")
        return ImageFont.truetype(str(path), size=size)
    return ImageFont.load_default(size=size)


def _draw_text_block(draw: ImageDraw.ImageDraw, text: str, x: int, y: int,
                     font: ImageFont.ImageFont, max_width: int, max_lines: int,
                     color: tuple[int, ...]) -> None:
    lines: list[str] = []
    current = ""
    for word in text.split():
        candidate = f"{current} {word}".strip()
        if current and draw.textlength(candidate, font=font) > max_width:
            lines.append(current)
            current = word
        else:
            current = candidate
    if current:
        lines.append(current)
    if any(draw.textlength(line, font=font) > max_width for line in lines) or len(lines) > max_lines:
        raise ValueError("Text does not fit inside the safe content margins; shorten the title or caption")
    line_height = max(20, font.getbbox("Ay")[3] + 6)
    for index, line in enumerate(lines):
        draw.text((x, y + index * line_height), line, fill=color, font=font)


def create_asset(
    kind: str, template: str, title: str, caption: str = "", background: str | None = None,
    accent: str | None = None, source: Image.Image | None = None, device_frame: bool = False,
    font_scale: float = 1.0, font_path: str | None = None,
) -> Image.Image:
    if template not in TEMPLATES:
        raise ValueError("Unknown creative template")
    if not 0.5 <= font_scale <= 2.0:
        raise ValueError("Font scale must be between 0.5 and 2.0")
    bg_default, ac_default = TEMPLATES[template]
    bg = safe_hex(background) if background else bg_default
    ac = safe_hex(accent) if accent else ac_default
    if kind == "icon":
        size = (512, 512)
    elif kind == "feature-graphic":
        size = (1024, 500)
    elif kind in {"phone-screenshot", "tablet-screenshot", "marketing-screenshot"}:
        size = (1080, 1920) if kind != "tablet-screenshot" else (1600, 1200)
    else:
        raise ValueError("Unsupported asset kind")
    image = Image.new("RGBA", size, (*bg, 255))
    draw = ImageDraw.Draw(image)
    pad = max(24, min(size) // 16)
    draw.rounded_rectangle((pad, pad, size[0] - pad, size[1] - pad), radius=pad, fill=(*ac, 255))
    inset = max(16, pad // 2)
    if source:
        source = ImageOps.fit(source, (size[0] - 2 * pad, size[1] - 2 * pad))
        image.alpha_composite(source, (pad, pad))
        draw = ImageDraw.Draw(image)
        # A readable dark panel is intentionally added only to marketing graphics.
        if kind in {"feature-graphic", "marketing-screenshot"} and caption:
            panel_y = size[1] - max(150, size[1] // 4)
            draw.rectangle((pad, panel_y, size[0] - pad, size[1] - pad), fill=(0, 0, 0, 190))
            _draw_text_block(draw, caption[:100], pad + inset, panel_y + inset,
                             _font(max(20, int(min(size) // 22 * font_scale)), font_path), size[0] - 2 * (pad + inset), 6, "white")
    else:
        title_y = size[1] // 5 if size[1] <= 600 else size[1] // 3
        caption_y = int(size[1] * 0.62) if size[1] <= 600 else size[1] // 2
        _draw_text_block(draw, title[:80], pad + inset, title_y,
                         _font(max(20, int(min(size) // 12 * font_scale)), font_path), size[0] - 2 * (pad + inset), 6, "white")
        if caption:
            _draw_text_block(draw, caption[:100], pad + inset, caption_y,
                             _font(max(16, int(min(size) // 24 * font_scale)), font_path), size[0] - 2 * (pad + inset), 8, "white")
    if device_frame and kind in {"phone-screenshot", "tablet-screenshot", "marketing-screenshot"}:
        draw = ImageDraw.Draw(image)
        draw.rounded_rectangle((4, 4, size[0] - 5, size[1] - 5), radius=max(18, min(size) // 24),
                               outline=(18, 22, 30), width=max(8, min(size) // 48))
    return image if kind == "icon" else image.convert("RGB")


def encode_png(image: Image.Image) -> bytes:
    output = io.BytesIO()
    image.save(output, format="PNG", optimize=True)
    data = output.getvalue()
    if len(data) > 8 * 1024 * 1024:
        raise ValueError("Generated image exceeds the 8 MiB asset limit")
    return data


def checksum(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def verify_asset(data: bytes, kind: str) -> dict:
    with Image.open(io.BytesIO(data)) as source_image:
        source_mode = source_image.mode
    image = load_image(data)
    expected = {"icon": (512, 512), "feature-graphic": (1024, 500),
                "phone-screenshot": (1080, 1920), "marketing-screenshot": (1080, 1920),
                "tablet-screenshot": (1600, 1200), "actual-gameplay-capture": None}[kind]
    findings = []
    if expected is not None and image.size != expected:
        findings.append({"code": "dimensions", "severity": "error", "details": f"Expected {expected[0]}x{expected[1]}, got {image.width}x{image.height}"})
    if kind in {"feature-graphic", "phone-screenshot", "tablet-screenshot", "marketing-screenshot", "actual-gameplay-capture"} and source_mode not in {"RGB", "L"}:
        findings.append({"code": "transparency", "severity": "error", "details": "Play preview graphics must be 24-bit PNG or JPEG without alpha"})
    if kind == "icon" and source_mode != "RGBA":
        findings.append({"code": "icon-format", "severity": "error", "details": "Play app icons must be 32-bit PNG with alpha"})
    if len(data) > 1024 * 1024 and kind == "icon":
        findings.append({"code": "file-size", "severity": "error", "details": "Icon exceeds 1 MiB"})
    if kind in {"phone-screenshot", "marketing-screenshot", "tablet-screenshot", "actual-gameplay-capture"}:
        low, high = min(image.size), max(image.size)
        if low < 320 or high > 3840 or high > low * 2:
            findings.append({"code": "screenshot-dimensions", "severity": "error", "details": "Screenshots must be 320–3840 px per side and no side may exceed twice the other"})
    return {"valid": not findings, "format": "PNG", "width": image.width, "height": image.height,
            "bytes": len(data), "sha256": checksum(data), "findings": findings,
            "policy_status": "technical checks only; not Google Play policy approval"}
