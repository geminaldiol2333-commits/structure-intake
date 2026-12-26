# Structure boxes from page ink. Works the same on vector and raster pages.
#
# A page is rendered, every non-white pixel is ink (colour counts, pale panel
# shading does not), and ink closer than GAP_PT is one group. ChemDraw leaves
# about 1.6 pt between a bond end and its label, so a label joins its bond while
# a compound number or a caption, 5 pt or more away, stays a separate group.
# A group is kept when it is drawn like a structure: several straight strokes
# of bond length at hexagon angles. Text lines and arrows are not.

from __future__ import annotations

import math
import re

import cv2
import fitz
import numpy as np

SCALE = 4.0          # px per pt for the ink pass
GAP_PT = 3.0         # ink closer than this is one group
INK_LEVEL = 200      # a pixel is ink when its darkest channel is below this


LONG_RULE_PT = 40.0       # solid straight ink runs longer than this are frames, rules, brackets or arrow shafts
LONG_DASH_RULE_PT = 95.0  # long dashed panel dividers (bridged before opening)

_SUBLABEL_RE = re.compile(
    r"^(H[234]?|[+-]|[•·]|O|N|S|P|C|B|F|Cl|Br|I|R'?|Ar|X|"
    r"Me|Et|Pr|iPr|Bu|tBu|nBu|Ph|Bn|Bz|Ac|Ts|Ms|Tf|Boc|Cbz|Fmoc|"
    r"TBS|TIPS|TES|TMS|MOM|PMB|SEM|THP|OH|NH|NH2|SH|CO2H|CO2Me|CO2Et|OAc|OMe|OEt)$"
)


def render(page, scale=SCALE, clip=None):
    rect = fitz.Rect(clip) if clip else page.rect
    pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=rect, alpha=False)
    rgb = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, pix.n)[:, :, :3].copy()
    return rgb, rect


def ink_pixels(rgb):
    """Darkest channel below INK_LEVEL. Same mask as rgb.min(axis=2).

    The length-3 reduction in numpy takes about a fifth of a second on a
    full page at SCALE 4. Plane-wise cv2.min matches it and is much faster.
    """
    dark = cv2.min(rgb[:, :, 0], rgb[:, :, 1])
    cv2.min(dark, rgb[:, :, 2], dst=dark)
    return (dark < INK_LEVEL).astype(np.uint8)


def too_small(px, scale):
    """Size checks in looks_like_structure that do not need line segments."""
    x0, y0, x1, y1 = px
    wide = (x1 - x0) / scale
    tall = (y1 - y0) / scale
    if wide < 14 or tall < 12:
        return True
    return tall < 14 and wide / max(tall, 1e-6) > 4


def _extract_rules(mask, scale=SCALE):
    """Detect solid & dashed long rules/dividers/arrow shafts in an ink mask."""
    n_solid = max(8, int(LONG_RULE_PT * scale))
    bridge_solid = max(1, int(round(0.5 * scale)))
    horiz = cv2.dilate(mask, np.ones((1, bridge_solid), np.uint8))
    horiz = cv2.morphologyEx(horiz, cv2.MORPH_OPEN, np.ones((1, n_solid), np.uint8))
    vert = cv2.dilate(mask, np.ones((bridge_solid, 1), np.uint8))
    vert = cv2.morphologyEx(vert, cv2.MORPH_OPEN, np.ones((n_solid, 1), np.uint8))

    bridge_dash = max(1, int(round(3.0 * scale)))
    max_thick = max(2, int(round(1.8 * scale)) + 1)
    thick_v = cv2.dilate(cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((max_thick, 1), np.uint8)), np.ones((3, 3), np.uint8))
    thick_h = cv2.dilate(cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((1, max_thick), np.uint8)), np.ones((3, 3), np.uint8))
    h_dash = cv2.dilate(mask, np.ones((1, bridge_dash), np.uint8))
    h_dash = cv2.morphologyEx(h_dash, cv2.MORPH_OPEN, np.ones((1, n_solid), np.uint8)) & (1 - thick_v)
    v_dash = cv2.dilate(mask, np.ones((bridge_dash, 1), np.uint8))
    v_dash = cv2.morphologyEx(v_dash, cv2.MORPH_OPEN, np.ones((n_solid, 1), np.uint8)) & (1 - thick_h)

    n_long_dash = max(16, int(LONG_DASH_RULE_PT * scale))
    h_long_dash = cv2.morphologyEx(cv2.dilate(mask, np.ones((1, bridge_dash), np.uint8)), cv2.MORPH_OPEN, np.ones((1, n_long_dash), np.uint8)) & (1 - thick_v)
    v_long_dash = cv2.morphologyEx(cv2.dilate(mask, np.ones((bridge_dash, 1), np.uint8)), cv2.MORPH_OPEN, np.ones((n_long_dash, 1), np.uint8)) & (1 - thick_h)

    external_rules = cv2.dilate(horiz | vert | h_long_dash | v_long_dash, np.ones((3, 3), np.uint8)) & mask
    rules = cv2.dilate(horiz | vert | h_dash | v_dash, np.ones((3, 3), np.uint8))
    return rules, external_rules


def strip_bitmap_text_lines(mask, scale=SCALE):
    """Suppress horizontal prose/caption text lines on textless scanned pages & screenshots."""
    count, labels, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
    glyphs = []
    min_h = max(3, int(round(3.5 * scale)))
    max_h = max(8, int(round(12.5 * scale)))
    max_w = max(8, int(round(15.0 * scale)))
    for cid in range(1, count):
        x, y, bw, bh, area = stats[cid]
        if min_h <= bh <= max_h and 1 <= bw <= max_w and area >= max(4, int(round(1.5 * scale))):
            glyphs.append((x, y, x + bw, y + bh, cid, bw, bh))
    if len(glyphs) < 5:
        return mask, np.zeros_like(mask)

    # Cluster glyphs lying on the same horizontal text line
    glyphs.sort(key=lambda g: ((g[1] + g[3]) * 0.5, g[0]))
    gap_x = max(3.0, 4.8 * scale)
    used = [False] * len(glyphs)
    text_ids = set()
    for i, g in enumerate(glyphs):
        if used[i]:
            continue
        line = [i]
        used[i] = True
        cur_y = (g[1] + g[3]) * 0.5
        cur_h = g[6]
        # Scan nearby items on the same horizontal band
        row_cands = [i]
        for j in range(i + 1, len(glyphs)):
            if used[j]:
                continue
            og = glyphs[j]
            oy = (og[1] + og[3]) * 0.5
            if oy - cur_y > max(4.0, 4.5 * scale):
                break
            if abs(oy - cur_y) <= max(3.0, 0.45 * max(cur_h, og[6])):
                if 0.5 <= (og[6] / max(cur_h, 1)) <= 1.85:
                    row_cands.append(j)
        if len(row_cands) < 5:
            continue
        row_cands.sort(key=lambda idx: glyphs[idx][0])
        run = [row_cands[0]]
        for idx in row_cands[1:]:
            prev = glyphs[run[-1]]
            nxt = glyphs[idx]
            if nxt[0] - prev[2] <= gap_x:
                run.append(idx)
            else:
                if len(run) >= 6:
                    span_w = glyphs[run[-1]][2] - glyphs[run[0]][0]
                    med_h = sorted(glyphs[k][6] for k in run)[len(run) // 2]
                    if span_w / max(med_h, 1) >= 4.2:
                        for k in run:
                            used[k] = True
                            text_ids.add(glyphs[k][4])
                run = [idx]
        if len(run) >= 6:
            span_w = glyphs[run[-1]][2] - glyphs[run[0]][0]
            med_h = sorted(glyphs[k][6] for k in run)[len(run) // 2]
            if span_w / max(med_h, 1) >= 4.2:
                for k in run:
                    used[k] = True
                    text_ids.add(glyphs[k][4])

    if not text_ids:
        return mask, np.zeros_like(mask)
    dropped = np.isin(labels, list(text_ids)).astype(np.uint8) & mask
    cleaned = mask & (1 - dropped)
    return cleaned, dropped


def ink_mask_from_rgb(rgb, scale=SCALE, drop_rules=True, strip_text_lines=False):
    """Build clean ink mask and removed-ink mask directly from an RGB numpy image."""
    mask = ink_pixels(rgb)
    removed = np.zeros_like(mask)
    if strip_text_lines:
        mask, dropped_text = strip_bitmap_text_lines(mask, scale=scale)
        removed |= dropped_text
    if drop_rules:
        rules, external_rules = _extract_rules(mask, scale=scale)
        removed |= external_rules
        mask = mask & (1 - rules)
    return mask, removed


def page_ink(page, scale=SCALE, clip=None, drop_text=True, drop_rules=True, with_parts=False):
    """Ink mask with body text and long straight rules taken out.

    with_parts also returns the RGB render and the ink that was taken out, so a
    caller can tell what a frame touches and white it out of a crop.
    """
    rgb, rect = render(page, scale, clip)
    raw = ink_pixels(rgb)
    mask = raw.copy()
    dropped_text = np.zeros_like(mask)
    if drop_text:
        # Body text, captions and headers are real text in a born-digital PDF.
        # Atom labels inside a drawing are usually glyph outlines or part of an
        # embedded picture. A real-text word within 2.2 pt of ink that is not
        # text is a label of that drawing and stays; Pass 2 also keeps short
        # stacked chemical sub-labels (e.g. H above N in NH) within 2 pt of kept labels.
        boxes = []
        for x0, y0, x1, y1, word, *_ in page.get_text("words", clip=rect):
            a = max(int((x0 - rect.x0) * scale) - 1, 0)
            b = max(int((y0 - rect.y0) * scale) - 1, 0)
            c = max(int(math.ceil((x1 - rect.x0) * scale)) + 1, 0)
            d = max(int(math.ceil((y1 - rect.y0) * scale)) + 1, 0)
            boxes.append((a, b, c, d, word.strip()))
        text = np.zeros_like(mask)
        for a, b, c, d, _word in boxes:
            text[b:d, a:c] = 1
        drawing = mask & (1 - text)
        near = int(round(2.2 * scale))
        kept_text = np.zeros_like(mask)
        dropped = []
        for a, b, c, d, word in boxes:
            around = drawing[max(b - near, 0):d + near, max(a - near, 0):c + near]
            if around.any():
                kept_text[b:d, a:c] = mask[b:d, a:c]
            else:
                dropped.append((a, b, c, d, word))
        sub_near = int(round(2.0 * scale))
        for a, b, c, d, word in dropped:
            if word and _SUBLABEL_RE.match(word):
                around = kept_text[max(b - sub_near, 0):d + sub_near, max(a - sub_near, 0):c + sub_near]
                if around.any():
                    continue
            dropped_text[b:d, a:c] = mask[b:d, a:c]
            mask[b:d, a:c] = 0
    external_rules = np.zeros_like(mask)
    if drop_rules:
        rules, external_rules = _extract_rules(mask, scale=scale)
        mask = mask & (1 - rules)
    if with_parts:
        return mask, rect, rgb, (dropped_text | external_rules)
    return mask, rect


def ink_groups(mask, scale=SCALE, gap_pt=GAP_PT):
    k = max(1, int(round(gap_pt * scale)))
    joined = cv2.dilate(mask, np.ones((k, k), np.uint8))
    count, labels, stats, _ = cv2.connectedComponentsWithStats(joined, connectivity=8)
    groups = []
    for index in range(1, count):
        x, y, w, h, _ = stats[index]
        sub = (labels[y:y + h, x:x + w] == index) & (mask[y:y + h, x:x + w] > 0)
        ys, xs = np.nonzero(sub)
        if len(xs) < 8:
            continue
        groups.append({
            "id": index,
            "px": (x + int(xs.min()), y + int(ys.min()), x + int(xs.max()) + 1, y + int(ys.max()) + 1),
            "ink": int(len(xs)),
        })
    return groups, labels


_LSD = None


def strokes(mask_crop, scale=SCALE):
    """Straight segments as (length_pt, angle_deg in [0, 180))."""
    global _LSD
    if _LSD is None:
        _LSD = cv2.createLineSegmentDetector()
    image = np.where(mask_crop > 0, 0, 255).astype(np.uint8)
    found = _LSD.detect(image)[0]
    out = []
    if found is None:
        return out
    for x1, y1, x2, y2 in found.reshape(-1, 4):
        length = math.hypot(x2 - x1, y2 - y1) / scale
        angle = math.degrees(math.atan2(y2 - y1, x2 - x1)) % 180.0
        out.append((length, angle))
    return out


def group_features(mask, labels, group, scale=SCALE):
    x0, y0, x1, y1 = group["px"]
    crop = ((labels[y0:y1, x0:x1] == group["id"]) & (mask[y0:y1, x0:x1] > 0)).astype(np.uint8)
    segs = strokes(crop, scale)
    long_segs = [s for s in segs if s[0] >= 4.0]
    slanted = [s for s in long_segs if 15 <= s[1] <= 75 or 105 <= s[1] <= 165]
    horizontal = [s for s in long_segs if s[1] < 8 or s[1] > 172]
    w_pt, h_pt = (x1 - x0) / scale, (y1 - y0) / scale
    return {
        "w": w_pt, "h": h_pt,
        "density": group["ink"] / max((x1 - x0) * (y1 - y0), 1),
        "n_long": len(long_segs),
        "n_slant": len(slanted) / 2.0,   # LSD reports both edges of a stroke
        "n_horiz": len(horizontal) / 2.0,
        "max_len": max((s[0] for s in long_segs), default=0.0),
    }


def looks_like_structure(f):
    if f["w"] < 14 or f["h"] < 12:
        return False
    if f["h"] < 14 and f["w"] / max(f["h"], 1e-6) > 4:
        return False          # one line of text, or an arrow
    if f["n_slant"] < 4 or f["n_long"] < 10:
        return False          # a cross mark or a stray glyph
    if f["n_slant"] / max(f["n_long"], 1) < 0.15:
        return False          # a block of text: many strokes, few of them slanted
    min_area_ratio = 0.0058 if (f["n_slant"] >= 5.0 and f["density"] <= 0.16) else 0.007
    if f["n_long"] / max(f["w"] * f["h"], 1e-6) < min_area_ratio:
        return False          # a chart or a sketch: big, with few strokes for its area
    return f["density"] <= 0.3


def to_pt(px_box, rect, scale=SCALE):
    x0, y0, x1, y1 = px_box
    return [round(rect.x0 + x0 / scale, 2), round(rect.y0 + y0 / scale, 2),
            round(rect.x0 + x1 / scale, 2), round(rect.y0 + y1 / scale, 2)]


TOUCH_PT = 1.5     # removed ink this close to a structure is something touching it
TOUCH_MIN_PX = 24  # at SCALE 4, about 1.5 pt of a 1 pt stroke


def _extract_groups_items(rgb, mask, removed, rect, scale=SCALE, gap_pt=GAP_PT, pad_pt=2.0, pt_coords=True):
    """Shared group extraction + clean crop generation for PDF pages and standalone images."""
    groups, labels = ink_groups(mask, scale, gap_pt)
    height, width = mask.shape
    pad = max(2, int(round(pad_pt * scale)))
    reach = max(1, int(round(TOUCH_PT * scale)))
    touch_min = max(12, int(round(TOUCH_MIN_PX * (scale / SCALE))))
    out = []
    for group in groups:
        if too_small(group["px"], scale):
            continue
        f = group_features(mask, labels, group, scale)
        if not looks_like_structure(f):
            continue
        x0, y0, x1, y1 = group["px"]
        a, b = max(x0 - pad, 0), max(y0 - pad, 0)
        c, d = min(x1 + pad, width), min(y1 + pad, height)
        own = (labels[b:d, a:c] == group["id"]) & (mask[b:d, a:c] > 0)
        keep = cv2.dilate(own.astype(np.uint8), np.ones((3, 3), np.uint8)) > 0
        crop = rgb[b:d, a:c].copy()
        crop[~keep] = 255
        sides = []
        if removed is not None:
            near = cv2.dilate(own.astype(np.uint8), np.ones((2 * reach + 1, 2 * reach + 1), np.uint8)) > 0
            hit = near & (removed[b:d, a:c] > 0) & ~own
            if int(hit.sum()) >= touch_min:
                ys, xs = np.nonzero(hit)
                gx0, gy0, gx1, gy1 = x0 - a, y0 - b, x1 - a, y1 - b
                band = reach + 2
                for side, sel in (("left", xs <= gx0 + band), ("right", xs >= gx1 - band),
                                  ("top", ys <= gy0 + band), ("bottom", ys >= gy1 - band)):
                    if int(sel.sum()) >= touch_min // 2:
                        sides.append(side)
                if not sides:
                    sides = ["inside"]
        if pt_coords and rect is not None:
            box_out = to_pt((a, b, c, d), rect, scale)
            ink_out = to_pt(group["px"], rect, scale)
        else:
            box_out = [float(a), float(b), float(c), float(d)]
            ink_out = [float(x0), float(y0), float(x1), float(y1)]
        out.append({
            "box": box_out,
            "ink_box": ink_out,
            "crop": crop,
            "touch": sides,
            "features": f,
        })
    return reading_order(out)


def bitmap_page_structures_cv(page, rgb=None, rect=None, scale=SCALE, gap_pt=GAP_PT, pad_pt=2.0):
    """Pure-OpenCV fallback detector for scanned/textless PDF pages when MolDet ONNX is absent."""
    if rgb is None or rect is None:
        rgb, rect = render(page, scale)
        try:
            import detector
            rgb = detector.normalize_bitmap_rgb(rgb)
        except Exception:
            pass
    mask, removed = ink_mask_from_rgb(rgb, scale=scale, drop_rules=True, strip_text_lines=True)
    return _extract_groups_items(rgb, mask, removed, rect, scale=scale, gap_pt=gap_pt, pad_pt=pad_pt, pt_coords=True)


def bitmap_structures_from_rgb(rgb, px_per_pt=None, pad_px=8):
    """Pure-OpenCV multi-structure detector for standalone screenshots & bitmap images."""
    if rgb is None or rgb.size == 0:
        return []
    scale = float(px_per_pt) if px_per_pt else 2.5
    pad_pt = max(1.0, pad_px / max(scale, 0.5))
    mask, removed = ink_mask_from_rgb(rgb, scale=scale, drop_rules=True, strip_text_lines=True)
    items = _extract_groups_items(rgb, mask, removed, rect=None, scale=scale, gap_pt=GAP_PT, pad_pt=pad_pt, pt_coords=False)
    for it in items:
        it["touch"] = []  # Never auto-hold screenshot crops as pending
    return items


def page_structures(page, scale=SCALE, gap_pt=GAP_PT, pad_pt=2.0, mode="auto"):
    """Kept groups with a clean crop each.

    mode="ink": original ink-only pass (kept for reproducible gt.json baselines).
    mode="auto" / "hybrid": routes scanned/raster PDF pages through detector.py
    and refines vector/hybrid pages with MolDet-Doc when ONNX weights are present.
    """
    if mode in ("auto", "hybrid"):
        import detector
        page_info = detector.classify_pdf_page(page)
        if page_info["mode"] == "raster":
            return detector.detect_raster_pdf_page(page, scale=scale, pad_pt=pad_pt)
        mask, rect, rgb, removed = page_ink(page, scale, with_parts=True)
        items = _extract_groups_items(rgb, mask, removed, rect, scale=scale, gap_pt=gap_pt, pad_pt=pad_pt, pt_coords=True)
        return detector.refine_vector_page_structures(
            page, items, rgb, mask, removed, scale=scale, pad_pt=pad_pt, page_info=page_info,
        )

    mask, rect, rgb, removed = page_ink(page, scale, with_parts=True)
    return _extract_groups_items(rgb, mask, removed, rect, scale=scale, gap_pt=gap_pt, pad_pt=pad_pt, pt_coords=True)


def reading_order(items):
    """Rows top to bottom, left to right in a row. A box joins a row when its
    vertical centre falls inside the row's span."""
    rows = []
    for item in sorted(items, key=lambda it: it["box"][1]):
        centre = (item["box"][1] + item["box"][3]) / 2
        for row in rows:
            if row["top"] <= centre <= row["bottom"]:
                row["items"].append(item)
                row["bottom"] = max(row["bottom"], item["box"][3])
                break
        else:
            rows.append({"top": item["box"][1], "bottom": item["box"][3], "items": [item]})
    ordered = []
    for row in rows:
        ordered.extend(sorted(row["items"], key=lambda it: it["box"][0]))
    return ordered


def page_boxes(page, scale=SCALE, gap_pt=GAP_PT, with_features=False, mode="ink"):
    if mode in ("auto", "hybrid"):
        items = page_structures(page, scale=scale, gap_pt=gap_pt, pad_pt=0.0, mode=mode)
        if with_features:
            return [{"box": it["ink_box"], "features": it.get("features") or {}, "keep": True} for it in items]
        return [it["ink_box"] for it in items]
    mask, rect = page_ink(page, scale)
    groups, labels = ink_groups(mask, scale, gap_pt)
    boxes = []
    for group in groups:
        if not with_features and too_small(group["px"], scale):
            continue
        f = group_features(mask, labels, group, scale)
        keep = looks_like_structure(f)
        if with_features:
            boxes.append({"box": to_pt(group["px"], rect, scale), "features": f, "keep": keep})
        elif keep:
            boxes.append(to_pt(group["px"], rect, scale))
    return boxes

