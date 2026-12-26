# -*- coding: utf-8 -*-
"""Zero-SFT multi-engine consensus, upright-safe TTA, and valence repair for
complex bridged rings, spiro rings, and cages.

Engines combined without fine-tuning:
  1. MolNexTR (original + pad_wide + +/-8 deg upright-safe TTA + colored-ink norm)
  2. MolScribe (graph + superatoms)
  3. COMO (Tanimoto-RL graph + postprocess, optional if checkpoint present)
  4. DECIMER 2.7.1 (CPU subprocess specialist for Deep Solve, 0 MB VRAM, optional)
"""
from __future__ import annotations

import atexit
import collections
import json
import math
import os
import subprocess
import tempfile
import threading

import cv2
import numpy as np
from rdkit import Chem, RDLogger

RDLogger.DisableLog("rdApp.*")

ROOT = os.path.dirname(os.path.abspath(__file__))
PROTO = os.path.join(os.path.dirname(ROOT), "intake-prototypes")

BASE_WEIGHTS = {
    "decimer": 1.45,
    "decimer_beam": 0.35,
    "molnextr": 1.05,
    "molscribe": 1.02,
    "como": 0.90,
    "molnextr_pad": 0.55,
    "molnextr_ink": 0.55,
    "molnextr_rot8": 0.45,
    "molnextr_rot-8": 0.45,
    "repair": 0.55,
}

FAMILY_NAMES = {
    "molnextr": "MN",
    "molscribe": "MS",
    "como": "CO",
    "decimer": "DEC",
}


def _como_ckpt():
    env = os.environ.get("COMO_CKPT", "").strip().strip('"')
    local = os.path.join(os.environ.get("LOCALAPPDATA", ""), "StructureIntake", "models", "como_tanimoto.pth")
    legacy = r"D:\AI_Tools\models\COMO\models\tanimoto\best.pth"
    for p in (env, legacy, local):
        if p and os.path.isfile(p):
            return p
    return ""


def _decimer_paths():
    py = os.environ.get("DECIMER_PYTHON", "").strip().strip('"') or r"D:\AI_Tools\decimer\.venv\Scripts\python.exe"
    model_dir = os.environ.get("DECIMER_MODEL_DIR", "").strip().strip('"') or r"D:\AI_Tools\models\DECIMER-V2\DECIMER_model"
    pystow_home = os.path.dirname(os.path.dirname(model_dir)) if os.path.isdir(model_dir) else r"D:\AI_Tools\models"
    if os.path.isfile(py) and os.path.isdir(model_dir):
        return py, pystow_home
    return "", ""


def complexity_tags(block="", smiles=""):
    """Classify ring topology (bridged, spiro, cage, heteroatom-rich) via RDKit SSSR."""
    mol = None
    if block:
        mol = Chem.MolFromMolBlock(block, sanitize=False)
    if (mol is None or mol.GetNumAtoms() == 0) and smiles:
        mol = Chem.MolFromSmiles(smiles, sanitize=False)
    if mol is None or mol.GetNumAtoms() == 0:
        return {"bridged": False, "spiro": False, "cage": False, "hetero_complex": False, "n_rings": 0, "tags": []}

    try:
        Chem.FastFindRings(mol)
        ri = mol.GetRingInfo()
        atom_rings = [set(r) for r in ri.AtomRings()]
    except Exception:
        atom_rings = []

    n_rings = len(atom_rings)
    bridged_pairs = 0
    spiro_pairs = 0
    for i in range(n_rings):
        for j in range(i + 1, n_rings):
            shared = len(atom_rings[i] & atom_rings[j])
            if shared >= 3:
                bridged_pairs += 1
            elif shared == 1:
                spiro_pairs += 1

    atom_ring_deg = collections.Counter()
    for r in atom_rings:
        for a in r:
            atom_ring_deg[a] += 1
    max_ring_deg = max(atom_ring_deg.values(), default=0)

    bridged = bridged_pairs >= 1
    spiro = spiro_pairs >= 1
    cage = (n_rings >= 4 and bridged) or bridged_pairs >= 2 or max_ring_deg >= 3
    hetero_ring = any(
        mol.GetAtomWithIdx(a).GetAtomicNum() not in (0, 1, 6)
        for r in atom_rings
        for a in r
    )

    tags = []
    if cage:
        tags.append("杂原子笼状骨架" if hetero_ring else "笼状骨架")
    elif bridged:
        tags.append("杂原子桥环" if hetero_ring else "桥环")
    if spiro:
        tags.append("杂原子螺环" if (hetero_ring and not bridged and not cage) else "螺环")

    return {
        "bridged": bridged,
        "spiro": spiro,
        "cage": cage,
        "hetero_complex": bool(hetero_ring and (bridged or spiro or cage)),
        "n_rings": n_rings,
        "tags": tags,
    }


def has_colored_ink(crop_path):
    """Detect whether a crop uses colored heteroatoms/highlights (e.g. Nature red/blue schemes)."""
    img = cv2.imread(crop_path)
    if img is None:
        return False
    b, g, r = img[:, :, 0].astype(np.int16), img[:, :, 1].astype(np.int16), img[:, :, 2].astype(np.int16)
    cmin = np.minimum(np.minimum(b, g), r)
    cmax = np.maximum(np.maximum(b, g), r)
    dark = cmin < 175
    colored = dark & ((cmax - cmin) > 35)
    n_dark = int(dark.sum())
    return n_dark >= 20 and (int(colored.sum()) / n_dark) >= 0.004


def make_tta_views(crop_path, work_dir):
    """Create upright-safe geometric & ink-normalized TTA variants. Returns list of (tag, path, angle_deg)."""
    img = cv2.imread(crop_path)
    if img is None:
        return []
    h, w = img.shape[:2]
    stem = os.path.splitext(os.path.basename(crop_path))[0]
    os.makedirs(work_dir, exist_ok=True)
    views = []

    # 1. Wide white border pad (shifts Swin patch boundaries, prevents label edge clipping)
    pad_y = max(12, int(round(h * 0.28)))
    pad_x = max(12, int(round(w * 0.28)))
    padded = cv2.copyMakeBorder(img, pad_y, pad_y, pad_x, pad_x, cv2.BORDER_CONSTANT, value=(255, 255, 255))
    p_pad = os.path.join(work_dir, f"{stem}_pad.png")
    cv2.imwrite(p_pad, padded)
    views.append(("molnextr_pad", p_pad, 0.0))

    # 2. Small +/-8 deg rotations (breaks crossing-bond overlap while keeping text legible)
    big_h, big_w = padded.shape[:2]
    for angle, tag in ((8.0, "molnextr_rot8"), (-8.0, "molnextr_rot-8")):
        M = cv2.getRotationMatrix2D((big_w / 2.0, big_h / 2.0), angle, 1.0)
        rot = cv2.warpAffine(padded, M, (big_w, big_h), borderValue=(255, 255, 255))
        p_rot = os.path.join(work_dir, f"{stem}_{tag}.png")
        cv2.imwrite(p_rot, rot)
        views.append((tag, p_rot, angle))

    # 3. Colored-ink normalization (darkens red/blue O/N atoms & highlights, clears pastel fills)
    if has_colored_ink(crop_path):
        norm = img.copy()
        cmin = norm.min(axis=2)
        cmax = norm.max(axis=2)
        pastel = cmin >= 195
        colored = (cmin < 175) & ((cmax.astype(np.int16) - cmin.astype(np.int16)) > 35)
        norm[pastel] = (255, 255, 255)
        norm[colored] = (0, 0, 0)
        p_ink = os.path.join(work_dir, f"{stem}_ink.png")
        cv2.imwrite(p_ink, norm)
        views.append(("molnextr_ink", p_ink, 0.0))

    return views


def unrotate_molblock(block, angle_deg):
    """Rotate V2000 atom coordinates by -angle_deg around centroid so rotated TTA views stay upright."""
    if not block or abs(angle_deg) < 1e-3 or "V2000" not in block:
        return block
    lines = block.splitlines()
    try:
        n_atoms = int(lines[3][0:3])
    except (IndexError, ValueError):
        return block
    if n_atoms <= 0 or len(lines) < 4 + n_atoms:
        return block
    pts = []
    for i in range(n_atoms):
        try:
            pts.append((float(lines[4 + i][0:10]), float(lines[4 + i][10:20])))
        except ValueError:
            return block
    cx = sum(p[0] for p in pts) / n_atoms
    cy = sum(p[1] for p in pts) / n_atoms
    rad = math.radians(-angle_deg)
    ca, sa = math.cos(rad), math.sin(rad)
    for i, (x, y) in enumerate(pts):
        dx, dy = x - cx, y - cy
        nx = cx + dx * ca - dy * sa
        ny = cy + dx * sa + dy * ca
        lines[4 + i] = f"{nx:10.4f}{ny:10.4f}" + lines[4 + i][20:]
    return "\n".join(lines) + ("\n" if block.endswith("\n") else "")


class ComoEngine:
    """Lazy-loaded COMO predictor running on CUDA alongside MolNexTR/MolScribe."""

    def __init__(self):
        self.model = None
        self.failed = False

    def available(self):
        return bool(_como_ckpt()) and not self.failed

    def _load(self):
        if self.model is not None or self.failed:
            return self.model
        ckpt = _como_ckpt()
        if not ckpt:
            self.failed = True
            return None
        try:
            import torch
            import como
            dev = "cuda" if torch.cuda.is_available() else "cpu"
            print("COMO", dev, flush=True)
            self.model = como.load_model(ckpt, device=dev)
        except Exception as exc:
            print("COMO load failed:", exc, flush=True)
            self.failed = True
            self.model = None
        return self.model

    def predict(self, crop_path):
        import como
        import prototype as page
        model = self._load()
        if model is None:
            return None
        res = como.predict(model, crop_path, beam_size=1, max_len=500, smiles_mode=None)
        if not isinstance(res, dict):
            return None
        syms = res.get("symbols") or []
        coords = res.get("coords") or []
        bmat = res.get("bond_mat")
        atoms = [{"atom_symbol": s, "coords": (float(c[0]), float(c[1]))} for s, c in zip(syms, coords)]
        bonds = []
        if bmat is not None and len(syms) == len(coords):
            n = len(syms)
            for i in range(n):
                for j in range(i + 1, n):
                    v_ij = int(bmat[i][j])
                    v_ji = int(bmat[j][i])
                    if v_ij == 5:
                        bonds.append({"endpoints": (i, j), "bond_type": "solid wedge"})
                    elif v_ji == 5:
                        bonds.append({"endpoints": (j, i), "bond_type": "solid wedge"})
                    elif v_ij == 6:
                        bonds.append({"endpoints": (i, j), "bond_type": "dashed wedge"})
                    elif v_ji == 6:
                        bonds.append({"endpoints": (j, i), "bond_type": "dashed wedge"})
                    elif v_ij in (1, 2, 3, 4):
                        bt = {1: "single", 2: "double", 3: "triple", 4: "aromatic"}[v_ij]
                        bonds.append({"endpoints": (i, j), "bond_type": bt})
        molfile = page.molblock_from_graph(atoms, bonds) if len(atoms) >= 3 else ""
        smi = ""
        try:
            smi = como.inference._result_to_smiles_postprocess(res) or ""
        except Exception:
            smi = ""
        if not smi:
            smi = (res.get("decode_smiles") or "").strip()
        if smi == "<invalid>":
            smi = ""
        ok_graph = bool(res.get("success") and molfile.strip())
        return {
            "molfile": molfile,
            "smiles": smi,
            "confidence": 0.82 if ok_graph else (0.50 if smi else 0.25),
            "atoms": atoms,
            "engine": "como",
        }


_DECIMER_WORKER_SCRIPT = r'''
import json, os, sys
os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "3")
os.environ["TF_ENABLE_ONEDNN_OPTS"] = "0"
from DECIMER import predict_SMILES

sys.stdout.write(json.dumps({"ready": True}) + "\n")
sys.stdout.flush()
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        req = json.loads(line)
        smi = predict_SMILES(req["path"]) or ""
        sys.stdout.write(json.dumps({"ok": True, "smiles": str(smi).strip()}) + "\n")
    except Exception as exc:
        sys.stdout.write(json.dumps({"ok": False, "error": str(exc)[:200]}) + "\n")
    sys.stdout.flush()
'''


class DecimerWorker:
    """In-process decimer-torch (CUDA) Deep Solve engine with TF CPU subprocess fallback."""

    def __init__(self):
        self._proc = None
        self._torch_mod = None
        self._torch_device = None
        self._torch_failed = False
        self._lock = threading.Lock()

    def _import_decimer_torch(self):
        try:
            import decimer_torch
            return decimer_torch
        except ImportError:
            import sys
            cand = r"D:\AI_Tools\decimer-torch\src"
            if os.path.isdir(cand):
                if cand not in sys.path:
                    sys.path.insert(0, cand)
                try:
                    import decimer_torch
                    return decimer_torch
                except Exception:
                    return None
            return None

    def _torch_available(self):
        backend = os.environ.get("DECIMER_BACKEND", "auto").strip().lower()
        if backend == "tf" or self._torch_failed:
            return False
        mod = self._import_decimer_torch()
        if mod is None:
            return False
        try:
            from decimer_torch.weights import resolve_weights_path
            import torch
            resolve_weights_path(hand_drawn=False, dtype=torch.float32)
            return True
        except Exception:
            return False

    def available(self):
        if self._torch_available():
            return True
        if os.environ.get("DECIMER_BACKEND", "auto").strip().lower() == "torch":
            return False
        py, _ = _decimer_paths()
        return bool(py)

    def _ensure_torch(self):
        if self._torch_mod is not None:
            return True
        if self._torch_failed:
            return False
        mod = self._import_decimer_torch()
        if mod is None:
            self._torch_failed = True
            return False
        try:
            import torch
            dev = os.environ.get("DECIMER_TORCH_DEVICE", "").strip()
            if not dev:
                dev = "cuda" if torch.cuda.is_available() else "cpu"
            mod.load_model(hand_drawn=False, device=dev, dtype="fp32")
            self._torch_mod = mod
            self._torch_device = dev
            print(f"decimer-torch {dev}", flush=True)
            return True
        except Exception as exc:
            print("decimer-torch load failed, falling back to TF subprocess:", exc, flush=True)
            self._torch_failed = True
            return False

    def _ensure_tf(self):
        if self._proc is not None and self._proc.poll() is None:
            return True
        py, pystow_home = _decimer_paths()
        if not py:
            return False
        env = os.environ.copy()
        env["PYSTOW_HOME"] = pystow_home
        env["TF_CPP_MIN_LOG_LEVEL"] = "3"
        env["TF_ENABLE_ONEDNN_OPTS"] = "0"
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self._proc = subprocess.Popen(
            [py, "-c", _DECIMER_WORKER_SCRIPT],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            env=env,
            creationflags=flags,
        )
        # Wait for ready banner (TF import takes ~40-60s on first call)
        while True:
            line = self._proc.stdout.readline()
            if not line:
                self.close()
                return False
            try:
                msg = json.loads(line)
                if msg.get("ready"):
                    return True
            except Exception:
                continue

    def _to_candidate(self, smi, engine, confidence):
        smi = (smi or "").strip()
        if not smi:
            return None
        mol = Chem.MolFromSmiles(smi)
        if mol is None or mol.GetNumAtoms() < 3 or mol.GetNumBonds() < 2:
            return None
        return {
            "molfile": "",
            "smiles": Chem.MolToSmiles(mol, isomericSmiles=True),
            "confidence": confidence,
            "atoms": [{"atom_symbol": a.GetSymbol()} for a in mol.GetAtoms()],
            "engine": engine,
            "smiles_only": True,
        }

    def predict_candidates(self, crop_path, beam_size=3):
        backend = os.environ.get("DECIMER_BACKEND", "auto").strip().lower()
        if backend != "tf" and self._torch_available():
            with self._lock:
                if self._ensure_torch():
                    try:
                        cands = self._torch_mod.predict_top_k(
                            crop_path,
                            beam_size=max(1, int(beam_size)),
                            device=self._torch_device,
                            dtype="fp32",
                        )
                        out = []
                        seen_iso = set()
                        for smi, _score in cands:
                            tag = "decimer" if not out else "decimer_beam"
                            conf = 0.88 if not out else 0.72
                            cand = self._to_candidate(smi, tag, conf)
                            if cand is None or cand["smiles"] in seen_iso:
                                continue
                            seen_iso.add(cand["smiles"])
                            out.append(cand)
                            if len(out) >= 3:
                                break
                        if out:
                            return out
                    except Exception as exc:
                        print("decimer-torch predict failed:", exc, flush=True)
            if backend == "torch":
                return []

        with self._lock:
            if not self._ensure_tf():
                return []
            try:
                self._proc.stdin.write(json.dumps({"path": crop_path}) + "\n")
                self._proc.stdin.flush()
                line = self._proc.stdout.readline()
                if not line:
                    self.close()
                    return []
                res = json.loads(line)
            except Exception:
                self.close()
                return []
        smi = (res.get("smiles") or "").strip() if res.get("ok") else ""
        cand = self._to_candidate(smi, "decimer", 0.88)
        return [cand] if cand is not None else []

    def predict(self, crop_path):
        cands = self.predict_candidates(crop_path, beam_size=1)
        return cands[0] if cands else None

    def close(self):
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


COMO_ENGINE = ComoEngine()
DECIMER_WORKER = DecimerWorker()


def close_workers():
    DECIMER_WORKER.close()


atexit.register(close_workers)


def repair_overvalence(block):
    """Conservative 1-bond crossing drop when neutral carbon(s) exceed valence 4.

    Accepts a repaired molblock ONLY if RDKit sanitization succeeds cleanly with
    zero radicals and a single connected fragment.
    """
    if not block or "V2000" not in block:
        return ""
    raw = Chem.MolFromMolBlock(block, sanitize=False)
    if raw is None or raw.GetNumAtoms() < 4:
        return ""
    over = []
    for atom in raw.GetAtoms():
        if atom.GetAtomicNum() == 6 and atom.GetFormalCharge() == 0:
            val = sum(b.GetBondTypeAsDouble() for b in atom.GetBonds())
            if val > 4.0:
                over.append(atom.GetIdx())
    if not over or len(over) > 2:
        return ""

    conf = raw.GetConformer() if raw.GetNumConformers() else None
    candidates = []
    seen_bonds = set()
    for aidx in over:
        for b in raw.GetAtomWithIdx(aidx).GetBonds():
            if b.GetBondType() != Chem.BondType.SINGLE:
                continue
            bi = b.GetIdx()
            if bi in seen_bonds:
                continue
            seen_bonds.add(bi)
            u, v = b.GetBeginAtomIdx(), b.GetEndAtomIdx()
            both_over = 1 if (u in over and v in over) else 0
            blen = 0.0
            if conf is not None:
                p, q = conf.GetAtomPosition(u), conf.GetAtomPosition(v)
                blen = math.hypot(p.x - q.x, p.y - q.y)
            candidates.append((both_over, blen, u, v))
    candidates.sort(reverse=True)

    for _bo, _bl, u, v in candidates[:8]:
        rw = Chem.RWMol(raw)
        rw.RemoveBond(u, v)
        test = rw.GetMol()
        try:
            Chem.SanitizeMol(test)
        except Exception:
            continue
        if any(a.GetNumRadicalElectrons() for a in test.GetAtoms()):
            continue
        if len(Chem.GetMolFrags(test)) != 1:
            continue
        try:
            return Chem.MolToMolBlock(test)
        except Exception:
            continue
    return ""


def _canon_pair(block, smiles="", smiles_only=False):
    import prototype as page
    if smiles_only or not block.strip():
        s = (smiles or "").strip()
        mol = Chem.MolFromSmiles(s) if s else None
        if mol is None or mol.GetNumAtoms() == 0:
            return "", ""
        return Chem.MolToSmiles(mol, isomericSmiles=True), Chem.MolToSmiles(mol, isomericSmiles=False)
    clean_block = page.clear_either_doubles(block)
    derived_smi, _ = page.derived_strings(clean_block, "")
    mol = Chem.MolFromSmiles(derived_smi) if derived_smi else None
    if mol is None:
        mol = Chem.MolFromMolBlock(clean_block)
    if mol is None or mol.GetNumAtoms() == 0:
        return "", ""
    return Chem.MolToSmiles(mol, isomericSmiles=True), Chem.MolToSmiles(mol, isomericSmiles=False)


def _engine_family(engine_tag):
    if engine_tag.startswith("molnextr"):
        return "molnextr"
    if engine_tag.startswith("molscribe"):
        return "molscribe"
    if engine_tag.startswith("como"):
        return "como"
    if engine_tag.startswith("decimer"):
        return "decimer"
    return engine_tag


def _quality_mult(notes):
    if not notes:
        return 1.0
    if any(("价态" in n or "缺键" in n or "没有读出" in n or "异常元素" in n) for n in notes):
        return 0.06
    return 0.25


def solve_complex(
    crop,
    initial_pred,
    models,
    review_fn,
    gate_fn,
    predict_batch_fn,
    include_decimer=False,
    force_escalate=False,
):
    """Run fast-path or multi-engine + TTA consensus and return Top-3 candidates."""
    import prototype as page

    init_block = page.clear_either_doubles(initial_pred.get("molfile") or "")
    init_ok, _ = gate_fn(initial_pred)
    init_notes = review_fn(init_block, initial_pred.get("smiles") or "") if init_ok else ["gate"]
    cplx = complexity_tags(init_block, initial_pred.get("smiles") or "")

    escalate = bool(force_escalate or (not init_ok) or init_notes or cplx["bridged"] or cplx["spiro"] or cplx["cage"])
    if not escalate:
        iso, conn = _canon_pair(init_block, initial_pred.get("smiles") or "", False)
        return {
            "best": dict(initial_pred, engine="molnextr"),
            "candidates": [{
                "engine": "molnextr",
                "label": "MN",
                "pred": dict(initial_pred, engine="molnextr"),
                "notes": init_notes,
                "iso_smi": iso,
                "conn_smi": conn,
                "support_families": ["MN"],
            }],
            "complexity": cplx,
            "agreement": "",
        }

    raw_entries = [("molnextr", dict(initial_pred, engine="molnextr"))]
    tmp_dir = tempfile.mkdtemp(prefix="tta_")
    try:
        # 1. Batched upright-safe TTA on MolNexTR
        views = make_tta_views(crop, tmp_dir)
        if views:
            try:
                tta_preds = predict_batch_fn([v[1] for v in views])
                for (tag, _vp, angle), tpred in zip(views, tta_preds):
                    tp = dict(tpred or {})
                    if abs(angle) > 1e-3 and tp.get("molfile"):
                        tp["molfile"] = unrotate_molblock(tp["molfile"], angle)
                    tp["engine"] = tag
                    raw_entries.append((tag, tp))
            except Exception:
                pass

        # 2. MolScribe
        if os.path.isfile(page.MOLSCRIBE_CKPT):
            try:
                ms = models.predict_image(crop)
                if ms:
                    ms = dict(ms, engine="molscribe")
                    raw_entries.append(("molscribe", ms))
            except Exception:
                pass

        # 3. COMO
        if COMO_ENGINE.available():
            try:
                co = COMO_ENGINE.predict(crop)
                if co:
                    raw_entries.append(("como", co))
            except Exception:
                pass

        # 4. DECIMER (Deep mode only: in-process decimer-torch CUDA Top-3 beam or TF CPU fallback)
        if include_decimer and DECIMER_WORKER.available():
            try:
                for dec_cand in DECIMER_WORKER.predict_candidates(crop, beam_size=3):
                    raw_entries.append((dec_cand["engine"], dec_cand))
            except Exception:
                pass
    finally:
        for fn in os.listdir(tmp_dir):
            try:
                os.remove(os.path.join(tmp_dir, fn))
            except Exception:
                pass
        try:
            os.rmdir(tmp_dir)
        except Exception:
            pass

    # Add conservative over-valence repair candidates for broken graph outputs
    extra_repairs = []
    for tag, pred in raw_entries:
        if pred.get("smiles_only"):
            continue
        blk = page.clear_either_doubles(pred.get("molfile") or "")
        if blk:
            rep = repair_overvalence(blk)
            if rep:
                rp = dict(pred)
                rp["molfile"] = rep
                rp["engine"] = tag + "_repair"
                extra_repairs.append(("repair", rp))
    raw_entries.extend(extra_repairs)

    # Evaluate and score every candidate
    evaluated = []
    for tag, pred in raw_entries:
        smiles_only = bool(pred.get("smiles_only"))
        ok_gate, _ = gate_fn(pred)
        if not ok_gate:
            continue
        blk = page.clear_either_doubles(pred.get("molfile") or "") if not smiles_only else ""
        notes = review_fn(blk, pred.get("smiles") or "") if not smiles_only else []
        iso, conn = _canon_pair(blk, pred.get("smiles") or "", smiles_only)
        if not iso or not conn:
            continue
        base_w = BASE_WEIGHTS.get(tag, 0.5)
        score = base_w * _quality_mult(notes)
        fam = _engine_family(pred.get("engine") or tag)
        evaluated.append({
            "tag": tag,
            "family": fam,
            "pred": pred,
            "notes": notes,
            "score": score,
            "iso_smi": iso,
            "conn_smi": conn,
            "smiles_only": smiles_only,
        })

    if not evaluated:
        return {
            "best": dict(initial_pred, engine="molnextr"),
            "candidates": [],
            "complexity": cplx,
            "agreement": "",
        }

    # Connectivity-first vote across distinct engine families & TTA views
    conn_scores = collections.defaultdict(float)
    iso_scores = collections.defaultdict(float)
    conn_families = collections.defaultdict(set)
    iso_families = collections.defaultdict(set)

    # Within each (family, iso_smi), avoid letting 4 MolNexTR TTA views inflate family count > 1,
    # while still letting agreeing TTA views boost confidence score moderately.
    seen_fam_conn = collections.defaultdict(float)
    for ev in evaluated:
        conn_scores[ev["conn_smi"]] += ev["score"]
        iso_scores[ev["iso_smi"]] += ev["score"]
        conn_families[ev["conn_smi"]].add(ev["family"])
        iso_families[ev["iso_smi"]].add(ev["family"])
        seen_fam_conn[(ev["family"], ev["conn_smi"])] = max(seen_fam_conn[(ev["family"], ev["conn_smi"])], ev["score"])

    # Sort unique isomeric molecules by:
    #   (connectivity cluster total score, isomeric total score, clean bonus, 2D-graph coordinate bonus)
    by_iso = {}
    for ev in evaluated:
        iso = ev["iso_smi"]
        # Prefer clean 2D-graph prediction (keeps original coordinates!) over smiles-only when tied on iso_smi
        cand_rank = (
            1 if not ev["notes"] else 0,
            1 if not ev["smiles_only"] else 0,
            ev["score"],
            float(ev["pred"].get("confidence") or 0.0),
        )
        prev = by_iso.get(iso)
        if prev is None or cand_rank > prev[0]:
            by_iso[iso] = (cand_rank, ev)

    ranked_isos = []
    for iso, (_cr, rep_ev) in by_iso.items():
        conn = rep_ev["conn_smi"]
        has_clean_graph = (not rep_ev["smiles_only"]) and (not rep_ev["notes"])
        # On a tied skeleton, 2D-graph models read actual wedge/dash bonds and keep 2D coordinates;
        # give clean 2D-graph stereoisomers a +0.55 bonus over SMILES-only stereoisomers.
        eff_iso_score = iso_scores[iso] + (0.55 if has_clean_graph else 0.0)
        total_key = (
            round(conn_scores[conn], 4),
            round(eff_iso_score, 4),
            1 if not rep_ev["notes"] else 0,
            1 if not rep_ev["smiles_only"] else 0,
        )
        fams = sorted(iso_families[iso], key=lambda f: -BASE_WEIGHTS.get(f, 0))
        label = "+".join(FAMILY_NAMES.get(f, f) for f in fams)
        ranked_isos.append((total_key, {
            "engine": rep_ev["pred"].get("engine") or rep_ev["tag"],
            "label": label,
            "pred": rep_ev["pred"],
            "notes": rep_ev["notes"],
            "score": round(eff_iso_score, 3),
            "iso_smi": iso,
            "conn_smi": conn,
            "support_families": [FAMILY_NAMES.get(f, f) for f in fams],
        }))

    ranked_isos.sort(key=lambda item: item[0], reverse=True)
    ordered = [item[1] for item in ranked_isos]

    # Build diverse Top-3: Top-1 winner, then best distinct skeletons first, then stereo variants
    top3 = [ordered[0]]
    seen_iso = {ordered[0]["iso_smi"]}
    seen_conn = {ordered[0]["conn_smi"]}
    for cand in ordered[1:]:
        if len(top3) >= 3:
            break
        if cand["conn_smi"] not in seen_conn and cand["iso_smi"] not in seen_iso:
            top3.append(cand)
            seen_conn.add(cand["conn_smi"])
            seen_iso.add(cand["iso_smi"])
    for cand in ordered[1:]:
        if len(top3) >= 3:
            break
        if cand["iso_smi"] not in seen_iso:
            top3.append(cand)
            seen_iso.add(cand["iso_smi"])

    best_cand = top3[0]
    n_iso_fam = len(iso_families[best_cand["iso_smi"]])
    n_conn_fam = len(conn_families[best_cand["conn_smi"]])
    if n_iso_fam >= 2:
        agreement = "多模型一致"
    elif n_conn_fam >= 2:
        agreement = "骨架一致（请核对立体）"
    elif len(top3) > 1:
        agreement = "模型分歧（已备选多候选）"
    else:
        agreement = ""

    # Update complexity tags from the winning molecule too if initial was broken
    win_cplx = complexity_tags(
        page.clear_either_doubles(best_cand["pred"].get("molfile") or ""),
        best_cand["iso_smi"],
    )
    if win_cplx["tags"] and not cplx["tags"]:
        cplx = win_cplx

    return {
        "best": best_cand["pred"],
        "candidates": top3,
        "complexity": cplx,
        "agreement": agreement,
    }
