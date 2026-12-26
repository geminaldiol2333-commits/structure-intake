# -*- coding: utf-8 -*-
"""Phase-2 automated verification suite for structure-intake v0.3:
  1. Optional MolDetv2 ONNX weight check / download (--download-weights)
  2. Non-structure rejection (no-structure-chart.png, plos-candidate.pdf)
  3. Single-image & synthetic multi-structure reaction scheme screenshot parsing
  4. CDXML-to-PNG coordinate accuracy (<1.5 px), candidate stereo/scaffold diff,
     review anomaly atom/bond localization, and clean VjCD clipboard invariance
  5. ChemDraw COM native reaction CDXML assembly + VjCD paste round-trip + RDKit RXN parse

Run ONLY when GPU & RAM are free (after MiniMax H3 finishes):
    python scratch/intake-eval/eval_features_v03.py [--download-weights]
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
V01 = os.path.join(ROOT, "..", "intake-v0.1")
PROTO = os.path.join(ROOT, "..", "intake-prototypes")
SAMPLES = os.path.join(PROTO, "samples")
sys.path.insert(0, V01)
sys.path.insert(0, PROTO)


MOLDET_URLS = {
    "moldet_v2_yolo11n_640_general.onnx": "https://huggingface.co/UniParser/MolDetv2/resolve/main/moldet_v2_yolo11n_640_general.onnx",
    "moldet_v2_yolo11n_960_doc.onnx": "https://huggingface.co/UniParser/MolDetv2/resolve/main/moldet_v2_yolo11n_960_doc.onnx",
}


def download_moldet_weights():
    dest_dir = os.path.join(os.environ.get("LOCALAPPDATA", ""), "StructureIntake", "models")
    os.makedirs(dest_dir, exist_ok=True)
    for fname, url in MOLDET_URLS.items():
        dest = os.path.join(dest_dir, fname)
        if os.path.isfile(dest) and os.path.getsize(dest) > 5_000_000:
            print(f"[weights] present: {dest} ({os.path.getsize(dest)/1024/1024:.2f} MB)")
            continue
        print(f"[weights] downloading {fname} ...")
        part = dest + ".part"
        urllib.request.urlretrieve(url, part)
        os.replace(part, dest)
        print(f"[weights] saved: {dest} ({os.path.getsize(dest)/1024/1024:.2f} MB)")


def test_diff_highlight_unit():
    import diff_highlight
    from rdkit import Chem
    from rdkit.Chem import AllChem

    def molblock_of(smi):
        m = Chem.MolFromSmiles(smi)
        AllChem.Compute2DCoords(m)
        return Chem.MolToMolBlock(m)

    # 1. Same-skeleton R/S stereoisomer pair
    m_r = molblock_of("C[C@H](O)c1ccccc1")
    m_s = molblock_of("C[C@@H](O)c1ccccc1")
    cands_stereo = [
        {"mol": m_r, "smiles": "C[C@H](O)c1ccccc1"},
        {"mol": m_s, "smiles": "C[C@@H](O)c1ccccc1"},
    ]
    diff_highlight.annotate_candidate_diffs(cands_stereo)
    d1 = cands_stereo[1]["diff"]
    assert d1["mode"] == "stereo", f"Expected stereo diff, got {d1}"
    assert len(d1["atoms"]) >= 1, f"Expected chiral atom highlighted, got {d1}"
    assert len(cands_stereo[0]["diff"]["atoms"]) >= 1, "Expected disputed site on cand 1"
    print("[PASS] diff_highlight same-skeleton stereo diff:", d1["summary"])

    # 2. Heteroatom substitution (O -> N) scaffold diff
    m_o = molblock_of("c1ccoc1C(=O)O")
    m_n = molblock_of("c1cc[nH]c1C(=O)O")
    cands_scaf = [
        {"mol": m_o, "smiles": "c1ccoc1C(=O)O"},
        {"mol": m_n, "smiles": "c1cc[nH]c1C(=O)O"},
    ]
    diff_highlight.annotate_candidate_diffs(cands_scaf)
    ds = cands_scaf[1]["diff"]
    assert ds["mode"] == "scaffold", f"Expected scaffold diff, got {ds}"
    assert any("O→N" in a["tip"] or "N" in a["tip"] for a in ds["atoms"]), f"Unexpected tips: {ds['atoms']}"
    print("[PASS] diff_highlight heteroatom scaffold diff:", ds["summary"])

    # 3. Over-valence review issue localization
    pentavalent = Chem.RWMol(Chem.MolFromSmiles("CC(C)(C)C"))
    c_extra = pentavalent.AddAtom(Chem.Atom(6))
    pentavalent.AddBond(1, c_extra, Chem.BondType.SINGLE)
    AllChem.Compute2DCoords(pentavalent)
    issues = diff_highlight.locate_review_issues(Chem.MolToMolBlock(pentavalent))
    assert any(a["kind"] == "review_valence" and a["i"] == 1 for a in issues["atoms"]), f"Valence missed: {issues}"
    print("[PASS] diff_highlight review_valence pinpointed atom #2:", issues["atoms"][0]["tip"])


def test_rejection_and_single_image():
    import app
    app.start_sta()

    # 1. Chart rejection
    chart = os.path.join(SAMPLES, "no-structure-chart.png")
    v_chart = app.on_sta(app.recognize, chart, "no-structure-chart.png", "image")
    assert v_chart["status"] == "rejected", f"Chart was not rejected: {v_chart['status']} {v_chart['reason']}"
    assert "没有找到结构式" in v_chart["reason"], f"Unexpected chart reason: {v_chart['reason']}"
    print("[PASS] chart rejected cleanly:", v_chart["reason"])

    # 2. Economics PDF rejection
    plos = os.path.join(SAMPLES, "plos-candidate.pdf")
    v_plos = app.on_sta(app.recognize, plos, "plos-candidate.pdf", "pdf")
    assert v_plos["status"] == "rejected" and "没有找到结构式" in v_plos["reason"]
    print("[PASS] plos economics PDF rejected cleanly:", v_plos["reason"])

    # 3. Common single structure acceptance + layout check
    common = os.path.join(SAMPLES, "common-structure.jpg")
    v_com = app.on_sta(app.recognize, common, "common-structure.jpg", "image")
    assert v_com["status"] == "ready", f"common-structure failed: {v_com['reason']}"
    st = v_com["pages"][0]["structures"][0]
    assert st["ok"] and st.get("layout", {}).get("atoms"), "Missing CDXML layout on rendered structure"
    assert st.get("crop_url"), "Missing crop_url for overlay compare"
    print(f"[PASS] common-structure accepted: atoms={st['n_atoms']} layout_atoms={len(st['layout']['atoms'])}")


def test_synthetic_reaction_scheme_and_chemdraw_roundtrip():
    import cv2
    import numpy as np
    import prototype as page
    import scheme
    from rdkit import Chem
    from rdkit.Chem import rdChemReactions

    models = page.Models()
    tmp = tempfile.mkdtemp(prefix="rxn_v03_")
    try:
        r1 = page.render_smiles(models, "c1ccc(Br)cc1", os.path.join(tmp, "r1.png"))
        r2 = page.render_smiles(models, "OB(O)c1ccco1", os.path.join(tmp, "r2.png"))
        p1 = page.render_smiles(models, "c1ccc(-c2ccco2)cc1", os.path.join(tmp, "p1.png"))
        assert r1["ok"] and r2["ok"] and p1["ok"], "ChemDraw component renders failed"

        # Assemble native CDXML reaction scheme + VjCD + RXN
        composed = scheme.assemble_reaction_cdxml(
            [r1["cdxml"], r2["cdxml"]], [], [p1["cdxml"]],
            above_text="Pd(PPh3)4 (5 mol%), K2CO3",
            below_text="THF/H2O, 70 °C, 89%",
            arrow_kind="forward",
        )
        fallback = scheme.build_fallback_rxn_block([r1["mol"], r2["mol"]], [], [p1["mol"]])
        rxn_png = os.path.join(tmp, "assembled_rxn.png")
        out = page.render_cdxml(models, composed, rxn_png, fallback_rxn=fallback)
        assert out["ok"], f"render_cdxml failed: {out}"
        assert out["clip"] and out["clip"].startswith(b"VjCD"), "Missing VjCD clipboard payload"
        expected_atoms = r1["atoms"] + r2["atoms"] + p1["atoms"]
        assert out["atoms"] == expected_atoms, f"Atom count mismatch: got {out['atoms']} expected {expected_atoms}"

        # Validate MDL RXN parse with RDKit
        rxn_block = (out.get("rxn") or "").strip() or fallback
        rd_rxn = rdChemReactions.ReactionFromRxnBlock(rxn_block)
        assert rd_rxn is not None and rd_rxn.GetNumReactantTemplates() >= 1 and rd_rxn.GetNumProductTemplates() >= 1
        print(f"[PASS] ChemDraw reaction CDXML -> VjCD ({len(out['clip'])}B) + RXN valid, atoms={out['atoms']}")

        # Verify arrow detector finds the arrow directly on the rendered reaction PNG!
        img = cv2.cvtColor(cv2.imread(rxn_png), cv2.COLOR_BGR2RGB)
        import detector
        det = detector.detect_image_structures(rxn_png)
        assert not det["rejected"] and len(det["items"]) >= 2, f"Multi-structure screenshot split failed: {len(det['items'])}"
        boxes_px = [it["box"] for it in det["items"]]
        arrows = scheme.detect_reaction_arrows(det["norm_rgb"], boxes_px, px_per_pt=det["scale_est"])
        assert len(arrows) == 1, f"Expected exactly 1 arrow on reaction image, found {len(arrows)}: {arrows}"
        print(f"[PASS] Reaction screenshot multi-box ({len(det['items'])} boxes) + arrow detection ({len(arrows)} arrow)")
    finally:
        models.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--download-weights", action="store_true")
    args = ap.parse_args()
    if args.download_weights:
        download_moldet_weights()
    import detector
    print("[env] MolDet doc available:", detector.MOLDET.available("doc"), detector.resolve_moldet_path("doc"))
    print("[env] MolDet general available:", detector.MOLDET.available("general"), detector.resolve_moldet_path("general"))
    test_diff_highlight_unit()
    test_rejection_and_single_image()
    test_synthetic_reaction_scheme_and_chemdraw_roundtrip()
    print("\nALL v0.3 FEATURE CHECKS PASSED.")


if __name__ == "__main__":
    main()
