# -*- coding: utf-8 -*-
"""Non-destructive visual diff & review anomaly highlighting on ChemDraw PNGs.

Extracts exact atom/bond/label canvas coordinates from ChemDraw's own CDXML
output (zero extra ChemDraw COM calls, zero clipboard VjCD contamination),
locates RDKit review_notes anomalies to exact atoms/bonds, and computes
skeleton/element/bond-order vs stereochemical diffs across Top-3 candidates.
"""
from __future__ import annotations

import math
import os
import re
import xml.etree.ElementTree as ET

import numpy as np
from PIL import Image
from rdkit import Chem, RDLogger
from rdkit.Chem import rdFMCS

RDLogger.DisableLog("rdApp.*")

_UNUSUAL_Z = {2, 10, 18, 36, 43, 54, 61, 86}
_GARBLED_ALIAS_RE = re.compile(r"(Ne\d|OsSi|OAl[^l]|OAlyl$|NHGbz|OSPBBT|SijI)")
_PT_TO_PX_600DPI = 600.0 / 72.0


def _parse_bbox(text: str):
    if not text:
        return None
    parts = text.strip().split()
    if len(parts) < 4:
        return None
    try:
        vals = [float(v) for v in parts[:4]]
        return (min(vals[0], vals[2]), min(vals[1], vals[3]), max(vals[0], vals[2]), max(vals[1], vals[3]))
    except ValueError:
        return None


def _parse_point(text: str):
    if not text:
        return None
    parts = text.strip().split()
    if len(parts) < 2:
        return None
    try:
        return float(parts[0]), float(parts[1])
    except ValueError:
        return None


def extract_cdxml_layout(cdxml_text: str, png_path: str) -> dict:
    """Map every top-level atom and bond in ChemDraw CDXML to normalized [0, 1] PNG coordinates."""
    if not cdxml_text or not png_path or not os.path.isfile(png_path):
        return {}
    try:
        root = ET.fromstring(cdxml_text.strip())
    except Exception:
        return {}

    try:
        with Image.open(png_path) as im:
            rgb = np.asarray(im.convert("RGB"), dtype=np.uint8)
    except Exception:
        return {}

    png_h, png_w = rgb.shape[:2]
    if png_w <= 0 or png_h <= 0:
        return {}

    # Collect top-level <fragment> elements directly under <page> so hidden expanded
    # superatom child fragments do not shift V2000 atom numbering.
    nodes = []
    bonds = []
    node_id_to_atom_idx = {}
    seq_idx = 0

    for page_el in root.findall("page"):
        for frag in page_el.findall("fragment"):
            for n in frag.findall("n"):
                pt = _parse_point(n.attrib.get("p", ""))
                if pt is None:
                    continue
                nid = n.attrib.get("id", "")
                raw_aid = n.attrib.get("AtomID", "")
                if raw_aid.isdigit():
                    atom_idx = int(raw_aid) - 1
                else:
                    atom_idx = seq_idx
                seq_idx += 1
                if nid:
                    node_id_to_atom_idx[nid] = atom_idx

                t_box = None
                for t in n.findall("t"):
                    tb = _parse_bbox(t.attrib.get("BoundingBox", ""))
                    if tb is not None:
                        t_box = tb
                        break
                nodes.append({
                    "i": atom_idx,
                    "pt": pt,
                    "t_box": t_box,
                })
            for b in frag.findall("b"):
                u = node_id_to_atom_idx.get(b.attrib.get("B", ""))
                v = node_id_to_atom_idx.get(b.attrib.get("E", ""))
                if u is not None and v is not None and u != v:
                    bonds.append({"u": u, "v": v})

    if not nodes:
        return {}

    cd_bbox = _parse_bbox(root.attrib.get("BoundingBox", ""))
    if cd_bbox is None:
        xs = [n["pt"][0] for n in nodes]
        ys = [n["pt"][1] for n in nodes]
        for n in nodes:
            if n["t_box"]:
                xs.extend((n["t_box"][0], n["t_box"][2]))
                ys.extend((n["t_box"][1], n["t_box"][3]))
        cd_bbox = (min(xs), min(ys), max(xs), max(ys))

    bx0, by0, bx1, by1 = cd_bbox
    span_w = max(1e-3, bx1 - bx0)
    span_h = max(1e-3, by1 - by0)

    scale_x = _PT_TO_PX_600DPI
    scale_y = _PT_TO_PX_600DPI
    ox = (png_w - span_w * scale_x) * 0.5
    oy = (png_h - span_h * scale_y) * 0.5

    # Fine-calibrate origin against actual non-white ink envelope in exported PNG (< 1 px error)
    ink = rgb.min(axis=2) < 245
    ys_ink, xs_ink = np.nonzero(ink)
    if len(xs_ink) >= 10:
        ix0, ix1 = float(xs_ink.min()), float(xs_ink.max())
        iy0, iy1 = float(ys_ink.min()), float(ys_ink.max())
        ink_w = max(1.0, ix1 - ix0)
        ink_h = max(1.0, iy1 - iy0)
        est_w = span_w * _PT_TO_PX_600DPI
        est_h = span_h * _PT_TO_PX_600DPI
        if abs(ink_w - est_w) <= max(14.0, 0.06 * est_w) and abs(ink_h - est_h) <= max(14.0, 0.06 * est_h):
            scale_x = ink_w / span_w
            scale_y = ink_h / span_h
            ox = ix0
            oy = iy0

    # Estimate typical bond radius in normalized canvas coordinates for SVG highlight circles
    blens = []
    pos_by_idx = {}
    for n in nodes:
        px = ox + (n["pt"][0] - bx0) * scale_x
        py = oy + (n["pt"][1] - by0) * scale_y
        pos_by_idx[n["i"]] = (px, py)
    for b in bonds:
        p = pos_by_idx.get(b["u"])
        q = pos_by_idx.get(b["v"])
        if p and q:
            d = math.hypot(p[0] - q[0], p[1] - q[1])
            if d > 2.0:
                blens.append(d)
    med_bond_px = sorted(blens)[len(blens) // 2] if blens else min(png_w, png_h) * 0.12
    atom_r_px = max(8.0, min(28.0, med_bond_px * 0.26))

    atoms_out = []
    for n in nodes:
        px, py = pos_by_idx[n["i"]]
        entry = {
            "i": n["i"],
            "x": round(max(0.0, min(1.0, px / png_w)), 4),
            "y": round(max(0.0, min(1.0, py / png_h)), 4),
        }
        if n["t_box"]:
            tx0 = ox + (n["t_box"][0] - bx0) * scale_x
            ty0 = oy + (n["t_box"][1] - by0) * scale_y
            tx1 = ox + (n["t_box"][2] - bx0) * scale_x
            ty1 = oy + (n["t_box"][3] - by0) * scale_y
            entry["box"] = [
                round(max(0.0, min(1.0, tx0 / png_w)), 4),
                round(max(0.0, min(1.0, ty0 / png_h)), 4),
                round(max(0.0, min(1.0, tx1 / png_w)), 4),
                round(max(0.0, min(1.0, ty1 / png_h)), 4),
            ]
        atoms_out.append(entry)

    return {
        "w": int(png_w),
        "h": int(png_h),
        "r": round(atom_r_px / max(png_w, png_h), 4),
        "atoms": atoms_out,
        "bonds": bonds,
    }


def _max_allowed_valence(z: int, formal_charge: int) -> int | None:
    """Conservative upper valence bound for common organic/main-group atoms."""
    if z <= 0:
        return None
    pt = Chem.GetPeriodicTable()
    try:
        vlist = list(pt.GetValenceList(z))
    except Exception:
        return None
    if not vlist or vlist[0] < 0:
        return None
    base_max = max(vlist)
    if z == 6:
        return 4 - abs(formal_charge) if abs(formal_charge) <= 1 else 4
    if z == 7:
        return 4 if formal_charge > 0 else 3
    if z == 8:
        return 3 if formal_charge > 0 else (1 if formal_charge < 0 else 2)
    if z in (9, 17, 35, 53):
        return base_max if formal_charge == 0 else max(base_max, 2)
    return base_max + abs(formal_charge)


def locate_review_issues(molblock: str, smiles: str = "") -> dict:
    """Pinpoint review_notes anomalies to exact 0-based atom/bond indices in molblock."""
    empty = {"atoms": [], "bonds": []}
    if not molblock:
        return empty
    raw = Chem.MolFromMolBlock(molblock, sanitize=False)
    if raw is None or raw.GetNumAtoms() == 0:
        return empty

    atom_issues = []
    bond_issues = []
    seen_atom_kind = set()

    def add_atom(idx: int, kind: str, tip: str):
        key = (idx, kind)
        if key not in seen_atom_kind:
            seen_atom_kind.add(key)
            atom_issues.append({"i": int(idx), "kind": kind, "tip": tip})

    # 1. Valence check via per-atom sanitize probe + explicit bond sum
    sanitized = Chem.Mol(raw)
    sanitize_failed = False
    try:
        Chem.SanitizeMol(sanitized)
    except Exception:
        sanitize_failed = True
        sanitized = None

    if sanitize_failed:
        for atom in raw.GetAtoms():
            idx = atom.GetIdx()
            z = atom.GetAtomicNum()
            if z <= 0:
                continue
            chg = atom.GetFormalCharge()
            bond_sum = sum(b.GetBondTypeAsDouble() for b in atom.GetBonds())
            max_val = _max_allowed_valence(z, chg)
            if max_val is not None and bond_sum > max_val + 0.1:
                sym = atom.GetSymbol()
                val_str = int(bond_sum) if abs(bond_sum - round(bond_sum)) < 0.05 else round(bond_sum, 1)
                add_atom(idx, "review_valence", f"{sym}#{idx + 1} 超出常见价态（当前连键总价态 {val_str}）")

    # 2. Radical / missing bond atoms
    if sanitized is not None:
        for atom in sanitized.GetAtoms():
            rad = atom.GetNumRadicalElectrons()
            if rad > 0:
                idx = atom.GetIdx()
                add_atom(idx, "review_radical", f"{atom.GetSymbol()}#{idx + 1} 缺键（被识别为自由基）")

    # 3. Unusual elements / isotopes & garbled aliases
    for atom in raw.GetAtoms():
        idx = atom.GetIdx()
        z = atom.GetAtomicNum()
        iso = atom.GetIsotope()
        sym = atom.GetSymbol()
        if z in _UNUSUAL_Z or z >= 84:
            add_atom(idx, "review_unusual", f"异常元素 {sym}#{idx + 1}，疑似误读")
        elif iso >= 100:
            add_atom(idx, "review_unusual", f"异常同位素 {iso}{sym}#{idx + 1}，疑似误读")
        if atom.HasProp("molFileAlias"):
            alias = atom.GetProp("molFileAlias").strip()
            if alias:
                unbalanced = (alias.count("(") != alias.count(")")) or (alias.count("[") != alias.count("]"))
                if alias.isdigit() or unbalanced or _GARBLED_ALIAS_RE.search(alias):
                    add_atom(idx, "review_alias", f"缩写标签「{alias}」疑似误读")

    # 4. Abnormally long crossing/misconnected bonds (> 2.5x median 2D bond length)
    if raw.GetNumConformers():
        conf = raw.GetConformer()
        lengths = []
        bond_lens = []
        for bond in raw.GetBonds():
            u, v = bond.GetBeginAtomIdx(), bond.GetEndAtomIdx()
            p, q = conf.GetAtomPosition(u), conf.GetAtomPosition(v)
            d = math.hypot(p.x - q.x, p.y - q.y)
            lengths.append(d)
            bond_lens.append((u, v, d))
        if lengths:
            median = sorted(lengths)[len(lengths) // 2]
            if median > 1e-4:
                for u, v, d in bond_lens:
                    ratio = d / median
                    if ratio > 2.5:
                        bond_issues.append({
                            "u": int(u),
                            "v": int(v),
                            "kind": "review_long_bond",
                            "tip": f"异常超长键（{ratio:.1f}× 中位键长），疑似跨环错连",
                        })

    return {"atoms": atom_issues, "bonds": bond_issues}


def _mol_for_diff(cand: dict):
    """Build a sanitized RDKit Mol preserving V2000 atom indices for diffing."""
    block = cand.get("mol") or ""
    if not block:
        return None
    mol = Chem.MolFromMolBlock(block, sanitize=False, removeHs=False)
    if mol is None or mol.GetNumAtoms() == 0:
        return None
    try:
        Chem.SanitizeMol(mol)
    except Exception:
        try:
            mol.UpdatePropertyCache(strict=False)
            Chem.FastFindRings(mol)
        except Exception:
            pass
    try:
        Chem.AssignStereochemistryFrom3D(mol)
    except Exception:
        pass
    try:
        Chem.AssignStereochemistry(mol, cleanIt=False, force=True)
    except Exception:
        pass
    return mol


def _conn_smiles(mol, fallback_smiles: str = "") -> str:
    if mol is not None:
        try:
            m = Chem.Mol(mol)
            Chem.RemoveStereochemistry(m)
            return Chem.MolToSmiles(m, isomericSmiles=False)
        except Exception:
            pass
    if fallback_smiles:
        m = Chem.MolFromSmiles(fallback_smiles)
        if m is not None:
            return Chem.MolToSmiles(m, isomericSmiles=False)
    return ""


def _atom_label(atom) -> str:
    if atom.HasProp("molFileAlias"):
        al = atom.GetProp("molFileAlias").strip()
        if al:
            return al
    return atom.GetSymbol()


def _bond_order_cn(btype) -> str:
    return {
        Chem.BondType.SINGLE: "单键",
        Chem.BondType.DOUBLE: "双键",
        Chem.BondType.TRIPLE: "三键",
        Chem.BondType.AROMATIC: "芳香键",
    }.get(btype, str(btype))


def _chiral_map(mol) -> dict[int, str]:
    try:
        pairs = Chem.FindMolChiralCenters(mol, includeUnassigned=True, useLegacyImplementation=False)
        return {int(idx): str(tag) for idx, tag in pairs}
    except Exception:
        return {}


def _stereo_bond_map(mol) -> dict[tuple[int, int], str]:
    out = {}
    for b in mol.GetBonds():
        if b.GetBondType() != Chem.BondType.DOUBLE:
            continue
        st = b.GetStereo()
        if st in (Chem.BondStereo.STEREOE, Chem.BondStereo.STEREOTRANS):
            tag = "E"
        elif st in (Chem.BondStereo.STEREOZ, Chem.BondStereo.STEREOCIS):
            tag = "Z"
        else:
            tag = ""
        key = (min(b.GetBeginAtomIdx(), b.GetEndAtomIdx()), max(b.GetBeginAtomIdx(), b.GetEndAtomIdx()))
        out[key] = tag
    return out


def _diff_same_connectivity(mol0, molk):
    """Exact 1-to-1 stereochemical diff between two stereoisomers with identical connectivity."""
    m0_flat = Chem.Mol(mol0)
    mk_flat = Chem.Mol(molk)
    Chem.RemoveStereochemistry(m0_flat)
    Chem.RemoveStereochemistry(mk_flat)
    match = mk_flat.GetSubstructMatch(m0_flat)
    if not match or len(match) != mol0.GetNumAtoms():
        return None

    # match[i0] == ik
    c0 = _chiral_map(mol0)
    ck = _chiral_map(molk)
    diff_atoms_k = []
    diff_bonds_k = []
    disputed_atoms_0 = []
    disputed_bonds_0 = []
    chiral_changes = 0
    ez_changes = 0

    for i0, ik in enumerate(match):
        t0 = c0.get(i0, "")
        tk = ck.get(ik, "")
        if t0 != tk and (t0 or tk):
            chiral_changes += 1
            sym = _atom_label(molk.GetAtomWithIdx(ik))
            s0 = t0 if t0 and t0 != "?" else "未标"
            sk = tk if tk and tk != "?" else "未标"
            tip_k = f"{sym}#{ik + 1} 立体构型与候选 1 不同（候选 1: {s0} → 当前: {sk}）"
            tip_0 = f"{_atom_label(mol0.GetAtomWithIdx(i0))}#{i0 + 1} 手性构型存在候选分歧（当前: {s0} vs {sk}）"
            diff_atoms_k.append({"i": int(ik), "kind": "stereo", "tip": tip_k})
            disputed_atoms_0.append({"i": int(i0), "kind": "disputed_stereo", "tip": tip_0})
            # Also highlight incident wedge/hash bond(s) if drawn
            for b in molk.GetAtomWithIdx(ik).GetBonds():
                if b.GetBondDir() in (Chem.BondDir.BEGINWEDGE, Chem.BondDir.BEGINDASH):
                    diff_bonds_k.append({
                        "u": int(b.GetBeginAtomIdx()),
                        "v": int(b.GetEndAtomIdx()),
                        "kind": "stereo",
                        "tip": tip_k,
                    })
            for b in mol0.GetAtomWithIdx(i0).GetBonds():
                if b.GetBondDir() in (Chem.BondDir.BEGINWEDGE, Chem.BondDir.BEGINDASH):
                    disputed_bonds_0.append({
                        "u": int(b.GetBeginAtomIdx()),
                        "v": int(b.GetEndAtomIdx()),
                        "kind": "disputed_stereo",
                        "tip": tip_0,
                    })

    e0 = _stereo_bond_map(mol0)
    ek = _stereo_bond_map(molk)
    for (u0, v0), s0 in e0.items():
        uk, vk = match[u0], match[v0]
        key_k = (min(uk, vk), max(uk, vk))
        sk = ek.get(key_k, "")
        if s0 != sk and (s0 or sk):
            ez_changes += 1
            tip_k = f"双键 E/Z 构型不同（候选 1: {s0 or '未标'} → 当前: {sk or '未标'}）"
            tip_0 = f"双键 E/Z 存在候选分歧（当前: {s0 or '未标'} vs {sk or '未标'}）"
            diff_bonds_k.append({"u": int(uk), "v": int(vk), "kind": "stereo", "tip": tip_k})
            disputed_bonds_0.append({"u": int(u0), "v": int(v0), "kind": "disputed_stereo", "tip": tip_0})

    parts = []
    if chiral_changes:
        parts.append(f"{chiral_changes} 处手性构型不同")
    if ez_changes:
        parts.append(f"{ez_changes} 处双键 E/Z 不同")
    summary = "与候选 1 同骨架 · " + ("、".join(parts) if parts else "仅绘图立体标记差异")
    return {
        "mode": "stereo",
        "summary": summary,
        "atoms": diff_atoms_k,
        "bonds": diff_bonds_k,
        "disputed_0_atoms": disputed_atoms_0,
        "disputed_0_bonds": disputed_bonds_0,
    }


def _diff_scaffold_mcs(mol0, molk):
    """MCS-based structural/element/bond-order diff when connectivity skeletons differ."""
    n0 = mol0.GetNumAtoms()
    nk = molk.GetNumAtoms()
    strict = rdFMCS.FindMCS(
        [mol0, molk],
        timeout=1,
        ringMatchesRingOnly=False,
        completeRingsOnly=False,
        atomCompare=rdFMCS.AtomCompare.CompareElements,
        bondCompare=rdFMCS.BondCompare.CompareOrder,
    )
    q_strict = Chem.MolFromSmarts(strict.smartsString) if strict and strict.smartsString else None
    m0_s = set(mol0.GetSubstructMatch(q_strict)) if q_strict is not None else set()
    mk_s = set(molk.GetSubstructMatch(q_strict)) if q_strict is not None else set()

    # Relaxed topological MCS helps distinguish element substitutions / bond-order changes
    relaxed = rdFMCS.FindMCS(
        [mol0, molk],
        timeout=1,
        ringMatchesRingOnly=False,
        completeRingsOnly=False,
        atomCompare=rdFMCS.AtomCompare.CompareAny,
        bondCompare=rdFMCS.BondCompare.CompareAny,
    )
    q_rel = Chem.MolFromSmarts(relaxed.smartsString) if relaxed and relaxed.smartsString else None
    r0_match = mol0.GetSubstructMatch(q_rel) if q_rel is not None else ()
    rk_match = molk.GetSubstructMatch(q_rel) if q_rel is not None else ()
    rel_k_to_0 = {ik: i0 for i0, ik in zip(r0_match, rk_match)} if len(r0_match) == len(rk_match) else {}

    diff_atoms_k = []
    diff_bonds_k = []
    disputed_atoms_0 = []
    disputed_bonds_0 = []
    elem_swaps = []
    bond_changes = 0
    extra_atoms = 0

    for ik in range(nk):
        if ik in mk_s:
            continue
        ak = molk.GetAtomWithIdx(ik)
        lk = _atom_label(ak)
        if ik in rel_k_to_0:
            i0 = rel_k_to_0[ik]
            a0 = mol0.GetAtomWithIdx(i0)
            l0 = _atom_label(a0)
            if l0 != lk:
                elem_swaps.append(f"{l0}→{lk}")
                tip_k = f"元素/基团与候选 1 不同（候选 1: {l0} → 当前: {lk}）"
                tip_0 = f"此处存在候选分歧（当前: {l0} vs {lk}）"
                diff_atoms_k.append({"i": int(ik), "kind": "scaffold", "tip": tip_k})
                disputed_atoms_0.append({"i": int(i0), "kind": "disputed_scaffold", "tip": tip_0})
                continue
        extra_atoms += 1
        diff_atoms_k.append({
            "i": int(ik),
            "kind": "scaffold",
            "tip": f"{lk}#{ik + 1} 属于与候选 1 不同的骨架或取代基区域",
        })

    for i0 in range(n0):
        if i0 not in m0_s:
            a0 = mol0.GetAtomWithIdx(i0)
            disputed_atoms_0.append({
                "i": int(i0),
                "kind": "disputed_scaffold",
                "tip": f"{_atom_label(a0)}#{i0 + 1} 与其他候选骨架存在分歧",
            })

    # Identify changed / added bonds in molk
    for b in molk.GetBonds():
        u, v = b.GetBeginAtomIdx(), b.GetEndAtomIdx()
        if u in mk_s and v in mk_s:
            # Check if bond order changed vs relaxed correspondence
            if u in rel_k_to_0 and v in rel_k_to_0:
                b0 = mol0.GetBondBetweenAtoms(rel_k_to_0[u], rel_k_to_0[v])
                if b0 is not None and b0.GetBondType() != b.GetBondType():
                    bond_changes += 1
                    tip = f"键级不同（候选 1: {_bond_order_cn(b0.GetBondType())} → 当前: {_bond_order_cn(b.GetBondType())}）"
                    diff_bonds_k.append({"u": int(u), "v": int(v), "kind": "scaffold", "tip": tip})
                    disputed_bonds_0.append({
                        "u": int(rel_k_to_0[u]),
                        "v": int(rel_k_to_0[v]),
                        "kind": "disputed_scaffold",
                        "tip": f"键级存在候选分歧（当前: {_bond_order_cn(b0.GetBondType())} vs {_bond_order_cn(b.GetBondType())}）",
                    })
            continue
        if u in rel_k_to_0 and v in rel_k_to_0:
            b0 = mol0.GetBondBetweenAtoms(rel_k_to_0[u], rel_k_to_0[v])
            if b0 is not None and b0.GetBondType() != b.GetBondType():
                bond_changes += 1
                tip = f"键级不同（候选 1: {_bond_order_cn(b0.GetBondType())} → 当前: {_bond_order_cn(b.GetBondType())}）"
            else:
                tip = "与候选 1 骨架连接差异键"
        else:
            tip = "与候选 1 骨架连接差异键"
        diff_bonds_k.append({"u": int(u), "v": int(v), "kind": "scaffold", "tip": tip})

    for b0 in mol0.GetBonds():
        u0, v0 = b0.GetBeginAtomIdx(), b0.GetEndAtomIdx()
        if u0 not in m0_s or v0 not in m0_s:
            disputed_bonds_0.append({
                "u": int(u0),
                "v": int(v0),
                "kind": "disputed_scaffold",
                "tip": "与其他候选存在连接差异",
            })

    summary_parts = []
    if elem_swaps:
        uniq_swaps = list(dict.fromkeys(elem_swaps))[:3]
        summary_parts.append("原子差异 " + "、".join(uniq_swaps))
    if bond_changes:
        summary_parts.append(f"{bond_changes} 根键级不同")
    delta_n = nk - n0
    if delta_n > 0:
        summary_parts.append(f"+{delta_n} 原子")
    elif delta_n < 0:
        summary_parts.append(f"{delta_n} 原子")
    elif extra_atoms and not elem_swaps:
        summary_parts.append(f"{extra_atoms} 处骨架/环系连接不同")
    summary = "较候选 1：" + ("，".join(summary_parts) if summary_parts else "骨架拓扑不同")

    return {
        "mode": "scaffold",
        "summary": summary,
        "atoms": diff_atoms_k,
        "bonds": diff_bonds_k,
        "disputed_0_atoms": disputed_atoms_0,
        "disputed_0_bonds": disputed_bonds_0,
    }


def annotate_candidate_diffs(candidates: list[dict]) -> None:
    """Attach candidate-vs-Top1 structural/stereo diff metadata in-place onto candidates."""
    if not candidates:
        return
    if len(candidates) == 1:
        candidates[0]["diff"] = {"mode": "single", "summary": "", "atoms": [], "bonds": []}
        return

    mol0 = _mol_for_diff(candidates[0])
    conn0 = _conn_smiles(mol0, candidates[0].get("smiles") or "")

    ref_disputed_atoms = {}
    ref_disputed_bonds = {}

    for cand in candidates[1:]:
        molk = _mol_for_diff(cand)
        if mol0 is None or molk is None:
            cand["diff"] = {"mode": "unknown", "summary": "", "atoms": [], "bonds": []}
            continue
        connk = _conn_smiles(molk, cand.get("smiles") or "")
        res = None
        if conn0 and connk and conn0 == connk:
            res = _diff_same_connectivity(mol0, molk)
        if res is None:
            res = _diff_scaffold_mcs(mol0, molk)

        cand["diff"] = {
            "mode": res["mode"],
            "summary": res["summary"],
            "atoms": res["atoms"],
            "bonds": res["bonds"],
        }
        for da in res.get("disputed_0_atoms") or []:
            ref_disputed_atoms.setdefault(da["i"], da)
        for db in res.get("disputed_0_bonds") or []:
            key = (min(db["u"], db["v"]), max(db["u"], db["v"]))
            ref_disputed_bonds.setdefault(key, db)

    n_disp = len(ref_disputed_atoms)
    candidates[0]["diff"] = {
        "mode": "reference",
        "summary": f"多模型分歧：虚线标出 {n_disp} 处候选争议位点" if n_disp else "",
        "atoms": list(ref_disputed_atoms.values()),
        "bonds": list(ref_disputed_bonds.values()),
    }
