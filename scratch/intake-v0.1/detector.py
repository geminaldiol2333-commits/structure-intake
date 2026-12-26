# -*- coding: utf-8 -*-
"""Hybrid bitmap / scanned-PDF / multi-structure image detector.

Combines optional UniParser/MolDetv2 YOLO11n ONNX weights (run on CPU via
onnxruntime with 0 MB GPU VRAM overhead and zero ultralytics dependency) with
adaptive scan-paper background whitening and ink-tight crop refinement.

Gracefully falls back to enhanced adaptive OpenCV detection whenever ONNX
weights are absent or MOLDET_DISABLE=1 is set.
"""
from __future__ import annotations

import math
import os
import threading

import cv2
import numpy as np
from PIL import Image


MOLDET_FILENAMES = {
    "doc": "moldet_v2_yolo11n_960_doc.onnx",
    "general": "moldet_v2_yolo11n_640_general.onnx",
}
MOLDET_ENV_VARS = {
    "doc": "MOLDET_DOC_ONNX",
    "general": "MOLDET_GENERAL_ONNX",
}
MOLDET_DEFAULT_IMGSZ = {
    "doc": 960,
    "general": 640,
}


def _moldet_disabled() -> bool:
    val = os.environ.get("MOLDET_DISABLE", "").strip().lower()
    return val in ("1", "true", "yes", "on")


def resolve_moldet_path(kind: str = "doc") -> str:
    """Resolve ONNX model path: env -> legacy D:\\AI_Tools\\models\\MolDetv2 -> %LOCALAPPDATA%."""
    if _moldet_disabled():
        return ""
    filename = MOLDET_FILENAMES.get(kind, MOLDET_FILENAMES["doc"])
    env_var = MOLDET_ENV_VARS.get(kind, "MOLDET_DOC_ONNX")
    env_path = os.environ.get(env_var, "").strip().strip('"')
    legacy = os.path.join(r"D:\AI_Tools\models\MolDetv2", filename)
    local = os.path.join(os.environ.get("LOCALAPPDATA", ""), "StructureIntake", "models", filename)
    for cand in (env_path, legacy, local):
        if cand and os.path.isfile(cand):
            return cand
    return ""


def _letterbox(img_rgb: np.ndarray, new_size: int, color=(114, 114, 114)):
    """Resize and pad RGB image to square (new_size, new_size), returning (img, scale, pad_x, pad_y)."""
    h, w = img_rgb.shape[:2]
    if h <= 0 or w <= 0:
        canvas = np.full((new_size, new_size, 3), color, dtype=np.uint8)
        return canvas, 1.0, 0.0, 0.0
    scale = min(new_size / float(w), new_size / float(h))
    nw = max(1, int(round(w * scale)))
    nh = max(1, int(round(h * scale)))
    interp = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_LINEAR
    resized = cv2.resize(img_rgb, (nw, nh), interpolation=interp)
    pad_x = (new_size - nw) / 2.0
    pad_y = (new_size - nh) / 2.0
    top = int(round(pad_y - 0.1))
    bottom = new_size - nh - top
    left = int(round(pad_x - 0.1))
    right = new_size - nw - left
    padded = cv2.copyMakeBorder(resized, top, bottom, left, right, cv2.BORDER_CONSTANT, value=color)
    return padded, scale, float(left), float(top)


def _box_iou(a, b) -> float:
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    if inter <= 0.0:
        return 0.0
    area_a = max(1e-6, (a[2] - a[0]) * (a[3] - a[1]))
    area_b = max(1e-6, (b[2] - b[0]) * (b[3] - b[1]))
    return inter / (area_a + area_b - inter)


def _box_cover(outer, inner) -> float:
    """Fraction of inner box covered by outer box."""
    ix = max(0.0, min(outer[2], inner[2]) - max(outer[0], inner[0]))
    iy = max(0.0, min(outer[3], inner[3]) - max(outer[1], inner[1]))
    area_in = max(1e-6, (inner[2] - inner[0]) * (inner[3] - inner[1]))
    return (ix * iy) / area_in


def _nms_and_dedup(dets: list[dict], iou_thres: float = 0.45) -> list[dict]:
    """Greedy class-agnostic NMS + nested-fragment cleanup."""
    if not dets:
        return []
    ordered = sorted(dets, key=lambda d: d["conf"], reverse=True)
    kept = []
    for cand in ordered:
        b = cand["box"]
        if (b[2] - b[0]) < 6 or (b[3] - b[1]) < 6:
            continue
        drop = False
        for prev in kept:
            if _box_iou(b, prev["box"]) >= iou_thres:
                drop = True
                break
            # Absorb tiny fragment strictly nested inside an already-accepted high-conf box
            if prev["conf"] >= 0.35 and _box_cover(prev["box"], b) >= 0.88:
                drop = True
                break
        if not drop:
            kept.append(cand)
    return kept


class MolDetEngine:
    """Lazy-loaded onnxruntime wrapper for MolDetv2 (doc + general).

    Defaults to CPUExecutionProvider (0 MB GPU VRAM, ~10-18 ms/page) unless
    MOLDET_DEVICE=cuda is explicitly requested.
    """

    def __init__(self):
        self._sessions = {}
        self._failed = set()
        self._lock = threading.Lock()

    def available(self, kind: str = "doc") -> bool:
        if kind in self._failed:
            return False
        path = resolve_moldet_path(kind)
        if not path:
            return False
        try:
            import onnxruntime  # noqa: F401
            return True
        except Exception:
            return False

    def _get_session(self, kind: str):
        if kind in self._sessions:
            return self._sessions[kind]
        if kind in self._failed:
            return None
        path = resolve_moldet_path(kind)
        if not path:
            return None
        with self._lock:
            if kind in self._sessions:
                return self._sessions[kind]
            if kind in self._failed:
                return None
            try:
                import onnxruntime as ort
                opts = ort.SessionOptions()
                opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
                n_threads = max(1, min(4, (os.cpu_count() or 4) // 2))
                opts.intra_op_num_threads = n_threads
                want_dev = os.environ.get("MOLDET_DEVICE", "cpu").strip().lower()
                avail = set(ort.get_available_providers())
                if want_dev == "cuda" and "CUDAExecutionProvider" in avail:
                    providers = ["CUDAExecutionProvider", "CPUExecutionProvider"]
                else:
                    providers = ["CPUExecutionProvider"]
                sess = ort.InferenceSession(path, sess_options=opts, providers=providers)
                self._sessions[kind] = sess
                return sess
            except Exception as exc:
                print(f"MolDet({kind}) load failed:", exc, flush=True)
                self._failed.add(kind)
                return None

    def predict_rgb(
        self,
        rgb: np.ndarray,
        kind: str = "doc",
        conf_thres: float = 0.30,
        iou_thres: float = 0.45,
    ) -> list[dict]:
        """Run MolDetv2 ONNX on an RGB uint8 numpy image. Returns list of {box, conf, cls}."""
        sess = self._get_session(kind)
        if sess is None or rgb is None or rgb.size == 0:
            return []
        inp = sess.get_inputs()[0]
        shape = inp.shape
        imgsz = MOLDET_DEFAULT_IMGSZ.get(kind, 640)
        if len(shape) >= 4 and isinstance(shape[2], int) and shape[2] > 0:
            imgsz = int(shape[2])

        h, w = rgb.shape[:2]
        padded, scale, pad_x, pad_y = _letterbox(rgb, imgsz)
        blob = np.ascontiguousarray(padded.transpose(2, 0, 1), dtype=np.float32) * (1.0 / 255.0)
        blob = blob[None, ...]

        with self._lock:
            outputs = sess.run(None, {inp.name: blob})
        if not outputs:
            return []
        out = np.asarray(outputs[0], dtype=np.float32)
        if out.ndim == 3:
            out = out[0]
        if out.ndim != 2 or out.size == 0:
            return []

        dets = []
        # Branch 1: End-to-end NMS export (K, 6) -> [x0, y0, x1, y1, conf, cls]
        if out.shape[1] == 6 and out.shape[0] <= 500:
            rows = out
            coord_scale = float(imgsz) if float(np.max(rows[:, :4])) <= 1.5 else 1.0
            for row in rows:
                conf = float(row[4])
                if conf < conf_thres:
                    continue
                x0 = (float(row[0]) * coord_scale - pad_x) / scale
                y0 = (float(row[1]) * coord_scale - pad_y) / scale
                x1 = (float(row[2]) * coord_scale - pad_x) / scale
                y1 = (float(row[3]) * coord_scale - pad_y) / scale
                dets.append({
                    "box": [
                        max(0.0, min(float(w), x0)),
                        max(0.0, min(float(h), y0)),
                        max(0.0, min(float(w), x1)),
                        max(0.0, min(float(h), y1)),
                    ],
                    "conf": round(conf, 4),
                    "cls": int(row[5]),
                })
            return _nms_and_dedup(dets, iou_thres=iou_thres)

        # Branch 2: Standard Ultralytics YOLO11 export (4 + C, N) -> transpose to (N, 4 + C)
        if out.shape[0] < out.shape[1]:
            preds = out.T
        else:
            preds = out
        if preds.shape[1] < 5:
            return []

        scores_mat = preds[:, 4:]
        cls_ids = np.argmax(scores_mat, axis=1)
        confs = scores_mat[np.arange(len(preds)), cls_ids]
        keep_idx = np.nonzero(confs >= conf_thres)[0]
        if len(keep_idx) == 0:
            return []

        kept_rows = preds[keep_idx]
        kept_confs = confs[keep_idx]
        kept_cls = cls_ids[keep_idx]
        coord_scale = float(imgsz) if float(np.max(kept_rows[:, :4])) <= 1.5 else 1.0

        for row, conf, cid in zip(kept_rows, kept_confs, kept_cls):
            cx = float(row[0]) * coord_scale
            cy = float(row[1]) * coord_scale
            bw = float(row[2]) * coord_scale
            bh = float(row[3]) * coord_scale
            x0 = (cx - bw * 0.5 - pad_x) / scale
            y0 = (cy - bh * 0.5 - pad_y) / scale
            x1 = (cx + bw * 0.5 - pad_x) / scale
            y1 = (cy + bh * 0.5 - pad_y) / scale
            dets.append({
                "box": [
                    max(0.0, min(float(w), x0)),
                    max(0.0, min(float(h), y0)),
                    max(0.0, min(float(w), x1)),
                    max(0.0, min(float(h), y1)),
                ],
                "conf": round(float(conf), 4),
                "cls": int(cid),
            })
        return _nms_and_dedup(dets, iou_thres=iou_thres)


MOLDET = MolDetEngine()


def normalize_bitmap_rgb(rgb: np.ndarray) -> np.ndarray:
    """Whiten gray/uneven scanned paper backgrounds while preserving colored ink."""
    if rgb is None or rgb.size == 0:
        return rgb
    h, w = rgb.shape[:2]
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    # Fast check: pure white born-digital renders need no background flattening
    p85 = float(np.percentile(gray, 85))
    p25 = float(np.percentile(gray, 25))
    if p85 >= 246.0 and p25 >= 235.0:
        return rgb

    # Downscale to estimate smooth illumination background cheaply
    ds = max(1.0, min(h, w) / 280.0)
    sh, sw = max(8, int(round(h / ds))), max(8, int(round(w / ds)))
    small = cv2.resize(rgb, (sw, sh), interpolation=cv2.INTER_AREA)
    k = max(9, int(round(min(sh, sw) * 0.06)) | 1)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))
    bg_small = cv2.morphologyEx(small, cv2.MORPH_CLOSE, kernel)
    bg_small = cv2.GaussianBlur(bg_small, (0, 0), sigmaX=max(3.0, k * 0.35))
    bg = cv2.resize(bg_small, (w, h), interpolation=cv2.INTER_LINEAR).astype(np.float32)

    norm = np.clip(rgb.astype(np.float32) * (255.0 / np.maximum(bg, 32.0)), 0.0, 255.0)
    # Push near-white scan grain cleanly to 255 without washing out colored lines
    cmin = norm.min(axis=2)
    cmax = norm.max(axis=2)
    grain = (cmin >= 225.0) & ((cmax - cmin) < 18.0)
    out = norm.astype(np.uint8)
    out[grain] = 255
    return out


def load_rgb_image(image_path: str) -> np.ndarray:
    """Open any Pillow-supported image onto a white RGB background."""
    with Image.open(image_path) as im:
        if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
            rgba = im.convert("RGBA")
            bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            rgb = Image.alpha_composite(bg, rgba).convert("RGB")
        else:
            rgb = im.convert("RGB")
        return np.asarray(rgb, dtype=np.uint8)


def classify_pdf_page(page) -> dict:
    """Classify a PyMuPDF page as raster (scanned/bitmap), hybrid (embedded bitmap figs), or vector."""
    words = page.get_text("words") or []
    drawings = page.get_drawings() or []
    page_area = max(1.0, float(page.rect.width) * float(page.rect.height))
    image_rects = []
    max_cov = 0.0
    try:
        seen = set()
        for info in page.get_images(full=True) or []:
            xref = info[0]
            if xref in seen:
                continue
            seen.add(xref)
            for rect in page.get_image_rects(xref) or []:
                clipped = rect & page.rect
                if clipped.is_empty:
                    continue
                cov = (clipped.width * clipped.height) / page_area
                if cov > max_cov:
                    max_cov = cov
                if cov >= 0.04:
                    image_rects.append([
                        round(float(clipped.x0), 2),
                        round(float(clipped.y0), 2),
                        round(float(clipped.x1), 2),
                        round(float(clipped.y1), 2),
                    ])
    except Exception:
        pass

    n_words = len(words)
    n_drawings = len(drawings)
    if n_words < 5 and (n_drawings < 12 or max_cov >= 0.40):
        mode = "raster"
    elif image_rects:
        mode = "hybrid"
    else:
        mode = "vector"
    return {
        "mode": mode,
        "n_words": n_words,
        "n_drawings": n_drawings,
        "max_img_cov": round(max_cov, 4),
        "image_rects": image_rects,
    }


def estimate_px_per_pt(rgb: np.ndarray, det_boxes=None) -> float:
    """Estimate effective pixels-per-PDF-point scale for arbitrary-resolution screenshots."""
    import boxes as inkboxes

    h, w = rgb.shape[:2]
    gray = rgb.min(axis=2)
    mask = (gray < inkboxes.INK_LEVEL).astype(np.uint8)

    # When structure boxes are known, sample bond strokes inside them so condition text does not skew scale
    if det_boxes:
        box_mask = np.zeros_like(mask)
        for b in det_boxes:
            x0 = max(0, int(math.floor(b[0])))
            y0 = max(0, int(math.floor(b[1])))
            x1 = min(w, int(math.ceil(b[2])))
            y1 = min(h, int(math.ceil(b[3])))
            if x1 > x0 and y1 > y0:
                box_mask[y0:y1, x0:x1] = 1
        sampled = mask & box_mask
        if int(sampled.sum()) >= 40:
            mask = sampled

    # Sample LSD stroke lengths on a reasonable resolution slice
    max_side = max(h, w)
    ds = 1.0
    if max_side > 1400:
        ds = 1400.0 / max_side
        sub = cv2.resize(mask, (max(1, int(w * ds)), max(1, int(h * ds))), interpolation=cv2.INTER_NEAREST)
    else:
        sub = mask
    segs = inkboxes.strokes(sub, scale=1.0)
    # Chemical bond strokes typically sit at ~10-18 pt (ACS1996 = 14.4 pt)
    slanted_px = sorted(s[0] / ds for s in segs if (15 <= s[1] <= 75 or 105 <= s[1] <= 165) and s[0] >= 5.0)
    if len(slanted_px) >= 8:
        # Use 70th percentile slanted segment length as ~14.0 pt bond length proxy
        bond_px = slanted_px[int(len(slanted_px) * 0.70)]
        est = bond_px / 14.0
        return float(max(1.2, min(9.5, est)))
    if det_boxes:
        med_h = sorted((b[3] - b[1]) for b in det_boxes)[len(det_boxes) // 2]
        return float(max(1.2, min(8.5, med_h / 65.0)))
    return float(max(1.5, min(4.5, max_side / 550.0)))


def _tighten_and_clean_crop(
    rgb: np.ndarray,
    mask: np.ndarray,
    removed: np.ndarray,
    box_px,
    scale: float,
    pad_px: int,
    touch_min_px: int = 24,
    touch_pt: float = 1.5,
):
    """Tighten a neural detection box to local ink and check external-ink touch."""
    h, w = rgb.shape[:2]
    x0 = max(0, int(math.floor(box_px[0])))
    y0 = max(0, int(math.floor(box_px[1])))
    x1 = min(w, int(math.ceil(box_px[2])))
    y1 = min(h, int(math.ceil(box_px[3])))
    if x1 - x0 < 8 or y1 - y0 < 8:
        return None

    sub_mask = mask[y0:y1, x0:x1]
    ys, xs = np.nonzero(sub_mask)
    if len(xs) < 12:
        # Fallback to raw darkness inside box (e.g. very faint or colored lines)
        raw_sub = (rgb[y0:y1, x0:x1].min(axis=2) < 215)
        ys, xs = np.nonzero(raw_sub)
        if len(xs) < 12:
            return None
        own_local = raw_sub
    else:
        own_local = sub_mask > 0

    ix0, iy0 = x0 + int(xs.min()), y0 + int(ys.min())
    ix1, iy1 = x0 + int(xs.max()) + 1, y0 + int(ys.max()) + 1
    a, b = max(0, ix0 - pad_px), max(0, iy0 - pad_px)
    c, d = min(w, ix1 + pad_px), min(h, iy1 + pad_px)

    # Keep only ink inside the detected box so neighbor molecules/arrows outside are whitened
    box_keep = np.zeros((d - b, c - a), dtype=np.uint8)
    oy0, ox0 = y0 - b, x0 - a
    oy1, ox1 = y1 - b, x1 - a
    box_keep[max(0, oy0):min(d - b, oy1), max(0, ox0):min(c - a, ox1)] = 1
    own = (mask[b:d, a:c] > 0) & (box_keep > 0)
    if not own.any():
        own = (rgb[b:d, a:c].min(axis=2) < 215) & (box_keep > 0)
    keep = cv2.dilate(own.astype(np.uint8), np.ones((3, 3), np.uint8)) > 0
    crop = rgb[b:d, a:c].copy()
    crop[~keep] = 255

    sides = []
    if removed is not None:
        reach = max(1, int(round(touch_pt * scale)))
        near = cv2.dilate(own.astype(np.uint8), np.ones((2 * reach + 1, 2 * reach + 1), np.uint8)) > 0
        hit = near & (removed[b:d, a:c] > 0) & ~own
        if int(hit.sum()) >= touch_min_px:
            hys, hxs = np.nonzero(hit)
            gx0, gy0, gx1, gy1 = ix0 - a, iy0 - b, ix1 - a, iy1 - b
            band = reach + 2
            for side, sel in (
                ("left", hxs <= gx0 + band),
                ("right", hxs >= gx1 - band),
                ("top", hys <= gy0 + band),
                ("bottom", hys >= gy1 - band),
            ):
                if int(sel.sum()) >= touch_min_px // 2:
                    sides.append(side)
            if not sides:
                sides = ["inside"]

    return {
        "px_box": (a, b, c, d),
        "ink_px_box": (ix0, iy0, ix1, iy1),
        "crop": crop,
        "touch": sides,
    }


def detect_raster_pdf_page(page, scale: float = 4.0, pad_pt: float = 2.0) -> list[dict]:
    """Detect structures on a pure-bitmap / scanned PDF page."""
    import boxes as inkboxes

    rgb_raw, rect = inkboxes.render(page, scale=scale)
    rgb = normalize_bitmap_rgb(rgb_raw)
    pad_px = max(2, int(round(pad_pt * scale)))

    if MOLDET.available("doc"):
        # Downscale to ~180 DPI for fast MolDet-Doc(960) inference, then refine crops at full `scale`
        det_scale = min(1.0, 2.5 / max(scale, 1e-6))
        if det_scale < 0.99:
            det_rgb = cv2.resize(
                rgb,
                (max(1, int(round(rgb.shape[1] * det_scale))), max(1, int(round(rgb.shape[0] * det_scale)))),
                interpolation=cv2.INTER_AREA,
            )
        else:
            det_rgb = rgb
            det_scale = 1.0
        dets = MOLDET.predict_rgb(det_rgb, kind="doc", conf_thres=0.30, iou_thres=0.45)
        if not dets:
            return []
        mask, removed = inkboxes.ink_mask_from_rgb(rgb, scale=scale, drop_rules=True, strip_text_lines=False)
        out = []
        for det in dets:
            b = [v / det_scale for v in det["box"]]
            cleaned = _tighten_and_clean_crop(rgb, mask, removed, b, scale=scale, pad_px=pad_px)
            if cleaned is None:
                continue
            out.append({
                "box": inkboxes.to_pt(cleaned["px_box"], rect, scale),
                "ink_box": inkboxes.to_pt(cleaned["ink_px_box"], rect, scale),
                "crop": cleaned["crop"],
                "touch": cleaned["touch"],
                "conf": det["conf"],
                "source": "moldet_raster",
            })
        return inkboxes.reading_order(out)

    # Pure OpenCV fallback when ONNX weights are absent
    return inkboxes.bitmap_page_structures_cv(page, rgb=rgb, rect=rect, scale=scale, pad_pt=pad_pt)


def refine_vector_page_structures(
    page,
    ink_items: list[dict],
    rgb: np.ndarray,
    mask: np.ndarray,
    removed: np.ndarray,
    scale: float = 4.0,
    pad_pt: float = 2.0,
    page_info: dict | None = None,
) -> list[dict]:
    """Use MolDet-Doc to prune 3D/logo false positives, split merged table boxes, and rescue embedded bitmaps."""
    import boxes as inkboxes

    if not MOLDET.available("doc"):
        return ink_items

    rect = page.rect
    page_mode = (page_info or {}).get("mode", "vector")
    # Fast skip on born-digital text-only pages with no ink candidates and no embedded raster figures
    if not ink_items and page_mode != "hybrid":
        return []

    det_scale = min(1.0, 2.5 / max(scale, 1e-6))
    if det_scale < 0.99:
        det_rgb = cv2.resize(
            rgb,
            (max(1, int(round(rgb.shape[1] * det_scale))), max(1, int(round(rgb.shape[0] * det_scale)))),
            interpolation=cv2.INTER_AREA,
        )
    else:
        det_rgb = rgb
        det_scale = 1.0

    # Permissive recall threshold so true vector molecules are never dropped by MolDet
    all_dets = MOLDET.predict_rgb(det_rgb, kind="doc", conf_thres=0.16, iou_thres=0.45)
    det_pt = []
    for det in all_dets:
        x0, y0, x1, y1 = (v / det_scale for v in det["box"])
        det_pt.append({
            "box": [rect.x0 + x0 / scale, rect.y0 + y0 / scale, rect.x0 + x1 / scale, rect.y0 + y1 / scale],
            "px": [x0, y0, x1, y1],
            "conf": det["conf"],
        })

    pad_px = max(2, int(round(pad_pt * scale)))
    refined = []

    for item in ink_items:
        ibox = item["box"]
        # 1. Check if one ink box merges >= 2 distinct high-conf MolDet molecules (e.g. reaction condition table)
        inside_dets = [
            d for d in det_pt
            if d["conf"] >= 0.38 and _box_cover(ibox, d["box"]) >= 0.65
        ]
        distinct_inner = []
        for d in sorted(inside_dets, key=lambda x: x["conf"], reverse=True):
            if all(_box_iou(d["box"], prev["box"]) < 0.12 for prev in distinct_inner):
                distinct_inner.append(d)

        if len(distinct_inner) >= 2:
            split_ok = []
            for d in distinct_inner:
                cleaned = _tighten_and_clean_crop(rgb, mask, removed, d["px"], scale=scale, pad_px=pad_px)
                if cleaned is not None:
                    split_ok.append({
                        "box": inkboxes.to_pt(cleaned["px_box"], rect, scale),
                        "ink_box": inkboxes.to_pt(cleaned["ink_px_box"], rect, scale),
                        "crop": cleaned["crop"],
                        "touch": cleaned["touch"],
                        "conf": d["conf"],
                        "source": "moldet_split",
                    })
            if len(split_ok) >= 2:
                refined.extend(split_ok)
                continue

        # 2. Prune non-structure false positives (3D ball-and-stick, journal logos, plots)
        has_support = any(
            _box_iou(ibox, d["box"]) >= 0.05 or _box_cover(d["box"], ibox) >= 0.18 or _box_cover(ibox, d["box"]) >= 0.18
            for d in det_pt
        )
        if not has_support:
            f = item.get("features") or {}
            # Keep only if stroke geometry is unmistakably a clean hexagonal chemical graph
            strong_chem = (
                f.get("n_slant", 0.0) >= 8.0
                and f.get("density", 1.0) <= 0.14
                and f.get("n_slant", 0.0) / max(f.get("n_long", 1), 1) >= 0.28
            )
            if not strong_chem:
                continue

        refined.append(item)

    # 3. On hybrid pages with embedded raster figures, rescue high-conf MolDet structures missed by ink pass
    if page_mode == "hybrid" and det_pt:
        img_rects = (page_info or {}).get("image_rects") or []
        for d in det_pt:
            if d["conf"] < 0.45:
                continue
            in_embedded = any(_box_cover(ir, d["box"]) >= 0.50 for ir in img_rects)
            if not in_embedded:
                continue
            already = any(
                _box_iou(r["box"], d["box"]) >= 0.25 or _box_cover(r["box"], d["box"]) >= 0.55
                for r in refined
            )
            if already:
                continue
            cleaned = _tighten_and_clean_crop(rgb, mask, removed, d["px"], scale=scale, pad_px=pad_px)
            if cleaned is not None:
                refined.append({
                    "box": inkboxes.to_pt(cleaned["px_box"], rect, scale),
                    "ink_box": inkboxes.to_pt(cleaned["ink_px_box"], rect, scale),
                    "crop": cleaned["crop"],
                    "touch": cleaned["touch"],
                    "conf": d["conf"],
                    "source": "moldet_rescue",
                })

    return inkboxes.reading_order(refined)


def detect_image_structures(image_path: str, pad_px: int = 8) -> dict:
    """Detect zero, one, or many chemical structures inside a bitmap image / screenshot."""
    import boxes as inkboxes

    rgb = load_rgb_image(image_path)
    h, w = rgb.shape[:2]
    if h < 16 or w < 16:
        return {"rejected": True, "reason": "图片太小，没有找到结构式。", "rgb": rgb, "norm_rgb": rgb, "scale_est": 2.0, "items": []}

    norm_rgb = normalize_bitmap_rgb(rgb)
    img_area = float(h * w)

    if MOLDET.available("general"):
        dets = MOLDET.predict_rgb(norm_rgb, kind="general", conf_thres=0.30, iou_thres=0.45)
        if not dets:
            # Retry once with 20% white margin for tightly-cropped single-molecule screenshots
            py = max(24, int(round(h * 0.20)))
            px = max(24, int(round(w * 0.20)))
            padded = cv2.copyMakeBorder(norm_rgb, py, py, px, px, cv2.BORDER_CONSTANT, value=(255, 255, 255))
            p_dets = MOLDET.predict_rgb(padded, kind="general", conf_thres=0.25, iou_thres=0.45)
            for d in p_dets:
                x0 = max(0.0, min(float(w), d["box"][0] - px))
                y0 = max(0.0, min(float(h), d["box"][1] - py))
                x1 = max(0.0, min(float(w), d["box"][2] - px))
                y1 = max(0.0, min(float(h), d["box"][3] - py))
                if (x1 - x0) >= 12 and (y1 - y0) >= 12:
                    dets.append({"box": [x0, y0, x1, y1], "conf": d["conf"], "cls": d["cls"]})

        if not dets:
            return {
                "rejected": True,
                "reason": "没有找到结构式。",
                "rgb": rgb,
                "norm_rgb": norm_rgb,
                "scale_est": estimate_px_per_pt(norm_rgb),
                "items": [],
            }

        scale_est = estimate_px_per_pt(norm_rgb, [d["box"] for d in dets])
        # Single tight molecule screenshot: preserve whole image so subtle terminal groups aren't clipped
        if len(dets) == 1:
            b = dets[0]["box"]
            cov = ((b[2] - b[0]) * (b[3] - b[1])) / max(img_area, 1.0)
            if cov >= 0.72:
                return {
                    "rejected": False,
                    "reason": "",
                    "rgb": rgb,
                    "norm_rgb": norm_rgb,
                    "scale_est": scale_est,
                    "items": [{
                        "box": [0.0, 0.0, float(w), float(h)],
                        "crop": rgb,
                        "touch": [],
                        "conf": dets[0]["conf"],
                        "full_image": True,
                    }],
                }

        # Multi-structure screenshot or single structure with wide margins/caption/arrows
        mask, removed = inkboxes.ink_mask_from_rgb(norm_rgb, scale=scale_est, drop_rules=True, strip_text_lines=False)
        items = []
        for det in dets:
            cleaned = _tighten_and_clean_crop(
                norm_rgb, mask, removed, det["box"], scale=scale_est, pad_px=pad_px,
                touch_min_px=max(16, int(round(6.0 * scale_est))),
            )
            if cleaned is None:
                # Fall back to direct padded crop if ink mask was too aggressive
                bx0 = max(0, int(math.floor(det["box"][0])) - pad_px)
                by0 = max(0, int(math.floor(det["box"][1])) - pad_px)
                bx1 = min(w, int(math.ceil(det["box"][2])) + pad_px)
                by1 = min(h, int(math.ceil(det["box"][3])) + pad_px)
                if bx1 - bx0 < 12 or by1 - by0 < 12:
                    continue
                items.append({
                    "box": [float(bx0), float(by0), float(bx1), float(by1)],
                    "crop": norm_rgb[by0:by1, bx0:bx1].copy(),
                    "touch": [],
                    "conf": det["conf"],
                    "full_image": False,
                })
            else:
                a, b, c, d_y = cleaned["px_box"]
                items.append({
                    "box": [float(a), float(b), float(c), float(d_y)],
                    "crop": cleaned["crop"],
                    "touch": [],  # On user screenshots, always recognize rather than holding as pending
                    "conf": det["conf"],
                    "full_image": False,
                })
        items = inkboxes.reading_order(items)
        if not items:
            return {
                "rejected": True,
                "reason": "没有找到结构式。",
                "rgb": rgb,
                "norm_rgb": norm_rgb,
                "scale_est": scale_est,
                "items": [],
            }
        return {
            "rejected": False,
            "reason": "",
            "rgb": rgb,
            "norm_rgb": norm_rgb,
            "scale_est": scale_est,
            "items": items,
        }

    # Fallback without ONNX weights: adaptive OpenCV ink-group + stroke geometry detector
    scale_est = estimate_px_per_pt(norm_rgb)
    items = inkboxes.bitmap_structures_from_rgb(norm_rgb, px_per_pt=scale_est, pad_px=pad_px)
    if items:
        if len(items) == 1:
            b = items[0]["box"]
            cov = ((b[2] - b[0]) * (b[3] - b[1])) / max(img_area, 1.0)
            if cov >= 0.72:
                items[0]["box"] = [0.0, 0.0, float(w), float(h)]
                items[0]["crop"] = rgb
                items[0]["full_image"] = True
        return {
            "rejected": False,
            "reason": "",
            "rgb": rgb,
            "norm_rgb": norm_rgb,
            "scale_est": scale_est,
            "items": items,
        }
    return {
        "rejected": True,
        "reason": "没有找到结构式。",
        "rgb": rgb,
        "norm_rgb": norm_rgb,
        "scale_est": scale_est,
        "items": [],
    }
