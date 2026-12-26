# v0.1 beta. One document at a time. PDF boxes come from page ink (boxes.py), then MolNexTR.
# A frame whose line still cuts ink is shown as pending and is not recognized.
# The user can draw a box on the source to recognize that region.
# A picture, including a screenshot, goes to MolNexTR. Wide pictures are padded square first.

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from urllib.parse import parse_qs, unquote, urlparse

PROTO = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "intake-prototypes")
sys.path.insert(0, PROTO)

import fitz  # noqa: E402
import prototype as page  # noqa: E402
from PIL import Image  # noqa: E402

import boxes as inkboxes  # noqa: E402
import consensus  # noqa: E402
import detector  # noqa: E402
import diff_highlight  # noqa: E402
import scheme  # noqa: E402

APP = os.path.dirname(os.path.abspath(__file__))
JOBS = os.path.join(APP, "jobs")
TITLE = "结构式提取"
PORT = 8766
ALLOWED = {".pdf", ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff", ".gif"}

LOCK = threading.Lock()
LAUNCH_FILE = ""
MODELS = None
JOB = {
    "id": "", "clips": {}, "cdxmls": {}, "rxn_clips": {}, "crops": {},
    "view": None, "folder": "", "source": "", "kind": "", "serial": {},
}
PREVIEW_SCALE = 1.15   # preview pixels per PDF point
CROP_PAD_PT = 2.0      # white margin around an ink-tight box before cropping
CROP_PAD_PX = 6        # the same margin for a picture
LETTERBOX_RATIO = 1.5  # pad wider crops square before feeding MolNexTR
BATCH_SIZE = 8         # batch size for MolNexTR inference
STA = queue.Queue()
STA_WAKE = None


def start_sta():
    """ChemDraw stays on one thread. A request thread exits, and that disconnects it."""
    global STA_WAKE
    import win32event
    STA_WAKE = win32event.CreateEvent(None, 0, 0, None)
    threading.Thread(target=_sta_worker, name="chemdraw-sta", daemon=True).start()


def _sta_worker():
    import pythoncom
    import win32event
    pythoncom.CoInitialize()
    while True:
        win32event.MsgWaitForMultipleObjects([STA_WAKE], False, 100, win32event.QS_ALLINPUT)
        pythoncom.PumpWaitingMessages()
        while True:
            try:
                func, args, done = STA.get_nowait()
            except queue.Empty:
                break
            try:
                done["value"] = func(*args)
            except Exception as exc:
                done["error"] = exc
            finally:
                done["event"].set()


def on_sta(func, *args):
    import win32event
    done = {"event": threading.Event()}
    STA.put((func, args, done))
    win32event.SetEvent(STA_WAKE)
    done["event"].wait()
    if "error" in done:
        raise done["error"]
    return done["value"]


def models():
    global MODELS
    if MODELS is None:
        MODELS = page.Models()
    return MODELS


def safe_name(name):
    base = os.path.basename(name or "").replace("\\", "").replace("/", "")
    return base[:180] or "未命名"


def extension_of(name):
    return os.path.splitext(safe_name(name))[1].lower()


def predict_files(paths):
    """Run MolNexTR in batches, padding wider crops to square so aspect distortion is avoided."""
    if not paths:
        return []
    standard_idx = []
    standard_paths = []
    wide_idx = []
    wide_paths = []
    for idx, path in enumerate(paths):
        if page.image_ratio(path) >= LETTERBOX_RATIO:
            wide_idx.append(idx)
            wide_paths.append(path)
        else:
            standard_idx.append(idx)
            standard_paths.append(path)
    results = [None] * len(paths)
    if standard_paths:
        preds = models().predict_molnextr_batch(standard_paths, batch_size=BATCH_SIZE)
        for idx, pred in zip(standard_idx, preds):
            results[idx] = pred
    if wide_paths:
        models().load_molnextr()
        model = models().molnextr
        saved = model.transform
        boxed_paths = []
        try:
            model.transform = page.square_model_transform()
            boxed_paths = [page.letterboxed_copy(path) for path in wide_paths]
            preds = models().predict_molnextr_batch(boxed_paths, batch_size=BATCH_SIZE)
            for idx, pred in zip(wide_idx, preds):
                results[idx] = pred
        finally:
            model.transform = saved
            for boxed in boxed_paths:
                if boxed and os.path.exists(boxed):
                    os.remove(boxed)
    return results


def predict_file(path):
    return predict_files([path])[0]


def stage_image(src, folder):
    os.makedirs(folder, exist_ok=True)
    ext = os.path.splitext(src)[1].lower()
    if ext in {".png", ".jpg", ".jpeg"}:
        dest = os.path.join(folder, "upload" + ext)
        if os.path.abspath(src) != os.path.abspath(dest):
            shutil.copyfile(src, dest)
        return dest
    dest = os.path.join(folder, "upload.png")
    with Image.open(src) as image:
        image.convert("RGB").save(dest)
    return dest


def public_structure(packed, url):
    render = url if url and os.path.isfile(url_to_file(url)) else ""
    return {
        "render": render,
        "mol": packed.get("mol") or "",
        "smiles": packed.get("smiles") or "",
        "smarts": packed.get("smarts") or "",
        "n_atoms": packed.get("n_atoms") or 0,
        "confidence": packed.get("confidence"),
        "ok": bool(packed.get("ok")),
        "reason": packed.get("reason") or "",
        "engine": packed.get("engine") or "",
    }


def url_to_file(url):
    path = unquote(url.split("?", 1)[0])
    if not path.startswith("/jobs/"):
        return ""
    full = os.path.normpath(os.path.join(JOBS, path[len("/jobs/"):].replace("/", os.sep)))
    jobs = os.path.normpath(JOBS)
    if not full.startswith(jobs + os.sep):
        return ""
    return full


def clip_of(packed):
    rel = (packed.get("clip_file") or "").replace("/", os.sep)
    if not rel:
        return ""
    return os.path.normpath(os.path.join(page.ROOT, rel))


def save_preview(pg, dest, scale):
    """Same pixels as render_page_preview with no boxes, without opening the PDF again."""
    pix = pg.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
    image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    image.save(dest)
    return pix.width, pix.height


SIDE_NAMES = {"left": "左边", "right": "右边", "top": "上边", "bottom": "下边", "inside": "框内"}


def failed_structure(reason):
    return {
        "render": "", "mol": "", "smiles": "", "smarts": "",
        "n_atoms": 0, "confidence": None, "ok": False, "pending": False, "reason": reason,
    }


def pending_structure(sides):
    where = "、".join(SIDE_NAMES.get(side, "框内") for side in sides)
    return {
        "render": "", "mol": "", "smiles": "", "smarts": "",
        "n_atoms": 0, "confidence": None, "ok": False, "pending": True,
        "reason": f"结构在{where}贴着箭头、括号、边框或文字，框可能不准，没有送去识别。"
                  "点「框选」在左边重新框一次。",
    }


def next_index(page_dir):
    """A fresh file number per page, so a redrawn box never reuses an old render."""
    serial = JOB["serial"]
    serial[page_dir] = serial.get(page_dir, -1) + 1
    return serial[page_dir]


_UNUSUAL_Z = {2, 10, 18, 36, 43, 54, 61, 86}
_GARBLED_ALIAS_RE = re.compile(
    r"(Ne\d|OsSi|OAl[^l]|OAlyl$|NHGbz|OSPBBT|SijI)"
)


def _unusual_atoms(mol):
    hits = []
    if mol is None:
        return hits
    for atom in mol.GetAtoms():
        z = atom.GetAtomicNum()
        iso = atom.GetIsotope()
        sym = atom.GetSymbol()
        if z in _UNUSUAL_Z or z >= 84:
            hits.append(sym)
        elif iso >= 100:
            hits.append(f"{iso}{sym}")
    return hits


def _garbled_aliases(mol):
    hits = []
    if mol is None:
        return hits
    for atom in mol.GetAtoms():
        if not atom.HasProp("molFileAlias"):
            continue
        alias = atom.GetProp("molFileAlias").strip()
        if not alias:
            continue
        unbalanced = (alias.count("(") != alias.count(")")) or (alias.count("[") != alias.count("]"))
        if alias.isdigit() or unbalanced or _GARBLED_ALIAS_RE.search(alias):
            hits.append(alias)
    return hits


def review_notes(block, smiles=""):
    """Cheap checks on the recognised graph. Any hit means: look before you use it.

    On the 726 ACS1996 benchmark images, 190 reads hit at least one check and
    3 % of those were exactly right; the 536 that hit none were 66 % right.
    """
    import math
    from rdkit import Chem, RDLogger
    RDLogger.DisableLog("rdApp.*")
    raw = Chem.MolFromMolBlock(block or "", sanitize=False)
    if raw is None or raw.GetNumAtoms() == 0:
        return ["没有读出分子"]
    notes = []
    mol = Chem.Mol(raw)
    try:
        Chem.SanitizeMol(mol)
    except Exception:
        notes.append("有原子超出常见价态，多半多连或错连了键")
        mol = None
    if mol is not None:
        if any(atom.GetNumRadicalElectrons() for atom in mol.GetAtoms()):
            notes.append("有原子缺键，被当成自由基")
        pieces = len(Chem.GetMolFrags(mol))
        if pieces > 1:
            notes.append(f"结果分成 {pieces} 块")
    unusual = _unusual_atoms(raw)
    if not unusual and smiles:
        smol = Chem.MolFromSmiles(smiles, sanitize=False)
        unusual = _unusual_atoms(smol)
    if unusual:
        uniq = "、".join(dict.fromkeys(unusual))
        notes.append(f"出现异常元素或同位素（{uniq}），多半是识别误读")
    garbled = _garbled_aliases(raw)
    if garbled:
        uniq = "、".join(dict.fromkeys(garbled))
        notes.append(f"缩写标签「{uniq}」疑似误读")
    if raw.GetNumConformers():
        conf = raw.GetConformer()
        lengths = []
        for bond in raw.GetBonds():
            a = conf.GetAtomPosition(bond.GetBeginAtomIdx())
            b = conf.GetAtomPosition(bond.GetEndAtomIdx())
            lengths.append(math.hypot(a.x - b.x, a.y - b.y))
        if lengths:
            median = sorted(lengths)[len(lengths) // 2]
            if median and max(lengths) > 2.5 * median:
                notes.append("有一根键比一般键长 2.5 倍以上")
    return notes


def _render_candidate(pred, page_dir, index, cand_idx, url, notes, crop_url=""):
    """Render one candidate (2D-graph molfile or SMILES-only) in ChemDraw and return (dict, clip_path, cdxml, ok)."""
    suffix = "" if cand_idx == 0 else f"_c{cand_idx}"
    stem = f"s{index:02d}{suffix}"
    png = os.path.join(page_dir, stem + ".png")
    if pred.get("smiles_only"):
        smi = (pred.get("smiles") or "").strip()
        rendered = page.render_smiles(models(), smi, png) if smi else {"ok": False, "reason": "没有有效 SMILES"}
        if not rendered.get("ok"):
            return failed_structure(rendered.get("reason") or "渲染失败"), "", "", False
        smiles, smarts = page.derived_strings(rendered["mol"], smi)
    else:
        block = page.clear_either_doubles(pred.get("molfile") or "")
        if not block.strip():
            return failed_structure("没有 mol"), "", "", False
        rendered = page.render_molblock(models(), block, png)
        if not rendered.get("ok"):
            return failed_structure(rendered.get("reason") or "渲染失败"), "", "", False
        smiles, smarts = page.derived_strings(rendered["mol"], pred.get("smiles") or "")

    os.makedirs(page_dir, exist_ok=True)
    mol_path = os.path.join(page_dir, stem + ".mol")
    smi_path = os.path.join(page_dir, stem + ".smi")
    smarts_path = os.path.join(page_dir, stem + ".smarts")
    clip_key = os.path.relpath(page_dir, page.OUT).replace("\\", "-").replace("/", "-")
    clip_path = os.path.join(page.OUT, "clips", f"{clip_key}-{stem}.bin")
    with open(mol_path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(rendered["mol"])
    with open(smi_path, "w", encoding="utf-8") as handle:
        handle.write(smiles)
    with open(smarts_path, "w", encoding="utf-8") as handle:
        handle.write(smarts)
    cdxml_text = rendered.get("cdxml") or ""
    if cdxml_text:
        with open(os.path.join(page_dir, stem + ".cdxml"), "w", encoding="utf-8", newline="\n") as handle:
            handle.write(cdxml_text)
    clip_out = ""
    if rendered.get("clip"):
        os.makedirs(os.path.dirname(clip_path), exist_ok=True)
        with open(clip_path, "wb") as handle:
            handle.write(rendered["clip"])
        clip_out = clip_path

    layout = diff_highlight.extract_cdxml_layout(cdxml_text, png) if cdxml_text else {}
    issues = diff_highlight.locate_review_issues(rendered["mol"], smiles)

    conf = pred.get("confidence")
    out = {
        "render": url if os.path.isfile(png) else "",
        "crop_url": crop_url or "",
        "mol": rendered["mol"],
        "smiles": smiles,
        "smarts": smarts,
        "n_atoms": rendered.get("atoms", 0),
        "confidence": None if conf is None else round(float(conf), 3),
        "ok": True,
        "reason": "",
        "engine": pred.get("engine") or "molnextr",
        "pending": False,
        "review": list(notes or []),
        "layout": layout,
        "issues": issues,
    }
    if out["review"]:
        out["reason"] = "需复核：" + "；".join(out["review"]) + "。"
    return out, clip_out, cdxml_text, True


def recognize_from_pred(crop, pred, page_dir, index, url, include_decimer=False, force_escalate=False, crop_url=""):
    """Evaluate a prediction, escalate complex/flagged crops via multi-engine consensus, and render Top-3."""
    res = consensus.solve_complex(
        crop, pred, models(), review_notes, page.molscribe_gate, predict_files,
        include_decimer=include_decimer, force_escalate=force_escalate,
    )
    raw_cands = res.get("candidates") or []
    if not raw_cands:
        raw_mol = page.clear_either_doubles(pred.get("molfile") or "")
        gate_ok, why = page.molscribe_gate(pred)
        if not gate_ok:
            return failed_structure(why), "", False
        notes = review_notes(raw_mol, pred.get("smiles") or "")
        out, clip, cdxml, ok = _render_candidate(pred, page_dir, index, 0, url, notes, crop_url=crop_url)
        out["complexity"] = res["complexity"]["tags"]
        out["agreement"] = ""
        out["candidates"] = []
        out["selected_candidate"] = 0
        out["diff"] = {"mode": "single", "summary": "", "atoms": [], "bonds": []}
        out["_cdxmls"] = {0: cdxml} if cdxml else {}
        return out, clip, ok

    rendered_cands = []
    extra_clips = {}
    extra_cdxmls = {}
    base_url = url[:-4] if url.endswith(".png") else url
    for k, cand in enumerate(raw_cands[:3]):
        c_url = url if k == 0 else f"{base_url}_c{k}.png"
        c_out, c_clip, c_cdxml, c_ok = _render_candidate(
            cand["pred"], page_dir, index, k, c_url, cand.get("notes") or [], crop_url=crop_url,
        )
        if not c_ok:
            continue
        c_out["label"] = cand.get("label") or c_out["engine"]
        c_out["support_families"] = cand.get("support_families") or []
        c_out["candidate_index"] = len(rendered_cands)
        extra_clips[len(rendered_cands)] = c_clip
        if c_cdxml:
            extra_cdxmls[len(rendered_cands)] = c_cdxml
        rendered_cands.append(c_out)

    if not rendered_cands:
        return failed_structure("候选结构渲染失败"), "", False

    diff_highlight.annotate_candidate_diffs(rendered_cands)

    main_out = dict(rendered_cands[0])
    main_out["complexity"] = res["complexity"]["tags"]
    main_out["agreement"] = res.get("agreement") or ""
    main_out["candidates"] = rendered_cands if len(rendered_cands) > 1 else []
    main_out["selected_candidate"] = 0
    main_out["_clips"] = extra_clips
    main_out["_cdxmls"] = extra_cdxmls
    return main_out, extra_clips.get(0, ""), True


def recognize_crop(crop, page_dir, index, url, include_decimer=False, force_escalate=False, crop_url=""):
    """MolNexTR on one crop, optional multi-engine consensus, then ChemDraw render."""
    try:
        pred = predict_file(crop)
    except Exception as exc:
        return failed_structure(str(exc)[:160]), "", False
    return recognize_from_pred(
        crop, pred, page_dir, index, url,
        include_decimer=include_decimer, force_escalate=force_escalate, crop_url=crop_url,
    )


def pdf_structure(found, number, page_dir, job_id):
    """One detected structure: recognize its clean crop, or hold it for review."""
    index = next_index(page_dir)
    if found["touch"]:
        return pending_structure(found["touch"]), "", False
    crop = os.path.join(page_dir, f"crop{index:02d}.png")
    Image.fromarray(found["crop"]).save(crop)
    return recognize_crop(crop, page_dir, index, f"/jobs/{job_id}/p{number}/s{index:02d}.png")


def frame_px(box, scale):
    return [round(v * scale, 2) for v in box]


def read_pdf(pdf_path, folder, job_id):
    page.ensure_dirs()
    pages = []
    clips = {}
    cdxmls = {}
    rxn_clips = {}
    crops = {}
    doc = fitz.open(pdf_path)
    try:
        page_infos = [detector.classify_pdf_page(pg) for pg in doc]
        found_by_page = [inkboxes.page_structures(pg, pad_pt=CROP_PAD_PT, mode="auto") for pg in doc]
        if not any(found_by_page):
            page_dir = os.path.join(folder, "p1")
            os.makedirs(page_dir, exist_ok=True)
            width, height = save_preview(doc[0], os.path.join(page_dir, "source.png"), PREVIEW_SCALE)
            number = doc[0].number + 1
            pages = [{
                "page": number,
                "source": f"/jobs/{job_id}/p1/source.png",
                "width": width,
                "height": height,
                "frames": [],
                "structures": [],
                "reactions": [],
                "page_mode": page_infos[0]["mode"] if page_infos else "vector",
            }]
            return (
                {"status": "rejected", "kind": "pdf", "reason": "没有找到结构式。", "pages": pages},
                clips, crops, cdxmls, rxn_clips,
            )

        initial_page = next(i for i, f in enumerate(found_by_page) if f)
        for pg, pinfo, found in zip(doc, page_infos, found_by_page):
            number = pg.number + 1
            page_dir = os.path.join(folder, f"p{number}")
            os.makedirs(page_dir, exist_ok=True)
            source = os.path.join(page_dir, "source.png")
            width, height = save_preview(pg, source, PREVIEW_SCALE)
            scale = width / pg.rect.width
            frames = []
            structures = []
            slots = []
            crop_paths = []
            for item in found:
                index = next_index(page_dir)
                if item["touch"]:
                    slots.append((item, index, None, ""))
                else:
                    crop = os.path.join(page_dir, f"crop{index:02d}.png")
                    Image.fromarray(item["crop"]).save(crop)
                    crop_paths.append(crop)
                    c_url = f"/jobs/{job_id}/p{number}/crop{index:02d}.png"
                    slots.append((item, index, crop, c_url))
            preds = predict_files(crop_paths) if crop_paths else []
            pred_iter = iter(preds)
            p_idx = len(pages)
            for item, index, crop, c_url in slots:
                s_idx = len(structures)
                if crop is None:
                    out, clip = pending_structure(item["touch"]), ""
                else:
                    pred = next(pred_iter)
                    out, clip, _ok = recognize_from_pred(
                        crop, pred, page_dir, index, f"/jobs/{job_id}/p{number}/s{index:02d}.png",
                        crop_url=c_url,
                    )
                    crops[(p_idx, s_idx)] = crop
                extra_clips = out.pop("_clips", {})
                extra_cdxmls = out.pop("_cdxmls", {})
                for k, cpath in extra_clips.items():
                    clips[(p_idx, s_idx, k)] = cpath
                for k, cxml in extra_cdxmls.items():
                    cdxmls[(p_idx, s_idx, k)] = cxml
                clips[(p_idx, s_idx)] = clip
                frames.append({"box": frame_px(item["box"], scale), "structure": s_idx, "pt": item["box"]})
                structures.append(out)

            reactions = []
            if len(frames) >= 2:
                try:
                    rxn_scale = 2.5
                    rgb_rxn, rect = inkboxes.render(pg, scale=rxn_scale)
                    if pinfo["mode"] == "raster":
                        rgb_rxn = detector.normalize_bitmap_rgb(rgb_rxn)
                    reactions = scheme.build_page_reactions(
                        frames, structures, rgb_rxn,
                        px_per_pt=rxn_scale,
                        preview_scale_x=width / max(rgb_rxn.shape[1], 1),
                        preview_scale_y=height / max(rgb_rxn.shape[0], 1),
                        fitz_page=(pg if pinfo["mode"] != "raster" else None),
                        page_rect=rect,
                    )
                except Exception:
                    reactions = []

            pages.append({
                "page": number,
                "source": f"/jobs/{job_id}/p{number}/source.png",
                "width": width,
                "height": height,
                "scale": scale,
                "page_mode": pinfo["mode"],
                "frames": frames,
                "structures": structures,
                "reactions": reactions,
            })
    finally:
        doc.close()
    view = {"status": "rejected", "kind": "pdf", "reason": "", "initial_page": initial_page, "pages": pages}
    refresh_status(view)
    return view, clips, crops, cdxmls, rxn_clips


def read_image(image_path, folder, job_id, title):
    page.ensure_dirs()
    doc_dir = os.path.join(folder, "doc")
    os.makedirs(doc_dir, exist_ok=True)
    source_name = "source" + os.path.splitext(image_path)[1].lower()
    source_file = os.path.join(doc_dir, source_name)
    if os.path.abspath(image_path) != os.path.abspath(source_file):
        shutil.copyfile(image_path, source_file)

    with Image.open(source_file) as im:
        width, height = im.size

    source_url = f"/jobs/{job_id}/doc/{source_name}"
    det = detector.detect_image_structures(source_file, pad_px=CROP_PAD_PX)
    clips = {}
    cdxmls = {}
    rxn_clips = {}
    crops = {}

    if det.get("rejected") or not det.get("items"):
        return {
            "status": "rejected",
            "kind": "image",
            "reason": det.get("reason") or "没有找到结构式。",
            "pages": [{
                "page": 1,
                "source": source_url,
                "width": width,
                "height": height,
                "page_mode": "image",
                "frames": [],
                "structures": [],
                "reactions": [],
            }],
        }, clips, crops, cdxmls, rxn_clips

    slots = []
    crop_paths = []
    for item in det["items"]:
        index = next_index(doc_dir)
        if item.get("full_image"):
            crop_path = source_file
            crop_url = source_url
        else:
            crop_path = os.path.join(doc_dir, f"crop{index:02d}.png")
            Image.fromarray(item["crop"]).save(crop_path)
            crop_url = f"/jobs/{job_id}/doc/crop{index:02d}.png"
        crop_paths.append(crop_path)
        slots.append((item, index, crop_path, crop_url))

    preds = predict_files(crop_paths) if crop_paths else []
    frames = []
    structures = []
    for (item, index, crop_path, crop_url), pred in zip(slots, preds):
        s_idx = len(structures)
        out, clip, _ok = recognize_from_pred(
            crop_path, pred, doc_dir, index, f"/jobs/{job_id}/doc/s{index:02d}.png",
            crop_url=crop_url,
        )
        extra_clips = out.pop("_clips", {})
        extra_cdxmls = out.pop("_cdxmls", {})
        for k, cpath in extra_clips.items():
            clips[(0, s_idx, k)] = cpath
        for k, cxml in extra_cdxmls.items():
            cdxmls[(0, s_idx, k)] = cxml
        clips[(0, s_idx)] = clip
        crops[(0, s_idx)] = crop_path
        b = item["box"]
        frames.append({
            "box": [round(float(b[0]), 2), round(float(b[1]), 2), round(float(b[2]), 2), round(float(b[3]), 2)],
            "structure": s_idx,
        })
        structures.append(out)

    reactions = []
    if len(frames) >= 2:
        try:
            reactions = scheme.build_page_reactions(
                frames, structures, det["norm_rgb"],
                px_per_pt=det.get("scale_est") or 2.5,
                preview_scale_x=1.0,
                preview_scale_y=1.0,
            )
        except Exception:
            reactions = []

    page_view = {
        "page": 1,
        "source": source_url,
        "width": width,
        "height": height,
        "page_mode": "image",
        "frames": frames,
        "structures": structures,
        "reactions": reactions,
    }

    if 1 <= len(reactions) <= 2:
        try:
            updated_rxn, rclip = scheme.assemble_and_render_reaction(
                models(), page, page_view, reactions[0],
                lambda sidx, sel: cdxmls.get((0, sidx, sel), ""),
                doc_dir, "rxn00", f"/jobs/{job_id}/doc",
            )
            reactions[0] = updated_rxn
            if rclip:
                rxn_clips[(0, 0)] = rclip
        except Exception:
            pass

    view = {
        "status": "rejected",
        "kind": "image",
        "reason": "",
        "pages": [page_view],
    }
    refresh_status(view)
    return view, clips, crops, cdxmls, rxn_clips


def recognize(src, name, kind_hint):
    page.ensure_dirs()
    job_id = time.strftime("%H%M%S") + f"{int(time.time() * 1000) % 1000:03d}"
    folder = os.path.join(JOBS, job_id)
    os.makedirs(folder, exist_ok=True)
    ext = extension_of(name)
    JOB["serial"] = {}
    crops = {}
    cdxmls = {}
    rxn_clips = {}
    if ext == ".pdf" or kind_hint == "pdf":
        stored = os.path.join(folder, "upload.pdf")
        if os.path.abspath(src) != os.path.abspath(stored):
            shutil.copyfile(src, stored)
        view, clips, crops, cdxmls, rxn_clips = read_pdf(stored, folder, job_id)
        JOB["source"] = stored
    else:
        staged = stage_image(src, folder)
        view, clips, crops, cdxmls, rxn_clips = read_image(staged, folder, job_id, safe_name(name))
        doc_dir = os.path.join(folder, "doc")
        JOB["serial"][doc_dir] = max(JOB["serial"].get(doc_dir, -1), len(view["pages"][0]["structures"]) - 1)
        JOB["source"] = os.path.join(doc_dir, "source" + os.path.splitext(staged)[1].lower())
    view["name"] = safe_name(name)
    view["id"] = job_id
    JOB["id"] = job_id
    JOB["clips"] = clips
    JOB["cdxmls"] = cdxmls
    JOB["rxn_clips"] = rxn_clips
    JOB["crops"] = crops
    JOB["view"] = view
    JOB["folder"] = folder
    JOB["kind"] = view.get("kind", "")
    return view


def box_overlap(a, b):
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    area_a = max(1e-6, (a[2] - a[0]) * (a[3] - a[1]))
    area_b = max(1e-6, (b[2] - b[0]) * (b[3] - b[1]))
    return inter / (area_a + area_b - inter), inter / area_b


def refresh_status(view):
    kept = pending = review = rxns = 0
    for page_view in view.get("pages") or []:
        rxns += len(page_view.get("reactions") or [])
        for frame in page_view.get("frames") or []:
            structure = page_view["structures"][frame["structure"]]
            kept += 1 if structure.get("ok") else 0
            review += 1 if structure.get("ok") and structure.get("review") else 0
            pending += 1 if structure.get("pending") else 0
    note = f"其中 {review} 个需复核。" if review else ""
    note += f"另有 {pending} 个框待确认。" if pending else ""
    rxn_note = f"检出 {rxns} 步反应。" if rxns else ""
    if kept:
        view["status"], view["reason"] = "ready", f"收下 {kept} 个结构。{rxn_note}{note}"
    elif any(page_view.get("frames") for page_view in view.get("pages") or []):
        view["status"], view["reason"] = "rejected", f"这些框没有通过识别。{note}"
    else:
        view["status"] = "rejected"
        if not view.get("reason"):
            view["reason"] = "没有找到结构式。"


def _invalidate_reactions_for_frame(page_index, frame_index):
    view = JOB.get("view")
    if not view:
        return
    page_view = view["pages"][page_index]
    for r_idx, rxn in enumerate(page_view.get("reactions") or []):
        members = set(rxn.get("reactants") or []) | set(rxn.get("agents") or []) | set(rxn.get("products") or [])
        if frame_index in members:
            rxn["reaction_smiles"] = scheme.compute_reaction_smiles(page_view, rxn)
            rxn["render"] = ""
            rxn["ok"] = False
            JOB.get("rxn_clips", {}).pop((page_index, r_idx), None)


def select_candidate_for_frame(page_index, frame_index, candidate_index):
    """Record user's active candidate choice so reaction assembly uses it."""
    view = JOB.get("view")
    if not view:
        raise ValueError("先打开一份文件。")
    page_view = view["pages"][page_index]
    frame = page_view["frames"][frame_index]
    st = page_view["structures"][frame["structure"]]
    cands = st.get("candidates") or []
    sel = max(0, min(int(candidate_index), max(0, len(cands) - 1)))
    st["selected_candidate"] = sel
    _invalidate_reactions_for_frame(page_index, frame_index)
    return view


def render_reaction_on_page(page_index, rxn_index, updates=None):
    """Create or update a reaction step and render its ACS1996 ChemDraw preview & VjCD clip."""
    view = JOB.get("view")
    if not view:
        raise ValueError("先打开一份文件。")
    page_view = view["pages"][page_index]
    reactions = page_view.setdefault("reactions", [])
    updates = updates or {}

    if updates.get("create"):
        rxn = {
            "id": len(reactions),
            "label": f"步骤 {len(reactions) + 1}",
            "arrow_kind": updates.get("arrow_kind") or "forward",
            "arrow_dir": "right",
            "arrow_box": [],
            "reactants": [int(i) for i in (updates.get("reactants") or [])],
            "agents": [int(i) for i in (updates.get("agents") or [])],
            "products": [int(i) for i in (updates.get("products") or [])],
            "above_text": str(updates.get("above_text") or ""),
            "below_text": str(updates.get("below_text") or ""),
            "render": "",
            "reaction_smiles": "",
            "rxn": "",
            "ok": False,
        }
        rxn["reaction_smiles"] = scheme.compute_reaction_smiles(page_view, rxn)
        reactions.append(rxn)
        rxn_index = len(reactions) - 1
        refresh_status(view)
        if not rxn["reactants"] and not rxn["products"]:
            view["focus_reaction"] = {"page": page_index, "reaction": rxn_index}
            return view
    else:
        rxn = reactions[rxn_index]
        for key in ("reactants", "agents", "products"):
            if key in updates and updates[key] is not None:
                rxn[key] = [int(i) for i in updates[key]]
        for key in ("above_text", "below_text", "arrow_kind"):
            if key in updates and updates[key] is not None:
                rxn[key] = str(updates[key])

    folder, job_id = JOB["folder"], view["id"]
    if view.get("kind") == "pdf":
        number = page_view["page"]
        out_dir = os.path.join(folder, f"p{number}")
        url_prefix = f"/jobs/{job_id}/p{number}"
    else:
        out_dir = os.path.join(folder, "doc")
        url_prefix = f"/jobs/{job_id}/doc"

    serial_idx = next_index(out_dir)
    stem = f"rxn{rxn_index:02d}_{serial_idx:02d}"
    cdxml_store = JOB.get("cdxmls") or {}
    updated_rxn, clip_path = scheme.assemble_and_render_reaction(
        models(), page, page_view, rxn,
        lambda sidx, sel: cdxml_store.get((page_index, sidx, sel), ""),
        out_dir, stem, url_prefix,
    )
    reactions[rxn_index] = updated_rxn
    if clip_path:
        JOB.setdefault("rxn_clips", {})[(page_index, rxn_index)] = clip_path
    view["focus_reaction"] = {"page": page_index, "reaction": rxn_index}
    return view


def recognize_box(page_index, box):
    """Recognize a box the user drew on the source preview (preview pixels)."""
    view = JOB.get("view")
    if not view:
        raise ValueError("先打开一份文件。")
    page_view = view["pages"][page_index]
    x0, x1 = sorted((float(box[0]), float(box[2])))
    y0, y1 = sorted((float(box[1]), float(box[3])))
    x0, y0 = max(0.0, x0), max(0.0, y0)
    x1, y1 = min(float(page_view["width"]), x1), min(float(page_view["height"]), y1)
    if x1 - x0 < 8 or y1 - y0 < 8:
        raise ValueError("框太小了，再框大一点。")
    folder, job_id = JOB["folder"], view["id"]
    if view.get("kind") == "pdf":
        number = page_view["page"]
        scale = page_view.get("scale") or PREVIEW_SCALE
        page_dir = os.path.join(folder, f"p{number}")
        doc = fitz.open(JOB["source"])
        try:
            bounds = list(doc[number - 1].rect)
        finally:
            doc.close()
        box_pt = [max(bounds[0], x0 / scale), max(bounds[1], y0 / scale),
                  min(bounds[2], x1 / scale), min(bounds[3], y1 / scale)]
        index = next_index(page_dir)
        crop = os.path.join(page_dir, f"crop{index:02d}.png")
        page.crop_page(JOB["source"], number - 1, box_pt, crop, scale=4.0)
        url = f"/jobs/{job_id}/p{number}/s{index:02d}.png"
        crop_url = f"/jobs/{job_id}/p{number}/crop{index:02d}.png"
        extra = {"pt": box_pt}
    else:
        page_dir = os.path.join(folder, "doc")
        index = next_index(page_dir)
        crop = os.path.join(page_dir, f"crop{index:02d}.png")
        with Image.open(JOB["source"]) as image:
            image.convert("RGB").crop((int(x0), int(y0), int(round(x1)), int(round(y1)))).save(crop)
        url = f"/jobs/{job_id}/doc/s{index:02d}.png"
        crop_url = f"/jobs/{job_id}/doc/crop{index:02d}.png"
        extra = {}
    out, clip, _ok = recognize_crop(crop, page_dir, index, url, crop_url=crop_url)
    out["manual"] = True
    extra_clips = out.pop("_clips", {})
    extra_cdxmls = out.pop("_cdxmls", {})
    structures = page_view["structures"]
    frames = page_view["frames"]
    structure_index = len(structures)
    structures.append(out)
    JOB["clips"][(page_index, structure_index)] = clip
    for k, cpath in extra_clips.items():
        JOB["clips"][(page_index, structure_index, k)] = cpath
    for k, cxml in extra_cdxmls.items():
        JOB.setdefault("cdxmls", {})[(page_index, structure_index, k)] = cxml
    JOB["crops"][(page_index, structure_index)] = crop
    new_frame = {"box": [round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2)],
                 "structure": structure_index, "manual": True, **extra}
    replaced = None
    for frame_index, frame in enumerate(frames):
        iou, covered = box_overlap(new_frame["box"], frame["box"])
        if iou >= 0.5 or covered >= 0.7:
            replaced = frame_index
            break
    if replaced is None:
        frames.append(new_frame)
        replaced = len(frames) - 1
    else:
        frames[replaced] = new_frame
    _invalidate_reactions_for_frame(page_index, replaced)
    refresh_status(view)
    view["focus"] = {"page": page_index, "frame": replaced}
    return view


def deep_recognize_frame(page_index, frame_index):
    """Run escalated 4-engine consensus (including DECIMER + COMO + TTA) on one frame."""
    view = JOB.get("view")
    if not view:
        raise ValueError("先打开一份文件。")
    page_view = view["pages"][page_index]
    frame = page_view["frames"][frame_index]
    old_struct_idx = frame["structure"]
    folder, job_id = JOB["folder"], view["id"]
    crop = JOB.get("crops", {}).get((page_index, old_struct_idx), "")
    old_st = page_view["structures"][old_struct_idx] if old_struct_idx < len(page_view["structures"]) else {}
    crop_url = old_st.get("crop_url") or ""
    if view.get("kind") == "pdf":
        number = page_view["page"]
        page_dir = os.path.join(folder, f"p{number}")
        index = next_index(page_dir)
        if not crop or not os.path.isfile(crop):
            box_pt = frame.get("pt")
            if not box_pt:
                scale = page_view.get("scale") or PREVIEW_SCALE
                b = frame["box"]
                box_pt = [b[0] / scale, b[1] / scale, b[2] / scale, b[3] / scale]
            crop = os.path.join(page_dir, f"crop{index:02d}.png")
            page.crop_page(JOB["source"], number - 1, box_pt, crop, scale=4.0)
            crop_url = f"/jobs/{job_id}/p{number}/crop{index:02d}.png"
        url = f"/jobs/{job_id}/p{number}/s{index:02d}.png"
    else:
        page_dir = os.path.join(folder, "doc")
        index = next_index(page_dir)
        if not crop or not os.path.isfile(crop):
            b = frame["box"]
            crop = os.path.join(page_dir, f"crop{index:02d}.png")
            with Image.open(JOB["source"]) as image:
                image.convert("RGB").crop((int(b[0]), int(b[1]), int(round(b[2])), int(round(b[3])))).save(crop)
            crop_url = f"/jobs/{job_id}/doc/crop{index:02d}.png"
        url = f"/jobs/{job_id}/doc/s{index:02d}.png"

    out, clip, _ok = recognize_crop(crop, page_dir, index, url, include_decimer=True, force_escalate=True, crop_url=crop_url)
    if frame.get("manual"):
        out["manual"] = True
    extra_clips = out.pop("_clips", {})
    extra_cdxmls = out.pop("_cdxmls", {})
    structures = page_view["structures"]
    new_struct_idx = len(structures)
    structures.append(out)
    JOB["clips"][(page_index, new_struct_idx)] = clip
    for k, cpath in extra_clips.items():
        JOB["clips"][(page_index, new_struct_idx, k)] = cpath
    for k, cxml in extra_cdxmls.items():
        JOB.setdefault("cdxmls", {})[(page_index, new_struct_idx, k)] = cxml
    JOB["crops"][(page_index, new_struct_idx)] = crop
    frame["structure"] = new_struct_idx
    _invalidate_reactions_for_frame(page_index, frame_index)
    refresh_status(view)
    view["focus"] = {"page": page_index, "frame": frame_index}
    return view


def dib_to_png(dib):
    bi_size = struct.unpack_from("<I", dib, 0)[0]
    bit_count = struct.unpack_from("<H", dib, 14)[0]
    compression = struct.unpack_from("<I", dib, 16)[0]
    clr_used = struct.unpack_from("<I", dib, 32)[0]
    extra = 0
    if bit_count <= 8:
        extra = (clr_used or (1 << bit_count)) * 4
    elif compression == 3 and bi_size == 40:
        extra = 12
    offset = 14 + bi_size + extra
    blob = struct.pack("<2sIHHI", b"BM", 14 + len(dib), 0, 0, offset) + dib
    image = Image.open(BytesIO(blob))
    out = BytesIO()
    image.convert("RGB").save(out, "PNG")
    return out.getvalue()


def clipboard_png():
    import win32clipboard
    win32clipboard.OpenClipboard()
    try:
        png_fmt = win32clipboard.RegisterClipboardFormat("PNG")
        if win32clipboard.IsClipboardFormatAvailable(png_fmt):
            data = win32clipboard.GetClipboardData(png_fmt)
            return bytes(data)
        if not win32clipboard.IsClipboardFormatAvailable(win32clipboard.CF_DIB):
            return None
        dib = win32clipboard.GetClipboardData(win32clipboard.CF_DIB)
    finally:
        win32clipboard.CloseClipboard()
    try:
        return dib_to_png(bytes(dib))
    except Exception:
        return None


def clipboard_sequence():
    return int(__import__("ctypes").windll.user32.GetClipboardSequenceNumber())


def host_running():
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        out = subprocess.check_output(
            ["tasklist", "/FI", "IMAGENAME eq ScreenClippingHost.exe", "/NH"],
            creationflags=flags,
        )
    except Exception:
        return False
    return b"ScreenClippingHost" in out


def find_hwnd():
    return int(__import__("ctypes").windll.user32.FindWindowW(None, TITLE))


def place_window(show):
    import ctypes
    user32 = ctypes.windll.user32
    hwnd = find_hwnd()
    if not hwnd:
        return
    user32.ShowWindow(hwnd, 9 if show else 6)
    if show:
        user32.keybd_event(0x12, 0, 0, 0)
        user32.keybd_event(0x12, 0, 2, 0)
        user32.SetForegroundWindow(hwnd)


def wait_snip():
    before = clipboard_sequence()
    subprocess.Popen(["explorer.exe", "ms-screenclip:"])
    saw = False
    deadline = time.time() + 90
    while time.time() < deadline:
        if host_running():
            saw = True
        if clipboard_sequence() != before:
            image = clipboard_png()
            if image:
                return image, ""
        if saw and not host_running():
            time.sleep(0.8)
            if clipboard_sequence() != before:
                image = clipboard_png()
                if image:
                    return image, ""
            return None, "截图取消了。"
        time.sleep(0.2)
    return None, "等截图超时了。"


def save_snip(image):
    job_id = time.strftime("%H%M%S") + f"{int(time.time() * 1000) % 1000:03d}"
    folder = os.path.join(JOBS, job_id)
    os.makedirs(folder, exist_ok=True)
    dest = os.path.join(folder, "snip.png")
    open(dest, "wb").write(image)
    return job_id, dest


class Api:
    def capture(self):
        if LOCK.locked():
            return {"ok": False, "reason": "等这一份识别完。"}
        place_window(False)
        time.sleep(0.35)
        try:
            image, reason = wait_snip()
        finally:
            place_window(True)
        if not image:
            return {"ok": False, "reason": reason or "没有截到图。"}
        job_id, _dest = save_snip(image)
        return {"ok": True, "id": job_id, "name": "截图.png", "url": f"/jobs/{job_id}/snip.png"}

    def choose_file(self):
        import webview
        if self_window() is None:
            return {"ok": False, "reason": "窗口还没准备好。"}
        picked = self_window().create_file_dialog(
            webview.FileDialog.OPEN,
            allow_multiple=False,
            file_types=("PDF 或图片 (*.pdf;*.png;*.jpg;*.jpeg;*.webp;*.bmp;*.tif;*.tiff)",),
        )
        if not picked:
            return {"ok": False, "reason": ""}
        return {"ok": True, "path": picked[0]}


WINDOW = None


def self_window():
    return WINDOW


def copy_structure(kind, text, clip_file):
    import win32clipboard
    win32clipboard.OpenClipboard()
    try:
        win32clipboard.EmptyClipboard()
        if kind in ("mol", "rxn_cdx") and clip_file and os.path.isfile(clip_file):
            fmt = win32clipboard.RegisterClipboardFormat("ChemDraw Interchange Format")
            win32clipboard.SetClipboardData(fmt, open(clip_file, "rb").read())
            if text:
                win32clipboard.SetClipboardData(13, text)
            return "已放入 ChemDraw，可直接粘贴整条反应式。" if kind == "rxn_cdx" else "已放入 ChemDraw，可直接粘贴。"
        win32clipboard.SetClipboardData(13, text)
        return "已复制文本。"
    finally:
        win32clipboard.CloseClipboard()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def send_json(self, payload, code=200):
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        if path == "/api/launch-file":
            self.send_json({"path": LAUNCH_FILE})
            return
        if path in ("/", "/index.html"):
            target = os.path.join(APP, "index.html")
        elif path.startswith("/jobs/"):
            target = url_to_file(path)
        else:
            target = ""
        if not target or not os.path.isfile(target):
            self.send_error(404)
            return
        data = open(target, "rb").read()
        kind = "text/html; charset=utf-8"
        if target.endswith(".png"):
            kind = "image/png"
        elif target.endswith((".jpg", ".jpeg")):
            kind = "image/jpeg"
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        if parsed.path == "/api/copy":
            self.copy(body)
            return
        if parsed.path == "/api/open":
            self.open_bytes(parsed, body)
            return
        if parsed.path == "/api/open-path":
            self.open_path(body)
            return
        if parsed.path == "/api/recognize":
            self.recognize_saved(body)
            return
        if parsed.path == "/api/recognize-box":
            self.recognize_drawn(body)
            return
        if parsed.path == "/api/deep-recognize":
            self.deep_recognize(body)
            return
        if parsed.path == "/api/select-candidate":
            self.select_candidate(body)
            return
        if parsed.path == "/api/render-reaction":
            self.render_reaction(body)
            return
        self.send_error(404)

    def select_candidate(self, body):
        try:
            payload = json.loads(body.decode("utf-8"))
            page_index = int(payload.get("page"))
            frame_index = int(payload.get("frame"))
            cand_index = int(payload.get("candidate") or 0)
        except Exception:
            self.send_json({"ok": False, "message": "参数读不出来。"}, 400)
            return
        try:
            view = select_candidate_for_frame(page_index, frame_index, cand_index)
            self.send_json({"ok": True, "view": view})
        except (ValueError, IndexError, KeyError) as exc:
            self.send_json({"ok": False, "message": str(exc) or "没有这一框。"}, 400)

    def render_reaction(self, body):
        try:
            payload = json.loads(body.decode("utf-8"))
            page_index = int(payload.get("page"))
            rxn_index = int(payload.get("reaction") or 0)
        except Exception:
            self.send_json({"ok": False, "message": "反应步骤参数读不出来。"}, 400)
            return
        if not LOCK.acquire(blocking=False):
            self.send_json({"ok": False, "message": "等这一份识别完。"}, 409)
            return
        try:
            view = on_sta(render_reaction_on_page, page_index, rxn_index, payload)
            self.send_json({"ok": True, "view": view})
        except (ValueError, IndexError, KeyError) as exc:
            self.send_json({"ok": False, "message": str(exc) or "没有这条反应步骤。"}, 400)
        except Exception as exc:
            self.send_json({"ok": False, "message": str(exc)[:180]}, 500)
        finally:
            LOCK.release()

    def deep_recognize(self, body):
        try:
            payload = json.loads(body.decode("utf-8"))
            page_index = int(payload.get("page"))
            frame_index = int(payload.get("frame"))
        except Exception:
            self.send_json({"ok": False, "message": "参数读不出来。"}, 400)
            return
        if not LOCK.acquire(blocking=False):
            self.send_json({"ok": False, "message": "等这一份识别完。"}, 409)
            return
        try:
            view = on_sta(deep_recognize_frame, page_index, frame_index)
            self.send_json({"ok": True, "view": view})
        except (ValueError, IndexError, KeyError) as exc:
            self.send_json({"ok": False, "message": str(exc) or "没有这一框。"}, 400)
        except Exception as exc:
            self.send_json({"ok": False, "message": str(exc)[:180]}, 500)
        finally:
            LOCK.release()

    def recognize_drawn(self, body):
        try:
            payload = json.loads(body.decode("utf-8"))
            page_index = int(payload.get("page"))
            box = [float(value) for value in payload.get("box")][:4]
            if len(box) != 4:
                raise ValueError
        except Exception:
            self.send_json({"ok": False, "message": "框的位置读不出来。"}, 400)
            return
        if not LOCK.acquire(blocking=False):
            self.send_json({"ok": False, "message": "等这一份识别完。"}, 409)
            return
        try:
            view = on_sta(recognize_box, page_index, box)
            self.send_json({"ok": True, "view": view})
        except (ValueError, IndexError, KeyError) as exc:
            self.send_json({"ok": False, "message": str(exc) or "没有这一页。"}, 400)
        except Exception as exc:
            self.send_json({"ok": False, "message": str(exc)[:180]}, 500)
        finally:
            LOCK.release()

    def copy(self, body):
        try:
            payload = json.loads(body.decode("utf-8"))
        except Exception:
            self.send_json({"ok": False, "message": "复制内容读不出来。"}, 400)
            return
        view = JOB.get("view") or {}
        kind = payload.get("kind") or "mol"
        if kind in ("rxn_cdx", "rxn_smiles", "rxn_block"):
            try:
                page_index = int(payload.get("page"))
                rxn_index = int(payload.get("reaction"))
                rxn = (view["pages"][page_index].get("reactions") or [])[rxn_index]
            except Exception:
                self.send_json({"ok": False, "message": "没有这条反应式。"}, 404)
                return
            if kind == "rxn_smiles":
                text = rxn.get("reaction_smiles") or ""
                clip = ""
            elif kind == "rxn_block":
                text = rxn.get("rxn") or ""
                clip = ""
            else:
                text = rxn.get("rxn") or ""
                clip = JOB.get("rxn_clips", {}).get((page_index, rxn_index), "")
                if not clip or not os.path.isfile(clip):
                    self.send_json({"ok": False, "message": "请先渲染这条反应式再复制。"}, 400)
                    return
            try:
                message = copy_structure(kind, text, clip)
            except Exception as exc:
                self.send_json({"ok": False, "message": str(exc)[:160]}, 500)
                return
            self.send_json({"ok": True, "message": message})
            return
        try:
            page_index = int(payload.get("page"))
            structure_index = int(payload.get("structure"))
            structure = view["pages"][page_index]["structures"][structure_index]
        except Exception:
            self.send_json({"ok": False, "message": "没有这份结果。"}, 404)
            return
        cand_idx = int(payload.get("candidate") or 0)
        cands = structure.get("candidates") or []
        chosen = cands[cand_idx] if (0 <= cand_idx < len(cands)) else structure
        text = chosen.get("mol") if kind == "mol" else chosen.get(kind) or ""
        clip = JOB.get("clips", {}).get((page_index, structure_index, cand_idx)) or JOB.get("clips", {}).get((page_index, structure_index), "")
        try:
            message = copy_structure(kind, text, clip)
        except Exception as exc:
            self.send_json({"ok": False, "message": str(exc)[:160]}, 500)
            return
        self.send_json({"ok": True, "message": message})

    def open_bytes(self, parsed, body):
        name = safe_name(parse_qs(parsed.query).get("name", ["upload"])[0])
        ext = extension_of(name)
        if ext not in ALLOWED or len(body) < 32:
            self.send_json({"status": "failed", "name": name, "reason": "只收 PDF 和常见图片。", "pages": []})
            return
        if not LOCK.acquire(blocking=False):
            self.send_json({"status": "failed", "name": name, "reason": "等这一份识别完。", "pages": []}, 409)
            return
        folder = os.path.join(JOBS, "incoming")
        os.makedirs(folder, exist_ok=True)
        src = os.path.join(folder, "upload" + ext)
        try:
            open(src, "wb").write(body)
            self.send_json(on_sta(recognize, src, name, "pdf" if ext == ".pdf" else "image"))
        except Exception as exc:
            self.send_json({"status": "failed", "name": name, "reason": str(exc)[:180], "pages": []}, 500)
        finally:
            LOCK.release()

    def open_path(self, body):
        try:
            payload = json.loads(body.decode("utf-8"))
            src = payload.get("path") or ""
        except Exception:
            self.send_json({"status": "failed", "reason": "路径读不出来。", "pages": []}, 400)
            return
        ext = extension_of(src)
        if ext not in ALLOWED or not os.path.isfile(src):
            self.send_json({"status": "failed", "name": safe_name(src), "reason": "只收 PDF 和常见图片。", "pages": []})
            return
        if not LOCK.acquire(blocking=False):
            self.send_json({"status": "failed", "name": safe_name(src), "reason": "等这一份识别完。", "pages": []}, 409)
            return
        try:
            self.send_json(on_sta(recognize, src, os.path.basename(src), "pdf" if ext == ".pdf" else "image"))
        except Exception as exc:
            self.send_json({"status": "failed", "name": safe_name(src), "reason": str(exc)[:180], "pages": []}, 500)
        finally:
            LOCK.release()

    def recognize_saved(self, body):
        try:
            payload = json.loads(body.decode("utf-8"))
            job_id = payload.get("id") or ""
        except Exception:
            self.send_json({"status": "failed", "reason": "截图编号读不出来。", "pages": []}, 400)
            return
        src = os.path.join(JOBS, job_id, "snip.png")
        jobs = os.path.normpath(JOBS)
        full = os.path.normpath(src)
        if not full.startswith(jobs + os.sep) or not os.path.isfile(full):
            self.send_json({"status": "failed", "reason": "截图文件不在了。", "pages": []}, 404)
            return
        if not LOCK.acquire(blocking=False):
            self.send_json({"status": "failed", "name": "截图.png", "reason": "等这一份识别完。", "pages": []}, 409)
            return
        try:
            self.send_json(on_sta(recognize, full, "截图.png", "image"))
        except Exception as exc:
            self.send_json({"status": "failed", "name": "截图.png", "reason": str(exc)[:180], "pages": []}, 500)
        finally:
            LOCK.release()


def bind():
    import socket
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler, bind_and_activate=False)
    server.allow_reuse_address = False
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        server.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    server.server_bind()
    server.server_activate()
    return server


def check(path):
    view = recognize(path, os.path.basename(path), "pdf" if path.lower().endswith(".pdf") else "image")
    atoms = [item.get("n_atoms") for page in view["pages"] for item in page["structures"]]
    print(view["status"], view["reason"], "atoms", atoms)


def launch_file_from_argv():
    for arg in sys.argv[1:]:
        if arg.startswith("-"):
            continue
        if os.path.isfile(arg):
            return os.path.abspath(arg)
    return ""


def main():
    global LAUNCH_FILE
    os.makedirs(JOBS, exist_ok=True)
    page.ensure_dirs()
    if len(sys.argv) >= 3 and sys.argv[1] == "--check":
        check(sys.argv[2])
        return
    LAUNCH_FILE = launch_file_from_argv()
    try:
        server = bind()
    except OSError:
        if LAUNCH_FILE:
            import ctypes
            ctypes.windll.user32.MessageBoxW(
                0,
                "结构式提取已经在运行。\n请先关掉它，再从右键打开这个文件。",
                TITLE,
                0x40,
            )
            return
        import webview
        webview.create_window(TITLE, html="<p style='font-family:sans-serif;padding:24px'>提取窗口已经在运行。</p>", width=480, height=180)
        webview.start(gui="edgechromium")
        return
    start_sta()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    import webview
    global WINDOW
    api = Api()
    WINDOW = webview.create_window(TITLE, url=f"http://127.0.0.1:{PORT}/", js_api=api, width=1280, height=860, text_select=True)
    WINDOW.events.closed += lambda: (consensus.close_workers(), server.shutdown())
    webview.start(gui="edgechromium")


if __name__ == "__main__":
    main()
