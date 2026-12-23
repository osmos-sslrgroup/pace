"""
Report Generator for PACE Calculation Module
Produces a multi-page WAVE-style .docx report with tables AND embedded charts.
Reference layout: calc_module_ref_pics/RO_report_summary.pdf

23 Nov 2026 - feed pre-treatment reporting
  * Overview shows Feed pH (raw) AND RO feed pH after pre-treatment (and feed-to-pass pH
    with recycle); the plain stream table gets a pH column and a "Treated feed" row.
  * Ion table "Feed" column is the actual feed to the pass (treated + recycle blend), so
    ions, TDS and rejection are on one basis (raw ions vs blend TDS before).
  * Conductivity in "RO Chemical Adjustments" uses the same feed ions (was TDS incl. SiO2).
  * Chemical dosing table shows the acid step (e.g. 7.20 -> 6.00) separately from the
    degasser step (6.00 -> 7.30) instead of raw -> final.
  * % saturation rows filled from the Genesys scaling analysis; antiscalant block added
    (21 Nov change set, step 3, applied here).
"""

import os
import io
import struct
import tempfile
from datetime import datetime

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import matplotlib.ticker as mticker
import numpy as np

from docx import Document
from docx.shared import Inches, Pt, RGBColor, Cm
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.table import WD_ALIGN_VERTICAL
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import qn, nsdecls

from calc_engine import normalize_elements_per_vessel

# ─── Colour constants ────────────────────────────────────────────────────────
BRAND_COLOR = RGBColor(65, 105, 225)  # Permionics Blue
RED_WARN    = RGBColor(192, 0, 0)
BLACK       = RGBColor(0, 0, 0)
HEX_BORDER  = "7F7F7F"
CHART_BRAND = "#4169E1"
CHART_BLUE  = "#1565C0"
CHART_ORANGE= "#E65100"
CHART_GRAY  = "#607D8B"

# Feed-water key map (feed_water dict -> ion symbol), shared by the report pages
_FW_ION_MAP = {
    'Na': 'sodium', 'Ca': 'calcium', 'Mg': 'magnesium', 'K': 'potassium',
    'Cl': 'chloride', 'SO4': 'sulfate', 'HCO3': 'bicarbonate',
    'Ba': 'barium', 'Sr': 'strontium', 'F': 'fluoride',
    'SiO2': 'silica', 'B': 'boron', 'NO3': 'nitrate',
    'PO4': 'phosphate', 'NH4': 'ammonium',
}

# ─── Matplotlib style ────────────────────────────────────────────────────────
plt.rcParams.update({
    'font.family': 'DejaVu Sans', 'font.size': 8,
    'axes.titlesize': 9, 'axes.titleweight': 'bold',
    'axes.labelsize': 8, 'axes.spines.top': False, 'axes.spines.right': False,
    'axes.grid': True, 'grid.alpha': 0.3, 'figure.dpi': 150,
    'figure.facecolor': 'white',
})


# ─────────────────────────────────────────────────────────────────────────────
# XML / docx helpers
# ─────────────────────────────────────────────────────────────────────────────

def _set_cell_bg(cell, color_hex):
    """Set the background color fill of a docx table cell."""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    tcPr = cell._element.get_or_add_tcPr()
    shading = OxmlElement('w:shd')
    shading.set(qn('w:fill'), color_hex)
    tcPr.append(shading)

def conv_flow(val, units_dict):
    """Convert flow rate value from m3/h to user-specified unit."""
    to_unit = units_dict.get('flow', 'm3/h')
    if to_unit == 'm3/d': return val * 24.0
    if to_unit == 'gpm': return val * 4.40287
    if to_unit == 'gpd': return val * 6340.13
    return val

def conv_press(val, units_dict):
    """Convert pressure value from bar to user-specified unit."""
    to_unit = units_dict.get('pressure', 'bar')
    if to_unit == 'psi': return val * 14.5038
    if to_unit == 'MPa': return val * 0.1
    if to_unit == 'kPa': return val * 100.0
    return val

def conv_flux(val, units_dict):
    """Convert membrane flux from LMH to user-specified unit."""
    to_unit = units_dict.get('flux', 'LMH')
    if to_unit == 'GFD': return val * 0.589
    return val

def lbl_flow(units_dict):
    """Return the display label for the selected flow unit."""
    u = units_dict.get('flow', 'm3/h')
    if u == 'm3/h': return 'm³/h'
    if u == 'm3/d': return 'm³/d'
    return u

def lbl_press(units_dict):
    """Return the display label for the selected pressure unit."""
    return units_dict.get('pressure', 'bar')

def lbl_flux(units_dict):
    """Return the display label for the selected flux unit."""
    return units_dict.get('flux', 'LMH')

def _set_cell_border(cell, **kw):
    """Set custom borders on a table cell using oxml elements."""
    tc   = cell._tc
    tcPr = tc.get_or_add_tcPr()
    bdr  = OxmlElement('w:tcBorders')
    for edge in ('top', 'left', 'bottom', 'right'):
        data = kw.get(edge)
        if data:
            el = OxmlElement(f'w:{edge}')
            for k, v in data.items():
                el.set(qn(f'w:{k}'), str(v))
            bdr.append(el)
    tcPr.append(bdr)

def _thin(color=HEX_BORDER):
    """Return thin border XML specification dictionary."""
    s = {"sz": "4", "val": "single", "color": color}
    return {"top": s, "left": s, "bottom": s, "right": s}

def _no_border():
    """Return borderless XML specification dictionary."""
    s = {"sz": "0", "val": "none", "color": "auto"}
    return {"top": s, "left": s, "bottom": s, "right": s}

def _set_row_cant_split(row):
    """Prevent a docx table row from splitting across a page boundary."""
    trPr = row._tr.get_or_add_trPr()
    if trPr.find(qn('w:cantSplit')) is None:
        trPr.append(OxmlElement('w:cantSplit'))


def _set_row_header(row):
    """Mark a docx table row to repeat as header if the table spans pages."""
    trPr = row._tr.get_or_add_trPr()
    if trPr.find(qn('w:tblHeader')) is None:
        trPr.append(OxmlElement('w:tblHeader'))


def _set_cell_margins(cell, top=28, bottom=28, left=65, right=65):
    """Set compact cell margins (in dxa / twips) for clean single-line tables."""
    tcPr = cell._element.get_or_add_tcPr()
    tcMar = tcPr.find(qn('w:tcMar'))
    if tcMar is None:
        tcMar = OxmlElement('w:tcMar')
        tcPr.append(tcMar)
    for edge, val in (('top', top), ('bottom', bottom), ('left', left), ('right', right)):
        el = tcMar.find(qn(f'w:{edge}'))
        if el is None:
            el = OxmlElement(f'w:{edge}')
            tcMar.append(el)
        el.set(qn('w:w'), str(val))
        el.set(qn('w:type'), 'dxa')


def _cell_text(cell, text, bold=False, italic=False, size=8.5, color=BLACK,
               align=WD_ALIGN_PARAGRAPH.LEFT):
    """Format and insert styled text into a docx table cell."""
    p = cell.paragraphs[0]
    p.alignment = align
    p.paragraph_format.space_before = Pt(0)
    p.paragraph_format.space_after  = Pt(0)
    p.paragraph_format.line_spacing = 1.05
    r = p.add_run(str(text))
    r.bold = bold; r.italic = italic
    r.font.color.rgb = color
    r.font.name = 'Calibri'; r.font.size = Pt(size)
    _set_cell_margins(cell)

def _run(para, text, bold=False, size=9.0, color=BLACK, italic=False):
    """Append a formatted run to a paragraph and return it."""
    r = para.add_run(str(text))
    r.bold = bold; r.italic = italic
    r.font.color.rgb = color
    r.font.name = 'Calibri'; r.font.size = Pt(size)
    return r

def _apply_col_widths(table, col_widths_cm):
    """Enforce exact column widths via fixed OOXML table layout and gridCol widths."""
    twips = [int(round(w * 567)) for w in col_widths_cm]
    table.autofit = False

    tblPr = table._tbl.tblPr
    for tag in ('w:tblW', 'w:tblLayout'):
        existing = tblPr.find(qn(tag))
        if existing is not None:
            tblPr.remove(existing)

    tblW = OxmlElement('w:tblW')
    tblW.set(qn('w:w'), str(sum(twips)))
    tblW.set(qn('w:type'), 'dxa')
    tblPr.append(tblW)

    tblLayout = OxmlElement('w:tblLayout')
    tblLayout.set(qn('w:type'), 'fixed')
    tblPr.append(tblLayout)

    tblGrid = table._tbl.tblGrid
    if tblGrid is not None:
        gridCols = tblGrid.findall(qn('w:gridCol'))
        for ci, w_dxa in enumerate(twips):
            if ci < len(gridCols):
                gridCols[ci].set(qn('w:w'), str(w_dxa))

    for row in table.rows:
        for ci, w_cm in enumerate(col_widths_cm):
            if ci >= len(row.cells):
                break
            cell = row.cells[ci]
            cell.width = Cm(w_cm)
            tcPr = cell._tc.get_or_add_tcPr()
            tcW = tcPr.find(qn('w:tcW'))
            if tcW is None:
                tcW = OxmlElement('w:tcW')
                tcPr.append(tcW)
            tcW.set(qn('w:w'), str(twips[ci]))
            tcW.set(qn('w:type'), 'dxa')


def _col_w(table, ci, cm_val):
    """Set the width of column ci across all rows of a docx table."""
    for row in table.rows:
        row.cells[ci].width = Cm(cm_val)

def _spacer(doc, pt=2, keep_with_next=False):
    """Insert an empty paragraph with compact bottom spacing."""
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(0)
    p.paragraph_format.space_after  = Pt(pt)
    p.paragraph_format.line_spacing = 1.0
    if keep_with_next:
        p.paragraph_format.keep_with_next = True
    return p

def _heading(doc, text, size=10.5, keep_with_next=True):
    """Insert a styled heading paragraph that stays attached to following content."""
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(4)
    p.paragraph_format.space_after  = Pt(2)
    p.paragraph_format.keep_with_next = keep_with_next
    _run(p, text, bold=True, size=size, color=BRAND_COLOR)
    return p

def _hr(doc):
    """Thin horizontal rule paragraph."""
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(0)
    p.paragraph_format.space_after  = Pt(2)
    pPr  = p._p.get_or_add_pPr()
    pBdr = OxmlElement('w:pBdr')
    bot  = OxmlElement('w:bottom')
    bot.set(qn('w:val'), 'single'); bot.set(qn('w:sz'), '4')
    bot.set(qn('w:space'), '1'); bot.set(qn('w:color'), '7F7F7F')
    pBdr.append(bot); pPr.append(pBdr)


def _fw_ions(fw):
    """Ion dict (Na, Ca, ...) from a feed_water dict (sodium, calcium, ...)."""
    return {ion: float(fw.get(key, 0.0) or 0.0) for ion, key in _FW_ION_MAP.items()}


def _ions_tds(ions):
    """TDS on the report basis: ionic salts + SiO2 (B and CO2 excluded)."""
    return sum(v for k, v in (ions or {}).items() if k not in ('B', 'CO2') and isinstance(v, (int, float)))


def _pd_get(pd, *keys):
    """First non-empty value among the given project_details keys (14 Dec 2026)."""
    for k in keys:
        v = (pd or {}).get(k)
        if v is not None and str(v).strip():
            return str(v).strip()
    return ''


def _fmt_date(v):
    """'2026-12-12' (HTML date input) -> '12/12/2026'; any other text unchanged."""
    if not v:
        return ''
    try:
        return datetime.strptime(str(v)[:10], '%Y-%m-%d').strftime('%d/%m/%Y')
    except ValueError:
        return str(v)


def _pass_feed_ions(sr):
    """
    Ions of the water actually fed to pass 1:
      recycle run -> treated feed + recycle blend; otherwise -> treated RO feed;
      fallback -> raw feed_water (no pre-treatment information).
    """
    rec = sr.get('recycle') or {}
    if rec.get('enabled') and rec.get('blended_feed_ions'):
        return dict(rec['blended_feed_ions'])
    if sr.get('ro_feed_ions'):
        return dict(sr['ro_feed_ions'])
    return _fw_ions(sr.get('feed_water_used', {}))


# ─────────────────────────────────────────────────────────────────────────────
# Generic table builders
# ─────────────────────────────────────────────────────────────────────────────

def _prop_table(doc, rows, widths=(9.5, 9.3)):
    """2-column property table (Label | Value), thin borders, shaded labels."""
    tbl = doc.add_table(rows=len(rows), cols=2)
    tbl.alignment = WD_TABLE_ALIGNMENT.LEFT
    for ri, (lbl, val) in enumerate(rows):
        _set_row_cant_split(tbl.rows[ri])
        c0 = tbl.rows[ri].cells[0]
        _cell_text(c0, lbl, size=8.5)
        _set_cell_border(c0, **_thin("D1D5DB"))
        _set_cell_bg(c0, "F8FAFC")

        c1 = tbl.rows[ri].cells[1]
        _cell_text(c1, val, size=8.5, align=WD_ALIGN_PARAGRAPH.CENTER)
        _set_cell_border(c1, **_thin("D1D5DB"))
    _apply_col_widths(tbl, list(widths))
    return tbl


def _pair_grid_table(doc, rows, col_widths=(4.5, 4.9, 4.5, 4.9), size=8.5):
    """4-column compact key-value grid (Label | Value | Label | Value) preserving left/right pairs."""
    if not rows:
        return None
    half = (len(rows) + 1) // 2
    left_rows = rows[:half]
    right_rows = rows[half:]
    tbl = doc.add_table(rows=half, cols=4)
    tbl.alignment = WD_TABLE_ALIGNMENT.LEFT
    for ri in range(half):
        _set_row_cant_split(tbl.rows[ri])
        l_lbl, l_val = left_rows[ri]
        r_lbl, r_val = right_rows[ri] if ri < len(right_rows) else ('', '')
        for ci_lbl, ci_val, lbl, val in (
            (0, 1, l_lbl, l_val),
            (2, 3, r_lbl, r_val),
        ):
            c_l = tbl.rows[ri].cells[ci_lbl]
            _cell_text(c_l, lbl, size=size)
            _set_cell_border(c_l, **_thin("D1D5DB"))
            if lbl:
                _set_cell_bg(c_l, "F8FAFC")
            c_v = tbl.rows[ri].cells[ci_val]
            _cell_text(c_v, val, size=size, align=WD_ALIGN_PARAGRAPH.CENTER)
            _set_cell_border(c_v, **_thin("D1D5DB"))
    _apply_col_widths(tbl, list(col_widths))
    return tbl


def _report_antiscalant_name(product_name: str) -> str:
    """Map internal Genesys antiscalant identifiers to client-facing Permaclean branding."""
    if not product_name:
        return '—'
    name = str(product_name).strip()
    if not name or name == '—':
        return '—'
    if name.lower().startswith('genesys'):
        return 'Permaclean'
    return name


def _data_table(doc, headers, rows, col_widths=None, font_size=8.0, keep_together=None):
    """
    Standard data table: bold centred header row(s) with shading, then alternating data rows.
    """
    if keep_together is None:
        keep_together = len(rows) <= 12
    n_cols = max(len(r) for r in headers + rows) if (headers + rows) else 1
    total  = len(headers) + len(rows)
    tbl    = doc.add_table(rows=total, cols=n_cols)
    tbl.alignment = WD_TABLE_ALIGNMENT.LEFT

    for ri, hrow in enumerate(headers):
        _set_row_cant_split(tbl.rows[ri])
        _set_row_header(tbl.rows[ri])
        for ci, val in enumerate(hrow[:n_cols]):
            c = tbl.rows[ri].cells[ci]
            _cell_text(c, val or '', bold=True, size=font_size, align=WD_ALIGN_PARAGRAPH.CENTER, color=RGBColor(30,41,59))
            if len(rows) > 0:
                c.paragraphs[0].paragraph_format.keep_with_next = True
            _set_cell_border(c, **_thin("94A3B8"))
            _set_cell_bg(c, "F1F5F9")

    for ri, drow in enumerate(rows):
        r_obj = tbl.rows[len(headers) + ri]
        _set_row_cant_split(r_obj)
        bg_color = "F8FAFC" if ri % 2 == 1 else "FFFFFF"
        for ci, val in enumerate(drow[:n_cols]):
            c = r_obj.cells[ci]
            al = WD_ALIGN_PARAGRAPH.LEFT if ci == 0 else WD_ALIGN_PARAGRAPH.CENTER
            _cell_text(c, val if val is not None else '', size=font_size, align=al)
            if keep_together and ri < len(rows) - 1:
                c.paragraphs[0].paragraph_format.keep_with_next = True
            _set_cell_border(c, **_thin("CBD5E1"))
            _set_cell_bg(c, bg_color)

    if col_widths:
        _apply_col_widths(tbl, list(col_widths[:n_cols]))
    return tbl


# ─────────────────────────────────────────────────────────────────────────────
# Chart generation helpers  (return BytesIO PNG)
# ─────────────────────────────────────────────────────────────────────────────

def _chart_bytes(fig):
    """Save a matplotlib figure to an in-memory PNG buffer and return it."""
    buf = io.BytesIO()
    fig.savefig(buf, format='png', bbox_inches='tight', dpi=150)
    buf.seek(0)
    plt.close(fig)
    return buf


def _chart_element_profile(elements, title, y_key, y_label, color=CHART_BRAND,
                            figsize=(5.5, 2.6)):
    """Line chart of a per-element metric across all elements."""
    xs   = [f"S{e['stage']}-E{e['position']}" for e in elements]
    ys   = [e[y_key] for e in elements]
    fig, ax = plt.subplots(figsize=figsize)
    ax.plot(xs, ys, marker='o', color=color, linewidth=1.8, markersize=4)
    ax.fill_between(range(len(ys)), ys, alpha=0.12, color=color)
    ax.set_title(title); ax.set_ylabel(y_label)
    ax.set_xticks(range(len(xs))); ax.set_xticklabels(xs, rotation=45, ha='right', fontsize=7)
    ax.yaxis.set_major_formatter(mticker.FormatStrFormatter('%.1f'))
    # Stage separators
    stages = [e['stage'] for e in elements]
    for i in range(1, len(stages)):
        if stages[i] != stages[i-1]:
            ax.axvline(x=i-0.5, color='gray', linestyle='--', linewidth=0.7, alpha=0.6)
    fig.tight_layout()
    return _chart_bytes(fig)


def _chart_dual_profile(elements, title, y1_key, y2_key, y1_label, y2_label,
                         figsize=(5.5, 2.6)):
    """Dual-axis line chart (e.g., flux + NDP)."""
    xs  = [f"S{e['stage']}-E{e['position']}" for e in elements]
    y1s = [e[y1_key] for e in elements]
    y2s = [e[y2_key] for e in elements]
    fig, ax1 = plt.subplots(figsize=figsize)
    ax2 = ax1.twinx()
    ax1.plot(xs, y1s, marker='o', color=CHART_BRAND, linewidth=1.8, markersize=4, label=y1_label)
    ax2.plot(xs, y2s, marker='s', color=CHART_ORANGE,  linewidth=1.8, markersize=4, label=y2_label)
    ax1.set_title(title); ax1.set_ylabel(y1_label, color=CHART_BRAND)
    ax2.set_ylabel(y2_label, color=CHART_ORANGE)
    ax1.set_xticks(range(len(xs))); ax1.set_xticklabels(xs, rotation=45, ha='right', fontsize=7)
    lines  = ax1.get_lines() + ax2.get_lines()
    labels = [y1_label, y2_label]
    ax1.legend(lines, labels, fontsize=7, loc='upper right')
    ax1.spines['top'].set_visible(False)
    fig.tight_layout()
    return _chart_bytes(fig)

def _chart_dual_profile_manual(elements, y1s, y2s, title, y1_label, y2_label, figsize=(5.5, 2.6)):
    """Dual-axis line chart with manually scaled values."""
    xs  = [f"S{e['stage']}-E{e['position']}" for e in elements]
    fig, ax1 = plt.subplots(figsize=figsize)
    ax2 = ax1.twinx()
    ax1.plot(xs, y1s, marker='o', color=CHART_BRAND, linewidth=1.8, markersize=4, label=y1_label)
    ax2.plot(xs, y2s, marker='s', color=CHART_ORANGE,  linewidth=1.8, markersize=4, label=y2_label)
    ax1.set_title(title); ax1.set_ylabel(y1_label, color=CHART_BRAND)
    ax2.set_ylabel(y2_label, color=CHART_ORANGE)
    ax1.set_xticks(range(len(xs))); ax1.set_xticklabels(xs, rotation=45, ha='right', fontsize=7)
    lines  = ax1.get_lines() + ax2.get_lines()
    labels = [y1_label, y2_label]
    ax1.legend(lines, labels, fontsize=7, loc='upper right')
    ax1.spines['top'].set_visible(False)
    fig.tight_layout()
    return _chart_bytes(fig)

def _chart_element_profile_manual(elements, ys, title, y_label, color, figsize=(3.0, 2.5)):
    """Single-axis line chart with manually scaled values."""
    xs  = [f"S{e['stage']}-E{e['position']}" for e in elements]
    fig, ax = plt.subplots(figsize=figsize)
    ax.plot(xs, ys, marker='o', color=color, linewidth=1.8, markersize=4)
    ax.set_title(title, fontsize=8)
    ax.set_ylabel(y_label, fontsize=7, color=color)
    ax.set_xticks(range(len(xs))); ax.set_xticklabels(xs, rotation=45, ha='right', fontsize=6)
    ax.spines['top'].set_visible(False); ax.spines['right'].set_visible(False)
    ax.tick_params(axis='both', which='major', labelsize=6)
    fig.tight_layout()
    return _chart_bytes(fig)


def _chart_bar_flow(stages, figsize=(5.5, 2.6)):
    """Grouped bar chart: Feed / Permeate / Concentrate per stage."""
    snames = [f"Stage {s['stage']}" for s in stages]
    feed   = [s['feed_flow']  for s in stages]
    perm   = [s['perm_flow']  for s in stages]
    conc   = [s['conc_flow']  for s in stages]
    x = np.arange(len(snames)); w = 0.25
    fig, ax = plt.subplots(figsize=figsize)
    ax.bar(x - w,   feed, w, label='Feed',        color=CHART_BLUE,   alpha=0.85)
    ax.bar(x,       perm, w, label='Permeate',    color=CHART_BRAND,  alpha=0.85)
    ax.bar(x + w,   conc, w, label='Concentrate', color=CHART_ORANGE, alpha=0.85)
    ax.set_title('Stage Flow Distribution (m³/h)')
    ax.set_ylabel('Flow (m³/h)')
    ax.set_xticks(x); ax.set_xticklabels(snames)
    ax.legend(fontsize=7)
    fig.tight_layout()
    return _chart_bytes(fig)


def _chart_ion_rejection(summary, figsize=(5.5, 2.8)):
    """Horizontal bar chart of % rejection per ion."""
    feed_ions = summary.get('feed_tds_ions', {})
    perm_ions = summary.get('perm_ions', {})
    # Build rejection from perm_ions vs feed_ions (use feed_water passed separately)
    ions, rejs = [], []
    for ion, fc in feed_ions.items():
        if fc > 0:
            pc  = perm_ions.get(ion, 0)
            rej = max(0, (1 - pc / fc) * 100)
            ions.append(ion)
            rejs.append(rej)
    if not ions:
        return None
    colors = [CHART_BRAND if r >= 99 else (CHART_BLUE if r >= 95 else CHART_ORANGE) for r in rejs]
    fig, ax = plt.subplots(figsize=figsize)
    bars = ax.barh(ions, rejs, color=colors, alpha=0.85)
    ax.set_xlim(0, 105)
    ax.set_title('Ion Rejection (%)'); ax.set_xlabel('Rejection (%)')
    for bar, rej in zip(bars, rejs):
        ax.text(bar.get_width() + 0.5, bar.get_y() + bar.get_height() / 2,
                f'{rej:.1f}%', va='center', fontsize=7)
    fig.tight_layout()
    return _chart_bytes(fig)


def _chart_ion_bar_comparison(feed_w, perm_ions, conc_ions, figsize=(6.0, 3.0)):
    """Grouped bar: Feed vs Permeate vs Concentrate for active ions."""
    active = {ion: val for ion, val in feed_w.items()
              if isinstance(val, (int, float)) and val > 0
              and ion not in ('temperature', 'ph', 'turbidity', 'tss', 'tds')}
    if not active:
        return None
    # Map feed_water keys to ion abbreviations
    key_map = {
        'sodium': 'Na', 'calcium': 'Ca', 'magnesium': 'Mg', 'potassium': 'K',
        'chloride': 'Cl', 'sulfate': 'SO4', 'bicarbonate': 'HCO3',
        'barium': 'Ba', 'strontium': 'Sr', 'fluoride': 'F',
        'silica': 'SiO2', 'boron': 'B', 'nitrate': 'NO3', 'phosphate': 'PO4',
        'ammonium': 'NH4',
    }
    ions  = [key_map.get(k, k) for k in active]
    feeds = list(active.values())
    perms = [perm_ions.get(ion, 0) for ion in ions]
    concs = [conc_ions.get(ion, 0) for ion in ions]

    x = np.arange(len(ions)); w = 0.28
    fig, ax = plt.subplots(figsize=figsize)
    ax.bar(x - w,   feeds, w, label='Feed',        color=CHART_BLUE,   alpha=0.85)
    ax.bar(x,       perms, w, label='Permeate',    color=CHART_BRAND,  alpha=0.85)
    ax.bar(x + w,   concs, w, label='Concentrate', color=CHART_ORANGE, alpha=0.85)
    ax.set_title('Ion Concentrations: Feed vs Permeate vs Concentrate (mg/L)')
    ax.set_ylabel('Concentration (mg/L)')
    ax.set_xticks(x); ax.set_xticklabels(ions, rotation=45, ha='right', fontsize=7)
    ax.legend(fontsize=7)
    fig.tight_layout()
    return _chart_bytes(fig)


def _chart_tds_profile(elements, figsize=(5.5, 2.6)):
    """Show feed-side and concentrate-side TDS rising along element train."""
    xs  = [f"S{e['stage']}-E{e['position']}" for e in elements]
    tds = [sum(v for k,v in e.get('feed_ions', {}).items() if k not in ("SiO2", "B", "CO2")) for e in elements]
    # Use rej_ions (concentrate-side ions) or conc_ions if present
    tds_conc = [
        sum(v for k,v in e.get('conc_ions', e.get('rej_ions', e.get('feed_ions', {}))).items() if k not in ("SiO2", "B", "CO2"))
        for e in elements
    ]
    fig, ax = plt.subplots(figsize=figsize)
    ax.plot(xs, tds,      marker='o', color=CHART_BLUE,   linewidth=1.8, markersize=4, label='Feed TDS')
    ax.plot(xs, tds_conc, marker='s', color=CHART_ORANGE, linewidth=1.8, markersize=4, label='Conc TDS')
    ax.fill_between(range(len(tds_conc)), tds, tds_conc, alpha=0.08, color=CHART_ORANGE)
    ax.set_title('TDS Profile Along Element Train (mg/L)')
    ax.set_ylabel('TDS (mg/L)')
    ax.set_xticks(range(len(xs))); ax.set_xticklabels(xs, rotation=45, ha='right', fontsize=7)
    ax.legend(fontsize=7)
    fig.tight_layout()
    return _chart_bytes(fig)


def _chart_capex_pie(capex, figsize=(4.0, 3.0)):
    """Generate a pie chart breakdown of CAPEX categories."""
    labels = ['Membranes', 'Vessels', 'HP Pump', 'Booster', 'Install+Cont.']
    mem_cost = capex.get('membranes_inr', 0) + capex.get('uf_membranes_inr', 0) + capex.get('uf_modules_inr', 0)
    vals   = [
        mem_cost,
        capex.get('vessels_inr', 0),
        capex.get('hp_pump_inr', 0) + capex.get('uf_pumps_inr', 0),
        capex.get('booster_pump_inr', 0),
        capex.get('ic_inr', 0) + capex.get('contingency_inr', 0),
    ]
    if sum(vals) <= 0:
        return None
    # Omit pie chart when standalone-UF has positive membrane cost but lacks itemized equipment breakdown
    if capex.get('uf_membranes_inr', 0) > 0 and sum(vals[1:]) == 0:
        return None
    colors = [CHART_BRAND, CHART_BLUE, CHART_ORANGE, CHART_GRAY, '#9C27B0']
    fig, ax = plt.subplots(figsize=figsize)
    wedges, texts, autotexts = ax.pie(
        vals, labels=labels, colors=colors,
        autopct='%1.1f%%', startangle=140,
        textprops={'fontsize': 7}, pctdistance=0.75
    )
    for t in autotexts: t.set_fontsize(6.5)
    ax.set_title('CAPEX Breakdown')
    fig.tight_layout()
    return _chart_bytes(fig)


def _chart_opex_bar(opex, figsize=(4.0, 2.6)):
    """Generate a bar chart of annual OPEX items."""
    labels = ['Energy', 'Membrane Repl.']
    vals   = [
        opex.get('energy_cost_pa_inr', 0),
        opex.get('membrane_repl_pa_inr', 0) or opex.get('uf_mem_repl_pa_inr', 0)
    ]
    colors = [CHART_ORANGE, CHART_BLUE]

    as_cost = opex.get('antiscalant_cost_pa_inr', 0)
    if as_cost > 0:
        labels.append('Antiscalant')
        vals.append(as_cost)
        colors.append('#9C27B0')

    uf_chem = opex.get('uf_ceb_chemicals_pa_inr', 0)
    if uf_chem > 0:
        labels.append('UF Chemicals')
        vals.append(uf_chem)
        colors.append('#00BCD4')

    ph_chem = opex.get('chemical_cost_pa_inr', 0)
    if ph_chem > 0:
        labels.append('pH Chemicals')
        vals.append(ph_chem)
        colors.append(CHART_GRAY)

    if sum(vals) <= 0:
        return None

    fig, ax = plt.subplots(figsize=figsize)
    bars = ax.bar(labels, [v/1e5 for v in vals], color=colors, alpha=0.85, width=0.45)
    ax.set_title('Annual OPEX Breakdown')
    ax.set_ylabel('Cost (₹ Lakhs/year)')
    for b, v in zip(bars, vals):
        ax.text(b.get_x() + b.get_width()/2, b.get_height() + 0.02,
                f'₹{v/1e5:.2f}L', ha='center', fontsize=7)
    fig.tight_layout()
    return _chart_bytes(fig)


def _png_size(buf):
    """Return (width_px, height_px) from a PNG BytesIO buffer, or (None, None)."""
    try:
        pos = buf.tell()
        buf.seek(0)
        head = buf.read(24)
        buf.seek(pos)
        if len(head) >= 24 and head[:8] == b'\x89PNG\r\n\x1a\n':
            return struct.unpack('>II', head[16:24])
    except Exception:
        pass
    return None, None


def _insert_chart(doc, buf, width_in=6.0, max_height_in=None):
    """Insert a chart image into the document, optionally capping rendered height."""
    if buf is None:
        return
    if max_height_in:
        w_px, h_px = _png_size(buf)
        if w_px and h_px and (width_in * h_px / w_px) > max_height_in:
            doc.add_picture(buf, height=Inches(max_height_in))
            return
    doc.add_picture(buf, width=Inches(width_in))


def _insert_two_charts(doc, buf1, buf2, width_in=3.0):
    """Place two chart images side-by-side in a borderless table."""
    if buf1 is None and buf2 is None:
        return
    tbl = doc.add_table(rows=1, cols=2)
    tbl.alignment = WD_TABLE_ALIGNMENT.LEFT
    for ci, buf in enumerate([buf1, buf2]):
        cell = tbl.rows[0].cells[ci]
        _set_cell_border(cell, **_no_border())
        if buf:
            p = cell.paragraphs[0]
            run = p.add_run()
            run.add_picture(buf, width=Inches(width_in))


# ─────────────────────────────────────────────────────────────────────────────
# Header / footer helpers
# ─────────────────────────────────────────────────────────────────────────────

def _add_header_block(doc, proj_name):
    """
    Company logo + PACE title in the PAGE HEADER of every section, so it repeats on every
    page of the report (FIX 14 Dec 2026 - it was a table in the body of page 1 only).
    """
    logo_path = os.path.join(os.path.dirname(__file__), 'assets', 'permionics_logo.png')
    for section in doc.sections:
        header = section.header
        header.is_linked_to_previous = False
        if header.tables:                      # already added (function called twice)
            continue
        section.header_distance = Cm(0.5)
        first_p = header.paragraphs[0] if header.paragraphs else None
        width = section.page_width - section.left_margin - section.right_margin
        tbl = header.add_table(rows=1, cols=2, width=width)
        left = tbl.rows[0].cells[0]
        left.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
        if os.path.exists(logo_path):
            p = left.paragraphs[0]
            p.alignment = WD_ALIGN_PARAGRAPH.LEFT
            p.add_run().add_picture(logo_path, width=Inches(1.8))
        else:
            _cell_text(left, 'PERMIONICS MEMBRANES PVT. LTD.', bold=True, size=13, color=BRAND_COLOR)
        right = tbl.rows[0].cells[1]
        right.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
        p = right.paragraphs[0]; p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        _run(p, 'PACE: PERMIONICS ANALYTICAL CALCULATION ENGINE', bold=True, size=9, color=BRAND_COLOR)
        for c in [left, right]:
            _set_cell_border(c, **_no_border())
        _apply_col_widths(tbl, [5.5, 13.5])
        # thin rule under the logo (a header must end with a paragraph anyway)
        rule = header.add_paragraph()
        rule.paragraph_format.space_before = Pt(0)
        rule.paragraph_format.space_after = Pt(0)
        pPr = rule._p.get_or_add_pPr()
        pBdr = OxmlElement('w:pBdr')
        bot = OxmlElement('w:bottom')
        bot.set(qn('w:val'), 'single'); bot.set(qn('w:sz'), '4')
        bot.set(qn('w:space'), '1'); bot.set(qn('w:color'), '7F7F7F')
        pBdr.append(bot); pPr.append(pBdr)
        # drop the empty paragraph Word puts at the top of a new header
        if first_p is not None and not first_p.text.strip():
            first_p._p.getparent().remove(first_p._p)


def _add_footer(doc, proj_name, date_str):
    """Add a styled footer with project metadata and page numbers to all sections."""
    for section in doc.sections:
        section.footer_distance = Cm(0.5)
        footer = section.footer
        footer.is_linked_to_previous = False
        ft = footer.paragraphs[0]
        ft.clear()
        pPr  = ft._p.get_or_add_pPr()
        pBdr = OxmlElement('w:pBdr')
        top  = OxmlElement('w:top')
        top.set(qn('w:val'), 'single'); top.set(qn('w:sz'), '4')
        top.set(qn('w:space'), '1'); top.set(qn('w:color'), '4169E1')
        pBdr.append(top); pPr.append(pBdr)
        _run(ft, f'Project: {proj_name}     Created: {date_str}     Page ', size=8, color=BRAND_COLOR)
        # Page number field
        for tag, text in [('begin', ''), ('', 'PAGE'), ('end', '')]:
            fc = OxmlElement('w:fldChar')
            fc.set(qn('w:fldCharType'), tag if tag else 'separate')
            it = OxmlElement('w:instrText'); it.text = text
            r  = OxmlElement('w:r')
            rPr = OxmlElement('w:rPr')
            c = OxmlElement('w:color'); c.set(qn('w:val'), '4169E1')
            rPr.append(c); r.append(rPr)
            r.append(fc if tag else it)
            ft._p.append(r)


# ─────────────────────────────────────────────────────────────────────────────
# Report Generator class
# ─────────────────────────────────────────────────────────────────────────────

class ReportGenerator:
    def __init__(self):
        """Initialize ReportGenerator with today's date formatted as DD/MM/YYYY."""
        self.today = datetime.now().strftime('%d/%m/%Y')

    def _chart_pfd_diagram(self, ro_results, sr):
        """Render a process flow diagram chart from RO simulation results."""
        if not ro_results:
            return None

        stages = ro_results.get('stages', [])
        if not stages:
            return None

        summary = ro_results.get('summary', {})
        boosters = ro_results.get('booster_pumps', [])

        # Parse vessel array
        vps = summary.get('vessels_per_stage', [4, 2])
        epv_l = normalize_elements_per_vessel(
            summary.get('elements_per_vessel', sr.get('elements_per_vessel', 6)), len(vps))

        # Determine number of stages
        num_stages = len(vps)
        rEdge = 4.5 + num_stages * 3.0

        fig, ax = plt.subplots(figsize=(6.5, 3.2), dpi=150)
        ax.axis('off')
        ax.set_xlim(-1, rEdge)
        ax.set_ylim(-2, 6)

        # Helper to draw text
        def txt(x, y, s, color='#1e293b', size=7.5, weight='normal', ha='center', zorder=3):
            """Draw styled text onto the matplotlib axis."""
            ax.text(x, y, s, color=color, fontsize=size, fontweight=weight, ha=ha, va='center', fontfamily='DejaVu Sans', zorder=zorder)

        # Helper to draw rect
        from matplotlib.patches import FancyBboxPatch, Circle, Polygon, Ellipse
        def draw_rect(x, y, w, h, fill, stroke, rx=0.1, zorder=2):
            """Draw a rounded rectangle onto the matplotlib axis."""
            p = FancyBboxPatch((x, y), w, h, boxstyle=f"round,pad=0,rounding_size={rx}", facecolor=fill, edgecolor=stroke, linewidth=1.2, zorder=zorder)
            ax.add_patch(p)

        # Helper to draw lines
        def draw_line(x1, y1, x2, y2, color, lw=1.5, style='-', zorder=1):
            """Draw a straight line segment onto the matplotlib axis."""
            ax.plot([x1, x2], [y1, y2], color=color, linewidth=lw, linestyle=style, zorder=zorder)

        # Draw PFD Header background
        draw_rect(-0.8, 5.0, rEdge + 1.2, 0.8, '#f1f5f9', '#cbd5e1', rx=0.05, zorder=2)
        txt(-0.4 + rEdge/2, 5.4, 'Process Flow Diagram', color='#1e293b', size=10, weight='bold', zorder=3)

        # Coordinate definitions
        N_ML = 1.0
        N_PP = 1.2
        N_VW = 1.4
        N_VH = 0.5
        N_VGY = 0.25

        feedX = 0.2
        filtX = feedX + N_PP
        hpX = filtX + N_PP
        p1CY = 2.0

        # 1. Feed Water
        # Draw feed water triangle pointing to the right
        feed_poly = Polygon([[feedX, p1CY - 0.4], [feedX, p1CY + 0.4], [feedX + 0.6, p1CY]], closed=True, facecolor='#eff6ff', edgecolor='#2563eb', linewidth=1.5, zorder=3)
        ax.add_patch(feed_poly)
        txt(feedX + 0.3, p1CY - 0.8, 'Feed', weight='bold', size=7, zorder=3)
        feed_flow = summary.get('feed_flow', 0)
        if feed_flow > 0:
            txt(feedX + 0.3, p1CY + 0.7, f"{feed_flow:.1f} m³/h", color='#2563eb', weight='bold', size=7.5, zorder=3)

        # 2. Pre-Filter
        draw_rect(filtX, p1CY - 0.5, 0.5, 1.0, '#f8fafc', '#cbd5e1', rx=0.05, zorder=2)
        # filter lines
        for y in [p1CY - 0.25, p1CY, p1CY + 0.25]:
            draw_line(filtX + 0.05, y, filtX + 0.45, y, '#cbd5e1', lw=1.0, zorder=3)
        # Filter top lid ellipse
        filter_ellipse = Ellipse((filtX + 0.25, p1CY + 0.5), 0.5, 0.1, facecolor='#e2e8f0', edgecolor='#cbd5e1', linewidth=1.2, zorder=3)
        ax.add_patch(filter_ellipse)
        txt(filtX + 0.25, p1CY - 0.8, 'Pre-Filter', size=7, zorder=3)

        # Connection Feed -> Filter -> Pump
        draw_line(feedX + 0.6, p1CY, filtX, p1CY, '#3b82f6', lw=2.0, zorder=1)
        draw_line(filtX + 0.5, p1CY, hpX, p1CY, '#3b82f6', lw=2.0, zorder=1)

        # 3. HP Pump
        pump_circle = Circle((hpX + 0.3, p1CY), 0.35, facecolor='#eff6ff', edgecolor='#2563eb', linewidth=2.0, zorder=2)
        ax.add_patch(pump_circle)
        pump_tri = Polygon([[hpX + 0.15, p1CY - 0.2], [hpX + 0.15, p1CY + 0.2], [hpX + 0.42, p1CY]], closed=True, facecolor='#2563eb', zorder=3)
        ax.add_patch(pump_tri)
        txt(hpX + 0.3, p1CY - 0.8, 'HP Pump', weight='bold', size=7, zorder=3)
        feed_press = summary.get('feed_pressure_bar', 0)
        if feed_press > 0:
            txt(hpX + 0.3, p1CY + 0.7, f"{feed_press:.1f} bar", color='#2563eb', weight='bold', size=7.5, zorder=3)

        # Connection Pump -> Stage 1
        sx0 = hpX + 1.2
        draw_line(hpX + 0.65, p1CY, sx0, p1CY, '#3b82f6', lw=2.0, zorder=1)

        # 4. RO Stages
        stage_x = []
        cur_x = sx0
        booster_map = {bp.get('from_stage'): bp for bp in boosters if bp.get('required')}

        # Helper function to size block height
        def stH(n):
            """Calculate the vertical height of an n-vessel stage block."""
            return n * N_VH + (n - 1) * N_VGY

        for si, nv in enumerate(vps):
            stage_x.append(cur_x)
            cur_x += N_VW + 1.2
            if booster_map.get(si + 1):
                cur_x += 0.5 # Add space for booster pump

        permY = -0.8

        for si, nv in enumerate(vps):
            cx = stage_x[si]
            n_el = epv_l[si]
            # Collapse stages with >4 vessels into top-2 / ellipsis / last-1 slots so tall arrays stay compact
            display_slots = [nv, None, 2, 1] if nv > 4 else list(range(nv, 0, -1))
            sH = stH(len(display_slots))
            topY = p1CY - sH / 2

            # Stage Header Label
            draw_rect(cx + N_VW/2 - 0.6, topY + sH + 0.4, 1.2, 0.35, '#2563eb', '#2563eb', rx=0.03, zorder=3)
            txt(cx + N_VW/2, topY + sH + 0.55, f"Stage {si+1}", color='#ffffff', weight='bold', size=7, zorder=4)

            # Stage recovery metrics
            stage_data = stages[si] if si < len(stages) else {}
            rec_pct = stage_data.get('recovery', 0) * 100
            draw_rect(cx + N_VW/2 - 0.7, topY + sH + 0.02, 1.4, 0.35, '#f8fafc', '#cbd5e1', rx=0.03, zorder=3)
            txt(cx + N_VW/2, topY + sH + 0.17, f"Rec: {rec_pct:.1f}%", color='#475569', size=6.5, zorder=4)

            # Draw vertical manifolds (from center of bottom vessel to center of top vessel)
            draw_line(cx - 0.1, topY + N_VH/2, cx - 0.1, topY + sH - N_VH/2, '#3b82f6', lw=3.5, zorder=2)
            draw_line(cx + N_VW + 0.1, topY + N_VH/2, cx + N_VW + 0.1, topY + sH - N_VH/2, '#ef4444', lw=3.5, zorder=2)

            # Draw vessels (summarized if > 4)
            for slot_idx, v_num in enumerate(display_slots):
                vy = topY + slot_idx * (N_VH + N_VGY)
                if v_num is None:
                    txt(cx + N_VW/2, vy + N_VH/2, '⋮', color='#475569', size=11, weight='bold', zorder=3)
                    continue
                draw_rect(cx, vy, N_VW, N_VH, '#f0f7ff', '#3b82f6', rx=0.05, zorder=2)
                draw_line(cx - 0.1, vy + N_VH/2, cx, vy + N_VH/2, '#3b82f6', lw=1.2, zorder=2)
                draw_line(cx + N_VW, vy + N_VH/2, cx + N_VW + 0.1, vy + N_VH/2, '#ef4444', lw=1.2, zorder=2)

                # Element dividers inside vessel
                ew = (N_VW - 0.15) / n_el
                for ei in range(n_el - 1):
                    draw_line(cx + 0.075 + ew*(ei+1), vy + 0.05, cx + 0.075 + ew*(ei+1), vy + N_VH - 0.05, '#bfdbfe', lw=0.8, style='--', zorder=3)

                txt(cx + N_VW/2, vy + N_VH/2, f"{si+1}-{v_num}", color='#1e293b', size=6.5, zorder=3)
                draw_line(cx + N_VW/2, vy, cx + N_VW/2, permY, '#10b981', lw=1.0, style='--', zorder=1)

            # Connect input line to feed manifold
            draw_line(cx - 0.5, p1CY, cx - 0.1, p1CY, '#3b82f6', lw=2.0, zorder=1)

            # Connect concentrate manifold to next stage or output
            if si < len(vps) - 1:
                next_cx = stage_x[si+1]
                from_x = cx + N_VW + 0.1
                to_x = next_cx - 0.5

                bp = booster_map.get(si + 1)
                if bp:
                    mid_x = (from_x + to_x) / 2
                    draw_line(from_x, p1CY, mid_x - 0.25, p1CY, '#ef4444', lw=2.0, zorder=1)
                    draw_line(mid_x + 0.25, p1CY, to_x, p1CY, '#3b82f6', lw=2.0, zorder=1)

                    # Booster pump circle
                    bp_circle = Circle((mid_x, p1CY), 0.28, facecolor='#fffbeb', edgecolor='#d97706', linewidth=1.5, zorder=2)
                    ax.add_patch(bp_circle)
                    bp_tri = Polygon([[mid_x - 0.1, p1CY - 0.15], [mid_x - 0.1, p1CY + 0.15], [mid_x + 0.12, p1CY]], closed=True, facecolor='#d97706', zorder=3)
                    ax.add_patch(bp_tri)

                    txt(mid_x, p1CY - 0.55, 'Booster', weight='bold', size=6, zorder=3)
                    txt(mid_x, p1CY + 0.45, f"+{bp.get('boost_dp_bar', 0):.1f} bar", color='#d97706', weight='bold', size=6, zorder=3)
                else:
                    draw_line(from_x, p1CY, to_x, p1CY, '#ef4444', lw=2.0, zorder=1)
            else:
                # Final reject stream
                from_x = cx + N_VW + 0.1
                to_x = from_x + 1.0
                draw_line(from_x, p1CY, to_x, p1CY, '#ef4444', lw=2.5, zorder=1)
                ax.annotate('', xy=(to_x, p1CY), xytext=(to_x - 0.25, p1CY), arrowprops=dict(arrowstyle="->", color='#ef4444', lw=2.5), zorder=3)
                txt(to_x, p1CY - 0.4, 'Reject', color='#ef4444', weight='bold', size=7, zorder=3)
                conc_flow = summary.get('conc_flow', 0)
                if conc_flow > 0:
                    txt(to_x, p1CY + 0.4, f"{conc_flow:.1f} m³/h", color='#ef4444', weight='bold', size=7.5, zorder=3)

        # 5. Permeate Collection header line - extended to directly connect to the Product Tank
        p1PermLx = stage_x[0] + N_VW/2
        p1PermRx = stage_x[-1] + N_VW/2
        tank_x = p1PermRx + 1.8

        draw_line(p1PermLx, permY, tank_x - 0.3, permY, '#10b981', lw=3.0, zorder=1)
        ax.annotate('', xy=(tank_x - 0.3, permY), xytext=(tank_x - 0.7, permY), arrowprops=dict(arrowstyle="->", color='#10b981', lw=3.0), zorder=3)
        txt(p1PermRx + 0.6, permY - 0.4, 'Permeate Stream', color='#10b981', weight='bold', size=7, zorder=3)

        perm_flow = summary.get('perm_flow', 0)
        if perm_flow > 0:
            txt(p1PermRx + 0.6, permY + 0.3, f"{perm_flow:.1f} m³/h", color='#10b981', weight='bold', size=7.5, zorder=3)

        # 6. Permeate Tank (draw cylindrical tank with body and top/bottom ellipses)
        draw_rect(tank_x - 0.3, permY - 0.5, 0.6, 0.8, '#ecfdf5', '#10b981', rx=0.02, zorder=2)
        top_ellipse = Ellipse((tank_x, permY + 0.3), 0.6, 0.12, facecolor='#d1fae5', edgecolor='#10b981', linewidth=1.2, zorder=3)
        ax.add_patch(top_ellipse)
        bot_ellipse = Ellipse((tank_x, permY - 0.5), 0.6, 0.12, facecolor='#d1fae5', edgecolor='#10b981', linewidth=1.5, zorder=3)
        ax.add_patch(bot_ellipse)
        txt(tank_x, permY - 0.8, 'Product Tank', color='#047857', weight='bold', size=6.5, zorder=3)

        return _chart_bytes(fig)

    def _setup_doc(self):
        """Create and configure a base python-docx Document with custom margins and typography."""
        doc = Document()
        for s in doc.sections:
            s.top_margin = Cm(1.1); s.bottom_margin = Cm(1.1)
            s.left_margin = Cm(1.2); s.right_margin = Cm(1.2)
            s.header_distance = Cm(0.5); s.footer_distance = Cm(0.5)
        doc.styles['Normal'].font.name = 'Calibri'
        doc.styles['Normal'].font.size = Pt(9.0)
        return doc

    # ── Page 1: Cover + System Overview ─────────────────────────────────────

    def _render_pfd_svg(self, svg_str):
        """Convert an SVG diagram string into a high-resolution PNG image buffer."""
        import tempfile, os, io
        from svglib.svglib import svg2rlg
        from reportlab.graphics import renderPM
        try:
            with tempfile.NamedTemporaryFile(suffix=".svg", delete=False) as f:
                f.write(svg_str.encode('utf-8'))
                temp_name = f.name
            drawing = svg2rlg(temp_name)
            buf = io.BytesIO()
            # Scaling up for better resolution in report
            drawing.renderScale = 2.0
            renderPM.drawToFile(drawing, buf, fmt="PNG", dpi=300)
            os.remove(temp_name)
            buf.seek(0)
            return buf
        except Exception as e:
            print(f"SVG Render error: {e}")
            return None

    def _page_uf_overview(self, doc, sr):
        """Build the Ultrafiltration (UF) summary section of the report."""
        uf_results = sr.get('uf_results')
        if not uf_results: return

        _heading(doc, 'UF Summary Report', size=13)

        overview = uf_results.get('overview', {})
        op_cond = uf_results.get('operating_conditions', {})

        ud = sr.get('units', {})
        flow_lbl = lbl_flow(ud)
        press_lbl = lbl_press(ud)
        flux_lbl = lbl_flux(ud)

        _heading(doc, 'UF System Overview', size=10.5)
        _prop_table(doc, [
            ('UF Module Model',             overview.get('module_type', '—')),
            ('Total Modules',               str(overview.get('total_modules', '—'))),
            ('Gross Feed Flow',             f"{conv_flow(overview.get('gross_feed_m3h', 0), ud):.1f} {flow_lbl}"),
            ('Net Product Flow',            f"{conv_flow(overview.get('net_product_m3h', 0), ud):.1f} {flow_lbl}"),
            ('Recovery',                    f"{overview.get('recovery_pct', 0):.1f} %"),
            ('Filtration Flux',             f"{conv_flux(op_cond.get('filtration_flux_lmh', 0), ud):.1f} {flux_lbl}"),
            ('Design TMP',                  f"{conv_press(overview.get('tmp_design_bar', 0), ud):.2f} {press_lbl}"),
            ('Filtration Duration',         f"{op_cond.get('filtration_duration_min', 0):.1f} min"),
            ('Backwash Duration',           f"{op_cond.get('backwash_duration_min', 0):.1f} min"),
        ], widths=(9.5, 9.3))
        _spacer(doc)
        self._uf_design_details(doc, uf_results, ud)   # UF_DESIGN_2026_12_22

        doc.add_page_break()

    def _uf_design_details(self, doc, uf, ud):
        """UF_DESIGN_2026_12_22: UF design details from uf_engine (water type, cycles, water balance, pressures,
        pumps, CEB chemicals, NaOCl, CIP, warnings). Values that rest on estimated module data say so."""
        if not uf or 'water_balance' not in uf:
            return
        o, oc = uf.get('overview', {}), uf.get('operating_conditions', {})
        wb, pr, pm = uf.get('water_balance', {}), uf.get('pressures', {}), uf.get('pumps', {})
        fl, fx, pl = lbl_flow(ud), lbl_flux(ud), lbl_press(ud)
        F = lambda v: f"{conv_flow(v or 0, ud):.2f} {fl}"
        P = lambda v: f"{conv_press(v or 0, ud):.2f} {pl}"
        est = ' (indicative - module permeability not yet confirmed)' if o.get('tmp_is_estimate') else ''
        rng = o.get('water_type_flux_range_lmh')

        _heading(doc, 'UF Design Basis', size=10.5)
        _prop_table(doc, [
            ('UF Feed Water Type', o.get('uf_water_type') or 'not selected'),
            ('Permionics Flux Range for this Water', f"{rng[0]:g} - {rng[1]:g} LMH" if rng else '—'),
            ('Configuration', f"{o.get('online_trains', '—')} online trains x {o.get('modules_per_train', '—')} modules"
                              f" (+ {o.get('standby_trains', 0)} standby, {o.get('redundant_trains', 0)} redundant)"),
            ('Design Flux', f"{conv_flux(o.get('design_flux_lmh', 0), ud):.1f} {fx}"),
            ('Operating Flux (during filtration)', f"{conv_flux(o.get('operating_flux_lmh', 0), ud):.1f} {fx}"),
            ('Average Flux (incl. backwash and CEB)', f"{conv_flux(o.get('average_flux_lmh', 0), ud):.1f} {fx}"),
            ('Temperature design / min. / max.', f"{oc.get('temperature_design_c', 0):.1f} / {oc.get('temperature_min_c', 0):.1f} / {oc.get('temperature_max_c', 0):.1f} °C"),
        ], widths=(9.5, 9.3))
        _spacer(doc)

        _heading(doc, 'UF Operating Cycle', size=10.5)
        _prop_table(doc, [
            ('Filtration / Backwash Duration', f"{oc.get('filtration_duration_min', 0):g} min / {oc.get('backwash_duration_min', 0):.1f} min"),
            ('Backwash Flux / CEB Flux', f"{oc.get('backwash_flux_lmh', 0):g} / {oc.get('ceb_flux_lmh', 0):g} LMH"),
            ('Forward Flush / Air Scour per Module', f"{oc.get('forward_flush_m3h_per_module', 0):g} m³/h / {oc.get('air_scour_nm3h_per_module', 0):g} Nm³/h"),
            ('Acid CEB / Alkali-Oxidant CEB Interval', f"{oc.get('acid_ceb_interval_h', 0):g} h / {oc.get('alkali_ceb_interval_h', 0):g} h"),
            ('CIP Interval / CIP Recycle per Module', f"{oc.get('cip_interval_d', 0):g} d / {oc.get('cip_recycle_m3h_per_module', 0):g} m³/h"),
            ('Availability', f"{oc.get('availability_pct', 0):.1f} %"),
        ], widths=(9.5, 9.3))
        _spacer(doc)

        _heading(doc, 'UF Water Balance', size=10.5)
        _prop_table(doc, [
            ('Feed', F(wb.get('feed_m3h'))),
            ('Strainer Loss', F(wb.get('strainer_loss_m3h'))),
            ('Gross Filtrate', F(wb.get('gross_filtrate_m3h'))),
            ('Net Filtrate (to next stage)', F(wb.get('net_filtrate_m3h'))),
            ('Backwash / CEB / Forward Flush Water', f"{F(wb.get('backwash_m3h'))} / {F(wb.get('ceb_m3h'))} / {F(wb.get('forward_flush_m3h'))}"),
            ('Total Waste', F(wb.get('waste_m3h'))),
            ('UF Recovery', f"{wb.get('recovery_pct', 0):.2f} % (minimum 90 %)"),
            ('Peak Feed Flow', F(wb.get('peak_feed_m3h'))),
        ], widths=(9.5, 9.3))
        _spacer(doc)

        _heading(doc, 'UF Pressures and Pumps', size=10.5)
        rows = [
            ('Clean TMP at Min. Temperature', P(pr.get('clean_tmp_tmin_bar')) + est),
            ('Feed Pressure at Module', P(pr.get('feed_pressure_at_module_bar')) + est),
            ('Backwash Pressure', P(pr.get('backwash_pressure_bar')) + est),
        ]
        for key, name in (('feed', 'Feed Pump'), ('backwash', 'Backwash Pump'), ('ceb', 'CEB Pump'), ('cip', 'CIP Pump')):
            if key in pm:
                rows.append((name, f"{F(pm[key].get('flow_m3h'))} at {P(pm[key].get('pressure_bar'))}"))
        rows.append(('Air Scour per Train', f"{(uf.get('air') or {}).get('air_scour_nm3h_per_train', 0):g} Nm³/h"))
        cip = uf.get('cip') or {}
        rows.append(('CIP Tank', f"{cip['tank_m3']:.2f} m³" if cip.get('tank_m3') else 'not sized (module hold-up volume not available)'))
        _prop_table(doc, rows, widths=(7.5, 6.5))
        _spacer(doc)

        ch = (uf.get('chemicals') or {}).get('ceb') or []
        if ch:
            _heading(doc, 'UF CEB Chemicals', size=10.5)
            _prop_table(doc, [(f"{c['kind']} - {c['chemical']}",
                               f"{c['dose_mg_l']:g} mg/L every {c['interval_h']:g} h; dosing {c['dosing_rate']:g} {c['dosing_rate_unit']}; "
                               f"{(c.get('litre_commercial_per_year') or c.get('kg_commercial_per_year')):,.0f} "
                               f"{'L' if c.get('litre_commercial_per_year') else 'kg'}/year")
                              for c in ch], widths=(7.5, 6.5))
            _spacer(doc)
        cl = uf.get('naocl') or {}
        if cl.get('ppmh_per_year'):
            _prop_table(doc, [('NaOCl Exposure', f"{cl['ppmh_per_year']:,.0f} ppm·h per year; "
                                                 f"{cl['limit_ppmh']:,.0f} ppm·h limit reached in {cl.get('years_to_limit') or '—'} years")],
                        widths=(9.5, 9.3))
            _spacer(doc)

        ws = uf.get('warnings') or []
        if ws:
            _heading(doc, 'UF Design Checks', size=10.5)
            _prop_table(doc, [('Error' if w.get('status') == 'FAIL' else 'Warning', w.get('type', '')) for w in ws], widths=(3.8, 15.0))
            _spacer(doc)

    def _page_system_overview(self, doc, sr):
        """Build the RO cover and system overview section including project info and flow diagram."""
        pd = sr.get('project_details') or {}
        proj_name = _pd_get(pd, 'name', 'project_name', 'projectName') or sr.get('project_name') or 'PACE Report'
        _add_header_block(doc, proj_name)
        _heading(doc, 'RO Summary Report', size=16)

        # ── Project Information Table (FIX 14 Dec 2026: Project Info tab fields) ──
        if pd:
            _heading(doc, 'Project Information', size=10.5)
            user_name = f"{pd.get('firstName', '')} {pd.get('lastName', '')}".strip()
            join = lambda a, b: ' – '.join(x for x in (a, b) if x)
            pd_rows = [
                ('Project Name', proj_name),
                ('Project ID',   _pd_get(pd, 'project_id', 'projectId')),
                ('Company',      _pd_get(pd, 'company')),
                ('Customer',     _pd_get(pd, 'customer')),
                ('Country',      _pd_get(pd, 'country')),
                ('Prepared By',  _pd_get(pd, 'engineer', 'prepared_by', 'preparedBy') or user_name),
                ('Username',     _pd_get(pd, 'username', 'userName')),
                ('Prepared For', _pd_get(pd, 'prepared_for', 'preparedFor', 'client')),
                ('Case',         join(_pd_get(pd, 'case_no', 'caseNo'), _pd_get(pd, 'case_desc', 'caseDesc'))),
                ('Revision',     join(_pd_get(pd, 'revision', 'rev'), _pd_get(pd, 'rev_desc', 'revDesc'))),
                ('Run Date',     _fmt_date(_pd_get(pd, 'run_date', 'runDate'))),
                ('PACE Version', _pd_get(pd, 'pace_version', 'paceVersion')),
            ]
            _pair_grid_table(doc, [(l, v) for l, v in pd_rows if v], col_widths=(3.6, 5.8, 3.6, 5.8))
            _spacer(doc, 2)

        _heading(doc, 'RO System Flow Diagram', size=10.5)

        pfd_buf = None
        if sr.get('pfd_png'):
            import base64
            import io
            try:
                # Strip data URL prefix if present (e.g. data:image/png;base64,...)
                b64_data = sr['pfd_png'].split(",")[1] if "," in sr['pfd_png'] else sr['pfd_png']
                image_data = base64.b64decode(b64_data)
                pfd_buf = io.BytesIO(image_data)
            except Exception as e:
                print(f"PNG Decode error: {e}")
        elif sr.get('pfd_svg'):
            pfd_buf = self._render_pfd_svg(sr.get('pfd_svg'))

        if not pfd_buf:
            ro_main = sr.get('pass1_results') or sr.get('ro_results')
            pfd_buf = self._chart_pfd_diagram(ro_main, sr)
        if pfd_buf:
            _insert_chart(doc, pfd_buf, width_in=4.9, max_height_in=2.15)
        else:
            train = sr.get('technology_train', '1P-RO')
            p = doc.add_paragraph()
            p.paragraph_format.space_after = Pt(6)
            diagram = (
                "             [4] Concentrate\n"
                "              ↑\n"
                " [1] Feed ──► [2] Pump ──► [Pass 1] ─────────────────────────────► [6] Product\n"
            ) if '1P' in train else (
                " [1] Feed ──► [Pass 1] ──► [Perm1] ──► [Pass 2] ──► [6] Product\n"
                "                  ↓                          ↓\n"
                "               Conc 1                    Conc 2\n"
            )
            _run(p, diagram)
            p.runs[-1].font.name = 'Courier New'; p.runs[-1].font.size = Pt(8)

        # ── Stream flow table ──
        ro_main = sr.get('pass1_results') or sr.get('ro_results') or {}
        sm  = ro_main.get('summary', {})
        rec = sm.get('total_recovery', 0) * 100
        ud = sr.get('units', {})
        flow_lbl = lbl_flow(ud)
        press_lbl = lbl_press(ud)
        flux_lbl = lbl_flux(ud)

        fw = sr.get('feed_water_used', {})
        pre = sr.get('feed_conditioning') or {}
        raw_ph = pre.get('ph_in', fw.get('ph'))
        treated_ph = pre.get('ph_out') if pre else None

        def _phs(v):
            return f"{v:.2f}" if isinstance(v, (int, float)) else '—'

        _heading(doc, 'RO Flow Table (Stream Level)')
        rec_streams = (sr.get('recycle') or {}).get('streams')
        if rec_streams:
            # Recycle run: full Toray-style stream table (raw, treated, blend, recycle, drain, product)
            _data_table(doc,
                [['#', 'Description', f'Flow ({flow_lbl})', 'TDS (mg/L)', f'Pressure ({press_lbl})', 'pH']],
                [[str(st.get('no', '')), st.get('name', ''),
                  f"{conv_flow(st.get('flow_m3h', 0), ud):.2f}", f"{st.get('tds_mg_l', 0):.1f}",
                  f"{conv_press(st.get('pressure_bar', 0), ud):.1f}",
                  f"{st['ph']:.2f}" if isinstance(st.get('ph'), (int, float)) else '—']
                 for st in rec_streams],
                col_widths=[0.8, 7.6, 2.7, 2.7, 2.8, 2.2])
            rc = sr['recycle']
            rec = rc.get('effective_system_recovery_pct', rec)
            p = doc.add_paragraph()
            _run(p, f"System recovery {rc.get('effective_system_recovery_pct', 0):.1f} %  |  "
                    f"Pass recovery {rc.get('pass_recovery_pct', 0):.1f} %  |  "
                    f"Recycle {conv_flow(rc.get('recycle_flow_m3h', 0), ud):.2f} {flow_lbl} "
                    f"({rc.get('recycle_ratio', 0)*100:.0f} % of concentrate)  |  "
                    f"Mass balance error {rc.get('mass_balance_error_pct', 0):.2f} %", size=8, italic=True)
            _spacer(doc)
        else:
            # FIX 23 Nov 2026: pH column, raw TDS for the raw feed and a treated-feed row
            raw_tds = _ions_tds(_fw_ions(fw))
            rows = [['1', 'Raw Feed to RO System',
                     f"{conv_flow(sr.get('target_flow_m3h', sm.get('feed_flow', 0)), ud):.1f}",
                     f"{raw_tds:.1f}", '0.0', _phs(raw_ph)]]
            if pre:
                rows.append(['2', 'Treated Feed (after pre-treatment)', f"{conv_flow(sm.get('feed_flow', 0), ud):.1f}",
                             f"{sm.get('feed_tds', 0):.1f}", '0.0', _phs(treated_ph)])
            rows += [
                ['3', 'Net Feed to Pass 1', f"{conv_flow(sm.get('feed_flow', 0), ud):.1f}",
                 f"{sm.get('feed_tds', 0):.1f}", f"{conv_press(sm.get('feed_pressure_bar', 0), ud):.1f}",
                 _phs(sm.get('feed_ph', treated_ph if pre else raw_ph))],
                ['4', 'Total Concentrate from Pass 1', f"{conv_flow(sm.get('conc_flow', 0), ud):.1f}",
                 f"{sm.get('conc_tds', 0):.0f}", f"{conv_press(sm.get('conc_pressure_bar', 0), ud):.1f}",
                 _phs(sm.get('conc_ph'))],
                ['6', 'Net Product from RO System', f"{conv_flow(sm.get('perm_flow', 0), ud):.1f}",
                 f"{sm.get('perm_tds', 0):.2f}", '0.0', _phs(sm.get('product_ph'))],
            ]
            _data_table(doc,
                [['#', 'Description', f'Flow ({flow_lbl})', 'TDS (mg/L)', f'Pressure ({press_lbl})', 'pH']],
                rows, col_widths=[0.8, 7.6, 2.7, 2.7, 2.8, 2.2])
            _spacer(doc, 2)

        # ── System overview table ──
        vps  = sm.get('vessels_per_stage', [1])
        epv_l = normalize_elements_per_vessel(sm.get('elements_per_vessel', sr.get('elements_per_vessel', 6)), len(vps))
        n_el  = sm.get('total_elements') or sum(v * e for v, e in zip(vps, epv_l))
        _heading(doc, 'RO System Overview')

        # Top row: units / recovery summary
        tbl_top = doc.add_table(rows=2, cols=6)
        top_data = [
            ['Total # of Units', '1', 'Online =', '1', 'Standby =', '0'],
            ['RO Recovery', f'{rec:.1f} %', 'System Flow Rate', f"{conv_flow(sr.get('target_flow_m3h', 0), ud):.1f} {flow_lbl}",
             'Net Product', f"{conv_flow(sm.get('perm_flow', 0), ud):.1f} {flow_lbl}"],
        ]
        for ri, row in enumerate(top_data):
            _set_row_cant_split(tbl_top.rows[ri])
            for ci, val in enumerate(row):
                c = tbl_top.rows[ri].cells[ci]
                _cell_text(c, val, bold=(ci % 2 == 0), size=8.5)
                _set_cell_border(c, **_thin())
        _apply_col_widths(tbl_top, [3.2, 2.5, 3.6, 3.1, 2.9, 3.5])
        _spacer(doc, 2)

        # pH rows (FIX 23 Nov 2026): raw feed, RO feed after pre-treatment, feed to pass
        ph_rows = [('Feed pH (raw water)', _phs(raw_ph))]
        if pre:
            ph_rows.append(('RO Feed pH (after pre-treatment)', _phs(treated_ph)))
        if (sr.get('recycle') or {}).get('enabled') and sm.get('feed_ph') is not None:
            ph_rows.append(('Feed pH to Pass (with recycle)', _phs(sm.get('feed_ph'))))
        ph_rows.append(('Product pH', _phs(sm.get('product_ph'))))

        # Detail property table
        proj_yr = sm.get('physics_year') or sr.get('physics_selected_year') or 0
        overview_rows = [
            ('Pass',                       'Pass 1'),
            ('Membrane Model',             sr.get('ro_membrane', '—')),
        ]
        if proj_yr and int(proj_yr) > 0:
            overview_rows.append(('Projection Year', f"Year {int(proj_yr)} (Projected)"))
        overview_rows.extend([
            ('Number of Elements',         str(n_el)),
            ('Vessels per Stage',          ' | '.join(str(v) for v in vps)),
            ('Elements per Vessel',        ' | '.join(str(e) for e in epv_l)),
            ('Feed Flow per Pass',         f"{conv_flow(sm.get('feed_flow', 0), ud):.1f} {flow_lbl}"),
            ('Feed TDS',                   f"{sm.get('feed_tds', 0):.1f} mg/L"),
            ('Feed Pressure',              f"{conv_press(sm.get('feed_pressure_bar', 0), ud):.1f} {press_lbl}"),
            ('Permeate Flow per Pass',     f"{conv_flow(sm.get('perm_flow', 0), ud):.1f} {flow_lbl}"),
            ('Concentrate Flow',           f"{conv_flow(sm.get('conc_flow', 0), ud):.1f} {flow_lbl}"),
            ('Average Flux',               f"{conv_flux(sm.get('avg_flux_lmh', 0), ud):.1f} {flux_lbl}"),
            ('Permeate TDS',               f"{sm.get('perm_tds', 0):.2f} mg/L"),
            ('Concentrate TDS',            f"{sm.get('conc_tds', 0):.0f} mg/L"),
            ('System Recovery',            f"{rec:.1f} %"),
            ('HP Pump Power',              f"{sm.get('hp_pump_power_kw', 0):.2f} kW"),
            ('Booster Pump Power',         f"{sm.get('booster_pump_power_kw', 0):.2f} kW"),
            ('Total Power',                f"{sm.get('total_power_kw', 0):.2f} kW"),
            ('Specific Energy Consumption',f"{sm.get('sec_kwh_m3', 0):.3f} kWh/m³"),
            ('Temperature',                f"{fw.get('temperature', 25):.1f} °C"),
        ])
        _pair_grid_table(doc, overview_rows + ph_rows, col_widths=(4.9, 4.5, 4.9, 4.5))

        self._footnote(doc)

    # ── Page 2: Stage + Element flow tables ─────────────────────────────────

    def _page_flow_tables(self, doc, ro: dict, membrane: str, pass_label: str, sr: dict):
        """Generate stage- and element-level RO flow tables and profile charts."""
        sm       = ro.get('summary', {})
        stages   = ro.get('stages', [])
        elements = ro.get('elements', [])
        vps      = sm.get('vessels_per_stage', [1])

        ud = sr.get('units', {})
        flow_lbl = lbl_flow(ud)
        press_lbl = lbl_press(ud)
        flux_lbl = lbl_flux(ud)

        # Stage-level table
        _heading(doc, f'RO Flow Table (Stage Level) – {pass_label}')
        stage_rows = []
        for i, stg in enumerate(stages):
            sn   = stg['stage']
            vs   = vps[i] if i < len(vps) else 1
            s_el = sorted([e for e in elements if e['stage'] == sn], key=lambda x: x['position'])
            if not s_el: continue
            avg_flux  = sum(e.get('flux', 0) for e in s_el) / len(s_el)
            avg_ndp   = sum(e.get('ndp', 0)  for e in s_el) / len(s_el)
            fp        = s_el[0].get('feed_pressure', 0)
            cp        = s_el[-1].get('conc_pressure', 0)
            dp        = fp - cp
            epv       = len(s_el)
            stage_rows.append([
                str(sn), membrane, str(vs), str(epv),
                f"{conv_flow(stg['feed_flow'], ud):.1f}",  f"{conv_press(fp, ud):.1f}",
                f"{conv_flow(stg['perm_flow'], ud):.1f}",  f"{conv_flow(stg['conc_flow'], ud):.1f}",
                f"{conv_press(cp, ud):.1f}", f"{conv_press(dp, ud):.1f}", f"{conv_flux(avg_flux, ud):.1f}", f"{conv_press(avg_ndp, ud):.1f}",
                f"{stg['recovery']*100:.1f}",
            ])
        _data_table(doc,
            [['Stage', 'Element Name', '#PV', 'Els/PV',
              f'Feed Flow\n({flow_lbl})', f'Feed Press\n({press_lbl})',
              f'Perm Flow\n({flow_lbl})', f'Conc Flow\n({flow_lbl})',
              f'Conc Press\n({press_lbl})', f'Press Drop\n({press_lbl})',
              f'Avg Flux\n({flux_lbl})', f'Avg NDP\n({press_lbl})', 'Recovery\n(%)']],
            stage_rows,
            col_widths=[1.0, 2.95, 0.8, 1.05, 1.5, 1.5, 1.5, 1.5, 1.45, 1.35, 1.35, 1.35, 1.5]
        )
        _spacer(doc, 3)

        # Element-level table
        _heading(doc, f'RO Flow Table (Element Level) – {pass_label}')
        el_rows = []
        for e in elements:
            feed_tds = sum(v for k,v in e.get('feed_ions', {}).items() if k not in ("B", "CO2"))
            perm_tds = sum(v for k,v in e.get('perm_ions', {}).items() if k not in ("B", "CO2"))
            el_rows.append([
                str(e.get('stage', '—')), str(e.get('position', '—')), membrane,
                f"{e.get('recovery', 0)*100:.1f}",
                f"{conv_flow(e.get('feed_flow', 0), ud):.1f}",  f"{conv_press(e.get('feed_pressure', 0), ud):.2f}",
                f"{feed_tds:.1f}",
                f"{conv_flow(e.get('perm_flow', 0), ud):.3f}",  f"{conv_flux(e.get('flux', 0), ud):.1f}",
                f"{conv_press(e.get('ndp', 0), ud):.2f}",         f"{e.get('beta', 0):.3f}",
                f"{perm_tds:.3f}",
            ])
        _data_table(doc,
            [['Stage', 'Elem', 'Model', 'Recovery\n(%)',
              f'Feed Flow\n({flow_lbl})', f'Feed Press\n({press_lbl})', 'Feed TDS\n(mg/L)',
              f'Perm Flow\n({flow_lbl})', f'Flux\n({flux_lbl})', f'NDP\n({press_lbl})',
              'β', 'Perm TDS\n(mg/L)']],
            el_rows,
            col_widths=[1.0, 0.9, 3.05, 1.5, 1.6, 1.6, 1.7, 1.6, 1.4, 1.4, 1.15, 1.7]
        )
        self._footnote(doc)
        _spacer(doc, 2)

        # (Stage Flow Bar Chart Removed as it's obvious from the table)

        _heading(doc, 'Hydraulic Performance & Visualization')

        # We need to scale chart arrays explicitly:
        flux_scaled = [conv_flux(e.get('flux', 0), ud) for e in elements]
        ndp_scaled = [conv_press(e.get('ndp', 0), ud) for e in elements]
        buf_flux_ndp = _chart_dual_profile_manual(elements, flux_scaled, ndp_scaled, 'Flux & NDP Along Element Train', f'Flux ({flux_lbl})', f'NDP ({press_lbl})', figsize=(5.8, 1.85))
        _insert_chart(doc, buf_flux_ndp, width_in=5.8)
        _spacer(doc, 2)

        press_scaled = [conv_press(e.get('feed_pressure', 0), ud) for e in elements]
        buf_press = _chart_element_profile_manual(elements, press_scaled, 'Feed Pressure Along Element Train', f'Pressure ({press_lbl})', CHART_ORANGE, figsize=(3.4, 1.85))
        buf_beta  = _chart_element_profile(elements, 'Concentration Polarization (β)', 'beta', 'β (–)', CHART_BLUE, figsize=(3.4, 1.85))
        _insert_two_charts(doc, buf_press, buf_beta, width_in=3.4)
        _spacer(doc, 2)

        # (TDS Profile Chart Removed as it's obvious from the table)
    # ── Page 3: Ion analysis ──────────────────────────────────────────────

    def _page_ion_analysis(self, doc, ro: dict, fw: dict, feed_ions: dict = None):
        """
        Ion table: Feed to pass | Concentrate | Permeate | Rejection.
        FIX 23 Nov 2026: the Feed column is the water actually fed to the pass (after
        pre-treatment, and blended with the recycle) - before, raw ions were shown next to
        the blend TDS, and rejection mixed the two bases.
        """
        _heading(doc, 'RO Solute Concentrations & Rejection Analysis', size=13)
        sm        = ro.get('summary', {})
        perm_ions = sm.get('perm_ions', {})
        conc_ions = sm.get('conc_ions', {})
        feed_ions = feed_ions or _fw_ions(fw)

        # Ion table
        _heading(doc, 'Ion Concentration Table – Feed | Concentrate | Permeate | Rejection')
        ion_rows = []
        for ion in _FW_ION_MAP:
            fc = float(feed_ions.get(ion, 0.0) or 0.0)
            pc = perm_ions.get(ion, 0.0)
            cc = conc_ions.get(ion, 0.0)
            rej = (1 - pc / fc) * 100 if fc > 0 else 100.0
            ion_rows.append([ion, f'{fc:.2f}', f'{cc:.2f}', f'{pc:.4f}', f'{rej:.2f} %'])

        feed_tds = sm.get('feed_tds', 0)
        perm_tds = sm.get('perm_tds', 0)
        conc_tds = sm.get('conc_tds', 0)
        rej_tds  = (1 - perm_tds / feed_tds) * 100 if feed_tds > 0 else 100.0

        # Conductivity is calculated from dissolved ionic salts only (excluding neutral SiO2 and B)
        feed_ionic = sum(float(feed_ions.get(ion, 0.0) or 0.0) for ion in _FW_ION_MAP if ion not in ('SiO2', 'B'))
        conc_ionic = sum(conc_ions.get(ion, 0.0) for ion in _FW_ION_MAP if ion not in ('SiO2', 'B'))
        perm_ionic = sum(perm_ions.get(ion, 0.0) for ion in _FW_ION_MAP if ion not in ('SiO2', 'B'))

        ion_rows.append(['TDS* (mg/L)',      f'{feed_tds:.1f}', f'{conc_tds:.1f}',  f'{perm_tds:.2f}',   f'{rej_tds:.2f} %'])
        ion_rows.append(['Conductivity (µS/cm)', f'{feed_ionic*2.02:.0f}', f'{conc_ionic*2.02:.0f}', f'{perm_ionic*2.02:.1f}', '—'])

        _data_table(doc,
            [['Ion Species', 'Feed to Pass (mg/L)', 'Concentrate (mg/L)', 'Permeate (mg/L)', 'Rejection (%)']],
            ion_rows,
            col_widths=[3.4, 3.8, 3.8, 3.8, 3.8]
        )
        p = doc.add_paragraph()
        p.paragraph_format.space_before = Pt(1)
        p.paragraph_format.space_after = Pt(1)
        _run(p, 'Feed to Pass = RO feed after pre-treatment (acid dosing / degasser)'
                + (', blended with the concentrate recycle.' if sm.get('recycle_flow') else '.'),
             size=7.5, italic=True)
        self._footnote(doc)
        _spacer(doc, 1)

        # (Ion Rejection Bar Chart and Concentration Comparison Charts removed as they are obvious from the table)

    # ── Chemical dosing & degasser (Toray DS2 style) ─────────────────────────

    _CHEM_NAMES = {"HCl": "Hydrochloric Acid", "H2SO4": "Sulphuric Acid", "NaOH": "Sodium Hydroxide"}

    @staticmethod
    def _f(v, fmt="{:.2f}", dash="—"):
        """Format a number or return a dash."""
        try:
            return fmt.format(float(v)) if v is not None else dash
        except (TypeError, ValueError):
            return dash

    def _page_chemicals_degasser(self, doc, sr: dict):
        """
        Chemical dosing (100 % basis, mg/L and kg/day), degasser / decarbonator
        performance and the carbonate (pH / HCO3 / CO2) balance through the train —
        laid out like the Toray DS2 'Chemicals 100 %' line and stream details.
        Shown only when a dosing point or degasser is configured.
        """
        ud = sr.get('units', {})
        flow_lbl = lbl_flow(ud)
        two_pass = bool(sr.get('pass2_results'))
        p1 = sr.get('pass1_results') or sr.get('ro_results') or {}
        s1 = p1.get('summary', {})
        p2 = sr.get('pass2_results') or {}
        s2 = p2.get('summary', {})
        rec = sr.get('recycle') or {}

        pre = sr.get('feed_conditioning') or {}
        post = sr.get('permeate_conditioning') or {}
        inter = (sr.get('conditioning') or {}).get('interstage') if two_pass else None
        inter = inter or {}

        # Flow at each dosing point (m3/h)
        if rec.get('enabled'):
            f_pre = rec.get('fresh_ro_feed_flow_m3h') or rec.get('fresh_feed_flow_m3h', 0.0)
        elif two_pass:
            f_pre = sr.get('target_flow_m3h', s1.get('feed_flow', 0.0))
        else:
            uf = (sr.get('uf_results') or {}).get('overview', {})
            f_pre = uf.get('net_product_m3h') or s1.get('feed_flow') or sr.get('target_flow_m3h', 0.0)
        f_inter = s1.get('perm_flow', 0.0) if two_pass else 0.0
        f_post = (s2 if two_pass else s1).get('perm_flow', 0.0)

        points = [("Pre-treatment (RO feed)", pre, f_pre)]
        if two_pass:
            points.append(("Interstage (Pass 2 feed)", inter, f_inter))
        points.append(("Post-treatment (product)", post, f_post))

        active = [(n, i, f) for n, i, f in points
                  if i and (i.get('dose_mg_l', 0) or i.get('co2_removed_mg_l', 0) or i.get('enabled')
                            or i.get('notes'))]
        if not active:
            return

        _heading(doc, 'Chemical Dosing & Degasser', size=13)

        # 1. Chemical dosing — Toray "Chemicals 100 %"
        _heading(doc, 'Chemical Dosing (100 % basis)')
        chem_rows, total_kg_d = [], 0.0
        for name, info, flow in active:
            dose = float(info.get('dose_mg_l', 0) or 0)
            if dose <= 0:
                continue
            kg_d = dose * flow * 24.0 / 1000.0
            total_kg_d += kg_d
            chem = info.get('chemical') or '—'
            # FIX 23 Nov 2026: pH reached by the CHEMICAL step. Acid is dosed before the
            # degasser, so the acid outlet pH is the degasser inlet pH (e.g. 7.20 -> 6.00);
            # ph_out is after the degasser (6.00 -> 7.30).
            ph_after_dose = info.get('ph_out')
            if chem in ('HCl', 'H2SO4') and info.get('degasser_applied') and info.get('degasser_ph_in') is not None:
                ph_after_dose = info.get('degasser_ph_in')
            chem_rows.append([name, self._CHEM_NAMES.get(chem, chem),
                              f"{self._f(info.get('ph_in'))} → {self._f(ph_after_dose)}",
                              f"{dose:.2f}", f"{conv_flow(flow, ud):.2f}", f"{kg_d:.2f}"])
        if chem_rows:
            _data_table(doc,
                [['Dosing Point', 'Chemical', 'pH (in → out)', 'Dose (mg/L)',
                  f'Treated Flow ({flow_lbl})', 'Consumption (kg/day)']],
                chem_rows, col_widths=[4.4, 3.8, 2.8, 2.3, 2.7, 2.8])
            p = doc.add_paragraph()
            p.paragraph_format.space_before = Pt(2)
            _run(p, f"Total chemical consumption: {total_kg_d:.2f} kg/day (100 % basis). ", size=8.5, bold=True)
            _run(p, "Doses are estimated from the carbonate balance; divide by the commercial "
                    "strength (e.g. 0.33 for 33 % HCl, 0.98 for 98 % H₂SO₄, 0.48 for 48 % NaOH) "
                    "for product consumption.", size=8, italic=True)
        else:
            p = doc.add_paragraph()
            _run(p, 'No acid or caustic dosing.', italic=True, size=9, color=BRAND_COLOR)
        _spacer(doc, 6)

        # 2. Degasser / decarbonator
        degas = [(n, i) for n, i, _ in active
                 if i.get('degasser_applied') or i.get('co2_removed_mg_l', 0)
                 or any('degasser' in str(t).lower() for t in i.get('notes', []))]
        if degas:
            _heading(doc, 'Degasser / Decarbonator')
            rows = []
            for name, info in degas:
                removed = float(info.get('co2_removed_mg_l', 0) or 0)
                d_in = info.get('degasser_co2_in_mg_l')
                d_out = info.get('degasser_co2_out_mg_l')
                if d_in is None:                       # older result without degasser fields
                    d_out = float(info.get('co2_out_mg_l', 0) or 0)
                    d_in = d_out + removed
                pct = removed / d_in * 100.0 if d_in else 0.0
                rows.append([name, f"{float(d_in):.2f}", f"{float(d_out):.2f}", f"{removed:.2f}", f"{pct:.1f}",
                             f"{self._f(info.get('degasser_ph_in'))} → {self._f(info.get('degasser_ph_out', info.get('ph_out')))}"])
            _data_table(doc,
                [['Location', 'CO₂ In (mg/L)', 'CO₂ Out (mg/L)', 'CO₂ Removed (mg/L)',
                  'Removal (%)', 'pH (in → out)']],
                rows, col_widths=[4.8, 2.6, 2.6, 3.0, 2.2, 3.6])
            _spacer(doc, 6)

        # 3. Carbonate balance — stream pH / HCO3 / CO2 (Toray stream details)
        _heading(doc, 'Carbonate Balance (pH / HCO₃ / CO₂)')
        fw = sr.get('feed_water_used', {})
        raw_ph = pre.get('ph_in', fw.get('ph'))
        raw_co2 = pre.get('co2_in_mg_l')
        ro_feed_ions = sr.get('ro_feed_ions', {})
        feed_co2 = s1.get('feed_co2_mg_l', sr.get('ro_feed_co2_mg_l'))
        rows = [['Raw feed', self._f(raw_ph), self._f(fw.get('bicarbonate'), "{:.1f}"), self._f(raw_co2, "{:.1f}")]]
        if pre:
            treated = rec.get('treated_feed_ions') or ro_feed_ions
            if pre.get('dose_mg_l') and pre.get('degasser_applied') and pre.get('chemical') in ('HCl', 'H2SO4'):
                # acid step and degasser step shown separately
                rows.append([f"After {pre.get('chemical')} dosing (degasser inlet)", self._f(pre.get('degasser_ph_in')),
                             self._f(treated.get('HCO3'), "{:.1f}"), self._f(pre.get('degasser_co2_in_mg_l'), "{:.1f}")])
            rows.append(['Treated feed (after pre-treatment)', self._f(pre.get('ph_out')),
                         self._f(treated.get('HCO3'), "{:.1f}"), self._f(pre.get('co2_out_mg_l'), "{:.1f}")])
        if rec.get('enabled'):
            bf = sr.get('blended_feed_water', {})
            rows.append(['Feed to pass (treated feed + recycle)', self._f(bf.get('ph', s1.get('feed_ph'))),
                         self._f(bf.get('bicarbonate'), "{:.1f}"), self._f(feed_co2, "{:.1f}")])
        rows.append(['Pass 1 concentrate', self._f(s1.get('conc_ph')),
                     self._f(s1.get('conc_ions', {}).get('HCO3'), "{:.1f}"), self._f(feed_co2, "{:.1f}")])
        rows.append(['Pass 1 permeate', self._f(s1.get('ro_perm_ph', s1.get('perm_ph'))),
                     self._f(s1.get('perm_ions', {}).get('HCO3'), "{:.3f}"),
                     self._f(s1.get('perm_co2_mg_l', feed_co2), "{:.1f}")])
        last = s1
        if two_pass:
            p2_feed = (p2.get('elements') or [{}])[0].get('feed_ions', {})
            rows.append(['Pass 2 feed (after interstage)', self._f(inter.get('ph_out', s1.get('perm_ph'))),
                         self._f(p2_feed.get('HCO3'), "{:.3f}"), self._f(inter.get('co2_out_mg_l'), "{:.1f}")])
            rows.append(['Pass 2 permeate', self._f(s2.get('ro_perm_ph', s2.get('perm_ph'))),
                         self._f(s2.get('perm_ions', {}).get('HCO3'), "{:.3f}"),
                         self._f(s2.get('perm_co2_mg_l'), "{:.1f}")])
            last = s2
        if post:
            rows.append(['Product (after post-treatment)', self._f(last.get('product_ph')),
                         self._f((last.get('product_ions') or {}).get('HCO3'), "{:.3f}"),
                         self._f(last.get('product_co2_mg_l'), "{:.2f}")])
        _data_table(doc, [['Stream', 'pH', 'HCO₃ (mg/L)', 'CO₂ (mg/L)']], rows,
                    col_widths=[8.8, 3.2, 3.4, 3.4])

        # 4. Notes from the dosing engine (why a dose was zero, location defaults, ...)
        notes = []
        for name, info, _ in active:
            notes += [str(n) for n in info.get('notes', [])]
        notes += [str(n) for n in (sr.get('conditioning') or {}).get('notes', []) if str(n) not in notes]
        if notes:
            p = doc.add_paragraph()
            p.paragraph_format.space_before = Pt(4)
            _run(p, 'Dosing notes: ', bold=True, size=8)
            for n in dict.fromkeys(notes):
                q = doc.add_paragraph(style=None)
                q.paragraph_format.space_after = Pt(0)
                _run(q, f"• {n}", size=8, italic=True, color=RED_WARN)
        p = doc.add_paragraph()
        p.paragraph_format.space_before = Pt(4)
        _run(p, 'CO₂ passes the membrane, so permeate and concentrate carry the RO-feed CO₂; '
                'their pH is calculated from HCO₃/CO₂ (pK₁ 6.35, CO₃ neglected below pH 8.3).',
             size=8, italic=True)
        _spacer(doc, 4)

    # ── Page 5: Warnings ─────────────────────────────────────────────────────

    def _page_warnings(self, doc, ro_results: dict, pass2_results: dict = None):
        """Generate design warnings, saturation indices, chemical adjustments, and antiscalant tables."""
        _heading(doc, 'RO Design Warnings', size=13, keep_with_next=True)

        all_warnings = []
        for w in ro_results.get('warnings', []):
            if 'Concentration Polarization' in w.get('type', ''):
                continue
            wc = dict(w); wc.setdefault('pass', '1'); all_warnings.append(wc)
        if pass2_results:
            for w in pass2_results.get('warnings', []):
                if 'Concentration Polarization' in w.get('type', ''):
                    continue
                wc = dict(w); wc['pass'] = '2'; all_warnings.append(wc)

        if all_warnings:
            rows = [[w.get('type', '—'), str(w.get('limit', '—')),
                     f"{w.get('value', 0):.3f}" if isinstance(w.get('value'), float) else str(w.get('value', '—')),
                     w.get('pass', '1'), str(w.get('element', '—'))]
                    for w in all_warnings]
            _data_table(doc,
                [['Design Warning', 'Limit', 'Actual Value', 'Pass', 'Element']],
                rows,
                col_widths=[9.4, 2.4, 2.4, 1.2, 3.2]
            )
        else:
            p = doc.add_paragraph()
            p.paragraph_format.space_before = Pt(1)
            p.paragraph_format.space_after  = Pt(2)
            p.paragraph_format.keep_with_next = True
            _run(p, 'no design warnings',
                 italic=True, size=9.0, color=BRAND_COLOR)

        _heading(doc, 'System Saturation Indices (PHREEQC)', keep_with_next=True)

        # Prefer the PHREEQC SI data attached during physics projection.
        # Fall back to the legacy heuristic if not available.
        conc_si = ro_results.get('concentrate_si')
        conc_ph = ro_results.get('concentrate_ph')
        feed_si = ro_results.get('feed_si', {})

        if conc_si:

            SI_LIMITS = {
                'Calcite':   {'mod': 0.0,  'high': 0.5, 'crit': 1.0,  'formula': 'CaCO3',        'rec_mod': 'Acid dosing or antiscalant recommended.', 'rec_high': 'Antiscalant dosing required.', 'rec_crit': 'Critical: reduce recovery or use strong acid/antiscalant.'},
                'Aragonite': {'mod': 0.0,  'high': 0.5, 'crit': 1.0,  'formula': 'CaCO3 (orth.)', 'rec_mod': 'Carbonate scaling risk.', 'rec_high': 'Antiscalant dosing required.', 'rec_crit': 'Critical: carbonate scaling very likely.'},
                'Dolomite':  {'mod': 0.0,  'high': 1.0, 'crit': 2.0,  'formula': 'CaMg(CO3)2',   'rec_mod': 'Monitor dolomite saturation.', 'rec_high': 'Antiscalant recommended.', 'rec_crit': 'Severe dolomite scaling risk.'},
                'Gypsum':    {'mod': 0.0,  'high': 0.3, 'crit': 0.5,  'formula': 'CaSO4.2H2O',   'rec_mod': 'Antiscalant recommended.', 'rec_high': 'Antiscalant required; reduce recovery if possible.', 'rec_crit': 'Critical: Gypsum scale likely even with antiscalant.'},
                'Anhydrite': {'mod': 0.0,  'high': 0.3, 'crit': 0.5,  'formula': 'CaSO4',         'rec_mod': 'Antiscalant recommended.', 'rec_high': 'Antiscalant required.', 'rec_crit': 'Critical: reduce recovery.'},
                'Barite':    {'mod': -0.2, 'high': 0.0, 'crit': 0.3,  'formula': 'BaSO4',         'rec_mod': 'Specialized antiscalant needed.', 'rec_high': 'Antiscalant required - Barite is very insoluble.', 'rec_crit': 'Critical: Barite scale almost certain without inhibitor.'},
                'Celestite': {'mod': 0.0,  'high': 0.2, 'crit': 0.4,  'formula': 'SrSO4',         'rec_mod': 'Specialized antiscalant recommended.', 'rec_high': 'Antiscalant required.', 'rec_crit': 'Critical: Celestite scaling likely.'},
                'Fluorite':  {'mod': 0.0,  'high': 0.5, 'crit': 0.5,  'formula': 'CaF2',          'rec_mod': 'Monitor fluoride-calcium balance.', 'rec_high': 'Antiscalant required.', 'rec_crit': 'Critical: Fluorite scaling risk.'},
                'SiO2(a)':   {'mod': -0.1, 'high': 0.0, 'crit': 0.2,  'formula': 'SiO2 (am.)',    'rec_mod': 'pH adjust. or silica antiscalant.', 'rec_high': 'Silica antiscalant required.', 'rec_crit': 'Critical: Silica fouling very likely; reduce recovery.'},
            }

            RISK_COLORS = {
                'NONE':     (None, 'No action required.'),
                'LOW':      ('70CF9F', 'Monitor. No immediate action required.'),
                'MODERATE': ('F59E0B', None),
                'HIGH':     ('F97316', None),
                'CRITICAL': ('EF4444', None),
            }

            si_rows = []
            for mineral, si_val in conc_si.items():
                lim = SI_LIMITS.get(mineral)
                if not lim:
                    continue
                risk = 'NONE'
                rec  = 'No action required.'
                if si_val > lim['crit']:
                    risk = 'CRITICAL'; rec = lim['rec_crit']
                elif si_val > lim['high']:
                    risk = 'HIGH';     rec = lim['rec_high']
                elif si_val > lim['mod']:
                    risk = 'MODERATE'; rec = lim['rec_mod']
                elif si_val > lim['mod'] - 0.2:
                    risk = 'LOW';      rec = 'Monitor. No immediate action required.'

                f_si_val = feed_si.get(mineral)

                if si_val <= -99:
                    risk = 'NONE'
                    rec = 'Constituent ions not present.'
                    si_str = '—'
                else:
                    si_str = f'{si_val:+.3f}'

                if f_si_val is not None and f_si_val > -99:
                    f_si_str = f'{f_si_val:+.3f}'
                else:
                    f_si_str = '—'

                si_rows.append([mineral, lim['formula'], f_si_str, si_str, risk, rec])
            if conc_ph is not None:
                # Add Feed pH if available
                feed_ph_val = ro_results.get('feed', {}).get('ph') if 'feed' in ro_results else '—'
                si_rows.append(['pH', 'Equilibrium H+', f"{feed_ph_val:.2f}" if isinstance(feed_ph_val, float) else str(feed_ph_val), f'{conc_ph:.2f}', 'COMPUTED', 'Dynamically computed from feed HCO3.'])

            _data_table(doc,
                [['Mineral', 'Formula', 'Feed SI', 'Conc. SI', 'Risk', 'Recommendation']],
                si_rows,
                col_widths=[2.2, 2.6, 1.8, 1.8, 2.2, 8.2]
            )
        else:
            # Legacy fallback
            from system_engine import _compute_nf_concentrate_scaling
            sm = ro_results.get('summary', {})
            conc_ions = sm.get('conc_ions', {})
            # FIX: LSI at the concentrate pH (after acid dosing); was a 7.0 default
            feed_ph = sm.get('conc_ph') or sm.get('feed_ph') or ro_results.get('feed_ph', 7.0)
            temp_c = 25.0
            try:
                if 'feed' in ro_results and 'temperature' in ro_results['feed']:
                    temp_c = float(ro_results['feed']['temperature'])
            except Exception:
                pass
            sol_rows = []
            try:
                scaling = _compute_nf_concentrate_scaling(conc_ions, feed_ph, temp_c)
                # FIX 23 Nov 2026: the value is shown with each warning (pH / acid effect visible)
                v = lambda k, f: scaling.get(k, {}).get(f)
                if scaling.get('CaCO3_calcite', {}).get('antiscalant_required'):
                    sol_rows.append([f"Calcite saturation exceeded (LSI {v('CaCO3_calcite', 'LSI'):+.2f} at concentrate pH {feed_ph:.2f}) - Risk of carbonate scaling.", 'Acid dosing or anti-scalant required.'])
                if scaling.get('CaSO4_gypsum', {}).get('antiscalant_required'):
                    sol_rows.append([f"Gypsum saturation exceeded (SI {v('CaSO4_gypsum', 'SI'):+.2f}) - Risk of calcium sulfate scaling.", 'Verify anti-scalant efficacy.'])
                if scaling.get('BaSO4_barite', {}).get('antiscalant_required'):
                    sol_rows.append([f"Barite saturation exceeded (SI {v('BaSO4_barite', 'SI'):+.2f}) - High risk of barium sulfate scaling.", 'Specialized anti-scalant required.'])
                if scaling.get('SrSO4_celestite', {}).get('antiscalant_required'):
                    sol_rows.append([f"Celestite saturation exceeded (SI {v('SrSO4_celestite', 'SI'):+.2f}) - Risk of strontium scaling.", 'Use specialized anti-scalant.'])
                if scaling.get('CaF2_fluorite', {}).get('antiscalant_required'):
                    sol_rows.append([f"Fluorite saturation exceeded (SI {v('CaF2_fluorite', 'SI'):+.2f}) - Risk of calcium fluoride scaling.", 'Use specialized anti-scalant.'])
                if scaling.get('SiO2', {}).get('antiscalant_required'):
                    sol_rows.append([f"Amorphous Silica saturation {v('SiO2', 'sat_pct'):.0f} % (> 80 %) - Risk of silica polymerization.", 'Consider pH adjustment or silica-specific anti-scalant.'])
            except Exception:
                pass
            if not sol_rows:
                sol_rows.append(['No critical solubility limits exceeded for major scalants.', 'General anti-scalant recommended as best practice.'])
            _data_table(doc, [['Warning', 'Recommended Solution']], sol_rows, col_widths=[10.0, 8.8])

        _spacer(doc, 3)

        _heading(doc, 'RO Chemical Adjustments (Pass 1 Feed vs Concentrate)')
        sm = ro_results.get('summary', {})
        feed_ions = ro_results.get('feed_ions', {})
        conc_ions = sm.get('conc_ions', {})
        feed_ionic = sum(v for k, v in feed_ions.items() if k not in ('SiO2', 'B', 'CO2')) if feed_ions else max(0.0, sm.get('feed_tds', 0) - feed_ions.get('SiO2', 0))
        conc_ionic = sum(v for k, v in conc_ions.items() if k not in ('SiO2', 'B', 'CO2')) if conc_ions else max(0.0, sm.get('conc_tds', 0) - conc_ions.get('SiO2', 0))

        # % saturation from the Genesys scaling analysis (21 Nov change set, step 3b)
        _sa = ro_results.get('scaling_analysis') or {}
        _up = _sa.get('untreated_pct') or {}
        def _sat(sp, where):
            val = (_up.get(where) or {}).get(sp)
            return f"{val:.1f}" if isinstance(val, (int, float)) else '—'

        _data_table(doc,
            [['Parameter', 'Pass 1 Feed', 'RO 1st Pass Conc.']],
            [
                ['pH',                          f"{sm.get('feed_ph', ro_results.get('feed_ph', 7.0)):.2f}",
                                                f"{sm['conc_ph']:.2f}" if sm.get('conc_ph') is not None else '—'],
                ['Free CO₂ (mg/L)',             f"{sm['feed_co2_mg_l']:.1f}" if sm.get('feed_co2_mg_l') is not None else '—',
                                                f"{sm['feed_co2_mg_l']:.1f}" if sm.get('feed_co2_mg_l') is not None else '—'],
                ['TDS* (mg/L)',                 f"{sm.get('feed_tds', 0):.1f}", f"{sm.get('conc_tds', 0):.0f}"],
                ['Conductivity (µS/cm)',        f"{feed_ionic*2.02:.0f}", f"{conc_ionic*2.02:.0f}"],
                ['CaSO₄ (% saturation)',        _sat('CaSO4', 'feed'), _sat('CaSO4', 'concentrate')],
                ['BaSO₄ (% saturation)',        _sat('BaSO4', 'feed'), _sat('BaSO4', 'concentrate')],
                ['SrSO₄ (% saturation)',        _sat('SrSO4', 'feed'), _sat('SrSO4', 'concentrate')],
                ['SiO₂ (% saturation)',         _sat('SiO2', 'feed'),  _sat('SiO2', 'concentrate')],
            ],
            col_widths=[8.8, 4.8, 5.0]
        )

        # Antiscalant summary
        _sel = _sa.get('selected')
        if _sel:
            _spacer(doc, 3)
            _prod_label = _report_antiscalant_name(_sel.get('product'))
            _rec_label = _report_antiscalant_name((_sa.get('recommendation') or {}).get('product', '—'))
            _heading(doc, f"Antiscalant – {_prod_label}")
            _d = _sel['dose']
            _tp = _sel['treated_pct']['concentrate']
            _data_table(doc, [['Item', 'Value']], [
                ['Recommended product', _rec_label],
                ['Feed dose (scale + iron)', f"{_d['total_feed_dose_mg_l']:.2f} mg/L ({_d['scale_dose_mg_l']:.2f} + {_d['iron_dose_mg_l']:.2f})"],
                ['Level in concentrate', f"{_d['concentrate_level_mg_l']:.2f} mg/L"],
                ['Consumption', f"{_d['kg_per_day']:.2f} kg/day"],
                ['Highest treated % of max', f"{_d['limiting_species']} {_d['max_treated_pct']:.1f} %"],
            ] + [[f"{k} (% of max, treated)", f"{val:.1f}"] for k, val in _tp.items() if val > 0],
            col_widths=[9.6, 9.0])

    # ── Page 6: Economics ────────────────────────────────────────────────────

    def _page_economics(self, doc, economics):
        """Generate CAPEX, OPEX, and lifecycle economic metrics summary tables."""
        _heading(doc, 'Economic Analysis Summary', size=13)

        capex   = economics.get('capex', {})
        opex    = economics.get('opex', {})
        metrics = economics.get('metrics', {})

        # CAPEX table
        _heading(doc, 'Capital Expenditure (CAPEX)')
        capex_rows = [
            ['RO Membrane Elements',           f"₹ {capex.get('membranes_inr', 0):,.0f}"],
            ['Pressure Vessels',               f"₹ {capex.get('vessels_inr', 0):,.0f}"],
            ['High Pressure Pump',             f"₹ {capex.get('hp_pump_inr', 0):,.0f}"],
            ['Booster Pumps',                  f"₹ {capex.get('booster_pump_inr', 0):,.0f}"],
        ]
        if capex.get('uf_modules_inr', 0) > 0:
            capex_rows.append(['UF Membrane Modules',  f"₹ {capex.get('uf_modules_inr', 0):,.0f}  ({capex.get('uf_modules_count', 0)} modules)"])
            capex_rows.append(['UF Feed & Backwash Pumps', f"₹ {capex.get('uf_pumps_inr', 0):,.0f}"])
        capex_rows += [
            ['Equipment Subtotal',             f"₹ {capex.get('equip_subtotal_inr', 0):,.0f}"],
            ['Installation & Commissioning',   f"₹ {capex.get('ic_inr', 0):,.0f}"],
            ['Contingency',                    f"₹ {capex.get('contingency_inr', 0):,.0f}"],
            ['TOTAL CAPEX',                    f"₹ {capex.get('total_capex_inr', 0):,.0f}"],
        ]
        _data_table(doc,
            [['Item', 'Cost (INR)']],
            capex_rows,
            col_widths=[12.0, 6.8]
        )
        _spacer(doc, 3)

        # OPEX table
        _heading(doc, 'Annual Operating Expenditure (OPEX)')
        opex_rows = [
            ['Annual Operating Hours',       f"{opex.get('annual_hours', 0):,.0f} hrs"],
            ['Electricity / Energy Cost',    f"₹ {opex.get('energy_cost_pa_inr', 0):,.0f}"],
        ]
        has_ro_repl = opex.get('membrane_repl_pa_inr', 0) > 0
        has_uf_repl = opex.get('uf_mem_repl_pa_inr', 0) > 0
        if has_ro_repl:
            opex_rows.append(['RO Membrane Replacement', f"₹ {opex.get('membrane_repl_pa_inr', 0):,.0f}"])
        if has_uf_repl:
            opex_rows.append(['UF Membrane Replacement', f"₹ {opex.get('uf_mem_repl_pa_inr', 0):,.0f}"])
        if not has_ro_repl and not has_uf_repl and opex.get('membranes_repl_pa_inr', 0) > 0:
            opex_rows.append(['Membrane Replacement', f"₹ {opex.get('membranes_repl_pa_inr', 0):,.0f}"])
        if opex.get('antiscalant_cost_pa_inr', 0) > 0:
            opex_rows.append(['Antiscalant Chemical Dosing', f"₹ {opex.get('antiscalant_cost_pa_inr', 0):,.0f}"])
        if opex.get('uf_ceb_chemicals_pa_inr', 0) > 0:
            opex_rows.append(['UF CEB Chemicals (Citric Acid + NaOCl)', f"₹ {opex.get('uf_ceb_chemicals_pa_inr', 0):,.0f}"])
        if opex.get('chemical_cost_pa_inr', 0) > 0:
            opex_rows.append(['pH Adjustment Chemicals (acid / caustic)', f"₹ {opex.get('chemical_cost_pa_inr', 0):,.0f}"])
        opex_rows.append(['TOTAL OPEX', f"₹ {opex.get('total_opex_pa_inr', 0):,.0f}"])
        _data_table(doc,
            [['Item', 'Cost (INR/year)']],
            opex_rows,
            col_widths=[12.0, 6.8]
        )
        _spacer(doc, 3)

        # Financial metrics
        _heading(doc, 'Financial Indicators & Levelised Cost')
        _data_table(doc,
            [['Metric', 'Value']],
            [
                ['Capital Recovery Factor (CRF)',          f"{metrics.get('crf', 0):.4f}"],
                ['Annualised CAPEX',                       f"₹ {metrics.get('annualised_capex_inr', 0):,.0f} / year"],
                ['Total Annual Cost (CAPEX + OPEX)',        f"₹ {metrics.get('total_annual_cost_inr', 0):,.0f} / year"],
                ['Annual Water Production',                f"{metrics.get('annual_production_kl', 0):,.0f} KL / year"],
                ['Levelised Cost of Water (LCOW)',         f"₹ {metrics.get('cost_per_kl_inr', 0):.2f} / KL"],
            ],
            col_widths=[12.0, 6.8]
        )
        _spacer(doc, 4)

        # Economics charts side by side
        _heading(doc, 'CAPEX Breakdown & Annual OPEX')
        buf_pie = _chart_capex_pie(capex)
        buf_opex_bar = _chart_opex_bar(opex)
        _insert_two_charts(doc, buf_pie, buf_opex_bar, width_in=3.4)

    # ── Physics-Based Multi-Year Projection ────────────────────────────────────

    def _chart_npf_nsp_trend(self, snapshots, figsize=(5.0, 2.15)):
        """NPF and NSP trend over years."""
        years = [s['year'] for s in snapshots]
        npfs  = [s.get('npf', 1.0) for s in snapshots]
        nsps  = [s.get('nsp', 1.0) for s in snapshots]
        fig, ax1 = plt.subplots(figsize=figsize)
        ax2 = ax1.twinx()
        l1, = ax1.plot(years, npfs, marker='o', color=CHART_BRAND, linewidth=2, markersize=5, label='NPF')
        l2, = ax2.plot(years, nsps, marker='s', color=CHART_ORANGE, linewidth=2, markersize=5, linestyle='--', label='NSP')
        ax1.axhline(0.85, color='red', linestyle=':', linewidth=0.8, alpha=0.6)
        ax1.set_title('Normalised Performance Factors (ASTM D4516-19a)')
        ax1.set_xlabel('Year'); ax1.set_ylabel('NPF (Permeability)', color=CHART_BRAND)
        ax2.set_ylabel('NSP (Salt Passage)', color=CHART_ORANGE)
        ax1.set_ylim(bottom=min(0.5, min(npfs)*0.9), top=1.05)
        ax2.set_ylim(bottom=0.5, top=max(1.1, max(nsps)*1.1))
        ax1.set_xticks(years)
        ax1.legend(handles=[l1, l2], fontsize=7, loc='lower left')
        ax1.spines['top'].set_visible(False)
        fig.tight_layout()
        return _chart_bytes(fig)

    def _chart_pressure_sec_trend(self, snapshots, figsize=(5.0, 2.15)):
        """Feed pressure and SEC over years."""
        years = [s['year'] for s in snapshots]
        pfeed = [s.get('feed_pressure_bar', 0) for s in snapshots]
        sec   = [s.get('sec_kwh_m3', 0) for s in snapshots]
        fig, ax1 = plt.subplots(figsize=figsize)
        ax2 = ax1.twinx()
        l1, = ax1.plot(years, pfeed, marker='o', color=CHART_BRAND, linewidth=2, markersize=5, label='Feed Pressure (bar)')
        l2, = ax2.plot(years, sec, marker='s', color=CHART_ORANGE, linewidth=2, markersize=5, linestyle='--', label='SEC (kWh/m³)')
        ax1.set_title('Feed Pressure & Specific Energy vs Year')
        ax1.set_xlabel('Year'); ax1.set_ylabel('Feed Pressure (bar)', color=CHART_BRAND)
        ax2.set_ylabel('SEC (kWh/m³)', color=CHART_ORANGE)
        ax1.set_xticks(years)
        ax1.legend(handles=[l1, l2], fontsize=7, loc='upper left')
        ax1.spines['top'].set_visible(False)
        fig.tight_layout()
        return _chart_bytes(fig)

    def _page_physics_projection(self, doc, physics: dict, proj_name: str,
                                  selected_year: int = 0):
        """Generate the Physics-Based Multi-Year Performance Projection section."""
        _heading(doc, 'Year-Wise Performance', size=13)

        snapshots = physics.get('annual_snapshots', [])
        if not snapshots:
            _run(doc.add_paragraph(), 'No physics projection data available.', size=9)
            return

        # ── Selected-year highlighted summary ────────────────────────────────
        sel = next((s for s in snapshots if s['year'] == selected_year), snapshots[-1])
        base = snapshots[0]

        _heading(doc, f'Year {selected_year} Performance Summary (vs Year 0 Baseline)', size=11)
        _data_table(doc,
            [['Parameter', 'Year 0 (Baseline)', f'Year {selected_year}', 'Change']],
            [
                ['Feed Pressure',
                 f"{base.get('feed_pressure_bar', 0):.2f} bar",
                 f"{sel.get('feed_pressure_bar', 0):.2f} bar",
                 f"{sel.get('feed_pressure_bar', 0) - base.get('feed_pressure_bar', 0):+.2f} bar"],
                ['Permeate Flow',
                 f"{base.get('perm_flow', 0):.2f} m³/h",
                 f"{sel.get('perm_flow', 0):.2f} m³/h",
                 f"{sel.get('perm_flow', 0) - base.get('perm_flow', 0):+.2f} m³/h"],
                ['Recovery',
                 f"{base.get('recovery', 0)*100:.1f}%",
                 f"{sel.get('recovery', 0)*100:.1f}%",
                 f"{(sel.get('recovery', 0) - base.get('recovery', 0))*100:+.1f}%"],
                ['Permeate TDS',
                 f"{base.get('perm_tds', 0):.1f} mg/L",
                 f"{sel.get('perm_tds', 0):.1f} mg/L",
                 f"{sel.get('perm_tds', 0) - base.get('perm_tds', 0):+.1f} mg/L"],
                ['SEC',
                 f"{base.get('sec_kwh_m3', 0):.3f} kWh/m³",
                 f"{sel.get('sec_kwh_m3', 0):.3f} kWh/m³",
                 f"{sel.get('sec_kwh_m3', 0) - base.get('sec_kwh_m3', 0):+.3f} kWh/m³"],
                ['NPF (Norm. Permeate Flow)',
                 f"{base.get('npf', 1.0):.3f}",
                 f"{sel.get('npf', 1.0):.3f}",
                 f"{sel.get('npf', 1.0) - 1.0:+.3f}"],
                ['NSP (Norm. Salt Passage)',
                 f"{base.get('nsp', 1.0):.3f}",
                 f"{sel.get('nsp', 1.0):.3f}",
                 f"{sel.get('nsp', 1.0) - 1.0:+.3f}"],
                ['FRI (Fouling Resistance Index)',
                 '0.000',
                 f"{sel.get('fri', 0):.4f}",
                 f"{sel.get('fri', 0):+.4f}"],
                ['B Relative (Salt Perm. Degradation)',
                 '1.000',
                 f"{sel.get('b_irr', 1.0):.4f}",
                 f"{sel.get('b_irr', 1.0) - 1.0:+.4f}"],
            ],
            col_widths=[7.4, 3.8, 3.8, 3.8]
        )
        _spacer(doc, 3)

        # ── Year-by-year performance table ────────────────────────────────────
        _heading(doc, 'Year-by-Year Performance Table', size=10.5)
        table_rows = []
        for s in snapshots:
            cip_flag = 'YES' if s.get('cip_triggered') else ''
            repl_flag = 'YES' if s.get('replacement_triggered') else ''
            table_rows.append([
                str(s['year']),
                f"{s.get('perm_flow', 0):.2f}",
                f"{s.get('recovery', 0)*100:.1f}",
                f"{s.get('feed_pressure_bar', 0):.2f}",
                f"{s.get('perm_tds', 0):.1f}",
                f"{s.get('sec_kwh_m3', 0):.3f}",
                f"{s.get('npf', 1.0):.3f}",
                f"{s.get('nsp', 1.0):.3f}",
                f"{s.get('fri', 0):.4f}",
                cip_flag,
                repl_flag,
            ])
        _data_table(doc,
            [['Year', 'Qp\n(m³/h)', 'Rec.\n(%)', 'P_feed\n(bar)', 'TDS\n(mg/L)',
              'SEC\n(kWh/m³)', 'NPF', 'NSP', 'FRI', 'CIP', 'Repl.']],
            table_rows,
            col_widths=[1.1, 2.0, 1.5, 2.0, 2.0, 2.4, 1.6, 1.6, 1.8, 1.4, 1.4]
        )
        _spacer(doc, 3)

        # ── Charts ────────────────────────────────────────────────────────────
        _heading(doc, 'Performance Trend Charts', size=10.5)
        buf_npf = self._chart_npf_nsp_trend(snapshots)
        buf_prs = self._chart_pressure_sec_trend(snapshots)
        _insert_two_charts(doc, buf_npf, buf_prs, width_in=3.4)
        _spacer(doc, 2)

    def _page_aging_summary(self, doc, aging: dict, proj_name: str):
        """Generate membrane aging summary table including end of life and degradation mechanisms."""
        _heading(doc, 'Membrane Aging Summary', size=16)
        _spacer(doc, 6)

        profile = aging.get('aging_profile', [])
        final_state = profile[-1] if profile else {}

        _data_table(doc,
            [['Parameter', 'Value']],
            [
                ['End of Life (Month)', f"Month {aging.get('end_of_life_month', 'N/A')}"],
                ['Dominant Degradation Mechanism', str(aging.get('dominant_mechanism', 'N/A')).replace('_', ' ').title()],
                ['Final Normalized Permeate Flow (NPF)', f"{final_state.get('npf', 0):.3f}"],
                ['Final Feed Pressure', f"{final_state.get('p_feed_bar', 0):.1f} bar"],
                ['Status', str(aging.get('status', 'N/A')).title()],
            ],
            col_widths=[7.5, 7.0]
        )
        _spacer(doc, 8)

    # ── Footnote ─────────────────────────────────────────────────────────────

    def _footnote(self, doc):
        """Add standard TDS and conductivity calculation footnotes to document."""
        p = doc.add_paragraph()
        p.paragraph_format.space_before = Pt(2)
        p.paragraph_format.space_after = Pt(2)
        _run(p, 'Footnotes: ', bold=True, size=7.5)
        _run(p, '*TDS includes dissolved ionic salts and neutral SiO₂ (excludes B and CO₂). Conductivity is calculated from ionic salts only. ',
             italic=True, size=7.5)

    # ══════════════════════════════════════════════════════════════════════════
    # Public entry point
    # ══════════════════════════════════════════════════════════════════════════

    def generate_calculation_report(self, system_results: dict,
                                    output_path: str = 'Calculation_Report.docx') -> str:
        """Generate comprehensive Word calculation report from system simulation results."""
        doc   = self._setup_doc()
        sr    = system_results
        train = sr.get('technology_train', '1P-RO')
        pd    = sr.get('project_details') or {}
        proj  = _pd_get(pd, 'name', 'project_name', 'projectName') or sr.get('project_name') or 'PACE Report'
        fw    = sr.get('feed_water_used', {})

        ro_results   = sr.get('ro_results')
        pass1_res    = sr.get('pass1_results')
        pass2_res    = sr.get('pass2_results')
        ro_main      = pass1_res if pass1_res else ro_results
        mem1         = sr.get('ro_membrane', '—')
        mem2         = sr.get('pass2_membrane', mem1)

        # Ions actually fed to pass 1 (treated + recycle) - one basis for every table
        pass_feed_ions = _pass_feed_ions(sr)

        # ── Page 1 ────────────────────────────────────────────────────────────
        if sr.get('uf_results') and 'UF' in train:
            self._page_uf_overview(doc, sr)

        self._page_system_overview(doc, sr)

        # ── Page 2: Stage + Element tables ───────────────────────────────────
        if ro_main:
            self._page_flow_tables(doc, ro_main, mem1, pass_label='Pass 1', sr=sr)

        if pass2_res:
            self._page_flow_tables(doc, pass2_res, mem2, pass_label='Pass 2', sr=sr)

        # ── Page 3: Ion analysis ──────────────────────────────────────────────
        if ro_main:
            self._page_ion_analysis(doc, ro_main, fw, feed_ions=pass_feed_ions)

        # ── Chemical dosing & degasser (only when configured) ───────────────
        self._page_chemicals_degasser(doc, sr)

        # ── Page 5: Warnings ──────────────────────────────────────────────────
        # Inject PHREEQC SI data into ro_main so _page_warnings can display it.
        # These keys are attached by the physics endpoint; missing on plain calculate-system calls.
        if ro_main is not None:
            ro_main['concentrate_si'] = sr.get('concentrate_si')
            ro_main['concentrate_ph'] = sr.get('concentrate_ph')
            ro_main['feed_si'] = sr.get('feed_si')
            ro_main['scaling_analysis'] = sr.get('scaling_analysis')
            ro_main['feed_ions'] = pass_feed_ions        # FIX 23 Nov: conductivity on the pass-feed ions
        self._page_warnings(doc, ro_main or {}, pass2_res)

        # ── Economics (optional, enabled via report UI checkbox) ─────────────
        economics = sr.get('economics')
        if economics and sr.get('include_economics', False):
            self._page_economics(doc, economics)

        # ── Page 7: Membrane Aging ───────────────────────────────────────────
        aging_res = sr.get('aging_results')
        if aging_res:
            self._page_aging_summary(doc, aging_res, proj)

        # ── Page 8: Physics-Based Multi-Year Performance Projection ──────────
        physics_res = sr.get('physics_results')
        if physics_res:
            selected_yr = sr.get('physics_selected_year', 0)
            self._page_physics_projection(doc, physics_res, proj, selected_year=selected_yr)

        # Footer
        _add_footer(doc, proj, _fmt_date(_pd_get(pd, 'run_date', 'runDate')) or self.today)

        doc.save(output_path)
        plt.close('all')
        return output_path
