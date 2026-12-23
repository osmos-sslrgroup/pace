"""
PACE - UF engine (rewritten 22 Dec 2026, UF_DESIGN_2026_12_22)

Same entry point as before:  UFEngine().simulate_uf(gross_feed_flow_m3h, temp_c, module_name, ...)
returns the old keys (overview, operating_conditions, water_quality, warnings) plus the new UF design results.

What changed against the old engine
  * The water balance is the one used by the UF design popup (index.html). It matches the five membrane
    projections of 18 and 21 Dec 2026 (flux, net filtrate and recovery within 1 %, TMP within 0.01 bar).
  * The design inputs come from `uf_config` (the popup's saved inputs, PACE_UF_CONFIG.inputs). Without it the
    engine uses the starting values of the UF water type (uf_design_basis.py) and sizes the system itself.
  * Minimum UF recovery 90 %: the filtration duration is raised (20 -> 90 min) and the modules re-sized until
    the recovery is >= 90.0 %. Below 90 % = error.
  * Removed hardcoded values: 90 min filtration, 168 h CEB, 90 d CIP, 1.5 x forward flush, Lp20 = 400,
    n = ceil(Q / design flux / area), fouled TMP = 2 x clean.
  * TMP = flux x VCF(T_min) / Lp25 (clean membrane, no fouling allowance), VCF referred to 25 degC.
  * Checks: module flux range, flow ranges and recovery = error; water-type flux range, datasheet limits
    (TMP, feed / backwash pressure, temperature, pH) and NaOCl = warning; CEB / CIP intervals and doses = no check.

Flux in this file is the INSTANTANEOUS flux during filtration unless it says "average".
"""

import math
from typing import Any, Dict, List, Optional

from membrane_database import MembraneDatabase
import uf_design_basis as B


def _num(v, default):
    try:
        if v is None or v == "":
            return default
        x = float(v)
        return x if math.isfinite(x) else default
    except (TypeError, ValueError):
        return default


def _clean(o):
    """inf / nan -> None, so the result is valid JSON."""
    if isinstance(o, float) and not math.isfinite(o):
        return None
    if isinstance(o, dict):
        return {k: _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_clean(v) for v in o]
    return o


def viscosity_factor(temp_c: float) -> float:
    """Viscosity at temp_c / viscosity at 25 degC (VCF > 1 below 25 degC)."""
    return math.exp(B.VISCOSITY_B * (1.0 / (temp_c + 273.15) - 1.0 / 298.15))


def _module(name: Optional[str]) -> Dict[str, Any]:
    m = MembraneDatabase.get_uf_module(name)          # raises ValueError for an unknown name
    return {
        "name": m.get("model") or name, "area": float(m["membrane_area_m2"]),
        "lo": float(m.get("min_flux_lmh", 30.0)), "hi": float(m["max_filtration_flux_lmh"]),
        "lp": float(m.get("permeability_Lp25", 140.0)), "lp_est": bool(m.get("permeability_is_estimate", True)),
        "hold": m.get("holdup_volume_l"), "p_feed": m.get("max_feed_pressure_bar"),
        "p_bw": float(m.get("max_backwash_pressure_bar", 2.5)), "tmp_max": float(m.get("max_tmp_bar", 2.0)),
        "t_max": float(m.get("max_temp_c", 40.0)), "ph": list(m.get("ph_range", [2.0, 11.0])),
        "cl_max": float(m.get("max_naocl_mg_l", B.NAOCL_MAX_MG_L)),
        "cl_life": float(m.get("max_naocl_exposure_ppmh", B.NAOCL_LIFE_PPMH)),
        "pore": m.get("pore_size_um"), "material": m.get("material"), "technique": m.get("technique"),
        "cost": float(m.get("unit_cost_inr", 100000.0)),
    }


class UFEngine:
    @staticmethod
    def _viscosity_correction(temp_c: float) -> float:
        """Backward-compatible viscosity correction factor wrapper (Vogel/Arrhenius relative to 25 degC)."""
        return viscosity_factor(temp_c)

    # ------------------------------------------------------------------
    # Inputs
    # ------------------------------------------------------------------
    @staticmethod
    def build_inputs(uf_config: Optional[Dict[str, Any]] = None, module_name: Optional[str] = None,
                     water_type: Optional[str] = None, source_type: Optional[str] = None):
        """
        Design inputs = defaults <- starting values of the water type <- uf_config (values the user saved).
        Returns (inputs, auto) where auto=True means the system must be sized here (no saved configuration).
        """
        cfg = dict(uf_config or {})
        s = dict(B.DEFAULTS)
        uwt = B.uf_water_type(cfg.get("uwt") or water_type, source_type)
        s["uwt"] = uwt
        for k, v in B.PRESETS.get(uwt, {}).items():
            s[k] = v
        auto = not ("perTrain" in cfg and "trains" in cfg and "flux" in cfg)
        for k, v in cfg.items():
            if k in ("uwt",):
                continue
            if k in B.FIELDS:
                s[k] = _num(v, s.get(k))
            else:
                s[k] = v
        s["module"] = str(module_name or cfg.get("module") or s["module"]).replace(" ", "")
        for k in B.INTEGER_FIELDS:
            s[k] = int(round(_num(s.get(k), B.DEFAULTS[k])))
        return s, auto

    # ------------------------------------------------------------------
    # Water balance (same formulas as the popup's compute())
    # ------------------------------------------------------------------
    @staticmethod
    def water_balance(s: Dict[str, Any], m: Dict[str, Any], q_feed: float, t_cold: float) -> Dict[str, Any]:
        n = s["trains"] * s["perTrain"]
        area = n * m["area"]
        valve = s["valves"] * s["tValve"]
        wash = s["bwAir"] / max(1, s["bwBetween"]) + s["bwDrain"] + s["bwTop"] + s["bwBot"]
        t_bw = (wash + s["bwFf"] + valve) / 60.0                                    # min
        has_ceb = s["cleaning"] != "Mini-CIP only"
        acid = has_ceb and (s.get("cebminOn") or s.get("ceborgOn"))
        alk = has_ceb and (s.get("cebalkOn") or s.get("ceboxiOn"))
        ceb_per_h = (1.0 / s["acidInt"] if acid else 0.0) + (1.0 / s["alkInt"] if alk else 0.0)
        # CEB = dosing steps + soak + one rinse backwash + forward flush (the rinse takes the place of a backwash)
        t_ceb = (s["cebAir"] + s["cebDrain"] + s["cebTop"] + s["cebBot"] + s["cebSoak"] * 60 + wash + s["cebFf"] + 2 * valve) / 60.0
        on = max(0.01, 1.0 - t_ceb * ceb_per_h / 60.0 - min(s["mit"], 1439) / 1440.0)
        avail = s["tFilt"] / (s["tFilt"] + t_bw) * on
        cyc = 60.0 / (s["tFilt"] + t_bw) * on                                      # backwashes per hour
        q_str = q_feed * s["strRec"] / 100.0
        bw_train = s["bwFlux"] * m["area"] * s["perTrain"] / 1000.0
        ceb_train = s["cebFlux"] * m["area"] * s["perTrain"] / 1000.0
        # water per module, m3/h
        bw1 = s["bwFlux"] * m["area"] / 1000.0 * (s["bwTop"] + s["bwBot"]) / 3600.0 * cyc
        ceb1 = s["cebFlux"] * m["area"] / 1000.0 * (s["cebTop"] + s["cebBot"]) / 3600.0 * ceb_per_h
        ff1 = s["ffFlow"] * (s["bwFf"] / 3600.0 * cyc + s["cebFf"] / 3600.0 * ceb_per_h)
        uses = [(s["ffWater"], ff1), (s["bwWater"], bw1), (s["cebWater"], ceb1)]
        frm = lambda w: sum(u for src, u in uses if src == w)
        pre1 = frm("Pretreated")
        gross = q_str - pre1 * n
        net = gross - frm("UF filtrate") * n
        flux = gross / avail * 1000.0 / area if area > 0 and avail > 0 else float("inf")
        denom = s["flux"] * m["area"] * avail / 1000.0 + pre1
        need = math.ceil(q_str / denom - 1e-9) if denom > 0 else float("inf")
        # peak feed = all trains filtering, or one train in forward flush while the others filter
        peak = max(gross / avail,
                   gross / avail * (s["trains"] - 1) / s["trains"] + s["ffFlow"] * s["perTrain"]
                   if s["ffWater"] == "Pretreated" else 0.0) / (s["strRec"] / 100.0)
        vcf = viscosity_factor(t_cold)
        tmp = flux * vcf / m["lp"]
        return {
            "n": n, "area": area, "flux": flux, "avg": gross * 1000.0 / area if area else 0.0,
            "t_bw": t_bw, "t_ceb": t_ceb, "ceb_per_h": ceb_per_h, "avail": avail, "cyc": cyc, "on": on,
            "q_str": q_str, "gross": gross, "net": net, "waste": (bw1 + ceb1 + ff1) * n,
            "bw_m3h": bw1 * n, "ceb_m3h": ceb1 * n, "ff_m3h": ff1 * n,
            "rec": net / q_str * 100.0 if q_str > 0 else 0.0, "peak": peak,
            "bw_train": bw_train, "ceb_train": ceb_train, "need": need, "vcf": vcf, "tmp": tmp,
            "p_in": s["pFil"] + s["pPipe"] + tmp, "p_bw": s["pBw"] + s["bwFlux"] * vcf / m["lp"],
            "cip_tank_m3": (s["perTrain"] * m["hold"] * s["szCip"] / 100.0 / 1000.0) if m["hold"] else None,
        }

    @staticmethod
    def _rec_ok(rec: float) -> bool:
        return round(rec * 10.0) / 10.0 >= B.MIN_RECOVERY_PCT          # compared as displayed, one decimal

    def _autosize(self, s, m, q, t_cold):
        r = self.water_balance(s, m, q, t_cold)
        if math.isfinite(r["need"]) and r["need"] > 0:
            s["perTrain"] = int(math.ceil(r["need"] / s["trains"]))

    def _fit(self, s, m, q, t_cold, t0=20):
        """Shortest filtration duration (whole min, t0..MAX_FILTRATION_MIN) that gives MIN_RECOVERY_PCT. True if found."""
        keep = (s["tFilt"], s["perTrain"])
        s["tFilt"] = max(1, int(math.ceil(t0 or 20)))
        need = self.water_balance(s, m, q, t_cold)["need"]
        if math.isfinite(need) and 0 < need < s["trains"]:       # small flow: no more trains than modules needed
            s["trains"] = int(need)
        for t in range(max(1, int(math.ceil(t0 or 20))), B.MAX_FILTRATION_MIN + 1):
            s["tFilt"] = t
            self._autosize(s, m, q, t_cold)
            if self._rec_ok(self.water_balance(s, m, q, t_cold)["rec"]):
                return True
        s["tFilt"], s["perTrain"] = keep
        self._autosize(s, m, q, t_cold)
        return False

    # ------------------------------------------------------------------
    # Main entry
    # ------------------------------------------------------------------
    def simulate_uf(self, gross_feed_flow_m3h: float, temp_c: float = 25.0, module_name: Optional[str] = None,
                    feed_turbidity: float = 0.0, feed_tss: Optional[float] = None, feed_tds: float = 0.0,
                    feed_ph: float = 7.0, uf_config: Optional[Dict[str, Any]] = None,
                    temp_min: Optional[float] = None, temp_max: Optional[float] = None,
                    water_type: Optional[str] = None, source_type: Optional[str] = None,
                    module_life_years: float = 7.0, feed_toc: Optional[float] = None) -> Dict[str, Any]:
        q = float(gross_feed_flow_m3h)
        s, auto = self.build_inputs(uf_config, module_name, water_type, source_type)
        m = _module(s["module"])
        t_des = _num(temp_c, 25.0)
        t_cold = _num(temp_min, t_des)
        t_hot = _num(temp_max, t_des)
        wr = B.UF_WATER_TYPES.get(s["uwt"])
        fit_found = True
        if auto:
            # starting flux = middle of the water-type range, kept inside the module range
            s["flux"] = min(m["hi"], max(m["lo"], (wr[0] + wr[1]) / 2.0)) if wr else m["lo"]
            fit_found = self._fit(s, m, q, t_cold, t0=B.DEFAULTS["tFilt"])
        r = self.water_balance(s, m, q, t_cold)
        warnings = self._checks(s, m, r, t_hot, feed_ph, wr, module_life_years, fit_found)
        design_ok = not any(w["status"] == "FAIL" for w in warnings)

        # recommended configurations: 1..8 online trains
        configs = []
        if math.isfinite(r["need"]) and r["need"] > 0:
            for t in range(1, 9):
                p = int(math.ceil(r["need"] / t))
                rr = self.water_balance(dict(s, trains=t, perTrain=p), m, q, t_cold)
                configs.append({"online_trains": t, "modules_per_train": p, "online_modules": t * p,
                                "operating_flux_lmh": round(rr["flux"], 1), "recovery_pct": round(rr["rec"], 2),
                                "selected": t == s["trains"] and p == s["perTrain"]})

        chem = self._chemicals(s, m, r)
        naocl = self._naocl_exposure(s, r, m, module_life_years)
        pumps = self._pumps(s, m, r)
        total_trains = s["trains"] + s["standby"] + s["redundant"]
        total_modules = total_trains * s["perTrain"]
        prod_turb = 0.1 if (feed_turbidity or 0) > 0 else 0.0

        return _clean({
            # ---- old keys (report_generator, script.js, system_engine) ----
            "overview": {
                "module_type": m["name"],
                "online_units": s["trains"],
                "total_modules": total_modules,
                "online_modules": r["n"],
                "gross_feed_m3h": round(q, 3),
                "net_product_m3h": round(r["net"], 3),
                "recovery_pct": round(r["rec"], 2),
                "tmp_design_bar": round(r["flux"] * viscosity_factor(t_des) / m["lp"], 3),
                "tmp_tmin_bar": round(r["tmp"], 3),
                "tmp_is_estimate": m["lp_est"],
                # new
                "uf_water_type": s["uwt"] or None,
                "water_type_flux_range_lmh": list(wr) if wr else None,
                "online_trains": s["trains"], "standby_trains": s["standby"], "redundant_trains": s["redundant"],
                "modules_per_train": s["perTrain"],
                "operating_flux_lmh": round(r["flux"], 1),
                "average_flux_lmh": round(r["avg"], 1),
                "design_flux_lmh": s["flux"],
                "gross_filtrate_m3h": round(r["gross"], 3),
                "waste_m3h": round(r["waste"], 3),
                "peak_feed_m3h": round(r["peak"], 2),
                "strainer_feed_m3h": round(r["q_str"], 3),
                "design_ok": design_ok,
                "auto_sized": auto,
            },
            "operating_conditions": {
                "filtration_duration_min": s["tFilt"],
                "filtration_flux_lmh": round(r["flux"], 1),
                "average_flux_lmh": round(r["avg"], 1),
                "backwash_duration_min": round(r["t_bw"], 2),
                "backwash_flux_lmh": s["bwFlux"],
                "ceb_duration_min": round(r["t_ceb"], 2),
                "ceb_flux_lmh": s["cebFlux"],
                "forward_flush_m3h_per_module": s["ffFlow"],
                "air_scour_nm3h_per_module": s["air"],
                "cip_recycle_m3h_per_module": s["cipFlow"],
                "acid_ceb_interval_h": s["acidInt"], "alkali_ceb_interval_h": s["alkInt"],
                "cip_interval_d": s["cipInt"], "cleaning_mode": s["cleaning"],
                "availability_pct": round(r["avail"] * 100.0, 2),
                "backwashes_per_hour": round(r["cyc"], 3), "cebs_per_hour": round(r["ceb_per_h"], 4),
                "temperature_design_c": t_des, "temperature_min_c": t_cold, "temperature_max_c": t_hot,
                "viscosity_factor_tmin": round(r["vcf"], 4),
            },
            "water_quality": {
                "temperature_c": t_des, "feed_turbidity_ntu": feed_turbidity, "prod_turbidity_ntu": prod_turb,
                "feed_tss_mgl": feed_tss, "prod_tss_mgl": 0.0 if feed_tss is not None else None,
                "feed_tds_mgl": feed_tds, "prod_tds_mgl": feed_tds,          # UF does not remove TDS
                "feed_toc_mgl": feed_toc,
                "prod_toc_mgl": None if feed_toc is None else round(feed_toc * (1 - s["toc"] / 100.0), 3),
                "feed_ph": feed_ph,
            },
            "sizing": {"total_modules": total_modules, "online_modules": r["n"], "total_trains": total_trains,
                       "modules_needed_online": r["need"], "recommended_configurations": configs},
            "water_balance": {
                "feed_m3h": round(q, 3), "after_strainer_m3h": round(r["q_str"], 3),
                "strainer_loss_m3h": round(q - r["q_str"], 3),
                "gross_filtrate_m3h": round(r["gross"], 3), "net_filtrate_m3h": round(r["net"], 3),
                "backwash_m3h": round(r["bw_m3h"], 3), "ceb_m3h": round(r["ceb_m3h"], 3),
                "forward_flush_m3h": round(r["ff_m3h"], 3), "waste_m3h": round(r["waste"], 3),
                "recovery_pct": round(r["rec"], 2), "peak_feed_m3h": round(r["peak"], 2),
                "water_sources": {"backwash": s["bwWater"], "forward_flush": s["ffWater"], "ceb": s["cebWater"],
                                  "cip": s["cipWater"]},
            },
            "pressures": {
                "clean_tmp_tmin_bar": round(r["tmp"], 3), "feed_pressure_at_module_bar": round(r["p_in"], 2),
                "backwash_pressure_bar": round(r["p_bw"], 2), "permeability_Lp25_lmh_bar": m["lp"],
                "permeability_is_estimate": m["lp_est"],
                "note": "Clean membrane, no fouling allowance. Pressure drops are user inputs (Additional settings).",
            },
            "pumps": pumps,
            "air": {"air_scour_nm3h_per_train": round(s["air"] * s["perTrain"], 1)},
            "chemicals": chem,
            "naocl": naocl,
            "cip": {"tank_m3": None if r["cip_tank_m3"] is None else round(r["cip_tank_m3"], 3),
                    "recycle_m3h_per_train": round(s["cipFlow"] * s["perTrain"], 2),
                    "temperature_c": s["cipTemp"],
                    "note": None if m["hold"] else "Module hold-up volume not available: CIP tank not sized."},
            "module": {"name": m["name"], "area_m2": m["area"], "flux_range_lmh": [m["lo"], m["hi"]],
                       "pore_size_um": m["pore"], "material": m["material"], "technique": m["technique"],
                       "max_feed_pressure_bar": m["p_feed"], "max_backwash_pressure_bar": m["p_bw"],
                       "max_tmp_bar": m["tmp_max"], "max_temp_c": m["t_max"], "ph_range": m["ph"],
                       "permeability_Lp25": m["lp"], "permeability_is_estimate": m["lp_est"],
                       "holdup_volume_l": m["hold"]},
            "design_inputs": s,
            "warnings": warnings,
        })

    # ------------------------------------------------------------------
    def _checks(self, s, m, r, t_hot, feed_ph, wr, life_y, fit_found) -> List[Dict[str, Any]]:
        out = []

        def add(typ, status, unit="", limit=None, estimate=None, level=None):
            out.append({"type": typ, "unit": unit, "limit": limit,
                        "estimate": None if estimate is None else round(estimate, 3), "status": status,
                        "severity": level or ("error" if status == "FAIL" else "warning")})

        # errors (block)
        if not self._rec_ok(r["rec"]):
            msg = (f"UF recovery below {B.MIN_RECOVERY_PCT:.0f} %" if fit_found else
                   f"{B.MIN_RECOVERY_PCT:.0f} % UF recovery not possible with up to {B.MAX_FILTRATION_MIN} min "
                   f"filtration - raise the flux or reduce backwash / flush time")
            add(msg, "FAIL", "%", B.MIN_RECOVERY_PCT, r["rec"])
        if not (m["lo"] <= s["flux"] <= m["hi"]):
            add(f"Design flux outside the {m['name']} range {m['lo']:g}-{m['hi']:g} LMH", "FAIL", "LMH",
                [m["lo"], m["hi"]], s["flux"])
        for k, (label, _d, unit, lo, hi) in B.FIELDS.items():
            if k == "flux" or self._disabled(s, k):
                continue
            v = s.get(k)
            if not isinstance(v, (int, float)) or not (lo <= v <= hi):
                add(f"{label} outside the allowed range {lo:g}-{hi:g} {unit}".strip(), "FAIL", unit, [lo, hi], v)
        # warnings
        if r["flux"] > s["flux"] * 1.0001:
            add("Operating flux above the design flux - pick a recommended configuration", "WARN", "LMH", s["flux"], r["flux"])
        if wr and not (wr[0] <= s["flux"] <= wr[1]):
            add(f"Design flux outside {wr[0]:g}-{wr[1]:g} LMH for {s['uwt'].lower()}", "WARN", "LMH", list(wr), s["flux"])
        if not wr:
            add("UF feed water type not selected - flux range not checked", "WARN")
        est = " (estimate)" if m["lp_est"] else ""
        if r["tmp"] > m["tmp_max"]:
            add(f"Clean TMP at min. temperature above the datasheet maximum{est}", "WARN", "bar", m["tmp_max"], r["tmp"])
        if m["p_feed"] and r["p_in"] > m["p_feed"]:
            add(f"Feed pressure at the module above the datasheet maximum{est}", "WARN", "bar", m["p_feed"], r["p_in"])
        if r["p_bw"] > m["p_bw"]:
            add(f"Backwash pressure above the datasheet maximum{est}", "WARN", "bar", m["p_bw"], r["p_bw"])
        if t_hot > m["t_max"]:
            add("Feed temperature above the datasheet maximum", "WARN", "degC", m["t_max"], t_hot)
        if s["cipTemp"] > m["t_max"]:
            add("CIP temperature above the datasheet maximum", "WARN", "degC", m["t_max"], s["cipTemp"])
        ph = _num(feed_ph, None)
        if ph is not None and not (m["ph"][0] <= ph <= m["ph"][1]):
            add("Feed pH outside the datasheet operating range", "WARN", "", m["ph"], ph)
        for on, dose, where in self._cl_doses(s):
            if on and dose > m["cl_max"]:
                add(f"{where} NaOCl dose above the maximum", "WARN", "mg/L", m["cl_max"], dose)
        year = self._naocl_year(s, r)
        if year > 0 and m["cl_life"] / year < life_y:
            add(f"NaOCl exposure reaches {m['cl_life']:,.0f} ppm.h before the {life_y:g}-year module life",
                "WARN", "years", life_y, m["cl_life"] / year)
        return out

    @staticmethod
    def _disabled(s, k) -> bool:
        mini = s["cleaning"] != "CEB only"
        ceb = s["cleaning"] != "Mini-CIP only"
        if k in ("tmpMini", "miniFlow", "miniInt"):
            return not mini
        if k in ("cebFlux", "acidInt", "alkInt", "tmpAcid", "tmpAlk"):
            return not ceb
        if k in ("refill", "szBw"):
            return s["tankOpt"] != "Backwash only"
        if k == "szBwF":
            return s["tankOpt"] == "Backwash only"
        for p in ("ceb", "cip"):
            for c in ("min", "org", "alk", "oxi"):
                if k == p + c:
                    return not s.get(p + c + "On")
        if k == "bwOxi":
            return not s.get("bwOxiOn")
        return False

    @staticmethod
    def _cl_doses(s):
        is_cl = lambda c: c == "NaOCl (12%)"
        use_ceb = s["cleaning"] != "Mini-CIP only"
        return [(use_ceb and s.get("ceboxiOn") and is_cl(s.get("ceboxiChem")), s.get("ceboxi", 0), "CEB"),
                (s.get("cipoxiOn") and is_cl(s.get("cipoxiChem")), s.get("cipoxi", 0), "CIP"),
                (s.get("bwOxiOn") and is_cl(s.get("bwOxiChem")), s.get("bwOxi", 0), "Backwash")]

    def _naocl_year(self, s, r) -> float:
        """NaOCl ppm.h per year: CEB soak + CIP (recycle + soak) + oxidant in every backwash."""
        d = self._cl_doses(s)
        return ((s["ceboxi"] * s["cebSoak"] / 60.0 * 8760.0 / s["alkInt"] if d[0][0] else 0.0)
                + (s["cipoxi"] * (s["cipRec"] + s["cipSoak"]) / 60.0 * 365.0 / s["cipInt"] if d[1][0] else 0.0)
                + (s["bwOxi"] * (s["bwTop"] + s["bwBot"]) / 3600.0 * 8760.0 * 60.0 / (s["tFilt"] + r["t_bw"]) if d[2][0] else 0.0))

    def _naocl_exposure(self, s, r, m, life_y):
        year = self._naocl_year(s, r)
        return {"ppmh_per_year": round(year, 0), "limit_ppmh": m["cl_life"],
                "years_to_limit": round(m["cl_life"] / year, 1) if year > 0 else None,
                "module_life_years": life_y}

    @staticmethod
    def _chemicals(s, m, r):
        """CEB chemical use: dosing rate during the CEB backwash and yearly consumption (100 % and commercial)."""
        rows = []
        if s["cleaning"] == "Mini-CIP only":
            return {"ceb": rows, "total_kg_100pct_per_year": 0.0}
        n = r["n"]
        vol_event = s["cebFlux"] * m["area"] / 1000.0 * (s["cebTop"] + s["cebBot"]) / 3600.0 * n   # m3 per CEB, all modules
        q_dose = s["cebFlux"] * m["area"] * s["perTrain"] / 1000.0                                  # m3/h per train
        total = 0.0
        for kind, interval in (("min", s["acidInt"]), ("org", s["acidInt"]), ("alk", s["alkInt"]), ("oxi", s["alkInt"])):
            if not s.get("ceb" + kind + "On"):
                continue
            chem = s.get("ceb" + kind + "Chem") or B.CHEM_KINDS[kind][1][0]
            w, rho = B.CHEMICALS.get(chem, (1.0, None))
            dose = float(s.get("ceb" + kind, 0) or 0)
            kg100 = dose * vol_event / 1000.0 * 8760.0 / interval
            total += kg100
            rate = dose * q_dose / 1000.0 / w                                   # kg/h commercial during dosing
            rows.append({"kind": B.CHEM_KINDS[kind][0], "chemical": chem, "dose_mg_l": dose,
                         "interval_h": interval, "events_per_year": round(8760.0 / interval, 1),
                         "dosing_rate": round(rate / rho, 3) if rho else round(rate, 3),
                         "dosing_rate_unit": "L/h" if rho else "kg/h",
                         "kg_100pct_per_year": round(kg100, 1), "kg_commercial_per_year": round(kg100 / w, 1),
                         "litre_commercial_per_year": round(kg100 / w / rho, 1) if rho else None})
        return {"ceb": rows, "total_kg_100pct_per_year": round(total, 1),
                "note": "CEB volume = CEB flux x area x (top + bottom backwash time) per event; CIP chemicals not included."}

    @staticmethod
    def _pumps(s, m, r):
        """Pump duty points (flow, pressure). kW = flow x pressure / 36 / efficiency is done in system_engine."""
        feed_bar = s["pFil"] + s["pPipe"] + s["pStr"] + r["tmp"]
        return {
            "feed": {"flow_m3h": round(r["peak"], 2), "pressure_bar": round(feed_bar, 2),
                     "duty_fraction": 1.0},
            "backwash": {"flow_m3h": round(r["bw_train"], 2), "pressure_bar": round(r["p_bw"], 2),
                         "duty_fraction": round(min(1.0, s["trains"] * r["cyc"] * (s["bwTop"] + s["bwBot"]) / 3600.0), 4)},
            "ceb": {"flow_m3h": round(r["ceb_train"], 2),
                    "pressure_bar": round(s["pBw"] + s["cebFlux"] * r["vcf"] / m["lp"], 2),
                    "duty_fraction": round(min(1.0, s["trains"] * r["ceb_per_h"] * (s["cebTop"] + s["cebBot"]) / 3600.0), 5)},
            "cip": {"flow_m3h": round(s["cipFlow"] * s["perTrain"], 2), "pressure_bar": s["pCip"],
                    "duty_fraction": round(min(1.0, (s["cipRec"] / 60.0) * s["trains"] * 365.0 / s["cipInt"] / 8760.0), 5)},
            "note": "Pressures are estimates from the piping drops entered on Additional settings.",
        }


def design_uf(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Helper for the /api/uf-design endpoint: payload = {feed_water, target_flow_m3h, uf_module, uf_config, source_type}."""
    fw = payload.get("feed_water") or {}
    cfg = payload.get("uf_config") or {}
    eco = payload.get("economic_params") or {}
    return UFEngine().simulate_uf(
        gross_feed_flow_m3h=_num(payload.get("target_flow_m3h"), 0.0),
        temp_c=_num(fw.get("temperature"), 25.0),
        module_name=payload.get("uf_module") or cfg.get("module"),
        feed_turbidity=_num(fw.get("turbidity"), 0.0),
        feed_tss=fw.get("tss"),
        feed_tds=_num(fw.get("tds"), 0.0),
        feed_ph=_num(fw.get("ph"), 7.0),
        uf_config=cfg,
        temp_min=fw.get("temp_min"), temp_max=fw.get("temp_max"),
        source_type=payload.get("source_type"),
        module_life_years=_num(eco.get("uf_membrane_lifetime"), 7.0),
        feed_toc=fw.get("toc"),
    )


def uf_operating_costs(uf_res: Dict[str, Any], eco: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """
    UF power and CEB chemical cost for system_engine economics (UF_DESIGN_2026_12_22).
      pump kW   = flow (m3/h) x pressure (bar) / 36 / efficiency;  efficiency = eco uf_pump_efficiency, default 0.70 [CONFIRM]
      average kW = feed pump + backwash / CEB / CIP pumps x their duty fraction + PLC power x trains
      energy    = average kW x plant hours x tariff
      chemicals = CEB chemicals (kg 100 %) x availability x price; price = eco uf_chemical_cost_per_kg, else
                  chemical_cost_per_kg (INR/kg, 100 % basis), else 20
    Before: 0.75 + 1.1 kW per module and 0.007 kg/m3 x 30 INR/kg for every design.
    """
    eco = eco or {}
    if hasattr(eco, "model_dump"):
        eco = eco.model_dump()
    avail = _num(eco.get("plant_availability"), 0.90)
    hours = avail * 8760.0
    tariff = _num(eco.get("electricity_tariff"), 7.50)
    eff = _num(eco.get("uf_pump_efficiency"), 0.70)
    pumps = uf_res.get("pumps") or {}
    ov = uf_res.get("overview") or {}
    if not pumps:                                    # result from an older engine: old per-module rule
        n = ov.get("total_modules", 0)
        kw = (0.75 + 1.10) * n
        return {"installed_kw": kw, "average_kw": kw, "energy_cost_pa_inr": kw * hours * tariff,
                "chemical_kg_pa": 0.007 * ov.get("net_product_m3h", 0) * hours,
                "chemical_cost_pa_inr": 0.007 * ov.get("net_product_m3h", 0) * hours * 30.0, "basis": "old per-module rule"}
    kw = {k: pumps[k]["flow_m3h"] * pumps[k]["pressure_bar"] / 36.0 / max(eff, 0.05) for k in ("feed", "backwash", "ceb", "cip")}
    s = uf_res.get("design_inputs") or {}
    plc = _num(s.get("kwPlc"), 0.1) * _num(s.get("trains"), 1)
    avg = sum(kw[k] * pumps[k]["duty_fraction"] for k in kw) + plc
    price = _num(eco.get("uf_chemical_cost_per_kg"), _num(eco.get("chemical_cost_per_kg"), 20.0))
    chem_kg = (uf_res.get("chemicals") or {}).get("total_kg_100pct_per_year", 0.0) * avail
    return {"installed_kw": round(sum(kw.values()), 2), "pump_kw": {k: round(v, 2) for k, v in kw.items()},
            "average_kw": round(avg, 2), "energy_kwh_pa": round(avg * hours, 0),
            "energy_cost_pa_inr": avg * hours * tariff, "chemical_kg_pa": round(chem_kg, 1),
            "chemical_cost_pa_inr": chem_kg * price, "pump_efficiency": eff, "chemical_price_inr_kg": price,
            "basis": "uf_engine pumps and CEB chemicals"}
