# -*- coding: utf-8 -*-
"""Reaction scheme parsing, condition extraction, and native ChemDraw CDXML assembly.

Evolves structure-intake toward scheme-intake:
  1. Detect horizontal/vertical reaction arrows (-> and equilibrium) on both
     born-digital PDF pages and multi-structure screenshots/bitmap pages.
  2. Group detected frames into ReactionSteps (reactants, agents, products)
     and extract above/below arrow condition text (PDF text layer or Tesseract).
  3. Assemble an editable ACS1996 ChemDraw reaction scheme (<CDXML> with
     <scheme><step>, <arrow>, <t> conditions, and 2D-preserving <fragment>s)
     plus V2000 $RXN fallback and Reaction SMILES.
"""
from __future__ import annotations

import copy
import math
import os
import re
import shutil
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as xml_escape

import cv2
import numpy as np


TESS_DEFAULT = r"C:\Program Files\Tesseract-OCR\tesseract.exe"

_CDXML_HEADER = '''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE CDXML SYSTEM "https://static.chemistry.revvitycloud.com/cdxml/CDXML.dtd">
<CDXML
 CreationProgram="structure-intake 0.3.0"
 Name="Reaction Scheme"
 BoundingBox="{bx0:.2f} {by0:.2f} {bx1:.2f} {by1:.2f}"
 FractionalWidths="yes"
 InterpretChemically="yes"
 ShowAtomQuery="yes"
 ShowAtomStereo="no"
 ShowAtomEnhancedStereo="no"
 ShowAtomNumber="no"
 ShowBondQuery="yes"
 ShowBondRxn="yes"
 ShowBondStereo="no"
 ShowTerminalCarbonLabels="no"
 ShowNonTerminalCarbonLabels="no"
 HideImplicitHydrogens="no"
 LabelFont="3"
 LabelSize="10"
 LabelFace="96"
 CaptionFont="3"
 CaptionSize="10"
 HashSpacing="2.50"
 MarginWidth="1.60"
 LineWidth="0.60"
 BoldWidth="2.00"
 BondLength="14.40"
 BondSpacing="18"
 ChainAngle="120"
 LabelJustification="Auto"
 CaptionJustification="Center"
 color="0"
 bgcolor="1"
><colortable>
<color r="1" g="1" b="1"/>
<color r="0" g="0" b="0"/>
<color r="1" g="0" b="0"/>
<color r="1" g="1" b="0"/>
<color r="0" g="1" b="0"/>
<color r="0" g="1" b="1"/>
<color r="0" g="0" b="1"/>
<color r="1" g="0" b="1"/>
</colortable><fonttable>
<font id="3" charset="iso-8859-1" name="Arial"/>
</fonttable><page
 id="1"
 BoundingBox="0 0 {pw:.2f} {ph:.2f}"
 HeaderPosition="36"
 FooterPosition="36"
 HeightPages="1"
 WidthPages="1"
>'''


def _find_tesseract() -> str:
    env = os.environ.get("TESSERACT_CMD", "").strip().strip('"')
    for cand in (env, TESS_DEFAULT, shutil.which("tesseract") or ""):
        if cand and os.path.isfile(cand):
            return cand
    return ""


def _contiguous_span(mask: np.ndarray, cx: float, cy: float, nx: float, ny: float, max_half: int) -> tuple[int, int]:
    """Measure contiguous ink reach (+side, -side) away from (cx, cy) along normal (nx, ny)."""
    h, w = mask.shape[:2]
    ix, iy = int(round(cx)), int(round(cy))
    if not (0 <= ix < w and 0 <= iy < h):
        return 0, 0
    # Allow 1-px centering jitter onto shaft
    if mask[iy, ix] == 0:
        found = False
        for d in (1, -1):
            tx = int(round(cx + nx * d))
            ty = int(round(cy + ny * d))
            if 0 <= tx < w and 0 <= ty < h and mask[ty, tx] > 0:
                cx, cy = float(tx), float(ty)
                found = True
                break
        if not found:
            return 0, 0

    pos = 0
    for d in range(1, max_half + 1):
        px = int(round(cx + nx * d))
        py = int(round(cy + ny * d))
        if 0 <= px < w and 0 <= py < h and mask[py, px] > 0:
            pos = d
        else:
            break
    neg = 0
    for d in range(1, max_half + 1):
        px = int(round(cx - nx * d))
        py = int(round(cy - ny * d))
        if 0 <= px < w and 0 <= py < h and mask[py, px] > 0:
            neg = d
        else:
            break
    return pos, neg


def _endcap_barb_score(mask: np.ndarray, tip_xy, axis_unit, px_per_pt: float, shaft_thick: float) -> float:
    """Detect arrowhead flare via contiguous-from-centerline thickness profile behind tip.

    Works consistently from 2.0 px/pt PDF renders up to 8.3 px/pt 600 DPI ChemDraw PNGs
    while ignoring floating condition text above/below the arrow and flat table rules.
    """
    h, w = mask.shape[:2]
    ux, uy = axis_unit
    nx, ny = -uy, ux
    tx, ty = tip_xy

    # Reject T-junctions / continuous borders where ink keeps going past the tip
    beyond = 0
    for step_pt in (1.2, 2.4, 3.6):
        px = int(round(tx + ux * step_pt * px_per_pt))
        py = int(round(ty + uy * step_pt * px_per_pt))
        if 0 <= px < w and 0 <= py < h and mask[py, px] > 0:
            beyond += 1
    if beyond >= 2:
        return 0.0

    # Calibrate effective pt scale from measured shaft thickness so high-DPI screenshots never truncate arrowhead sampling
    eff_scale = max(px_per_pt, shaft_thick / 0.95)
    max_half = max(5, int(round(7.5 * eff_scale)))
    sample_pts = [0.6, 1.5, 2.5, 3.5, 4.5, 5.6, 6.8, 8.0, 9.6, 11.5, 13.0]
    spans = []
    pos_list = []
    neg_list = []
    for s_pt in sample_pts:
        cx = tx - ux * s_pt * eff_scale
        cy = ty - uy * s_pt * eff_scale
        p, n = _contiguous_span(mask, cx, cy, nx, ny, max_half)
        spans.append(1 + p + n if (p > 0 or n > 0) else 0)
        pos_list.append(p)
        neg_list.append(n)

    # Check peak barb thickness in the arrowhead zone (0.6..8.0 pt behind tip)
    head_zone = spans[:8]
    peak = max(head_zone) if head_zone else 0
    min_flare = max(shaft_thick + max(3.0, 1.4 * eff_scale), shaft_thick * 2.0)
    if peak < min_flare:
        return 0.0

    # Reject solid perpendicular walls/brackets that hit max_half ceiling across multiple slices
    if sum(1 for sp in head_zone if sp >= 2 * max_half) >= 2:
        return 0.0

    # Behind the arrowhead (9.6..13.0 pt), thickness should settle back near the thin shaft
    tail_after = min(spans[8:]) if len(spans) > 8 else shaft_thick
    if tail_after > max(shaft_thick + max(3.0, 1.4 * eff_scale), peak * 0.78):
        return 0.0

    # Count how many slices show genuine flare above shaft thickness
    flared = sum(1 for sp in head_zone if sp >= shaft_thick + max(2.0, 0.7 * eff_scale))
    if flared < 2:
        return 0.0

    both_sided = sum(
        1 for p, n in zip(pos_list[:8], neg_list[:8])
        if p >= max(2, int(round(0.6 * eff_scale))) and n >= max(2, int(round(0.6 * eff_scale)))
    )
    return float(peak - shaft_thick) + 1.5 * float(flared) + 1.5 * float(both_sided)


def detect_reaction_arrows(
    rgb: np.ndarray,
    struct_boxes_px: list[list[float]],
    px_per_pt: float = 4.0,
) -> list[dict]:
    """Detect horizontal and vertical reaction arrows (forward and equilibrium) in pixel space."""
    if rgb is None or rgb.size == 0 or len(struct_boxes_px) < 2:
        return []
    h, w = rgb.shape[:2]
    mask = (rgb.min(axis=2) < 200).astype(np.uint8)

    # Mask out interior of every detected structure box (inset by 1.5 pt so touching arrows survive)
    inset = max(2, int(round(1.5 * px_per_pt)))
    for b in struct_boxes_px:
        x0 = max(0, int(round(b[0])) + inset)
        y0 = max(0, int(round(b[1])) + inset)
        x1 = min(w, int(round(b[2])) - inset)
        y1 = min(h, int(round(b[3])) - inset)
        if x1 > x0 and y1 > y0:
            mask[y0:y1, x0:x1] = 0

    struct_sides = sorted(min(b[2] - b[0], b[3] - b[1]) for b in struct_boxes_px)
    med_side = struct_sides[len(struct_sides) // 2] if struct_sides else 0.0
    min_len_px = max(18, int(round(15.0 * px_per_pt)), int(round(0.22 * med_side)))
    max_len_px = max(int(round(240.0 * px_per_pt)), int(round(max(h, w) * 0.52)))
    max_thick_px = max(5, int(round(2.8 * px_per_pt)))

    raw_candidates = []

    # Horizontal shafts
    horiz = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((1, min_len_px), np.uint8))
    n_h, _, stats_h, _ = cv2.connectedComponentsWithStats(horiz, connectivity=8)
    for idx in range(1, n_h):
        x, y, bw, bh, _area = stats_h[idx]
        if bw < min_len_px or bw > max_len_px or bh > max_thick_px:
            continue
        ymid = y + bh * 0.5
        # Verify clean thin shaft in the middle third (rejects prose underlines / dense bars)
        mid_spans = [
            1 + sum(_contiguous_span(mask, x + bw * f, ymid, 0.0, 1.0, max_thick_px + 4))
            for f in (0.35, 0.50, 0.65)
        ]
        shaft_thick = float(sorted(mid_spans)[1])
        if shaft_thick > max_thick_px + 2 or (bw / max(shaft_thick, 1.0)) < 7.0:
            continue
        s_right = _endcap_barb_score(mask, (x + bw - 1, ymid), (1.0, 0.0), px_per_pt, shaft_thick)
        s_left = _endcap_barb_score(mask, (x, ymid), (-1.0, 0.0), px_per_pt, shaft_thick)
        if s_right < 4.5 and s_left < 4.5:
            continue
        raw_candidates.append({
            "orient": "h",
            "x0": float(x), "y0": float(y), "x1": float(x + bw), "y1": float(y + bh),
            "ymid": float(ymid), "xmid": float(x + bw * 0.5),
            "s_pos": s_right, "s_neg": s_left,
        })

    # Vertical shafts
    vert = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((min_len_px, 1), np.uint8))
    n_v, _, stats_v, _ = cv2.connectedComponentsWithStats(vert, connectivity=8)
    for idx in range(1, n_v):
        x, y, bw, bh, _area = stats_v[idx]
        if bh < min_len_px or bh > max_len_px or bw > max_thick_px:
            continue
        xmid = x + bw * 0.5
        mid_spans = [
            1 + sum(_contiguous_span(mask, xmid, y + bh * f, 1.0, 0.0, max_thick_px + 4))
            for f in (0.35, 0.50, 0.65)
        ]
        shaft_thick = float(sorted(mid_spans)[1])
        if shaft_thick > max_thick_px + 2 or (bh / max(shaft_thick, 1.0)) < 7.0:
            continue
        s_down = _endcap_barb_score(mask, (xmid, y + bh - 1), (0.0, 1.0), px_per_pt, shaft_thick)
        s_up = _endcap_barb_score(mask, (xmid, y), (0.0, -1.0), px_per_pt, shaft_thick)
        if s_down < 4.5 and s_up < 4.5:
            continue
        raw_candidates.append({
            "orient": "v",
            "x0": float(x), "y0": float(y), "x1": float(x + bw), "y1": float(y + bh),
            "ymid": float(y + bh * 0.5), "xmid": float(xmid),
            "s_pos": s_down, "s_neg": s_up,
        })

    # Merge closely parallel double shafts (equilibrium arrows <=>) and deduplicate
    used = set()
    arrows = []
    eq_gap = max(3.0, 6.0 * px_per_pt)
    for i, c in enumerate(raw_candidates):
        if i in used:
            continue
        partner = None
        for j in range(i + 1, len(raw_candidates)):
            if j in used or raw_candidates[j]["orient"] != c["orient"]:
                continue
            o = raw_candidates[j]
            if c["orient"] == "h":
                ov = min(c["x1"], o["x1"]) - max(c["x0"], o["x0"])
                span = max(c["x1"] - c["x0"], o["x1"] - o["x0"], 1.0)
                if abs(c["ymid"] - o["ymid"]) <= eq_gap and ov / span >= 0.65:
                    partner = j
                    break
            else:
                ov = min(c["y1"], o["y1"]) - max(c["y0"], o["y0"])
                span = max(c["y1"] - c["y0"], o["y1"] - o["y0"], 1.0)
                if abs(c["xmid"] - o["xmid"]) <= eq_gap and ov / span >= 0.65:
                    partner = j
                    break

        used.add(i)
        pad_b = max(3.0, 3.5 * px_per_pt)
        if partner is not None:
            used.add(partner)
            o = raw_candidates[partner]
            x0, y0 = min(c["x0"], o["x0"]), min(c["y0"], o["y0"])
            x1, y1 = max(c["x1"], o["x1"]), max(c["y1"], o["y1"])
            kind = "equilibrium"
            if c["orient"] == "h":
                ym = (y0 + y1) * 0.5
                arrows.append({
                    "kind": kind, "dir": "right",
                    "tail": [x0, ym], "head": [x1, ym],
                    "box": [x0, max(0.0, y0 - pad_b), x1, min(float(h), y1 + pad_b)],
                })
            else:
                xm = (x0 + x1) * 0.5
                arrows.append({
                    "kind": kind, "dir": "down",
                    "tail": [xm, y0], "head": [xm, y1],
                    "box": [max(0.0, x0 - pad_b), y0, min(float(w), x1 + pad_b), y1],
                })
            continue

        if c["orient"] == "h":
            if c["s_pos"] >= c["s_neg"]:
                arrows.append({
                    "kind": "forward", "dir": "right",
                    "tail": [c["x0"], c["ymid"]], "head": [c["x1"], c["ymid"]],
                    "box": [c["x0"], max(0.0, c["y0"] - pad_b), c["x1"], min(float(h), c["y1"] + pad_b)],
                })
            else:
                arrows.append({
                    "kind": "forward", "dir": "left",
                    "tail": [c["x1"], c["ymid"]], "head": [c["x0"], c["ymid"]],
                    "box": [c["x0"], max(0.0, c["y0"] - pad_b), c["x1"], min(float(h), c["y1"] + pad_b)],
                })
        else:
            if c["s_pos"] >= c["s_neg"]:
                arrows.append({
                    "kind": "forward", "dir": "down",
                    "tail": [c["xmid"], c["y0"]], "head": [c["xmid"], c["y1"]],
                    "box": [max(0.0, c["x0"] - pad_b), c["y0"], min(float(w), c["x1"] + pad_b), c["y1"]],
                })
            else:
                arrows.append({
                    "kind": "forward", "dir": "up",
                    "tail": [c["xmid"], c["y1"]], "head": [c["xmid"], c["y0"]],
                    "box": [max(0.0, c["x0"] - pad_b), c["y0"], min(float(w), c["x1"] + pad_b), c["y1"]],
                })

    arrows.sort(key=lambda a: (round(a["box"][1] / max(10.0, 12.0 * px_per_pt)), a["box"][0]))
    return arrows


def _clean_condition_text(text: str) -> str:
    if not text:
        return ""
    lines = []
    for raw in text.splitlines():
        s = " ".join(raw.split()).strip()
        if not s:
            continue
        # Drop isolated noise punctuation
        if len(s) == 1 and s in "|_~`^.,;:-":
            continue
        lines.append(s)
    return "\n".join(lines)


def _extract_zone_text(
    rgb: np.ndarray,
    zone_px,
    exclude_boxes_px: list[list[float]],
    px_per_pt: float,
    fitz_page=None,
    page_rect=None,
) -> str:
    """Extract condition text from a zone using PDF text layer first, Tesseract fallback on bitmaps."""
    h, w = rgb.shape[:2]
    x0 = max(0, int(math.floor(zone_px[0])))
    y0 = max(0, int(math.floor(zone_px[1])))
    x1 = min(w, int(math.ceil(zone_px[2])))
    y1 = min(h, int(math.ceil(zone_px[3])))
    if x1 - x0 < 8 or y1 - y0 < 6:
        return ""

    # 1. Native PDF text layer (exact, zero OCR errors)
    if fitz_page is not None and page_rect is not None:
        import fitz
        clip = fitz.Rect(
            page_rect.x0 + x0 / px_per_pt,
            page_rect.y0 + y0 / px_per_pt,
            page_rect.x0 + x1 / px_per_pt,
            page_rect.y0 + y1 / px_per_pt,
        )
        words = fitz_page.get_text("words", clip=clip) or []
        kept_words = []
        for wx0, wy0, wx1, wy1, word, *_ in words:
            wpx = [
                (wx0 - page_rect.x0) * px_per_pt,
                (wy0 - page_rect.y0) * px_per_pt,
                (wx1 - page_rect.x0) * px_per_pt,
                (wy1 - page_rect.y0) * px_per_pt,
            ]
            # Skip words lying inside a structure box
            wcx, wcy = (wpx[0] + wpx[2]) * 0.5, (wpx[1] + wpx[3]) * 0.5
            if any(b[0] <= wcx <= b[2] and b[1] <= wcy <= b[3] for b in exclude_boxes_px):
                continue
            kept_words.append((wy0, wx0, word))
        if kept_words:
            kept_words.sort(key=lambda item: (round(item[0] / 4.0), item[1]))
            lines = []
            cur_y = None
            cur_line = []
            for wy, _wx, word in kept_words:
                if cur_y is None or abs(wy - cur_y) <= 5.0:
                    cur_line.append(word)
                    cur_y = wy if cur_y is None else (cur_y + wy) * 0.5
                else:
                    lines.append(" ".join(cur_line))
                    cur_line = [word]
                    cur_y = wy
            if cur_line:
                lines.append(" ".join(cur_line))
            return _clean_condition_text("\n".join(lines))

    # 2. Bitmap / screenshot Tesseract fallback when condition ink exists
    crop = rgb[y0:y1, x0:x1].copy()
    for b in exclude_boxes_px:
        bx0 = max(0, int(math.floor(b[0])) - x0)
        by0 = max(0, int(math.floor(b[1])) - y0)
        bx1 = min(crop.shape[1], int(math.ceil(b[2])) - x0)
        by1 = min(crop.shape[0], int(math.ceil(b[3])) - y0)
        if bx1 > bx0 and by1 > by0:
            crop[by0:by1, bx0:bx1] = 255
    dark = int((crop.min(axis=2) < 190).sum())
    if dark < max(12, int(round(3.0 * px_per_pt))):
        return ""

    tess = _find_tesseract()
    if not tess:
        return ""
    try:
        import pytesseract
        pytesseract.pytesseract.tesseract_cmd = tess
        ch, cw = crop.shape[:2]
        if ch < 56:
            scale_up = min(4.0, 64.0 / max(ch, 1))
            crop = cv2.resize(crop, (max(1, int(round(cw * scale_up))), max(1, int(round(ch * scale_up)))), interpolation=cv2.INTER_CUBIC)
        crop = cv2.copyMakeBorder(crop, 10, 10, 10, 10, cv2.BORDER_CONSTANT, value=(255, 255, 255))
        txt = pytesseract.image_to_string(crop, config="--psm 6")
        return _clean_condition_text(txt)
    except Exception:
        return ""


def _active_candidate_of(structure: dict) -> dict:
    if not structure:
        return {}
    cands = structure.get("candidates") or []
    sel = int(structure.get("selected_candidate") or 0)
    if 0 <= sel < len(cands):
        return cands[sel]
    return structure


def compute_reaction_smiles(page_view: dict, rxn: dict) -> str:
    """Compute 'reactants>agents>products' Reaction SMILES from active candidates."""
    frames = page_view.get("frames") or []
    structures = page_view.get("structures") or []

    def gather(indices):
        out = []
        for fidx in indices or []:
            if 0 <= fidx < len(frames):
                sidx = frames[fidx].get("structure")
                if sidx is not None and 0 <= sidx < len(structures):
                    cand = _active_candidate_of(structures[sidx])
                    smi = (cand.get("smiles") or "").strip()
                    if smi:
                        out.append(smi)
        return ".".join(out)

    r = gather(rxn.get("reactants"))
    a = gather(rxn.get("agents"))
    p = gather(rxn.get("products"))
    if not r and not p:
        return ""
    return f"{r}>{a}>{p}"


def build_page_reactions(
    frames: list[dict],
    structures: list[dict],
    rgb: np.ndarray,
    px_per_pt: float,
    preview_scale_x: float,
    preview_scale_y: float,
    fitz_page=None,
    page_rect=None,
) -> list[dict]:
    """Detect arrows on a page/screenshot and group frames into structured ReactionSteps."""
    if len(frames) < 2 or rgb is None or rgb.size == 0:
        return []
    h, w = rgb.shape[:2]

    # Map frame preview boxes into `rgb` pixel coordinates
    # preview_scale_x = preview_w / rgb_w
    inv_sx = 1.0 / max(preview_scale_x, 1e-6)
    inv_sy = 1.0 / max(preview_scale_y, 1e-6)
    boxes_rgb = [
        [f["box"][0] * inv_sx, f["box"][1] * inv_sy, f["box"][2] * inv_sx, f["box"][3] * inv_sy]
        for f in frames
    ]

    arrows = detect_reaction_arrows(rgb, boxes_rgb, px_per_pt=px_per_pt)
    if not arrows:
        return []

    areas = sorted((b[2] - b[0]) * (b[3] - b[1]) for b in boxes_rgb)
    med_area = areas[len(areas) // 2]
    heights = sorted((b[3] - b[1]) for b in boxes_rgb)
    med_h = heights[len(heights) // 2]
    widths = sorted((b[2] - b[0]) for b in boxes_rgb)
    med_w = widths[len(widths) // 2]

    h_arrows = [a for a in arrows if a["dir"] in ("right", "left")]
    reactions = []

    for arrow in arrows:
        ax0, ay0, ax1, ay1 = arrow["box"]
        ax_mid = (ax0 + ax1) * 0.5
        ay_mid = (ay0 + ay1) * 0.5
        reactants = []
        agents = []
        products = []

        if arrow["dir"] in ("right", "left"):
            row_tol = max(med_h * 0.85, 28.0 * px_per_pt)
            # Find neighboring arrows on the same row to bound multi-step chains A -> B -> C
            prev_arrow_x = 0.0
            next_arrow_x = float(w)
            for other in h_arrows:
                if other is arrow:
                    continue
                oy_mid = (other["box"][1] + other["box"][3]) * 0.5
                if abs(oy_mid - ay_mid) <= row_tol:
                    if other["box"][2] <= ax0 + 4.0:
                        prev_arrow_x = max(prev_arrow_x, other["box"][2])
                    elif other["box"][0] >= ax1 - 4.0:
                        next_arrow_x = min(next_arrow_x, other["box"][0])

            left_side = []
            right_side = []
            for idx, b in enumerate(boxes_rgb):
                bcx = (b[0] + b[2]) * 0.5
                bcy = (b[1] + b[3]) * 0.5
                b_area = (b[2] - b[0]) * (b[3] - b[1])

                # Small structure directly above or below arrow -> agent/catalyst
                x_pad = 10.0 * px_per_pt
                if (ax0 - x_pad) <= bcx <= (ax1 + x_pad) and b_area < med_area * 0.68:
                    if 0.0 <= (ay0 - b[3]) <= 52.0 * px_per_pt:
                        agents.append(idx)
                        continue
                    if 0.0 <= (b[1] - ay1) <= 52.0 * px_per_pt:
                        agents.append(idx)
                        continue

                # Main row overlap check
                v_overlap = min(b[3], ay_mid + row_tol * 0.5) - max(b[1], ay_mid - row_tol * 0.5)
                if abs(bcy - ay_mid) > row_tol and v_overlap <= 0:
                    continue
                max_reach = max(med_w * 3.0, 210.0 * px_per_pt)
                if prev_arrow_x - 4.0 <= bcx < ax0 and (ax0 - b[2]) <= max_reach:
                    left_side.append((b[0], idx))
                elif ax1 < bcx <= next_arrow_x + 4.0 and (b[0] - ax1) <= max_reach:
                    right_side.append((b[0], idx))

            left_side.sort()
            right_side.sort()
            if arrow["dir"] == "right":
                reactants = [i for _, i in left_side]
                products = [i for _, i in right_side]
            else:
                reactants = [i for _, i in right_side]
                products = [i for _, i in left_side]

            cond_pad_x = 12.0 * px_per_pt
            above_h = 34.0 * px_per_pt
            below_h = 26.0 * px_per_pt
            above_zone = [ax0 - cond_pad_x, ay0 - above_h, ax1 + cond_pad_x, ay0 - 1.0]
            below_zone = [ax0 - cond_pad_x, ay1 + 1.0, ax1 + cond_pad_x, ay1 + below_h]
        else:
            col_tol = max(med_w * 0.90, 36.0 * px_per_pt)
            above_cands = []
            below_cands = []
            for idx, b in enumerate(boxes_rgb):
                bcx = (b[0] + b[2]) * 0.5
                if abs(bcx - ax_mid) > col_tol:
                    continue
                if b[3] <= ay0 + 8.0 * px_per_pt:
                    above_cands.append((ay0 - b[3], idx))
                elif b[1] >= ay1 - 8.0 * px_per_pt:
                    below_cands.append((b[1] - ay1, idx))
            above_cands.sort()
            below_cands.sort()
            top_pick = [above_cands[0][1]] if above_cands and above_cands[0][0] <= med_h * 2.2 else []
            bot_pick = [below_cands[0][1]] if below_cands and below_cands[0][0] <= med_h * 2.2 else []
            if arrow["dir"] == "down":
                reactants, products = top_pick, bot_pick
            else:
                reactants, products = bot_pick, top_pick
            cond_w = 110.0 * px_per_pt
            above_zone = [ax1 + 2.0, ay0 - 8.0 * px_per_pt, ax1 + cond_w, ay1 + 8.0 * px_per_pt]
            below_zone = [ax0 - cond_w, ay0 - 8.0 * px_per_pt, ax0 - 2.0, ay1 + 8.0 * px_per_pt]

        if not reactants or not products:
            continue

        above_text = _extract_zone_text(rgb, above_zone, boxes_rgb, px_per_pt, fitz_page=fitz_page, page_rect=page_rect)
        below_text = _extract_zone_text(rgb, below_zone, boxes_rgb, px_per_pt, fitz_page=fitz_page, page_rect=page_rect)
        rxn = {
            "id": len(reactions),
            "label": f"步骤 {len(reactions) + 1}",
            "arrow_kind": arrow["kind"],
            "arrow_dir": arrow["dir"],
            "arrow_box": [
                round(ax0 * preview_scale_x, 2),
                round(ay0 * preview_scale_y, 2),
                round(ax1 * preview_scale_x, 2),
                round(ay1 * preview_scale_y, 2),
            ],
            "reactants": reactants,
            "agents": agents,
            "products": products,
            "above_text": above_text,
            "below_text": below_text,
            "render": "",
            "reaction_smiles": "",
            "rxn": "",
            "ok": False,
        }
        rxn["reaction_smiles"] = compute_reaction_smiles({"frames": frames, "structures": structures}, rxn)
        reactions.append(rxn)

    return reactions


def _extract_fragments_from_cdxml(cdxml_text: str):
    """Parse top-level <fragment> elements and compute their combined visual bounding box (pt)."""
    if not cdxml_text:
        return [], None
    try:
        root = ET.fromstring(cdxml_text.strip())
    except Exception:
        return [], None
    frags = []
    for page_el in root.findall("page"):
        for frag in page_el.findall("fragment"):
            frags.append(copy.deepcopy(frag))
    if not frags:
        return [], None

    xs, ys = [], []
    for frag in frags:
        fb = frag.attrib.get("BoundingBox", "")
        if fb:
            parts = fb.split()
            if len(parts) >= 4:
                try:
                    xs.extend((float(parts[0]), float(parts[2])))
                    ys.extend((float(parts[1]), float(parts[3])))
                except ValueError:
                    pass
        for el in frag.iter():
            p = el.attrib.get("p", "")
            if p:
                pts = p.split()
                if len(pts) >= 2:
                    try:
                        xs.append(float(pts[0]))
                        ys.append(float(pts[1]))
                    except ValueError:
                        pass
            bb = el.attrib.get("BoundingBox", "")
            if bb:
                parts = bb.split()
                if len(parts) >= 4:
                    try:
                        xs.extend((float(parts[0]), float(parts[2])))
                        ys.extend((float(parts[1]), float(parts[3])))
                    except ValueError:
                        pass
    if not xs or not ys:
        return [], None
    return frags, (min(xs), min(ys), max(xs), max(ys))


def _remap_and_shift_fragment(frag: ET.Element, dx: float, dy: float, id_counter: list[int]):
    """Remap all CDXML IDs inside a fragment uniquely and shift all 2D coordinates by (dx, dy)."""
    id_map = {}

    def alloc_id(old_id: str) -> str:
        if old_id in id_map:
            return id_map[old_id]
        id_counter[0] += 1
        new_id = str(id_counter[0])
        id_map[old_id] = new_id
        return new_id

    for el in frag.iter():
        if "id" in el.attrib:
            alloc_id(el.attrib["id"])

    for el in frag.iter():
        if "id" in el.attrib:
            el.attrib["id"] = id_map[el.attrib["id"]]
        if "Z" in el.attrib:
            id_counter[0] += 1
            el.attrib["Z"] = str(id_counter[0])
        for ref_attr in ("B", "E", "SupersededBy"):
            if ref_attr in el.attrib and el.attrib[ref_attr] in id_map:
                el.attrib[ref_attr] = id_map[el.attrib[ref_attr]]
        if "BondCircularOrdering" in el.attrib:
            tokens = el.attrib["BondCircularOrdering"].split()
            el.attrib["BondCircularOrdering"] = " ".join(id_map.get(t, t) for t in tokens)
        if "p" in el.attrib:
            parts = el.attrib["p"].split()
            if len(parts) >= 2:
                try:
                    el.attrib["p"] = f"{float(parts[0]) + dx:.2f} {float(parts[1]) + dy:.2f}"
                except ValueError:
                    pass
        if "BoundingBox" in el.attrib:
            parts = el.attrib["BoundingBox"].split()
            if len(parts) >= 4:
                try:
                    el.attrib["BoundingBox"] = (
                        f"{float(parts[0]) + dx:.2f} {float(parts[1]) + dy:.2f} "
                        f"{float(parts[2]) + dx:.2f} {float(parts[3]) + dy:.2f}"
                    )
                except ValueError:
                    pass
        for pt3_attr in ("Center3D", "MajorAxisEnd3D", "MinorAxisEnd3D", "Head3D", "Tail3D"):
            if pt3_attr in el.attrib:
                parts = el.attrib[pt3_attr].split()
                if len(parts) >= 3:
                    try:
                        el.attrib[pt3_attr] = (
                            f"{float(parts[0]) + dx:.2f} {float(parts[1]) + dy:.2f} {parts[2]}"
                        )
                    except ValueError:
                        pass
    return frag.attrib.get("id", "")


def _text_block_xml(tid: int, zid: int, cx: float, baseline_y: float, text: str, align: str = "Center") -> tuple[str, tuple]:
    """Create a ChemDraw <t> caption element with estimated bounding box."""
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        return "", (cx, baseline_y, cx, baseline_y)
    max_chars = max(len(ln) for ln in lines)
    est_w = max(8.0, max_chars * 5.6)
    line_h = 12.0
    est_h = len(lines) * line_h
    x0 = cx - est_w * 0.5
    y0 = baseline_y - est_h
    x1 = cx + est_w * 0.5
    y1 = baseline_y
    spans = []
    for i, ln in enumerate(lines):
        esc = xml_escape(ln)
        suffix = "\n" if i + 1 < len(lines) else ""
        spans.append(f'<s font="3" size="10" color="0">{esc}{suffix}</s>')
    xml = (
        f'<t id="{tid}" p="{cx:.2f} {baseline_y:.2f}" '
        f'BoundingBox="{x0:.2f} {y0:.2f} {x1:.2f} {y1:.2f}" '
        f'Z="{zid}" Justification="{align}" CaptionJustification="{align}" LineHeight="auto">'
        + "".join(spans)
        + "</t>"
    )
    return xml, (x0, y0, x1, y1)


def assemble_reaction_cdxml(
    reactant_cdxmls: list[str],
    agent_cdxmls: list[str],
    product_cdxmls: list[str],
    above_text: str = "",
    below_text: str = "",
    arrow_kind: str = "forward",
) -> str:
    """Compose a native editable ACS1996 ChemDraw CDXML reaction scheme with <scheme><step>."""
    r_parsed = [_extract_fragments_from_cdxml(c) for c in reactant_cdxmls]
    a_parsed = [_extract_fragments_from_cdxml(c) for c in agent_cdxmls]
    p_parsed = [_extract_fragments_from_cdxml(c) for c in product_cdxmls]
    r_parsed = [(f, b) for f, b in r_parsed if f and b]
    a_parsed = [(f, b) for f, b in a_parsed if f and b]
    p_parsed = [(f, b) for f, b in p_parsed if f and b]
    if not r_parsed and not p_parsed:
        return ""

    id_counter = [10]
    body_xml = []
    reactant_ids = []
    product_ids = []
    plus_ids = []
    above_ids = []
    below_ids = []
    all_xs = []
    all_ys = []

    y_axis = 260.0
    cursor_x = 48.0
    plus_gap = 14.0
    arrow_gap = 18.0

    def place_group(parsed_list, target_ids):
        nonlocal cursor_x
        for g_idx, (frags, bbox) in enumerate(parsed_list):
            if g_idx > 0:
                cursor_x += plus_gap
                id_counter[0] += 1
                pid = id_counter[0]
                id_counter[0] += 1
                pz = id_counter[0]
                px = cursor_x + 4.0
                plus_xml, pbox = _text_block_xml(pid, pz, px, y_axis + 3.5, "+", align="Center")
                body_xml.append(plus_xml)
                plus_ids.append(str(pid))
                all_xs.extend((pbox[0], pbox[2]))
                all_ys.extend((pbox[1], pbox[3]))
                cursor_x += 8.0 + plus_gap

            bw = max(10.0, bbox[2] - bbox[0])
            cy = (bbox[1] + bbox[3]) * 0.5
            dx = cursor_x - bbox[0]
            dy = y_axis - cy
            for frag in frags:
                fid = _remap_and_shift_fragment(frag, dx, dy, id_counter)
                if fid:
                    target_ids.append(fid)
                body_xml.append(ET.tostring(frag, encoding="unicode"))
            all_xs.extend((bbox[0] + dx, bbox[2] + dx))
            all_ys.extend((bbox[1] + dy, bbox[3] + dy))
            cursor_x += bw

    # 1. Reactants
    place_group(r_parsed, reactant_ids)

    # 2. Arrow width sized to fit agents & condition lines comfortably
    text_est_w = 0.0
    for block in (above_text, below_text):
        for ln in (block or "").splitlines():
            text_est_w = max(text_est_w, len(ln.strip()) * 5.8)
    agent_total_w = sum(max(12.0, b[2] - b[0]) for _, b in a_parsed) + max(0, len(a_parsed) - 1) * 12.0
    arrow_w = max(56.0, min(260.0, max(text_est_w, agent_total_w) + 20.0))

    cursor_x += arrow_gap
    tail_x = cursor_x
    head_x = cursor_x + arrow_w
    arrow_cx = (tail_x + head_x) * 0.5

    id_counter[0] += 1
    gid = id_counter[0]
    id_counter[0] += 1
    aid = id_counter[0]
    id_counter[0] += 1
    gz = id_counter[0]
    id_counter[0] += 1
    az = id_counter[0]

    if arrow_kind == "equilibrium":
        body_xml.append(
            f'<graphic id="{gid}" BoundingBox="{head_x:.2f} {y_axis:.2f} {tail_x:.2f} {y_axis:.2f}" '
            f'Z="{gz}" GraphicType="Line" ArrowType="Equilibrium" HeadSize="1000" SupersededBy="{aid}"/>'
        )
        body_xml.append(
            f'<arrow id="{aid}" BoundingBox="{tail_x:.2f} {y_axis - 3.5:.2f} {head_x:.2f} {y_axis + 3.5:.2f}" '
            f'Z="{az}" FillType="None" ArrowheadHead="HalfLeft" ArrowheadTail="HalfLeft" '
            f'ArrowheadType="Solid" HeadSize="1000" ArrowheadCenterSize="875" ArrowheadWidth="250" '
            f'ArrowShaftSpacing="250" Head3D="{head_x:.2f} {y_axis:.2f} 0" Tail3D="{tail_x:.2f} {y_axis:.2f} 0"/>'
        )
    else:
        body_xml.append(
            f'<graphic id="{gid}" BoundingBox="{head_x:.2f} {y_axis:.2f} {tail_x:.2f} {y_axis:.2f}" '
            f'Z="{gz}" GraphicType="Line" ArrowType="FullHead" HeadSize="1000" SupersededBy="{aid}"/>'
        )
        body_xml.append(
            f'<arrow id="{aid}" BoundingBox="{tail_x:.2f} {y_axis - 2.5:.2f} {head_x:.2f} {y_axis + 2.5:.2f}" '
            f'Z="{az}" FillType="None" ArrowheadHead="Full" ArrowheadType="Solid" '
            f'HeadSize="1000" ArrowheadCenterSize="875" ArrowheadWidth="250" '
            f'Head3D="{head_x:.2f} {y_axis:.2f} 0" Tail3D="{tail_x:.2f} {y_axis:.2f} 0"/>'
        )
    all_xs.extend((tail_x, head_x))
    all_ys.extend((y_axis - 4.0, y_axis + 4.0))

    # 3. Objects above arrow: agent fragments + above_text
    # Note: In ChemDraw CDXML, <t p="x y"> is the TOP line's baseline; multiline captions grow downward.
    above_cursor_y = y_axis - 9.0
    if above_text and above_text.strip():
        lines_above = [ln for ln in above_text.strip().splitlines() if ln.strip()]
        top_baseline_y = above_cursor_y - max(0, len(lines_above) - 1) * 12.0
        id_counter[0] += 1
        tid = id_counter[0]
        id_counter[0] += 1
        tz = id_counter[0]
        txml, tbox = _text_block_xml(tid, tz, arrow_cx, top_baseline_y, above_text.strip(), align="Center")
        if txml:
            body_xml.append(txml)
            above_ids.append(str(tid))
            all_xs.extend((tbox[0], tbox[2]))
            all_ys.extend((tbox[1], tbox[3]))
            above_cursor_y = top_baseline_y - 16.0

    if a_parsed:
        ax_cur = arrow_cx - agent_total_w * 0.5
        for frags, bbox in a_parsed:
            bw = max(12.0, bbox[2] - bbox[0])
            dx = ax_cur - bbox[0]
            dy = above_cursor_y - bbox[3]
            for frag in frags:
                fid = _remap_and_shift_fragment(frag, dx, dy, id_counter)
                if fid:
                    above_ids.append(fid)
                body_xml.append(ET.tostring(frag, encoding="unicode"))
            all_xs.extend((bbox[0] + dx, bbox[2] + dx))
            all_ys.extend((bbox[1] + dy, bbox[3] + dy))
            ax_cur += bw + 12.0

    # 4. Objects below arrow: below_text (top line baseline 14 pt below arrow, grows downward)
    if below_text and below_text.strip():
        below_top_y = y_axis + 14.0
        id_counter[0] += 1
        tid = id_counter[0]
        id_counter[0] += 1
        tz = id_counter[0]
        txml, tbox = _text_block_xml(tid, tz, arrow_cx, below_top_y, below_text.strip(), align="Center")
        if txml:
            body_xml.append(txml)
            below_ids.append(str(tid))
            all_xs.extend((tbox[0], tbox[2]))
            all_ys.extend((tbox[1], tbox[3] + max(0, len(below_text.strip().splitlines()) - 1) * 12.0))

    # 5. Products
    cursor_x = head_x + arrow_gap
    place_group(p_parsed, product_ids)

    # 6. Semantic <scheme><step>
    id_counter[0] += 1
    sid = id_counter[0]
    id_counter[0] += 1
    stid = id_counter[0]
    step_attrs = [f'id="{stid}"', f'ReactionStepArrows="{aid}"']
    if reactant_ids:
        step_attrs.append(f'ReactionStepReactants="{" ".join(reactant_ids)}"')
    if product_ids:
        step_attrs.append(f'ReactionStepProducts="{" ".join(product_ids)}"')
    if plus_ids:
        step_attrs.append(f'ReactionStepPlusses="{" ".join(plus_ids)}"')
    if above_ids:
        step_attrs.append(f'ReactionStepObjectsAboveArrow="{" ".join(above_ids)}"')
    if below_ids:
        step_attrs.append(f'ReactionStepObjectsBelowArrow="{" ".join(below_ids)}"')
    body_xml.append(f'<scheme id="{sid}"><step {" ".join(step_attrs)}/></scheme>')

    bx0 = min(all_xs) - 8.0
    by0 = min(all_ys) - 8.0
    bx1 = max(all_xs) + 8.0
    by1 = max(all_ys) + 8.0
    pw = max(540.0, bx1 + 48.0)
    ph = max(720.0, by1 + 48.0)
    header = _CDXML_HEADER.format(bx0=bx0, by0=by0, bx1=bx1, by1=by1, pw=pw, ph=ph)
    raw_xml = header + "\n".join(body_xml) + "</page></CDXML>"
    # Escape non-ASCII characters (e.g. °C, α, β, ±) to XML numeric entities for ChemDraw COM compatibility
    return raw_xml.encode("ascii", "xmlcharrefreplace").decode("ascii")


def _shift_v2000_molblock(block: str, dx: float, dy: float) -> tuple[str, tuple]:
    """Shift a V2000 molblock in 2D coordinate space and return (shifted_block, (x0,y0,x1,y1))."""
    if not block or "V2000" not in block:
        return block, (0.0, 0.0, 0.0, 0.0)
    lines = block.splitlines()
    try:
        n_atoms = int(lines[3][0:3])
    except (IndexError, ValueError):
        return block, (0.0, 0.0, 0.0, 0.0)
    if n_atoms <= 0 or len(lines) < 4 + n_atoms:
        return block, (0.0, 0.0, 0.0, 0.0)
    xs, ys = [], []
    for i in range(n_atoms):
        try:
            x = float(lines[4 + i][0:10]) + dx
            y = float(lines[4 + i][10:20]) + dy
            xs.append(x)
            ys.append(y)
            lines[4 + i] = f"{x:10.4f}{y:10.4f}" + lines[4 + i][20:]
        except ValueError:
            return block, (0.0, 0.0, 0.0, 0.0)
    return "\n".join(lines).rstrip("\n") + "\n", (min(xs), min(ys), max(xs), max(ys))


def build_fallback_rxn_block(
    reactant_mols: list[str],
    agent_mols: list[str],
    product_mols: list[str],
) -> str:
    """Build a standard MDL V2000 $RXN block with non-overlapping horizontal 2D coordinates."""
    r_blocks = [m for m in reactant_mols if m and "V2000" in m]
    p_blocks = [m for m in product_mols if m and "V2000" in m]
    if not r_blocks and not p_blocks:
        return ""

    out_mols = []
    cursor_x = 0.0
    gap = 4.5

    def place(blocks):
        nonlocal cursor_x
        for blk in blocks:
            _, (x0, y0, x1, y1) = _shift_v2000_molblock(blk, 0.0, 0.0)
            cy = (y0 + y1) * 0.5
            shifted, _ = _shift_v2000_molblock(blk, cursor_x - x0, -cy)
            out_mols.append(shifted)
            cursor_x += max(2.0, x1 - x0) + gap

    place(r_blocks)
    cursor_x += 4.0  # space for reaction arrow
    place(p_blocks)

    header = f"$RXN\n\n  structure-intake\n\n{len(r_blocks):3d}{len(p_blocks):3d}\n"
    return header + "".join("$MOL\n" + m for m in out_mols)


def assemble_and_render_reaction(
    models,
    page_module,
    page_view: dict,
    rxn: dict,
    cdxml_lookup,
    out_dir: str,
    stem: str,
    url_prefix: str,
) -> tuple[dict, str]:
    """Assemble and render a reaction step via ChemDraw COM on the STA thread."""
    frames = page_view.get("frames") or []
    structures = page_view.get("structures") or []

    def collect(frame_indices):
        cdxmls = []
        mols = []
        for fidx in frame_indices or []:
            if not (0 <= fidx < len(frames)):
                continue
            sidx = frames[fidx].get("structure")
            if sidx is None or not (0 <= sidx < len(structures)):
                continue
            st = structures[sidx]
            cand = _active_candidate_of(st)
            if not cand.get("ok"):
                continue
            sel = int(st.get("selected_candidate") or 0)
            cdxml = cdxml_lookup(sidx, sel)
            mol = cand.get("mol") or ""
            if not cdxml and mol:
                # Re-export CDXML quickly from cached V2000 mol if missing
                tmp_png = os.path.join(out_dir, f"_tmp_{stem}_{sidx}.png")
                res = page_module.render_molblock(models, mol, tmp_png)
                if res.get("ok"):
                    cdxml = res.get("cdxml") or ""
                if os.path.exists(tmp_png):
                    try:
                        os.remove(tmp_png)
                    except Exception:
                        pass
            if cdxml:
                cdxmls.append(cdxml)
            if mol:
                mols.append(mol)
        return cdxmls, mols

    r_cdxmls, r_mols = collect(rxn.get("reactants"))
    a_cdxmls, a_mols = collect(rxn.get("agents"))
    p_cdxmls, p_mols = collect(rxn.get("products"))

    if not r_mols and not p_mols:
        updated = dict(rxn, ok=False, reason="反应步骤中缺少已识别成功的反应物或产物。")
        return updated, ""

    composed_cdxml = assemble_reaction_cdxml(
        r_cdxmls, a_cdxmls, p_cdxmls,
        above_text=rxn.get("above_text") or "",
        below_text=rxn.get("below_text") or "",
        arrow_kind=rxn.get("arrow_kind") or "forward",
    )
    fallback_rxn = build_fallback_rxn_block(r_mols, a_mols, p_mols)

    os.makedirs(out_dir, exist_ok=True)
    png_path = os.path.join(out_dir, stem + ".png")
    rendered = page_module.render_cdxml(models, composed_cdxml, png_path, fallback_rxn=fallback_rxn)
    if not rendered.get("ok"):
        updated = dict(rxn, ok=False, reason=rendered.get("reason") or "反应式渲染失败。")
        return updated, ""

    rxn_text = (rendered.get("rxn") or "").strip() or fallback_rxn
    rsmi = compute_reaction_smiles(page_view, rxn)

    with open(os.path.join(out_dir, stem + ".rxn"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(rxn_text)
    with open(os.path.join(out_dir, stem + ".rsmi"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(rsmi)
    if rendered.get("cdxml"):
        with open(os.path.join(out_dir, stem + ".cdxml"), "w", encoding="utf-8", newline="\n") as fh:
            fh.write(rendered["cdxml"])

    clip_path = ""
    if rendered.get("clip"):
        clip_key = os.path.relpath(out_dir, page_module.OUT).replace("\\", "-").replace("/", "-")
        clip_path = os.path.join(page_module.OUT, "clips", f"{clip_key}-{stem}.bin")
        os.makedirs(os.path.dirname(clip_path), exist_ok=True)
        with open(clip_path, "wb") as fh:
            fh.write(rendered["clip"])

    updated = dict(rxn)
    updated["render"] = f"{url_prefix}/{stem}.png" if os.path.isfile(png_path) else ""
    updated["reaction_smiles"] = rsmi
    updated["rxn"] = rxn_text
    updated["ok"] = True
    updated["reason"] = ""
    return updated, clip_path
