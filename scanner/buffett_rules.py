"""Reglas «Buffett de verdad» v2 — UNA sola fuente para el escáner (app) y para la prueba histórica.

Lo que ves en la app sale exactamente de este código, el mismo que se prueba con datos de 2014 a hoy.

Reglas fijadas el 29-nov-2026 (v2), antes de ver sus resultados históricos:

NEGOCIO MARAVILLOSO
- No financiera (bancos, aseguradoras y REIT se valoran de otra forma).
- ROIC: mediana >= 15% en los últimos 3-4 años y ningún año < 10%.
- FCF positivo todos los años (mínimo 3).
- Margen operativo estable (oscila <= 10 pp) y >= 15%; o >= 3% si el ROIC mediano es >= 20%
  (negocios de alta rotación tipo Costco o Walmart).
- Deuda neta / EBITDA <= 2.
- Ventas creciendo >= 3% anual compuesto.
- Nota de calidad del escáner >= 80.

PRECIO RAZONABLE (cualquiera de las tres)
- Al menos un 10% por debajo del valor del DCF conservador (margen de seguridad).
- P/FCF <= 22 si las ventas crecen >= 5% anual.
- P/FCF <= 15 si crecen menos.

TESIS (solo para mantener o vender)
- Criterios de fallo por año: ROIC < 10%, FCF <= 0, margen hundido (< 10%, o < 60% de su margen
  habitual si es un negocio de margen bajo), deuda > 3x EBITDA (último año).
- VENDER si el MISMO criterio falla 2 años seguidos, o si coinciden 2 fallos a la vez
  (contando «ventas cayendo» como agravante).
- REVISAR si hay un único fallo aislado (aviso, no venta).
"""

from __future__ import annotations

import statistics
from typing import Any, Dict, List, Optional

RULES_VERSION = "buffett-v2"

RULES: Dict[str, Any] = {
    "roic_median_min_pct": 15.0,
    "roic_floor_pct": 10.0,
    "min_years": 3,
    "op_margin_min_pct": 15.0,
    "op_margin_min_high_roic_pct": 3.0,
    "high_roic_pct": 20.0,
    "margin_spread_max_pp": 10.0,
    "net_debt_ebitda_max": 2.0,
    "rev_cagr_min_pct": 3.0,
    "quality_min": 80,
    "margin_of_safety_pct": 10.0,
    "p_fcf_max_growth": 22.0,
    "p_fcf_growth_min_pct": 5.0,
    "p_fcf_max_slow": 15.0,
    "sell_roic_below_pct": 10.0,
    "sell_margin_below_pct": 10.0,
    "sell_margin_rel_floor": 0.6,
    "sell_net_debt_ebitda_above": 3.0,
}

LABEL_BUY = "COMPRAR"
LABEL_WISH = "LISTA_DESEOS"
THESIS_OK = "OK"
THESIS_REVIEW = "REVISAR"
THESIS_SELL = "VENDER"


def _clean(xs: Optional[List[Any]]) -> List[float]:
    out: List[float] = []
    for x in xs or []:
        try:
            if x is not None:
                v = float(x)
                if v == v:  # no NaN
                    out.append(v)
        except (TypeError, ValueError):
            continue
    return out


def _year_fails(roics: List[float], fcfs: List[float], margins: List[float], idx: int, margin_floor: float) -> List[str]:
    fails: List[str] = []
    if idx < len(roics) and roics[idx] < RULES["sell_roic_below_pct"]:
        fails.append("roic")
    if idx < len(fcfs) and fcfs[idx] <= 0:
        fails.append("fcf")
    if idx < len(margins) and margins[idx] < margin_floor:
        fails.append("margen")
    return fails


FAIL_TEXT = {
    "roic": "ROIC por debajo del 10%",
    "fcf": "flujo de caja libre negativo",
    "margen": "margen operativo hundido",
    "deuda": "deuda por encima de 3x EBITDA",
    "ventas": "ventas cayendo",
}


def evaluate(f: Dict[str, Any]) -> Dict[str, Any]:
    """Evalúa una empresa.

    Campos esperados en f (los que falten cuentan como «sin dato» y nunca aprueban):
    sector_profile, roic_years, fcf_years_values, op_margin_years (más reciente primero), rev_cagr_pct,
    rev_yoy_pct, net_debt_ebitda, ebitda_negative, quality_score, passes_quality, price,
    discount_vs_base_pct, p_fcf, dcf_base.
    """
    R = RULES
    roics = _clean(f.get("roic_years"))
    fcfs = _clean(f.get("fcf_years_values"))
    margins = _clean(f.get("op_margin_years"))
    nde = f.get("net_debt_ebitda")
    rev_cagr = f.get("rev_cagr_pct")
    checks: List[Dict[str, Any]] = []

    def chk(key: str, ok: bool, text: str) -> bool:
        checks.append({"key": key, "ok": bool(ok), "text": text})
        return bool(ok)

    roic_med = statistics.median(roics) if roics else None
    margin_med = statistics.median(margins) if margins else None
    spread = (max(margins) - min(margins)) if len(margins) >= 2 else None

    ok_all = True
    ok_all &= chk("sector", f.get("sector_profile") != "financial", "No es banco, aseguradora ni REIT")
    ok_all &= chk(
        "roic",
        len(roics) >= R["min_years"] and roic_med is not None and roic_med >= R["roic_median_min_pct"]
        and min(roics) >= R["roic_floor_pct"],
        f"ROIC mediano ≥ {R['roic_median_min_pct']:g}% y ningún año < {R['roic_floor_pct']:g}%"
        + (f" (mediana {roic_med:.0f}%, peor {min(roics):.0f}%)" if roics else " (sin datos)"),
    )
    ok_all &= chk(
        "fcf",
        len(fcfs) >= R["min_years"] and all(v > 0 for v in fcfs),
        f"FCF positivo todos los años ({sum(1 for v in fcfs if v > 0)}/{len(fcfs)})",
    )
    latest_m = margins[0] if margins else None
    margin_ok = latest_m is not None and spread is not None and spread <= R["margin_spread_max_pp"] and (
        latest_m >= R["op_margin_min_pct"]
        or (roic_med is not None and roic_med >= R["high_roic_pct"] and latest_m >= R["op_margin_min_high_roic_pct"])
    )
    ok_all &= chk(
        "margen",
        margin_ok,
        "Margen estable (≤10 pp) y ≥15% (o ≥3% con ROIC ≥20%)"
        + (f" (último {latest_m:.1f}%, oscilación {spread:.1f} pp)" if latest_m is not None and spread is not None else " (sin datos)"),
    )
    ok_all &= chk(
        "deuda",
        not f.get("ebitda_negative") and (nde is None or nde <= R["net_debt_ebitda_max"]),
        f"Deuda neta ≤ {R['net_debt_ebitda_max']:g}x EBITDA" + (f" ({nde:.1f}x)" if nde is not None else " (caja neta)"),
    )
    ok_all &= chk(
        "ventas",
        rev_cagr is not None and rev_cagr >= R["rev_cagr_min_pct"],
        f"Ventas creciendo ≥ {R['rev_cagr_min_pct']:g}%/año" + (f" ({rev_cagr:+.1f}%)" if rev_cagr is not None else " (sin datos)"),
    )
    ok_all &= chk(
        "calidad",
        bool(f.get("passes_quality")) and (f.get("quality_score") or 0) >= R["quality_min"],
        f"Nota de calidad ≥ {R['quality_min']} ({f.get('quality_score') or 0})",
    )
    wonderful = bool(ok_all)

    # --- Precio razonable y precio al que pasaría a COMPRAR ---
    price = f.get("price")
    disc = f.get("discount_vs_base_pct")
    p_fcf = f.get("p_fcf")
    dcf_base = f.get("dcf_base")
    growth_ok = rev_cagr is not None and rev_cagr >= R["p_fcf_growth_min_pct"]
    p_fcf_cap = R["p_fcf_max_growth"] if growth_ok else R["p_fcf_max_slow"]
    fair_dcf = disc is not None and disc >= R["margin_of_safety_pct"]
    fair_pfcf = p_fcf is not None and 0 < p_fcf <= p_fcf_cap
    fair = bool(fair_dcf or fair_pfcf)
    buy_below = None
    cands = []
    if dcf_base:
        cands.append(dcf_base * (1.0 - R["margin_of_safety_pct"] / 100.0))
    if price and p_fcf and p_fcf > 0:
        cands.append(price / p_fcf * p_fcf_cap)
    if cands:
        buy_below = round(max(cands), 2)

    # --- Tesis: ¿mantener, revisar o vender? ---
    margin_floor = R["sell_margin_below_pct"]
    if margin_med is not None and margin_med < R["op_margin_min_pct"]:
        margin_floor = min(margin_floor, margin_med * R["sell_margin_rel_floor"])
    f0 = _year_fails(roics, fcfs, margins, 0, margin_floor)
    f1 = _year_fails(roics, fcfs, margins, 1, margin_floor)
    if nde is not None and nde > R["sell_net_debt_ebitda_above"]:
        f0.append("deuda")
    if f.get("ebitda_negative"):
        f0.append("margen") if "margen" not in f0 else None
    agrav = []
    rev_yoy = f.get("rev_yoy_pct")
    if rev_yoy is not None and rev_yoy < 0:
        agrav.append("ventas")
    repeated = [k for k in f0 if k in f1]
    if repeated or (len(f0) + (len(agrav) if f0 else 0)) >= 2:
        thesis = THESIS_SELL
        reasons = [FAIL_TEXT[k] + (" (2 años seguidos)" if k in repeated else "") for k in f0] + [FAIL_TEXT[k] for k in agrav if f0]
    elif f0:
        thesis = THESIS_REVIEW
        reasons = [FAIL_TEXT[k] + " (1 año: vigilar)" for k in f0]
    else:
        thesis = THESIS_OK
        reasons = []

    if wonderful and fair and thesis == THESIS_OK:
        label = LABEL_BUY
    elif wonderful:
        label = LABEL_WISH
    else:
        label = None

    return {
        "buffett_rules": RULES_VERSION,
        "buffett_wonderful": wonderful,
        "buffett_fair": fair,
        "buffett_label": label,
        "buffett_thesis": thesis,
        "buffett_thesis_reasons": reasons,
        "buffett_buy_below": buy_below,
        "buffett_checks": checks,
        "buffett_roic_median": round(roic_med, 1) if roic_med is not None else None,
    }


def rank_key(rec: Dict[str, Any]) -> tuple:
    """Orden de preferencia: mejor calidad primero, luego mayor descuento."""
    disc = rec.get("discount_vs_base_pct")
    return (-(rec.get("quality_score") or 0), -(disc if disc is not None else -99.0))
