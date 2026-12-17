import os
import sys
from pathlib import Path
from docx import Document

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from calc_engine import ROEngine, TORAY_AGING, toray_aging, toray_flow_factor
from physics_aging_engine import PhysicsAgingEngine
from report_generator import ReportGenerator, _pd_get, _fmt_date
from system_engine import SystemEngine


def test_report_project_info_and_logo_in_every_page_header(tmp_path):
    engine = SystemEngine()
    inp = {
        "technology_train": "1P-RO",
        "feed_water": {
            "sodium": 50.0, "calcium": 30.0, "magnesium": 8.0, "potassium": 4.0,
            "chloride": 135.0, "sulfate": 80.0, "bicarbonate": 160.0,
            "temperature": 25.0, "ph": 7.2, "turbidity": 0.2, "tss": 0.0, "tds": 470.0,
        },
        "target_flow_m3h": 50.0,
        "target_recovery_pct": 75.0,
        "ro_membrane": "HPA-RO-8040-LF-WW",
        "stages": 2,
        "vessels_per_stage": [4, 2],
        "elements_per_vessel": 6,
    }
    res = engine.calculate_system(inp)
    res["project_name"] = "JSW(RO-2)"
    res["project_details"] = {
        "name": "JSW(RO-2)",
        "project_id": "PRJ-101",
        "company": "Permionics",
        "customer": "JSW Steel",
        "country": "India",
        "engineer": "Test Engineer",
        "username": "teng",
        "prepared_for": "JSW Team",
        "case_no": "1",
        "case_desc": "Base",
        "revision": "1",
        "rev_desc": "Initial",
        "run_date": "2026-12-12",
        "pace_version": "2.0",
    }

    assert _fmt_date("2026-12-12") == "12/12/2026"
    assert _pd_get(res["project_details"], "missing", "customer") == "JSW Steel"

    out_docx = tmp_path / "test_dec14_report.docx"
    rg = ReportGenerator()
    rg.generate_calculation_report(res, str(out_docx))
    assert out_docx.exists()

    doc = Document(str(out_docx))
    # Logo & title live in section header (repeats on every page)
    assert len(doc.sections) >= 1
    hdr = doc.sections[0].header
    assert len(hdr.tables) == 1
    hdr_text = " ".join(c.text for row in hdr.tables[0].rows for c in row.cells)
    assert "PACE: PERMIONICS ANALYTICAL CALCULATION ENGINE" in hdr_text
    assert "Customized Membrane Solutions" not in hdr_text
    assert 'w:type="fixed"' in doc.tables[0]._tbl.xml

    # Project Information table values & footer run date
    all_tables_text = "\n".join(
        "|".join(c.text for c in row.cells)
        for t in doc.tables for row in t.rows if len(row.cells) >= 2
    )
    for expected in ("PRJ-101", "JSW Steel", "Test Engineer", "1 – Base", "1 – Initial", "12/12/2026"):
        assert expected in all_tables_text, f"Missing {expected} in report tables"

    ftr_text = doc.sections[0].footer.paragraphs[0].text
    assert "JSW(RO-2)" in ftr_text
    assert "12/12/2026" in ftr_text


def test_degasser_applies_only_to_ro_permeate():
    engine = SystemEngine()
    inp = {
        "technology_train": "RO",
        "feed_water": {
            "sodium": 130.0, "calcium": 85.0, "magnesium": 28.0, "potassium": 4.5,
            "chloride": 241.44, "sulfate": 110.0, "bicarbonate": 180.0,
            "temperature": 25.0, "ph": 7.5, "tds": 815.0,
        },
        "target_flow_m3h": 50.0,
        "target_recovery_pct": 75.0,
        "ro_membrane": "HPA-RO-8040-LF-WW",
        "stages": 2,
        "vessels_per_stage": [4, 2],
        "elements_per_vessel": 6,
        # Even if passed with pre-treatment location, degasser must move to RO permeate
        "degasser": {"enabled": True, "efficiency": 95, "residual_co2_mg_l": 5, "location": "pre"},
        "feed_conditioning": {"enabled": True, "chemical": "HCl", "target_ph": 6.5, "co2_degassing": True},
        "permeate_conditioning": {"enabled": True, "chemical": "NaOH", "target_ph": 7.2},
    }
    res = engine.calculate_system(inp)
    fc = res.get("feed_conditioning") or {}
    pc = res.get("permeate_conditioning") or {}
    # Feed gets HCl only (no degasser stripping on feed)
    assert fc.get("degasser_applied") is False
    assert abs(res["ro_feed_ph"] - 6.5) < 0.2
    # Degasser applied post-treatment on RO permeate
    assert pc.get("degasser_applied") is True


def test_toray_aging_flow_factors_and_projection():
    assert toray_flow_factor("SEAWATER", 0)[0] == 0.945
    assert toray_flow_factor("WASTEWATER", 0)[0] == 0.861
    assert toray_flow_factor("RO_PERMEATE", 0)[0] == 0.977
    assert toray_flow_factor("LOW_TDS", 0)[0] == 0.923
    assert toray_flow_factor("SEAWATER_BEACH", 0)[0] == 1.0

    ro = ROEngine()
    ions = {"Na": 500.0, "Cl": 770.0, "Ca": 50.0, "HCO3": 120.0}
    res_well = ro.simulate_system(
        feed_flow_m3h=50.0, feed_pressure_bar=15.0, feed_ions=ions, temp_c=25.0,
        membrane_model="BW30-400", stages=2, vessels_per_stage=[4, 2], elements_per_vessel=6,
        source_type="WELL_WATER",
    )
    assert res_well["summary"]["water_type"] == "Brackish Well"
    assert res_well["summary"]["flow_factor"] == 0.923

    res_missing = ro.simulate_system(
        feed_flow_m3h=50.0, feed_pressure_bar=15.0, feed_ions=ions, temp_c=25.0,
        membrane_model="BW30-400", stages=2, vessels_per_stage=[4, 2], elements_per_vessel=6,
        source_type="SEAWATER_BEACH",
    )
    assert res_missing["summary"]["flow_factor"] == 1.0
    assert any("No Toray flow factor for Sea Well" in w["type"] for w in res_missing["warnings"])

    phys = PhysicsAgingEngine()
    proj = phys.run_toray_projection(
        baseline_ro_result=res_well, feed_ions=ions, temp_c=25.0, membrane_model="BW30-400",
        stages=2, vessels_per_stage=[4, 2], elements_per_vessel=6,
        target_recovery_pct=res_well["summary"]["total_recovery"] * 100.0,
        feed_flow_m3h=50.0, n_years=5, source_type="WELL_WATER",
    )
    snaps = proj["annual_snapshots"]
    assert len(snaps) == 6
    assert proj["aging_basis"] == "toray"
    assert proj["aging_water_type"] == "Brackish Well"
    # Permeate flow constant, feed pressure and TDS strictly increasing across years
    q0 = snaps[0]["perm_flow"]
    for i in range(1, 6):
        assert abs(snaps[i]["perm_flow"] - q0) < 1e-6
        assert snaps[i]["feed_pressure_bar"] > snaps[i - 1]["feed_pressure_bar"]
        assert snaps[i]["perm_tds"] > snaps[i - 1]["perm_tds"]

    # Missing Toray water type returns Year 0 + aging_message
    proj_missing = phys.run_toray_projection(
        baseline_ro_result=res_missing, feed_ions=ions, temp_c=25.0, membrane_model="BW30-400",
        stages=2, vessels_per_stage=[4, 2], elements_per_vessel=6,
        target_recovery_pct=res_missing["summary"]["total_recovery"] * 100.0,
        feed_flow_m3h=50.0, n_years=5, source_type="SEAWATER_BEACH",
    )
    assert len(proj_missing["annual_snapshots"]) == 1
    assert "No Toray ageing data yet" in proj_missing.get("aging_message", "")


def test_auth_401_omits_www_authenticate_header():
    from fastapi.testclient import TestClient
    import base64
    from server import app

    client = TestClient(app)
    bad_tok = base64.b64encode(b"wrong:creds").decode()
    resp_bad = client.post("/api/verify-auth", headers={"Authorization": f"Basic {bad_tok}"})
    assert resp_bad.status_code == 401
    assert "www-authenticate" not in {k.lower() for k in resp_bad.headers.keys()}

    good_user = os.environ.get("API_USERNAME", "pace_permionics")
    good_pass = os.environ.get("API_PASSWORD", "satyaraj_permionics@2026")
    good_tok = base64.b64encode(f"{good_user}:{good_pass}".encode()).decode()
    resp_ok = client.post("/api/verify-auth", headers={"Authorization": f"Basic {good_tok}"})
    assert resp_ok.status_code == 200


def test_launch_page_route_and_root_redirect():
    from fastapi.testclient import TestClient
    from server import app

    client = TestClient(app)
    resp_root = client.get("/", follow_redirects=False)
    assert resp_root.status_code == 307
    assert resp_root.headers.get("location") == "/index.html"

    resp_launch = client.get("/launch")
    assert resp_launch.status_code == 200
    assert "text/html" in resp_launch.headers.get("content-type", "")
    assert 'id="pace-launch-btn"' in resp_launch.text
    assert "/index.html?from=launch" in resp_launch.text
    assert (BACKEND / "server.py").read_bytes() == (BACKEND / "server_impl.py").read_bytes()
