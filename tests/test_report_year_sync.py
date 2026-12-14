import sys
from pathlib import Path
from docx import Document

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from report_generator import ReportGenerator
from server import PhysicsCalcInput, SystemCalcInput, _apply_selected_year_to_result, calculate_system_physics
from system_engine import SystemEngine


def _sample_payload():
    return {
        "technology_train": "RO",
        "feed_water": {
            "calcium": 85.0, "magnesium": 28.0, "sodium": 130.0, "potassium": 4.5,
            "chloride": 241.44, "sulfate": 110.0, "bicarbonate": 180.0,
            "temperature": 25.0, "ph": 7.2, "tds": 815.0,
        },
        "target_flow_m3h": 50.0,
        "target_recovery_pct": 75.0,
        "source_type": "WELL_WATER",
        "ro_membrane": "HPA-RO-8040-LF-WW",
        "stages": 2,
        "vessels_per_stage": [4, 2],
        "elements_per_vessel": 6,
    }


def test_apply_selected_year_updates_overview_and_recycle():
    base = SystemEngine().calculate_system_with_recycle({**_sample_payload(), "recycle_enabled": True, "recycle_flow_m3h": 10.0})
    base_summ = base["ro_results"]["summary"]
    p0 = base_summ["feed_pressure_bar"]
    t0 = base_summ["perm_tds"]
    s0 = base_summ["sec_kwh_m3"]
    hp0 = base_summ["hp_pump_power_kw"]
    tot0 = base_summ["total_power_kw"]

    physics_res = {
        "annual_snapshots": [
            {"year": 0, "feed_pressure_bar": p0, "perm_tds": t0, "sec_kwh_m3": s0, "npf": 1.0, "nsp": 1.0, "fri": 0.0, "b_irr": 1.0},
            {"year": 3, "feed_pressure_bar": round(p0 * 1.15, 3), "perm_tds": round(t0 * 1.33, 3), "sec_kwh_m3": round(s0 * 1.15, 4), "npf": 0.9187, "nsp": 1.33, "fri": 0.0, "b_irr": 1.331},
        ]
    }
    _apply_selected_year_to_result(base, physics_res, 3)

    assert base_summ["physics_year"] == 3
    assert base_summ["feed_pressure_bar"] == physics_res["annual_snapshots"][1]["feed_pressure_bar"]
    assert base_summ["perm_tds"] == physics_res["annual_snapshots"][1]["perm_tds"]
    assert base_summ["sec_kwh_m3"] == physics_res["annual_snapshots"][1]["sec_kwh_m3"]
    assert base_summ["hp_pump_power_kw"] == round(hp0 * (physics_res["annual_snapshots"][1]["feed_pressure_bar"] / p0), 2)
    assert base_summ["total_power_kw"] == round(tot0 * (physics_res["annual_snapshots"][1]["sec_kwh_m3"] / s0), 2)
    assert base["recycle"]["feed_pressure_bar"] == base_summ["feed_pressure_bar"]
    assert base["recycle"]["permeate_tds_mg_l"] == base_summ["perm_tds"]


def test_report_replicates_selected_year_overview_values(tmp_path):
    payload = _sample_payload()
    phys_inp = PhysicsCalcInput(**payload, projection_year=4, n_years=5)
    phys_out = calculate_system_physics(phys_inp)

    # Simulate the generate_calc_report flow (Year-0 engine re-run + snapshot merge)
    report_result = SystemEngine().calculate_system(payload)
    report_result["physics_results"] = phys_out["physics_results"]
    report_result["physics_selected_year"] = 4
    _apply_selected_year_to_result(report_result, phys_out["physics_results"], 4)

    ui_summ = phys_out["ro_results"]["summary"]
    rep_summ = report_result["ro_results"]["summary"]
    assert rep_summ["feed_pressure_bar"] == ui_summ["feed_pressure_bar"]
    assert rep_summ["perm_tds"] == ui_summ["perm_tds"]
    assert rep_summ["sec_kwh_m3"] == ui_summ["sec_kwh_m3"]
    assert rep_summ["hp_pump_power_kw"] == ui_summ["hp_pump_power_kw"]
    assert rep_summ["total_power_kw"] == ui_summ["total_power_kw"]

    out_docx = tmp_path / "year4_report.docx"
    ReportGenerator().generate_calculation_report(report_result, str(out_docx))
    doc = Document(str(out_docx))
    tables_txt = "\n".join(
        f"{r.cells[0].text}|{r.cells[1].text}"
        for t in doc.tables for r in t.rows if len(r.cells) >= 2
    )
    assert "Projection Year|Year 4 (Projected)" in tables_txt
    assert f"Feed Pressure|{ui_summ['feed_pressure_bar']:.1f} bar" in tables_txt
    assert f"Permeate TDS|{ui_summ['perm_tds']:.2f} mg/L" in tables_txt
    assert f"Specific Energy Consumption|{ui_summ['sec_kwh_m3']:.3f} kWh/m³" in tables_txt
