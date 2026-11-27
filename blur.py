"""Blur sensitive areas of a thumbnail.

pass 1  blur_image()   NudeNet only, fast. Used for the post channel image.
pass 2  blur_image2()  NudeNet + an anime-specific detector (dghs-imgutils), run on the whole image AND on overlapping tiles, boxes
                       merged. Used just before a main channel post. If nothing is found but an image classifier says the picture is
                       explicit (and pass 1 found nothing either), the fallback from .env applies (skip the image / blur it all).
"""
import os
import tempfile
import threading
import time

from PIL import Image, ImageDraw, ImageFilter

import config

_lock = threading.Lock()
_det = None
_down = {}   # model name -> time it failed: not retried for 10 minutes (its download retries take about a minute)


def _usable(name):
    return time.time() - _down.get(name, 0) > 600


def _detector():
    global _det
    if _det is None:
        from nudenet import NudeDetector  # loaded on first use; the model ships inside the package
        _det = NudeDetector()
    return _det


# ------------------------------------------------------------------ helpers
def _censor(im, box, pad):
    """Mosaic + soft oval over box=(x0, y0, x1, y1), in place. Tiny boxes (a nipple) get a minimum size so they are really hidden."""
    W, H = im.size
    x0, y0, x1, y1 = box
    px, py = (x1 - x0) * pad, (y1 - y0) * pad
    x0, y0, x1, y1 = x0 - px, y0 - py, x1 + px, y1 + py
    m = 0.06 * min(W, H)
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    if x1 - x0 < m:
        x0, x1 = cx - m / 2, cx + m / 2
    if y1 - y0 < m:
        y0, y1 = cy - m / 2, cy + m / 2
    x0, y0, x1, y1 = max(0, int(x0)), max(0, int(y0)), min(W, int(x1)), min(H, int(y1))
    if x1 - x0 < 4 or y1 - y0 < 4:
        return False
    region = im.crop((x0, y0, x1, y1))
    rw, rh = region.size
    cell = max(rw / 10, rh / 10, 0.012 * min(W, H))            # mosaic cell size, never tiny
    small = region.resize((max(2, int(rw / cell)), max(2, int(rh / cell))), Image.BILINEAR)
    soft = small.resize((rw, rh), Image.NEAREST).filter(ImageFilter.GaussianBlur(max(2, min(rw, rh) // 12)))
    mask = Image.new("L", (rw, rh), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, rw - 1, rh - 1), fill=255)
    mask = mask.filter(ImageFilter.GaussianBlur(max(2, min(rw, rh) // 10)))
    im.paste(soft, (x0, y0), mask)
    return True


def _ioa(a, b):
    ix, iy = max(0, min(a[2], b[2]) - max(a[0], b[0])), max(0, min(a[3], b[3]) - max(a[1], b[1]))
    return ix * iy / max(1, min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1])))


def _merge(boxes):
    """Overlapping boxes (from different detectors / tiles) become one."""
    boxes = [list(b) for b in boxes]
    changed = True
    while changed:
        changed = False
        for i in range(len(boxes)):
            for j in range(i + 1, len(boxes)):
                if _ioa(boxes[i], boxes[j]) >= 0.25:
                    a, b = boxes[i], boxes[j]
                    boxes[i] = [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]
                    del boxes[j]
                    changed = True
                    break
            if changed:
                break
    return boxes


# ------------------------------------------------------------------ pass 1
def blur_image(src, dst):
    """Writes a JPEG to dst with each detected area pixelated + softened. Returns how many areas were blurred."""
    with _lock:
        found = _detector().detect(src)
    im = Image.open(src).convert("RGB")
    n = 0
    for d in found:
        if d["class"] not in config.BLUR_LABELS or d["score"] < config.BLUR_CONF:
            continue
        x, y, w, h = d["box"]
        if _censor(im, (x, y, x + w, y + h), config.BLUR_PAD):
            n += 1
    im.save(dst, "JPEG", quality=92)
    return n


# ------------------------------------------------------------------ pass 2
def _variants(im):
    """The whole image, then (for a closer look) 4 overlapping tiles: each detector sees small details at a higher resolution."""
    W, H = im.size
    yield (0, 0), im
    if config.BLUR2_TILES and min(W, H) >= 240:
        tw, th = int(W * 0.6), int(H * 0.6)
        for ox in (0, W - tw):
            for oy in (0, H - th):
                yield (ox, oy), im.crop((ox, oy, ox + tw, oy + th))


def blur_image2(src, dst, prior=None):
    """Second pass. prior = how many areas pass 1 blurred in this image (None = unknown).
    Always writes dst. Returns {"n", "found": [(source, label, score)], "explicit", "verdict", "warn": [...]}.
    verdict: "ok" | "skip" (post without the image) | "full" (whole image blurred) | "unsure" (explicit, nothing found, fallback=none).
    Raises RuntimeError when no detector works at all."""
    res = {"n": 0, "found": [], "explicit": None, "verdict": "ok", "warn": []}
    im = Image.open(src).convert("RGB")
    boxes, nude_ok, anime_ok = [], True, _usable("anime")
    if not anime_ok:
        res["warn"].append("anime detector unavailable (failed recently, retrying later)")
    with _lock:
        for (ox, oy), part in _variants(im):
            if nude_ok:
                tmp = None
                try:
                    fd, tmp = tempfile.mkstemp(suffix=".jpg")
                    os.close(fd)
                    part.save(tmp, "JPEG", quality=95)
                    for d in _detector().detect(tmp):
                        if d["class"] in config.BLUR_LABELS and d["score"] >= config.BLUR2_NUDENET_CONF:
                            x, y, w, h = d["box"]
                            boxes.append((ox + x, oy + y, ox + x + w, oy + y + h))
                            res["found"].append(("NudeNet", d["class"], round(d["score"], 2)))
                except Exception as e:
                    nude_ok = False
                    res["warn"].append(f"NudeNet failed: {str(e)[:120]}")
                finally:
                    if tmp and os.path.exists(tmp):
                        os.remove(tmp)
            if anime_ok:
                try:
                    from imgutils.detect.censor import detect_censors
                    for (x0, y0, x1, y1), label, score in detect_censors(part, level=config.BLUR2_CENSOR_LEVEL,
                                                                         conf_threshold=config.BLUR2_CENSOR_CONF):
                        boxes.append((ox + x0, oy + y0, ox + x1, oy + y1))
                        res["found"].append(("anime", label, round(float(score), 2)))
                except Exception as e:
                    anime_ok = False
                    _down["anime"] = time.time()
                    res["warn"].append(f"anime detector unavailable (pip install dghs-imgutils, and internet for its first download): {str(e)[:120]}")
    if not nude_ok and not anime_ok:
        raise RuntimeError("no sensitive-area detector is working: " + "; ".join(res["warn"]))
    merged = _merge(boxes)
    for b in merged:
        _censor(im, b, config.BLUR_PAD)
    res["n"] = len(merged)

    # safety net: the picture looks explicit, but nothing was found here and pass 1 found nothing either
    if not merged and prior == 0 and _usable("explicit"):
        try:
            from imgutils.validate import nsfw_pred_score
            s = nsfw_pred_score(src)
            res["explicit"] = round(float(s.get("hentai", 0)) + float(s.get("porn", 0)), 2)
        except Exception as e:
            _down["explicit"] = time.time()
            res["warn"].append(f"explicit-image check unavailable: {str(e)[:100]}")
        if res["explicit"] is not None and res["explicit"] >= config.BLUR2_EXPLICIT:
            fb = config.BLUR2_FALLBACK
            if fb == "full":
                W, H = im.size
                im = im.resize((max(2, W // 24), max(2, H // 24)), Image.BILINEAR).resize((W, H), Image.NEAREST)
                im = im.filter(ImageFilter.GaussianBlur(max(4, min(W, H) // 40)))
                res["verdict"] = "full"
            elif fb == "skip":
                res["verdict"] = "skip"
            else:
                res["verdict"] = "unsure"
    im.save(dst, "JPEG", quality=92)
    return res
