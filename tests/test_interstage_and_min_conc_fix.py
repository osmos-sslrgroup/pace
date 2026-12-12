import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import calc_engine as ce
from calc_engine import ROEngine, min_conc_flow_m3h, MIN_CONC_FLOW_8IN_M3H
from membrane_database import MembraneDatabase
from system_engine import SystemEngine, _interstage_loss
from server import SystemCalcInput, PhysicsCalcInput


def test_min_conc_flow_8in_and_4in_scaling():
    mem_8 = {"diameter_m": 0.201, "min_conc_flow_m3h": 3.63}
    assert min_conc_flow_m3h(mem_8, "RO_PERMEATE") == (2.4, "RO Permeate")
    assert min_conc_flow_m3h(mem_8, "RO_PERMEATE_HIGH_PH") == (3.0, "RO Permeate (High pH)")
    assert min_conc_flow_m3h(mem_8, "WELL_WATER") == (3.0, "Brackish Well")
    assert min_conc_flow_m3h(mem_8, "LOW_TDS") == (3.0, "Brackish Well")
    assert min_conc_flow_m3h(mem_8, "BRACKISH_GW") == (3.0, "Brackish Well")
    assert min_conc_flow_m3h(mem_8, "SURFACE_SDI3") == (3.0, "Brackish Surface MF/UF")
    assert min_conc_flow_m3h(mem_8, "SURFACE") == (3.63, "Brackish Surface")
    assert min_conc_flow_m3h(mem_8, "SEAWATER") == (3.63, "Sea Open")
    assert min_conc_flow_m3h(mem_8, "SEAWATER_BEACH") == (3.63, "Sea Well")
    assert min_conc_flow_m3h(mem_8, "WASTEWATER") == (3.63, "Tertiary Waste (Filtered)")
    assert min_conc_flow_m3h(mem_8, "WASTEWATER_UF") == (3.63, "Tertiary Waste MF/UF")
    assert min_conc_flow_m3h(mem_8, None) == (3.63, "membrane datasheet")
    assert min_conc_flow_m3h(mem_8, "UNKNOWN_SRC") == (3.63, "membrane datasheet")

    mem_4 = {"diameter_m": 0.102, "min_conc_flow_m3h": 0.91}
    lim, basis = min_conc_flow_m3h(mem_4, "RO_PERMEATE")
    assert lim == round(0.91 * 2.4 / 3.63, 3)
    assert basis == "RO Permeate"


def test_conc_flow_warning_uses_exit_flow_and_no_legacy_interstage_warning():
    engine = ROEngine()
    ions = {"Na": 200.0, "Cl": 308.0, "Ca": 40.0, "HCO3": 100.0, "SO4": 60.0}
    res = engine.simulate_system(
        feed_flow_m3h=50.0,
        feed_pressure_bar=14.0,
        feed_ions=ions,
        temp_c=25.0,
        membrane_model="HPA-RO-8040-LF-WW",
        stages=2,
        vessels_per_stage=[4, 2],
        elements_per_vessel=6,
        enable_booster=False,
        interstage_loss_bar=0.25,
        source_type="WELL_WATER",
    )
    warning_types = [w["type"] for w in res["warnings"]]
    assert not any("Interstage pressure low" in t for t in warning_types)
    assert not any(t.startswith("Flow < Min Conc Flow") for t in warning_types)
    assert res["summary"]["interstage_loss_bar"] == 0.25
    assert res["summary"]["min_conc_flow_m3h"] == 3.0
    assert res["summary"]["min_conc_flow_basis"] == "Brackish Well"
    assert res["booster_pumps"][0]["interstage_loss_bar"] == 0.25

    for w in res["warnings"]:
        if w["type"].startswith("Conc Flow < Min Conc Flow"):
            assert w["limit"] == 3.0
            assert w["basis"] == "Brackish Well"


def test_starvation_warning_fires_when_stage_2_ndp_low():
    engine = ROEngine()
    ions = {"Na": 2500.0, "Cl": 3850.0}
    res = engine.simulate_system(
        feed_flow_m3h=30.0,
        feed_pressure_bar=8.0,
        feed_ions=ions,
        temp_c=25.0,
        membrane_model="BW30-400",
        stages=2,
        vessels_per_stage=[4, 2],
        elements_per_vessel=6,
        enable_booster=False,
        interstage_loss_bar=3.0,
        source_type="WELL_WATER",
    )
    warning_types = [w["type"] for w in res["warnings"]]
    assert any(
        "Stage 2 NDP low - consider booster" in t or "Stage 2 flux < 50% of Stage 1" in t
        for t in warning_types
    )


def test_system_engine_interstage_loss_helper_and_server_schema():
    assert _interstage_loss({}) == 0.0
    assert _interstage_loss({"interstage_loss_bar": 0.4}) == 0.4
    assert _interstage_loss({"dp_interbank_bar": 0.3}) == 0.3
    assert _interstage_loss({"interstage_loss_bar": 0.5}, {"interstage_loss_bar": 0.2}) == 0.2
    assert _interstage_loss({"interstage_loss_bar": -1.0}) == 0.0

    assert "interstage_loss_bar" in SystemCalcInput.model_fields
    assert "interstage_loss_bar" in PhysicsCalcInput.model_fields
    assert SystemCalcInput.model_fields["interstage_loss_bar"].default == 0.0
    assert PhysicsCalcInput.model_fields["interstage_loss_bar"].default == 0.0


def test_toray_calibration_preserved_in_calc_engine():
    assert hasattr(ce, "split_carbonate")
    assert hasattr(ce, "respeciate_carbonate")
    assert hasattr(ce, "TDS_EXCLUDE")
    assert ce.TDS_EXCLUDE == ("CO2",)
    mem = MembraneDatabase.get_ro_membrane("TM720D-400")
    assert "dp_factor" in mem and "k_factor" in mem
