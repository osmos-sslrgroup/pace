"""
PACE - UF design basis (added 22 Dec 2026)

Everything the UF engine needs that is NOT a property of one module:
  * Permionics design flux range by UF feed water type (instantaneous flux during filtration)
  * Feed Data water-type code -> UF water type
  * Starting values per water type (from the membrane projections of 18 Dec 2026 and 21 Dec 2026)
  * Default value and allowed range of every UF design input (same keys as the UF popup in index.html)
  * Commercial chemicals (strength, density)
  * Minimum UF recovery and NaOCl limits

Module data (area, flux range, datasheet limits, permeability, hold-up) is in
membrane_database.py -> MembraneDatabase.UF_MODULES.

Values marked [CONFIRM] are not yet confirmed by Permionics.
"""

MIN_RECOVERY_PCT = 90.0          # minimum UF recovery (Permionics, 21 Dec 2026)
MAX_FILTRATION_MIN = 90          # longest filtration duration tried when sizing for MIN_RECOVERY_PCT
NAOCL_MAX_MG_L = 2000.0          # NaOCl max at any time (equivalent PVDF module data, 22 Dec 2026) [CONFIRM for PES]
NAOCL_LIFE_PPMH = 1500000.0      # NaOCl max exposure over the module life, ppm*h [CONFIRM for PES]
VISCOSITY_B = 1808.0             # VCF = exp(B * (1/T_K - 1/298.15)), referred to 25 degC

# ---- Permionics design flux range by water type, LMH (given 21 Dec 2026). Instantaneous (during filtration).
UF_WATER_TYPES = {
    "Soft water":      (55.0, 60.0),
    "Municipal water": (55.0, 60.0),
    "Well water":      (55.0, 65.0),
    "Surface water":   (55.0, 60.0),
    "Sea water":       (40.0, 50.0),
    "Waste water":     (45.0, 55.0),
}

# ---- Feed Data water-type code (data-source-type / source_type) -> UF water type.
# RO permeate types: no UF water type, the user chooses one in the popup.
FEED_SOURCE_TO_UF = {
    "WELL_WATER": "Well water", "LOW_TDS": "Well water", "BRACKISH_GW": "Well water",
    "SURFACE": "Surface water", "SURFACE_SDI3": "Surface water",
    "SEAWATER": "Sea water", "SEAWATER_BEACH": "Sea water",
    "WASTEWATER": "Waste water", "WASTEWATER_UF": "Waste water",
}

# ---- Starting values per water type. Projections: 18 Dec 2026 (waste water), 21 Dec 2026 (well, surface, sea).
# Soft and municipal water: no projection yet -> common defaults [CONFIRM; proposal: same as well water].
# These are STARTING VALUES only: CEB, acid and CIP settings vary with feed quality, module and conditions.
# No warning when the user changes them.
_CLEAN = {"bwFlux": 110, "cebFlux": 60, "ffFlow": 4.6, "air": 10, "cipFlow": 1.5, "bwFf": 30, "cebFf": 30,
          "cebmin": 400, "cebalkOn": True, "cebalk": 650, "ceboxi": 750, "bwOxiOn": True, "bwOxi": 2}
PRESETS = {
    "Well water":    dict(_CLEAN, acidInt=336, alkInt=168, cipInt=90),
    "Surface water": dict(_CLEAN, acidInt=168, alkInt=24, cipInt=30),
    "Sea water":     dict(_CLEAN, acidInt=168, alkInt=24, cipInt=60),
    "Waste water":   {"ffFlow": 3, "air": 15, "cipFlow": 2, "acidInt": 36, "alkInt": 12, "cipInt": 30, "bwFf": 50, "cebFf": 50,
                      "cebmin": 400, "cebalkOn": True, "cebalk": 650, "ceboxi": 750, "bwOxiOn": True, "bwOxi": 2},
}

# ---- Every UF design input: key -> (label, default, unit, min, max).  Same keys as the popup (index.html).
# Outside [min, max] = blocked (error).  For "flux" the module's own flux range is used instead.
FIELDS = {
    "strRec": ("Strainer recovery", 99.5, "%", 1, 100), "strSize": ("Strainer size", 150, "um", 1, 1000),
    "tmpBw": ("TMP increase, backwash", 0, "mbar/h", 0, 1000), "tmpAcid": ("TMP increase, acid CEB", 0, "mbar/h", 0, 1000),
    "tmpAlk": ("TMP increase, alkali CEB", 0, "mbar/h", 0, 1000), "tmpCip": ("TMP increase, CIP", 0, "mbar/h", 0, 1000),
    "tmpMini": ("TMP increase, mini-CIP", 0, "mbar/h", 0, 1000),
    "flux": ("Filtrate flux (during filtration)", 35, "LMH", 35, 120),
    # flow limits confirmed by Permionics 22 Dec 2026
    "bwFlux": ("Backwash flux", 100, "LMH", 40, 120), "cebFlux": ("CEB flux", 100, "LMH", 60, 120),
    "ffFlow": ("Forward flush / module", 1.9, "m3/h", 0, 6.25), "air": ("Air flow / module", 12, "Nm3/h", 10, 20),
    "cipFlow": ("CIP recycle / module", 1.5, "m3/h", 1, 4), "miniFlow": ("Mini-CIP recycle / module", 1.5, "m3/h", 1, 4),
    "tFilt": ("Filtration duration", 20, "min", 1, 240), "acidInt": ("Acid CEB interval", 72, "h", 1, 8760),
    "alkInt": ("Alkali / oxidant CEB interval", 12, "h", 1, 8760), "cipInt": ("CIP interval", 60, "d", 1, 365),
    "miniInt": ("Mini-CIP interval", 0, "d", 0, 365), "mit": ("Integrity test offline time / train", 0, "min/day", 0, 1440),
    "trains": ("Online trains", 3, "", 1, 40), "standby": ("Standby trains", 0, "", 0, 10),
    "redundant": ("Redundant trains", 0, "", 0, 10), "perTrain": ("Modules / train", 23, "", 1, 400),
    "bwAir": ("BW air scour", 20, "s", 0, 600), "bwDrain": ("BW drain", 30, "s", 0, 600), "bwTop": ("Top backwash", 30, "s", 0, 600),
    "bwBot": ("Bottom backwash", 30, "s", 0, 600), "bwFf": ("BW forward flush", 70, "s", 0, 600),
    "bwBetween": ("Backwashes between air scour", 1, "", 1, 50),
    "cebAir": ("CEB air scour", 20, "s", 0, 600), "cebDrain": ("CEB drain", 30, "s", 0, 600), "cebTop": ("CEB top backwash", 45, "s", 0, 600),
    "cebBot": ("CEB bottom backwash", 45, "s", 0, 600), "cebFf": ("CEB forward flush", 45, "s", 0, 600),
    "cebSoak": ("CEB chemical soaking", 10, "min", 0, 240),
    "cipTemp": ("CIP recycle temperature", 35, "degC", 5, 45), "cipBw": ("Backwash cycles within a CIP", 2, "", 0, 20),
    "cipHeat": ("CIP heating step", 10, "min", 0, 600), "cipRec": ("CIP recycle", 30, "min", 0, 600),
    "cipSoak": ("CIP chemical soaking", 90, "min", 0, 1440),
    "pAir": ("Max. air scour pressure", 0.75, "bar", 0, 5), "pFil": ("Filtrate pressure", 0.5, "bar", 0, 10),
    "pPipe": ("Filtration piping drop, 25 degC", 0.4, "bar", 0, 10), "pStr": ("Strainer drop, 25 degC", 0.1, "bar", 0, 10),
    "pBw": ("Backwash piping drop, 25 degC", 0.5, "bar", 0, 10), "pCip": ("CIP piping drop, 35 degC", 2.5, "bar", 0, 10),
    "store": ("Chemical storage time", 30, "days", 1, 365), "refill": ("Backwash-only tank refill", 0, "%", 0, 100),
    "szBwF": ("Backwash + filtrate tank, of minimum", 100, "%", 50, 500), "szBw": ("Backwash-only tank, of minimum", 100, "%", 50, 500),
    "szCip": ("CIP tank, of module volume", 200, "%", 100, 1000),
    "kwPlc": ("PLC power / train", 0.1, "kW", 0, 50), "kwValve": ("Power / valve", 0, "kW", 0, 5),
    "valves": ("Valves / train", 6, "", 0, 50), "tValve": ("Valve open / close time", 5, "s", 0, 120),
    "toc": ("TOC rejection", 0, "%", 0, 100), "bwOxi": ("Backwash oxidant dose", 0, "mg/L", 0, 5000),
}
INTEGER_FIELDS = {"trains", "standby", "redundant", "perTrain", "bwBetween", "cipBw", "valves"}

# Chemical kinds and commercial chemicals: name -> (strength fraction, density kg/L or None for powder)
CHEM_KINDS = {"min": ("Mineral acid", ["HCl (32%)", "H2SO4 (98%)"]),
              "org": ("Organic acid", ["Citric acid (100%)", "Oxalic acid (100%)"]),
              "alk": ("Alkali", ["NaOH (50%)"]),
              "oxi": ("Oxidant", ["NaOCl (12%)", "H2O2 (35%)"])}
CHEMICALS = {"HCl (32%)": (0.32, 1.16), "H2SO4 (98%)": (0.98, 1.84), "Citric acid (100%)": (1.0, None),
             "Oxalic acid (100%)": (1.0, None), "NaOH (50%)": (0.50, 1.525), "NaOCl (12%)": (0.12, 1.135),
             "H2O2 (35%)": (0.35, 1.13)}
WATER_SOURCES = ["UF filtrate", "Pretreated", "RO permeate", "RO concentrate"]

DEFAULTS = {
    "module": "PERMA-UF-2860T", "edited": [], "uwt": "", "feedCode": "", "cleaning": "CEB only",
    "standbyOpt": "Constant operating flux, variable system output", "tankOpt": "Backwash + filtrate",
    "bwWater": "UF filtrate", "ffWater": "Pretreated", "protocol": "Normal protocol",
    "bwOxiOn": False, "bwOxiChem": "NaOCl (12%)", "cebWater": "UF filtrate", "cipWater": "UF filtrate",
}
DEFAULTS.update({k: v[1] for k, v in FIELDS.items()})
for _p, _k, _on, _d in (("ceb", "min", 1, 550), ("ceb", "org", 0, 0), ("ceb", "alk", 0, 0), ("ceb", "oxi", 1, 350),
                        ("cip", "min", 1, 2000), ("cip", "org", 1, 20000), ("cip", "alk", 1, 1000), ("cip", "oxi", 1, 2000)):
    DEFAULTS[_p + _k + "On"] = bool(_on)
    DEFAULTS[_p + _k + "Chem"] = CHEM_KINDS[_k][1][0]
    DEFAULTS[_p + _k] = _d
    FIELDS[_p + _k] = ("Dose", _d, "mg/L", 0, 50000)

PRESET_KEYS = sorted({k for p in PRESETS.values() for k in p})


def uf_water_type(value=None, source_type=None) -> str:
    """UF water type from an explicit value (name or Feed Data code) or the Feed Data source_type; '' if unknown."""
    for v in (value, source_type):
        if not v:
            continue
        s = str(v).strip()
        if s in UF_WATER_TYPES:
            return s
        code = s.upper()
        if code in FEED_SOURCE_TO_UF:
            return FEED_SOURCE_TO_UF[code]
        low = s.lower()
        for name in UF_WATER_TYPES:                     # "waste", "sea water", "Surface" ...
            if low.split()[0] == name.lower().split()[0]:
                return name
    return ""
