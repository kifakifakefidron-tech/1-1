"""Сравнение кадров интерьера, в том числе внутри коллажей."""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from itertools import groupby
from pathlib import Path
import re

import numpy as np
from PIL import Image, ImageOps

from . import config


_LOCAL = re.compile(r"/photos/(\d{1,10})/([a-f0-9]{16}\.(?:jpg|jpeg|png|webp))")
_SCALES = ((1, 1), (.85, 1), (.68, 1), (1, .85), (1, .68), (.86, .86), (.73, .89), (.89, .73))
_SIMILARITY = .92
_PHOTO_LIMIT = 12


@dataclass(frozen=True)
class Frame:
    photo: str
    box: tuple[int, int, int, int]
    samples: np.ndarray
    sketch: np.ndarray


def _gutter(region, axis):
    # Узкая полоса почти одного цвета отделяет кадры даже у коллажей с разной сеткой.
    span = region.shape[1 - axis]
    margin = max(32, round(span * .17))
    if span < 2 * margin:
        return None
    colors = np.median(region, axis=axis, keepdims=True)
    fraction = (np.max(np.abs(region - colors), axis=2) <= 12).mean(axis=axis)
    positions = np.flatnonzero(fraction >= .78)
    choices = []
    for _, run in groupby(enumerate(positions), key=lambda item: item[1] - item[0]):
        lines = [int(line) for _, line in run]
        start, end = lines[0], lines[-1] + 1
        if start < margin or end > span - margin or len(lines) > max(4, round(span * .035)):
            continue
        center = 1 - abs((start + end) / span - 1)
        choices.append((float(fraction[lines].mean()) + .12 * center, start, end))
    return max(choices, default=None)


def _boxes(image):
    pixels = np.asarray(image).astype(np.int16)
    whole = (0, 0, image.width, image.height)

    def split(box, axes, depth):
        if depth == 4:
            yield box
            return
        x, y, right, bottom = box
        region = pixels[y:bottom, x:right]
        for axis in axes:
            gutter = _gutter(region, axis)
            if gutter is None:
                continue
            _, start, end = gutter
            parts = ((x, y, x + start, bottom), (x + end, y, right, bottom)) if axis == 0 else (
                (x, y, right, y + start), (x, y + end, right, bottom))
            for part in parts:
                yield from split(part, axes, depth + 1)
            return
        yield box

    return tuple(dict.fromkeys((*split(whole, (0, 1), 0), *split(whole, (1, 0), 0))))[:18]


def _photo_content(frame):
    colors = np.asarray(frame.resize((40, 40), Image.Resampling.BILINEAR))
    luminance = np.asarray(frame.convert("L").resize((40, 40), Image.Resampling.BILINEAR))
    white = (colors.min(axis=2) >= 227).mean()
    return luminance.std() >= 11 and white < .68 and not (white > .44 and (luminance < 65).mean() > .02)


def _samples(frame):
    if not _photo_content(frame):
        return None
    gray = frame.convert("L")
    values = []
    for width, height in _SCALES:
        for dx in ((0,) if width == 1 else (0, .25, .5, .75, 1)):
            for dy in ((0,) if height == 1 else (0, .25, .5, .75, 1)):
                x, y = round((1 - width) * gray.width * dx), round((1 - height) * gray.height * dy)
                crop = gray.crop((x, y, x + round(width * gray.width), y + round(height * gray.height)))
                vector = np.asarray(crop.resize((24, 24), Image.Resampling.BILINEAR), dtype=np.float32).flatten()
                vector -= vector.mean()
                values.append(vector / max(1, np.linalg.norm(vector)))
    return np.stack(values)


@lru_cache(maxsize=64)
def _frames(path, modified, size):
    try:
        with Image.open(path) as source:
            if source.width * source.height > 30_000_000:
                return ()
            image = ImageOps.exif_transpose(source).convert("RGB")
        image.thumbnail((320, 320), Image.Resampling.LANCZOS)
        if min(image.size) < 28 or not _photo_content(image):
            return ()
        out = []
        for box in _boxes(image):
            x, y, right, bottom = box
            tile = image.crop((x + 2, y + 2, right - 2, bottom - 2))
            if min(tile.size) >= 28 and (samples := _samples(tile)) is not None:
                sketch = samples.reshape((-1, 8, 3, 8, 3)).mean(axis=(2, 4)).reshape((-1, 64))
                sketch /= np.maximum(np.linalg.norm(sketch, axis=1, keepdims=True), .001)
                out.append(Frame(path.name, box, samples.astype(np.float16), sketch))
        return tuple(out)
    except (OSError, ValueError, Image.DecompressionBombError):
        return ()


def frames(urls):
    out = []
    seen = set()
    for url in urls[:_PHOTO_LIMIT]:
        match = _LOCAL.fullmatch(url)
        if not match or match[2] in seen:
            continue
        seen.add(match[2])
        path = Path(config.PHOTOS_DIR) / match[1] / match[2]
        try:
            stat = path.stat()
        except OSError:
            continue
        out.extend(_frames(path, stat.st_mtime_ns, stat.st_size))
    return out


def _same_frame(a, b):
    if a.photo != b.photo:
        return float((a.samples[0] * b.samples[0]).sum()) >= .97
    x, y, right, bottom = a.box
    xx, yy, rr, bb = b.box
    overlap = max(0, min(right, rr) - max(x, xx)) * max(0, min(bottom, bb) - max(y, yy))
    return overlap > .25 * min((right - x) * (bottom - y), (rr - xx) * (bb - yy))


def shared_frames(left, right):
    """Число независимых совпавших кадров, до двух."""
    matches = []
    for a in left:
        for b in right:
            estimates = a.sketch @ b.sketch.T
            where = np.flatnonzero(estimates >= .90)
            if not len(where):
                continue
            if len(where) > 48:
                where = where[np.argpartition(estimates.flat[where], -48)[-48:]]
            rows, columns = np.unravel_index(where, estimates.shape)
            score = float((a.samples[rows].astype(np.float32) * b.samples[columns]).sum(axis=1).max())
            if score >= _SIMILARITY:
                matches.append((score, a, b))
    chosen = []
    for _, a, b in sorted(matches, key=lambda item: item[0], reverse=True):
        if any(_same_frame(a, x) or _same_frame(b, y) for x, y in chosen):
            continue
        chosen.append((a, b))
        if len(chosen) == 2:
            break
    return len(chosen)
