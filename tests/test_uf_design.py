"""
PACE UF design - integration checks after UF_DESIGN_2026_12_22.
"""
import base64
import json
import os
import sys
from pathlib import Path
from docx import Document
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import uf_design_basis as B
from membrane_database import MembraneDatabase as M
from report_generator import ReportGenerator
from server import app
from system_engine import SystemEngine
from uf_engine import UFEngine, uf_operating_costs

E = UFEngine()


def _ov(q, mod, wt, trains, per, tf, flux=55, tmin=None):
    cfg = dict(module=mod, uwt=wt, trains=trains, perTrain=per, tFilt=tf, flux=flux)
    return E.simulate_uf(q, 25, mod, uf_config=cfg, temp_min=tmin)["overview"]


def test_projection_cases():
    # membrane projections 21 Dec 2026: 375 m3/h, 2 trains x 95 x 51 m2, 38 min filtration
    for wt, flux, net, rec, tmp in (("Well water", 40, 336.3, 90.13, 0.22),
                                    ("Surface water", 41, 336.2, 90.09, 0.23),
                                    ("Sea water", 41, 336.1, 90.07, 0.23)):
        o = _ov(375, "PERMA-UF-2860T", wt, 2, 95, 38)
        assert abs(o["operating_flux_lmh"] - flux) <= 0.01 * flux + 0.5
        assert abs(o["net_product_m3h"] - net) <= 0.01 * net
        assert abs(o["recovery_pct"] - rec) <= 1.0
        assert abs(o["tmp_tmin_bar"] - tmp) <= 0.011


def test_all_modules_all_water_types_reach_90():
    for q in (5, 100, 800):
        for mod in M.UF_MODULES:
            for wt in B.UF_WATER_TYPES:
                r = E.simulate_uf(q, 25, mod, water_type=wt)
                assert r["overview"]["design_ok"], (q, mod, wt, r["warnings"])
                assert round(r["overview"]["recovery_pct"], 1) >= 90.0


def test_module_table():
    assert len(M.UF_MODULES) == 24
    for n in ("PERMA-UF-0886TX", "PERMA-UF-1079", "PERMA-UF-1092", "PERMA-UF-1092T"):
        assert n in M.UF_MODULES
    m = M.get_uf_module("PERMA - UF - 0886TX")
    assert m["membrane_area_m2"] == 72 and m["max_feed_pressure_bar"] == 3.0
    assert M.get_uf_module(None)["model"] == M.DEFAULT_UF_MODULE


def test_unknown_module_is_an_error():
    try:
        M.get_uf_module("SFP-2860")
    except ValueError:
        return
    raise AssertionError("unknown module name must raise ValueError")


def test_flux_outside_water_range_is_warning_only():
    o = E.simulate_uf(100, 25, "PERMA-UF-2860T", uf_config=dict(uwt="Waste water", flux=60, trains=2, perTrain=20, tFilt=40))
    w = [x for x in o["warnings"] if "outside 45-55" in x["type"]]
    assert w and w[0]["status"] == "WARN"


def test_flow_out_of_range_blocks():
    o = E.simulate_uf(100, 25, "PERMA-UF-2860T", water_type="Well water", uf_config=dict(bwFlux=130))
    assert not o["overview"]["design_ok"]


def test_ceb_intervals_no_warning():
    o = E.simulate_uf(100, 25, "PERMA-UF-2860T", water_type="Waste water", uf_config=dict(acidInt=500, alkInt=200, cipInt=200))
    assert not any("interval" in w["type"].lower() for w in o["warnings"])


def test_costs_and_json():
    r = E.simulate_uf(100, 25, "PERMA-UF-2880", source_type="WASTEWATER", temp_min=15)
    c = uf_operating_costs(r, {"plant_availability": 0.9})
    assert c["installed_kw"] > 0 and c["chemical_cost_pa_inr"] > 0
    json.dumps(r, allow_nan=False)


def test_uf_design_endpoint_and_server_sync():
    assert (BACKEND / "server.py").read_bytes() == (BACKEND / "server_impl.py").read_bytes()
    client = TestClient(app)
    u = os.environ.get("API_USERNAME", "pace_permionics")
    p = os.environ.get("API_PASSWORD", "satyaraj_permionics@2026")
    headers = {"Authorization": f"Basic {base64.b64encode(f'{u}:{p}'.encode()).decode()}"}

    ok = client.post("/api/uf-design", headers=headers, json={
        "target_flow_m3h": 375,
        "uf_module": "PERMA-UF-2860T",
        "source_type": "WELL_WATER",
        "feed_water": {"temperature": 25.0, "temp_min": 20.0, "temp_max": 30.0},
    })
    assert ok.status_code == 200
    body = ok.json()
    assert body["overview"]["module_type"] == "PERMA-UF-2860T"
    assert "water_balance" in body

    bad = client.post("/api/uf-design", headers=headers, json={
        "target_flow_m3h": 100,
        "uf_module": "SFP-2860",
    })
    assert bad.status_code == 400


def test_uf_report_includes_design_details(tmp_path):
    res = SystemEngine().calculate_system({
        "technology_train": "UF+RO",
        "feed_water": {
            "calcium": 85.0, "magnesium": 28.0, "sodium": 130.0, "potassium": 4.5,
            "chloride": 241.44, "sulfate": 110.0, "bicarbonate": 180.0,
            "temperature": 25.0, "ph": 7.2, "tds": 815.0, "tss": 10.0,
        },
        "target_flow_m3h": 50.0,
        "target_recovery_pct": 75.0,
        "source_type": "WELL_WATER",
        "ro_membrane": "HPA-RO-8040-LF-WW",
        "uf_module": "PERMA-UF-2860T",
        "stages": 2,
        "vessels_per_stage": [4, 2],
        "elements_per_vessel": 6,
    })
    out_docx = tmp_path / "uf_ro_report.docx"
    ReportGenerator().generate_calculation_report(res, str(out_docx))
    doc = Document(str(out_docx))
    text = "\n".join(
        [p.text for p in doc.paragraphs]
        + [c.text for t in doc.tables for r in t.rows for c in r.cells]
    )
    for expected in ("UF Design Basis", "UF Operating Cycle", "UF Water Balance", "UF Pressures and Pumps"):
        assert expected in text
