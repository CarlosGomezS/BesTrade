"""Prueba histórica (backtest) del Radar Cocodrilo v11.5 — "¿habría funcionado en el pasado?".

Qué hace
--------
1. Descarga de la SEC (EDGAR CompanyFacts) las cuentas anuales oficiales 10-K de las empresas de EE. UU.
   del S&P 500 + S&P 400, con la FECHA EN QUE SE PUBLICÓ cada dato ("filed"). Así, en cada mes del pasado
   solo se usa lo que el mercado ya conocía ese día (sin mirar el futuro).
2. Descarga de Yahoo los precios mensuales (cierres ajustados por splits y por dividendos).
3. Cada fin de mes desde 2014 aplica EXACTAMENTE las mismas funciones del escáner
   (calidad, DCF anclado a ventas, estado y nivel de oportunidad) y monta carteras:
     - FUERTES: ENTRADA_YA + GANGA (máx. 10, mismo peso)
     - AMPLIA:  ENTRADA_YA + GANGA + MUY_BUENA (máx. 15)
     - TODAS:   cualquier OPORTUNIDAD (máx. 20)
   Si un mes no hay señales, ese dinero se queda en el S&P 500 (como harías en la vida real).
4. Compara contra el S&P 500 (SPY), el MSCI World (URTH) y contra el MISMO universo a partes iguales
   (esta última es la comparación justa: tiene el mismo sesgo de supervivencia que la estrategia).
5. Emite un veredicto: VALIDADA / PROMETEDORA / NO_VALIDADA, que la app y el escáner usan para
   decidir cuánto dinero recomendar por idea.

Limitaciones (se publican en el JSON para que nunca se oculten)
--------------------------------------------------------------
- Solo empresas de EE. UU. (la SEC no tiene las europeas).
- Universo = empresas que HOY están en los índices: faltan las que quebraron o salieron (sesgo de supervivencia).
  Por eso la referencia principal es el universo a partes iguales, no solo el S&P 500.
- No hay histórico de previsiones de analistas, ni noticias, ni IA: se prueba el motor cuantitativo.
- Precios mensuales (no intradía) y costes estimados del 0,2% por operación.

Ejecución: python scanner/backtest.py   (en GitHub Actions; necesita acceso a sec.gov y Yahoo)
"""

from __future__ import annotations

import bisect
import json
import math
import os
import statistics
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import pandas as pd

SCANNER_DIR = Path(__file__).resolve().parent
if str(SCANNER_DIR) not in sys.path:
    sys.path.insert(0, str(SCANNER_DIR))

import buffett_rules as br  # noqa: E402
import buffett_scanner as bs  # noqa: E402
import oracle_v10 as o10  # noqa: E402

BACKTEST_VERSION = "bt-1.1"
APP_STRATEGY = "buffett_v2_8"
# Prueba de robustez: ¿funciona el método sin las 4 empresas que más aportaron?
ROBUSTNESS_EXCLUDE = ("AAPL", "MSFT", "ORCL", "INTU")   # la estrategia que usa la app (su veredicto decide los avisos y tamaños)
ROOT = SCANNER_DIR.parent
OUT_BACKTEST_JSON = ROOT / "data" / "backtest.json"

BT_START = os.environ.get("BT_START", "2014-01")
BT_MAX_TICKERS = int(os.environ.get("BT_MAX_TICKERS", "950"))
BT_WORKERS = int(os.environ.get("BT_WORKERS", "4"))
BT_COST_PCT = float(os.environ.get("BT_COST_PCT", "0.2"))   # coste por operación (comisión + horquilla), en %
BT_MIN_MCAP_USD = float(os.environ.get("BT_MIN_MCAP_USD", "1000000000"))
SEC_MIN_INTERVAL_S = 0.13   # < 10 peticiones/segundo (límite oficial de la SEC)

STRONG = ("ENTRADA_YA", "GANGA")
BROAD = ("ENTRADA_YA", "GANGA", "MUY_BUENA")
ALL_OPP = ("ENTRADA_YA", "GANGA", "MUY_BUENA", "BUENA")


def _by_conviction(r: Dict[str, Any]) -> float:
    return -(r.get("conviction_score") or 0)


def _by_quality(r: Dict[str, Any]) -> Tuple[float, float]:
    return (-(r.get("quality_score") or 0), -(r.get("conviction_score") or 0))


# Estrategias evaluadas. Las 3 primeras son la app tal cual; las "variantes" se definieron ANTES de ver
# sus resultados (no se ajustan a posteriori) y solo cuentan si funcionan en las DOS mitades del periodo.
PORTFOLIOS: Dict[str, Dict[str, Any]] = {
    "fuertes": {"label": "ENTRAR YA + GANGA", "max_n": 10, "sort": _by_conviction,
                "filter": lambda r: r.get("opportunity_tier") in STRONG},
    "amplia": {"label": "ENTRAR YA + GANGA + MUY BUENA", "max_n": 15, "sort": _by_conviction,
               "filter": lambda r: r.get("opportunity_tier") in BROAD},
    "todas": {"label": "Todas las OPORTUNIDAD", "max_n": 20, "sort": _by_conviction,
              "filter": lambda r: r.get("opportunity_tier") in ALL_OPP},
    "v_fuertes_tendencia": {"label": "Variante: fuertes solo si el precio ya no cae (> media 10 meses)", "max_n": 10,
                            "sort": _by_conviction, "variant": True,
                            "filter": lambda r: r.get("opportunity_tier") in STRONG and r.get("trend_up")},
    "v_amplia_tendencia": {"label": "Variante: amplia solo si el precio ya no cae (> media 10 meses)", "max_n": 15,
                           "sort": _by_conviction, "variant": True,
                           "filter": lambda r: r.get("opportunity_tier") in BROAD and r.get("trend_up")},
    "v_calidad_precio_justo": {"label": "Variante: calidad ≥85 a precio razonable (P/FCF ≤ 25), sin exigir caída",
                               "max_n": 20, "sort": _by_quality, "variant": True,
                               "filter": lambda r: r.get("passes_quality") and (r.get("quality_score") or 0) >= 85
                               and r.get("p_fcf") is not None and 0 < r["p_fcf"] <= 25},
    "v_calidad_tendencia": {"label": "Variante: calidad ≥85, P/FCF ≤ 25 y tendencia alcista", "max_n": 20,
                            "sort": _by_quality, "variant": True,
                            "filter": lambda r: r.get("passes_quality") and (r.get("quality_score") or 0) >= 85
                            and r.get("p_fcf") is not None and 0 < r["p_fcf"] <= 25 and r.get("trend_up")},
}
HALF_SPLIT = "2020-01"

# =====================================================================================
# EXPERIMENTOS (29-nov-2026, fijados antes de ver resultados): otras estrategias conocidas,
# completas, sin las 4 de Buffett v2 (AAPL, MSFT, ORCL, INTU) y sin las 10 que más subieron en el periodo.
# =====================================================================================
LEVERAGE = 1.5
BORROW_RATE_PCT = 4.0   # interés anual del dinero prestado


def _mom_desc(r: Dict[str, Any]) -> float:
    return -(r.get("mom_12_1") if r.get("mom_12_1") is not None else -9.0)


def _vol_asc(r: Dict[str, Any]) -> float:
    return r.get("vol_12m") if r.get("vol_12m") is not None else 9.0


def _is_quality(r: Dict[str, Any]) -> bool:
    return bool(r.get("passes_quality")) and (r.get("quality_score") or 0) >= 80


EXPERIMENT_BASE: Dict[str, Dict[str, Any]] = {
    "x_mom20": {"label": "Momentum: las 20 que más subieron (12 meses)", "max_n": 20, "sort": _mom_desc,
                "pick": lambda r: r.get("mom_12_1") is not None},
    "x_mom10": {"label": "Momentum concentrado: las 10 que más subieron", "max_n": 10, "sort": _mom_desc,
                "pick": lambda r: r.get("mom_12_1") is not None},
    "x_cal_mom": {"label": "Calidad ≥80 + momentum (20)", "max_n": 20, "sort": _mom_desc,
                  "pick": lambda r: _is_quality(r) and r.get("mom_12_1") is not None},
    "x_baja_vol": {"label": "Baja volatilidad: las 30 más tranquilas", "max_n": 30, "sort": _vol_asc,
                   "pick": lambda r: r.get("vol_12m") is not None},
    "x_cal_baja_vol": {"label": "Calidad ≥80 + baja volatilidad (20)", "max_n": 20, "sort": _vol_asc,
                       "pick": lambda r: _is_quality(r) and r.get("vol_12m") is not None},
}
LEVERAGED_EXPERIMENTS = ("x_mom20", "x_cal_mom")


def top_performers(prices: "PriceBook", tickers: Iterable[str], months: List[pd.Period], n: int = 10) -> List[str]:
    """Las n empresas que más subieron en TODO el periodo (información del futuro: solo para quitarlas)."""
    out = []
    for t in tickers:
        if t not in prices.adj.columns:
            continue
        col = prices.adj[t].loc[[m for m in months if m in prices.adj.index]].dropna()
        if len(col) >= 24 and col.iloc[0] > 0:
            out.append((float(col.iloc[-1] / col.iloc[0]), t))
    out.sort(reverse=True)
    return [t for _, t in out[:n]]


def build_experiments(top10: List[str]) -> Dict[str, Dict[str, Any]]:
    excl_sets = {"": frozenset(), "_sin_top4": frozenset(ROBUSTNESS_EXCLUDE), "_sin_top10": frozenset(top10)}
    out: Dict[str, Dict[str, Any]] = {}
    for base_key, cfg in EXPERIMENT_BASE.items():
        for suf, ex in excl_sets.items():
            pick = cfg["pick"]
            out[base_key + suf] = {
                "label": cfg["label"] + {"": "", "_sin_top4": " · sin las 4", "_sin_top10": " · sin las 10 mejores"}[suf],
                "max_n": cfg["max_n"],
                "sort": cfg["sort"],
                "experiment": True,
                "exclusion": suf or "completa",
                "filter": (lambda r, _p=pick, _ex=ex: r["ticker"] not in _ex and _p(r)),
            }
    return out


def leverage_rets(rets: List[Optional[float]], lev: float = LEVERAGE, borrow_pct: float = BORROW_RATE_PCT) -> List[Optional[float]]:
    cost = (lev - 1.0) * borrow_pct / 100.0 / 12.0
    return [None if r is None else max(-1.0, lev * r - cost) for r in rets]

# =====================================================================================
# "BUFFETT DE VERDAD" — reglas fijadas ANTES de ver resultados (29-nov-2026). No se retocan a posteriori.
# =====================================================================================
BUFFETT_RULES = {
    "roic_min_each_year_pct": 15.0,      # ventaja duradera: ROIC >= 15% en cada uno de los últimos 3-4 años
    "min_roic_years": 3,
    "op_margin_min_pct": 15.0,
    "margin_spread_max_pp": 10.0,        # márgenes estables (no cíclica)
    "net_debt_ebitda_max": 2.0,
    "rev_cagr_min_pct": 3.0,
    "quality_min": 80,
    "fair_price_p_fcf_max": 22.0,        # precio razonable: bajo el DCF base O P/FCF <= 22 (sin exigir caída)
    "max_positions": 15,
    "sell_roic_below_pct": 10.0,         # tesis rota (única causa de venta)
    "sell_op_margin_below_pct": 10.0,
    "sell_net_debt_ebitda_above": 3.0,
    "rebuy_cooldown_months": 12,
}
BUFFETT_VALIDATION = {
    "excess_vs_universe_min_pp": 2.0,
    "excess_vs_sp500_min_pp": 1.0,
    "t_min": 2.0,
    "half_t_min": 1.0,
    "max_dd_worse_than_sp500_max_pp": 12.0,
    "min_buys": 40,
    "hit_rate_36m_min_pct": 52.0,
}


def buffett_flags(state: Dict[str, Any], rec: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Calcula si una empresa es 'negocio maravilloso', si está a 'precio razonable' y si su tesis está rota."""
    R = BUFFETT_RULES
    stm = state.get("stm") or {}
    roics = [x for x in (state.get("roic_years") or []) if x is not None]
    opm = state.get("operating_margin_pct")
    nde = stm.get("net_debt_ebitda")
    fcf_pos, fcf_tot = stm.get("fcf_years_pos") or 0, stm.get("fcf_years_total") or 0
    fcf_last = stm.get("fcf_latest")
    broken = (
        (roics and roics[0] < R["sell_roic_below_pct"])
        or (fcf_last is not None and fcf_last <= 0)
        or (opm is not None and opm < R["sell_op_margin_below_pct"])
        or (nde is not None and nde > R["sell_net_debt_ebitda_above"])
        or bool(stm.get("ebitda_negative"))
    )
    wonderful = (
        state.get("sector_profile") != "financial"
        and len(roics) >= R["min_roic_years"] and min(roics) >= R["roic_min_each_year_pct"]
        and fcf_tot >= 3 and fcf_pos == fcf_tot
        and opm is not None and opm >= R["op_margin_min_pct"]
        and state.get("margin_spread_pp") is not None and state["margin_spread_pp"] <= R["margin_spread_max_pp"]
        and (nde is None or nde <= R["net_debt_ebitda_max"])
        and not stm.get("ebitda_negative")
        and stm.get("rev_cagr_pct") is not None and stm["rev_cagr_pct"] >= R["rev_cagr_min_pct"]
        and rec is not None and rec.get("passes_quality") and (rec.get("quality_score") or 0) >= R["quality_min"]
    )
    fair = False
    if rec is not None:
        disc = rec.get("discount_vs_base_pct")
        pf = rec.get("p_fcf")
        fair = (disc is not None and disc >= 0) or (pf is not None and 0 < pf <= R["fair_price_p_fcf_max"])
    return {
        "wonderful": bool(wonderful),
        "fair": bool(fair),
        "broken": bool(broken),
        "quality": (rec or {}).get("quality_score") or 0,
        "disc": (rec or {}).get("discount_vs_base_pct"),
    }


def buffett_v2_flags(state: Dict[str, Any], rec: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Mismas reglas que la app (buffett_rules.evaluate) a partir de los datos point-in-time."""
    stm = state.get("stm") or {}
    dcf = (rec or {}).get("dcf") or {}
    facts = {
        "sector_profile": state.get("sector_profile"),
        "roic_years": state.get("roic_years") or stm.get("roic_years"),
        "fcf_years_values": stm.get("fcf_years_values"),
        "op_margin_years": stm.get("op_margin_years"),
        "rev_cagr_pct": stm.get("rev_cagr_pct"),
        "rev_yoy_pct": stm.get("rev_yoy_pct"),
        "net_debt_ebitda": stm.get("net_debt_ebitda"),
        "ebitda_negative": stm.get("ebitda_negative"),
        "quality_score": (rec or {}).get("quality_score"),
        "passes_quality": (rec or {}).get("passes_quality"),
        "price": (rec or {}).get("price"),
        "discount_vs_base_pct": (rec or {}).get("discount_vs_base_pct"),
        "p_fcf": (rec or {}).get("p_fcf"),
        "dcf_base": dcf.get("intrinsic_base"),
    }
    ev = br.evaluate(facts)
    return {
        "wonderful": ev["buffett_wonderful"] and rec is not None,
        "fair": ev["buffett_fair"],
        "broken": ev["buffett_thesis"] == br.THESIS_SELL,
        "quality": (rec or {}).get("quality_score") or 0,
        "disc": (rec or {}).get("discount_vs_base_pct"),
    }


def simulate_buffett(
    months: List[pd.Period],
    flags_by_month: Dict[pd.Period, Dict[str, Dict[str, Any]]],
    prices: "PriceBook",
    spy: Optional[pd.Series],
    ew_rets: List[Optional[float]],
    require_fair_price: bool = True,
    cost_pct: float = BT_COST_PCT,
    max_positions: Optional[int] = None,
) -> Dict[str, Any]:
    """Comprar y mantener: hasta 15 negocios maravillosos; solo se vende si la tesis se rompe.

    El dinero sin invertir está en el S&P 500. Sin reequilibrios: las ganadoras crecen solas.
    """
    R = dict(BUFFETT_RULES)
    if max_positions:
        R["max_positions"] = max_positions
    cost = cost_pct / 100.0
    positions: Dict[str, Dict[str, Any]] = {}
    cash = 1.0
    last_sold: Dict[str, int] = {}
    rets: List[float] = []
    n_pos: List[int] = []
    buys: List[Dict[str, Any]] = []
    sells: List[Dict[str, Any]] = []

    def spy_ret(m0: pd.Period, m1: pd.Period) -> float:
        if spy is None:
            return 0.0
        a, b = spy.get(m0), spy.get(m1)
        if a is None or b is None or pd.isna(a) or pd.isna(b) or a <= 0:
            return 0.0
        return float(b) / float(a) - 1.0

    for i in range(len(months) - 1):
        m, m1 = months[i], months[i + 1]
        flags = flags_by_month.get(m, {})
        v0 = cash + sum(p["value"] for p in positions.values())

        # 1) Ventas solo por tesis rota (o si la empresa deja de presentar cuentas 3 meses seguidos)
        for t in list(positions):
            f = flags.get(t)
            pos = positions[t]
            if f is None:
                pos["missing"] += 1
                if pos["missing"] < 3:
                    continue
                reason = "sin cuentas recientes"
            elif f["broken"]:
                reason = "tesis rota"
            else:
                pos["missing"] = 0
                continue
            cash += pos["value"] * (1.0 - cost)
            sells.append({"month": str(m), "ticker": t, "held_months": i - pos["entry_i"], "reason": reason,
                          "gain_pct": round((pos["value"] / pos["cost_basis"] - 1.0) * 100.0, 1)})
            last_sold[t] = i
            del positions[t]

        # 2) Compras si hay hueco
        slots = R["max_positions"] - len(positions)
        if slots > 0:
            cands = [
                (t, f) for t, f in flags.items()
                if f["wonderful"] and (f["fair"] or not require_fair_price) and not f["broken"]
                and t not in positions and (i - last_sold.get(t, -999)) >= R["rebuy_cooldown_months"]
                and prices.adj_price(t, m) is not None
            ]
            cands.sort(key=lambda x: (-x[1]["quality"], -(x[1]["disc"] if x[1]["disc"] is not None else -99)))
            target = v0 / R["max_positions"]
            for t, f in cands[:slots]:
                amt = min(target, cash)
                if amt < target * 0.5:
                    break
                cash -= amt
                positions[t] = {"value": amt * (1.0 - cost), "cost_basis": amt, "entry_i": i, "missing": 0}
                buys.append({"month": str(m), "ticker": t, "i": i})

        # 3) Rentabilidad del mes
        cash *= 1.0 + spy_ret(m, m1)
        for t, pos in positions.items():
            r = prices.ret(t, m, m1)
            pos["value"] *= 1.0 + (r if r is not None else 0.0)
        v1 = cash + sum(p["value"] for p in positions.values())
        rets.append(v1 / v0 - 1.0 if v0 > 0 else 0.0)
        n_pos.append(len(positions))

    # Estudio de cada compra a 12 y 36 meses (vs universo y S&P 500)
    ev = {"n": len(buys)}
    for h in (12, 36):
        xs_uni, xs_spy, raw = [], [], []
        for b in buys:
            i = b["i"]
            if i + h >= len(months):
                continue
            r = prices.ret(b["ticker"], months[i], months[i + h])
            if r is None:
                continue
            uni_c, ok = 1.0, True
            for j in range(i, i + h):
                if ew_rets[j] is None:
                    ok = False
                    break
                uni_c *= 1.0 + ew_rets[j]
            sr = None
            if spy is not None:
                a, bb = spy.get(months[i]), spy.get(months[i + h])
                if a is not None and bb is not None and not pd.isna(a) and not pd.isna(bb) and a > 0:
                    sr = float(bb) / float(a) - 1.0
            raw.append(r)
            if ok:
                xs_uni.append(r - (uni_c - 1.0))
            if sr is not None:
                xs_spy.append(r - sr)
        ev[f"n_{h}m"] = len(raw)
        ev[f"avg_return_{h}m_pct"] = round(statistics.mean(raw) * 100, 1) if raw else None
        ev[f"hit_rate_vs_universe_{h}m_pct"] = round(sum(1 for x in xs_uni if x > 0) / len(xs_uni) * 100, 1) if xs_uni else None
        ev[f"hit_rate_vs_sp500_{h}m_pct"] = round(sum(1 for x in xs_spy if x > 0) / len(xs_spy) * 100, 1) if xs_spy else None
        ev[f"median_excess_{h}m_vs_universe_pct"] = round(statistics.median(xs_uni) * 100, 1) if xs_uni else None
        ev[f"loss_rate_{h}m_pct"] = round(sum(1 for x in raw if x < 0) / len(raw) * 100, 1) if raw else None
    return {
        "rets": rets,
        "avg_positions": round(statistics.mean(n_pos), 1) if n_pos else 0,
        "buys": [{k: v for k, v in b.items() if k != "i"} for b in buys],
        "sells": sells,
        "final_holdings": sorted(positions.keys()),
        "events": ev,
    }


def decide_buffett_verdict(st: Dict[str, Any], spy_stats: Dict[str, Any]) -> Dict[str, Any]:
    V = BUFFETT_VALIDATION
    ev = st["events"]
    checks = {
        "gana_universo": (st["excess_vs_universe_pct_year"] or -99) >= V["excess_vs_universe_min_pp"],
        "gana_sp500": (st["excess_vs_sp500_pct_year"] or -99) >= V["excess_vs_sp500_min_pp"],
        "ventaja_solida": (st["excess_vs_universe_t"] or -99) >= V["t_min"],
        "gana_2014_2019": (st["first_half"]["excess_vs_universe_pct_year"] or -99) > 0 and (st["first_half"]["t"] or -99) >= V["half_t_min"],
        "gana_2020_2026": (st["second_half"]["excess_vs_universe_pct_year"] or -99) > 0 and (st["second_half"]["t"] or -99) >= V["half_t_min"],
        "caida_aceptable": (
            st["stats"]["max_dd_pct"] is not None and spy_stats.get("max_dd_pct") is not None
            and st["stats"]["max_dd_pct"] >= spy_stats["max_dd_pct"] - V["max_dd_worse_than_sp500_max_pp"]
        ),
        "compras_suficientes": (ev.get("n") or 0) >= V["min_buys"],
        "acierta_36m": (ev.get("hit_rate_vs_universe_36m_pct") or 0) >= V["hit_rate_36m_min_pct"],
    }
    labels = {
        "gana_universo": "Gana al mismo universo a partes iguales por ≥2 puntos/año",
        "gana_sp500": "Gana al S&P 500 por ≥1 punto/año",
        "ventaja_solida": "Ventaja estadísticamente sólida (t ≥ 2)",
        "gana_2014_2019": "Gana en 2014-2019 (t ≥ 1)",
        "gana_2020_2026": "Gana en 2020-2026 (t ≥ 1)",
        "caida_aceptable": "Su peor caída no es mucho peor que la del S&P 500",
        "compras_suficientes": "Al menos 40 compras para poder juzgar",
        "acierta_36m": "Más de la mitad de las compras baten al universo a 3 años",
    }
    reasons = [("✅ " if ok else "❌ ") + labels[k] for k, ok in checks.items()]
    if all(checks.values()):
        code, label = "VALIDADA", "Buffett de verdad: validado por la historia"
    elif checks["gana_universo"] and checks["gana_2014_2019"] and checks["gana_2020_2026"]:
        code, label = "PROMETEDORA", "Buffett de verdad: prometedor (no concluyente)"
    else:
        code, label = "NO_VALIDADA", "Buffett de verdad: la historia no demuestra ventaja"
    return {"code": code, "label": label, "checks": checks, "reasons": reasons}
BENCH_SYMBOLS = {"sp500": "SPY", "msci_world": "URTH"}

# --- Etiquetas US-GAAP (por orden de prioridad) ---
DURATION_TAGS: Dict[str, List[str]] = {
    "revenue": [
        "RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues", "SalesRevenueNet",
        "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueGoodsNet",
    ],
    "op_income": ["OperatingIncomeLoss"],
    "net_income": ["NetIncomeLoss", "ProfitLoss", "NetIncomeLossAvailableToCommonStockholdersBasic"],
    "pretax": [
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments",
    ],
    "tax": ["IncomeTaxExpenseBenefit"],
    "ocf": ["NetCashProvidedByUsedInOperatingActivities", "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"],
    "capex": [
        "PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets",
        "PaymentsToAcquirePropertyPlantAndEquipmentAndIntangibleAssets", "PaymentsForCapitalImprovements",
    ],
    "sbc": ["ShareBasedCompensation", "AllocatedShareBasedCompensationExpense"],
    "dna": [
        "DepreciationDepletionAndAmortization", "DepreciationAmortizationAndAccretionNet",
        "DepreciationAndAmortization", "Depreciation",
    ],
}
SHARES_TAGS = ["WeightedAverageNumberOfDilutedSharesOutstanding", "WeightedAverageNumberOfShareOutstandingBasicAndDiluted"]
INSTANT_TAGS: Dict[str, List[str]] = {
    "equity": ["StockholdersEquity", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"],
    "cash": ["CashAndCashEquivalentsAtCarryingValue", "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"],
    "lt_debt": ["LongTermDebtNoncurrent", "LongTermDebt"],
    "cur_debt": ["LongTermDebtCurrent", "DebtCurrent"],
    "st_debt": ["ShortTermBorrowings", "CommercialPaper"],
}


# =====================================================================================
# 1) Datos SEC point-in-time
# =====================================================================================

# concept -> end_date -> lista ordenada de (filed, valor)
PitSeries = Dict[str, List[Tuple[str, float]]]


def _days_between(a: str, b: str) -> Optional[int]:
    try:
        return (datetime.strptime(b[:10], "%Y-%m-%d") - datetime.strptime(a[:10], "%Y-%m-%d")).days
    except Exception:
        return None


def extract_pit(us_gaap: Dict[str, Any], tags: List[str], unit: str, duration: bool) -> PitSeries:
    """Extrae valores anuales de 10-K/10-K/A conservando la fecha de publicación de cada uno.

    Para cada cierre fiscal usa la primera etiqueta (por prioridad) que tenga datos para ese cierre.
    """
    out: PitSeries = {}
    for tag in tags:
        node = us_gaap.get(tag)
        if not isinstance(node, dict):
            continue
        arr = (node.get("units") or {}).get(unit) or []
        per_end: Dict[str, List[Tuple[str, float]]] = {}
        for x in arr:
            if not isinstance(x, dict):
                continue
            form = str(x.get("form") or "").upper().strip()
            if form not in ("10-K", "10-K/A"):
                continue
            end_s = str(x.get("end") or "")[:10]
            filed_s = str(x.get("filed") or "")[:10]
            val = o10._sf(x.get("val"))
            if val is None or len(end_s) != 10 or len(filed_s) != 10:
                continue
            if duration:
                start_s = str(x.get("start") or "")[:10]
                days = _days_between(start_s, end_s) if len(start_s) == 10 else None
                if days is None or days < 330 or days > 385:
                    continue
            per_end.setdefault(end_s, []).append((filed_s, val))
        for end_s, lst in per_end.items():
            if end_s in out:
                continue  # ya cubierto por una etiqueta de mayor prioridad
            lst.sort()
            # deduplicar mismo día de publicación (se queda el último valor de ese día)
            dedup: Dict[str, float] = {}
            for f, v in lst:
                dedup[f] = v
            out[end_s] = sorted(dedup.items())
    return out


def pit_value(series: PitSeries, end_s: str, as_of: str) -> Optional[float]:
    """Valor de un cierre fiscal tal y como se conocía en la fecha as_of (última publicación <= as_of)."""
    lst = series.get(end_s)
    if not lst:
        return None
    idx = bisect.bisect_right(lst, (as_of, float("inf"))) - 1
    return lst[idx][1] if idx >= 0 else None


def sic_to_profile(sic: Optional[str]) -> Tuple[str, str, str]:
    """SIC de la SEC -> (sector, industria) en el vocabulario que entiende classify_sector_profile."""
    try:
        code = int(str(sic or "0"))
    except ValueError:
        code = 0
    if 6000 <= code <= 6799:
        return "Financial Services", "Bank / Insurance / REIT", "financial"
    if 5200 <= code <= 5999 or 5000 <= code <= 5199:
        return "Consumer", "Retail / Wholesale distribution", "retail"
    if (3570 <= code <= 3579) or (3600 <= code <= 3699) or (7370 <= code <= 7379) or (3820 <= code <= 3829) or code in (4899, 4813):
        return "Technology", "Software / Hardware", "tech"
    return "Industrials", "General", "general"


class Company:
    """Cuentas oficiales de una empresa con su historial de publicación."""

    def __init__(self, ticker: str, facts: Dict[str, Any], sic: Optional[str] = None) -> None:
        self.ticker = ticker
        us_gaap = (facts.get("facts") or {}).get("us-gaap") or {}
        self.series: Dict[str, PitSeries] = {}
        for k, tags in DURATION_TAGS.items():
            self.series[k] = extract_pit(us_gaap, tags, "USD", duration=True)
        self.series["shares"] = extract_pit(us_gaap, SHARES_TAGS, "shares", duration=True)
        for k, tags in INSTANT_TAGS.items():
            self.series[k] = extract_pit(us_gaap, tags, "USD", duration=False)
        self.sector, self.industry, self.profile = sic_to_profile(sic)
        # Cierres fiscales "ancla": los que tienen ingresos o flujo de caja anual
        anchors = set(self.series["revenue"].keys()) | set(self.series["ocf"].keys())
        self.fy_first_filed: Dict[str, str] = {}
        for end_s in anchors:
            firsts = []
            for k in ("revenue", "ocf", "net_income"):
                lst = self.series[k].get(end_s)
                if lst:
                    firsts.append(lst[0][0])
            if firsts:
                self.fy_first_filed[end_s] = min(firsts)
        # Fechas en que cambió lo que se sabía de la empresa (cada nueva publicación anual)
        filed_dates = set()
        for k in ("revenue", "ocf", "net_income", "op_income", "equity", "cash", "shares"):
            for lst in self.series[k].values():
                for f, _ in lst:
                    filed_dates.add(f)
        self.filing_dates: List[str] = sorted(filed_dates)

    def state_at(self, as_of: str) -> Optional[str]:
        idx = bisect.bisect_right(self.filing_dates, as_of) - 1
        return self.filing_dates[idx] if idx >= 0 else None

    def known_fy_ends(self, as_of: str, max_years: int = 4) -> List[str]:
        ends = [e for e, f in self.fy_first_filed.items() if f <= as_of]
        ends.sort(reverse=True)
        return ends[:max_years]

    def value(self, concept: str, end_s: str, as_of: str) -> Optional[float]:
        return pit_value(self.series.get(concept) or {}, end_s, as_of)


class _RateLimiter:
    def __init__(self, min_interval: float) -> None:
        self.min_interval = min_interval
        self._lock = threading.Lock()
        self._last = 0.0

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            delay = self._last + self.min_interval - now
            if delay > 0:
                time.sleep(delay)
            self._last = time.monotonic()


_sec_limiter = _RateLimiter(SEC_MIN_INTERVAL_S)


def _sec_get(url: str, retries: int = 3) -> Any:
    headers = {"User-Agent": o10.SEC_USER_AGENT, "Accept": "application/json", "Accept-Encoding": "gzip"}
    last_exc: Optional[Exception] = None
    for attempt in range(retries):
        _sec_limiter.wait()
        try:
            return o10._read_http_json(url, headers=headers, timeout=30)
        except Exception as exc:  # 429/5xx/timeout
            last_exc = exc
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"SEC no disponible: {url} ({last_exc})")


def fetch_company(ticker: str, cik: str) -> Optional[Company]:
    facts = _sec_get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json")
    sic = None
    try:
        sub = _sec_get(f"https://data.sec.gov/submissions/CIK{cik}.json")
        sic = sub.get("sic") if isinstance(sub, dict) else None
    except Exception:
        sic = None
    comp = Company(ticker, facts, sic)
    if len(comp.fy_first_filed) < 2:
        return None
    return comp


# =====================================================================================
# 2) Métricas por "estado" (cambian solo cuando se publica un 10-K nuevo)
# =====================================================================================

def build_statements(comp: Company, as_of: str) -> Optional[Dict[str, Any]]:
    """Reconstruye las tablas tipo Yahoo con lo publicado hasta as_of y calcula las métricas del escáner."""
    ends = comp.known_fy_ends(as_of)
    if len(ends) < 2:
        return None
    latest = ends[0]
    # Cuentas demasiado viejas (empresa que dejó de presentar 10-K): sin estado válido
    if (_days_between(latest, as_of) or 9999) > 470:
        return None

    def col_vals(concept: str) -> Dict[pd.Timestamp, float]:
        d: Dict[pd.Timestamp, float] = {}
        for e in ends:
            v = comp.value(concept, e, as_of)
            if v is not None:
                d[pd.Timestamp(e)] = v
        return d

    fin_rows = {
        "Net Income": col_vals("net_income"),
        "Total Revenue": col_vals("revenue"),
        "EBIT": col_vals("op_income"),
        "Tax Provision": col_vals("tax"),
        "Pretax Income": col_vals("pretax"),
        "Diluted Average Shares": col_vals("shares"),
    }
    capex = {k: -abs(v) for k, v in col_vals("capex").items()}
    cf_rows = {
        "Operating Cash Flow": col_vals("ocf"),
        "Capital Expenditure": capex,
        "Stock Based Compensation": col_vals("sbc"),
    }
    debt_cols: Dict[pd.Timestamp, float] = {}
    for e in ends:
        parts = [comp.value(k, e, as_of) for k in ("lt_debt", "cur_debt", "st_debt")]
        known = [p for p in parts if p is not None]
        debt_cols[pd.Timestamp(e)] = float(sum(known)) if known else 0.0
    bs_rows = {
        "Total Debt": debt_cols,
        "Stockholders Equity": col_vals("equity"),
        "Cash And Cash Equivalents": col_vals("cash"),
    }

    def to_df(rows: Dict[str, Dict[pd.Timestamp, float]]) -> pd.DataFrame:
        rows = {k: v for k, v in rows.items() if v}
        if not rows:
            return pd.DataFrame()
        df = pd.DataFrame(rows).T
        return df[sorted(df.columns, reverse=True)]

    class _T:  # objeto con la misma forma que yf.Ticker para reutilizar compute_roic_and_statements
        financials = to_df(fin_rows)
        balance_sheet = to_df(bs_rows)
        cashflow = to_df(cf_rows)

    rev0 = comp.value("revenue", latest, as_of)
    rev1 = comp.value("revenue", ends[1], as_of)
    op0 = comp.value("op_income", latest, as_of)
    dna0 = comp.value("dna", latest, as_of)
    cash0 = comp.value("cash", latest, as_of)
    ebitda = (op0 + (dna0 or 0.0)) if op0 is not None else None
    info = {
        "totalDebt": debt_cols.get(pd.Timestamp(latest)),
        "totalCash": cash0,
        "ebitda": ebitda,
    }
    stm = bs.compute_roic_and_statements(_T(), info)

    opm = (op0 / rev0 * 100.0) if (op0 is not None and rev0 and rev0 > 0) else None
    rev_yoy = ((rev0 / rev1 - 1.0) * 100.0) if (rev0 and rev1 and rev1 > 0) else None

    # Riesgo cíclico (misma regla que el oráculo: oscilación del margen operativo en 3-4 años)
    margins = []
    for e in ends:
        o, r = comp.value("op_income", e, as_of), comp.value("revenue", e, as_of)
        if o is not None and r and r > 0:
            margins.append(o / r * 100.0)
    cyclical = False
    margin_spread = (max(margins) - min(margins)) if len(margins) >= 2 else None
    if len(margins) >= 3:
        spread = max(margins) - min(margins)
        avg_m = sum(margins) / len(margins)
        cyclical = spread >= 12.0 and (avg_m <= 0 or spread / max(abs(avg_m), 1.0) >= 0.45)

    ni0 = comp.value("net_income", latest, as_of)
    shares0 = comp.value("shares", latest, as_of)
    shares_filed = None
    lst = (comp.series.get("shares") or {}).get(latest) or []
    for f, _ in lst:
        if f <= as_of:
            shares_filed = f
    return {
        "as_of": as_of,
        "fy_end": latest,
        "stm": stm,
        "operating_margin_pct": opm,
        "revenue_growth_pct": rev_yoy,
        "net_income": ni0,
        "shares": shares0,
        "shares_filed": shares_filed or as_of,
        "is_cyclical_risk": cyclical,
        "margin_spread_pp": margin_spread,
        "roic_years": list(stm.get("roic_years") or []),
        "sector": comp.sector,
        "industry": comp.industry,
        "sector_profile": comp.profile,
    }


# =====================================================================================
# 3) Precios mensuales
# =====================================================================================

class PriceBook:
    """Precios mensuales por ticker: cierre (ajustado por splits), cierre ajustado total, dividendos y splits."""

    def __init__(self, close: pd.DataFrame, adj: pd.DataFrame, divs: pd.DataFrame, splits: pd.DataFrame) -> None:
        self.close = close.sort_index()
        self.adj = adj.sort_index()
        self.divs = divs.reindex(self.close.index).fillna(0.0)
        self.splits = splits.reindex(self.close.index).fillna(0.0)
        self.months: List[pd.Period] = list(self.close.index)
        self._pos = {m: i for i, m in enumerate(self.months)}
        # Splits precalculados por ticker: [(mes, ratio)] solo los meses con split
        self._split_events: Dict[str, List[Tuple[pd.Period, float]]] = {}
        for t in self.splits.columns:
            col = self.splits[t]
            ev = [(m, float(r)) for m, r in col.items() if pd.notna(r) and r and r > 0 and float(r) != 1.0]
            if ev:
                self._split_events[t] = ev

    def has(self, ticker: str) -> bool:
        return ticker in self.close.columns

    def price(self, ticker: str, m: pd.Period) -> Optional[float]:
        try:
            v = self.close.at[m, ticker]
        except KeyError:
            return None
        return float(v) if pd.notna(v) and v > 0 else None

    def adj_price(self, ticker: str, m: pd.Period) -> Optional[float]:
        try:
            v = self.adj.at[m, ticker]
        except KeyError:
            return None
        return float(v) if pd.notna(v) and v > 0 else None

    def momentum_12_1(self, ticker: str, m: pd.Period) -> Optional[float]:
        """Rentabilidad de los 12 meses previos sin contar el último (clásico «12-1»), con dividendos."""
        i = self._pos.get(m)
        if i is None or i < 12 or ticker not in self.adj.columns:
            return None
        a, b = self.adj[ticker].iloc[i - 12], self.adj[ticker].iloc[i - 1]
        if pd.isna(a) or pd.isna(b) or a <= 0:
            return None
        return float(b) / float(a) - 1.0

    def vol_12m(self, ticker: str, m: pd.Period) -> Optional[float]:
        i = self._pos.get(m)
        if i is None or i < 12 or ticker not in self.adj.columns:
            return None
        w = self.adj[ticker].iloc[i - 12: i + 1].dropna()
        if len(w) < 13:
            return None
        r = w.pct_change().dropna()
        return float(r.std()) if len(r) >= 11 else None

    def high_12m(self, ticker: str, m: pd.Period) -> Optional[float]:
        i = self._pos.get(m)
        if i is None or ticker not in self.close.columns:
            return None
        window = self.close[ticker].iloc[max(0, i - 11): i + 1].dropna()
        return float(window.max()) if not window.empty else None

    def sma(self, ticker: str, m: pd.Period, months: int = 10) -> Optional[float]:
        i = self._pos.get(m)
        if i is None or ticker not in self.close.columns or i + 1 < months:
            return None
        window = self.close[ticker].iloc[i - months + 1: i + 1].dropna()
        return float(window.mean()) if len(window) == months else None

    def dividend_yield_pct(self, ticker: str, m: pd.Period) -> Optional[float]:
        i = self._pos.get(m)
        p = self.price(ticker, m)
        if i is None or p is None or ticker not in self.divs.columns:
            return None
        d = float(self.divs[ticker].iloc[max(0, i - 11): i + 1].sum())
        return d / p * 100.0

    def split_factor_after(self, ticker: str, date_s: str) -> float:
        """Producto de los splits ocurridos DESPUÉS de date_s (para pasar acciones de la SEC a la escala del precio)."""
        ev = self._split_events.get(ticker)
        if not ev:
            return 1.0
        p0 = pd.Period(date_s[:7], freq="M")
        f = 1.0
        for m, ratio in ev:
            if m > p0:
                f *= ratio
        return f

    def ret(self, ticker: str, m0: pd.Period, m1: pd.Period) -> Optional[float]:
        a, b = self.adj_price(ticker, m0), self.adj_price(ticker, m1)
        if a is None or b is None:
            return None
        return b / a - 1.0


def download_prices(tickers: List[str], start: str = "2012-01-01") -> PriceBook:
    import yfinance as yf

    close_parts, adj_parts, div_parts, split_parts = [], [], [], []
    chunk = 80
    for i in range(0, len(tickers), chunk):
        batch = tickers[i: i + chunk]
        df = None
        for attempt in range(3):
            try:
                df = yf.download(
                    batch, start=start, interval="1mo", auto_adjust=False, actions=True,
                    group_by="column", threads=True, progress=False,
                )
                if df is not None and not df.empty:
                    break
            except Exception as exc:
                print(f"⚠️ Yahoo lote {i // chunk + 1}: {exc}")
            time.sleep(3.0 * (attempt + 1))
        if df is None or df.empty:
            continue
        if not isinstance(df.columns, pd.MultiIndex):
            df.columns = pd.MultiIndex.from_product([df.columns, batch[:1]])
        fields = set(df.columns.get_level_values(0))

        def field(name: str) -> pd.DataFrame:
            if name in fields:
                return df[name]
            return pd.DataFrame(index=df.index)

        close_parts.append(field("Close"))
        adj_parts.append(field("Adj Close") if "Adj Close" in fields else field("Close"))
        div_parts.append(field("Dividends"))
        split_parts.append(field("Stock Splits"))
        print(f"  Precios: {min(i + chunk, len(tickers))}/{len(tickers)}")
        time.sleep(1.0)

    def combine(parts: List[pd.DataFrame], how: str) -> pd.DataFrame:
        parts = [p for p in parts if p is not None and not p.empty]
        if not parts:
            return pd.DataFrame()
        out = pd.concat(parts, axis=1)
        out = out.loc[:, ~out.columns.duplicated()]
        idx = pd.to_datetime(out.index)
        if getattr(idx, "tz", None) is not None:
            idx = idx.tz_localize(None)
        out.index = idx.to_period("M")
        if out.index.has_duplicates:
            g = out.groupby(level=0)
            if how == "sum":
                out = g.sum(min_count=1)
            elif how == "prod":
                out = g.apply(lambda x: x.replace(0, pd.NA).prod(min_count=1))
            else:
                out = g.last()
        return out.apply(pd.to_numeric, errors="coerce")

    close = combine(close_parts, "last")
    adj = combine(adj_parts, "last")
    divs = combine(div_parts, "sum")
    splits = combine(split_parts, "prod")
    return PriceBook(close, adj, divs, splits)


# =====================================================================================
# 4) Evaluación mensual con la lógica del escáner
# =====================================================================================

def evaluate_company_month(
    comp: Company,
    state: Dict[str, Any],
    prices: PriceBook,
    m: pd.Period,
    dcf_cache: Dict[Tuple[str, str], Any],
) -> Optional[Dict[str, Any]]:
    t = comp.ticker
    price = prices.price(t, m)
    if price is None or not state.get("shares") or state["shares"] <= 0:
        return None
    factor = prices.split_factor_after(t, state["shares_filed"])
    shares_adj = state["shares"] * factor
    mcap = price * shares_adj
    if mcap < BT_MIN_MCAP_USD:
        return None
    stm = state["stm"]
    high = prices.high_12m(t, m)
    dd = ((price / high) - 1.0) * 100.0 if high else None
    fcf_latest = stm.get("fcf_latest")
    p_fcf = (mcap / fcf_latest) if (fcf_latest and fcf_latest > 0) else None
    ni = state.get("net_income")
    pe = (mcap / ni) if (ni and ni > 0) else None

    record: Dict[str, Any] = {
        "ticker": t,
        "sector_profile": state["sector_profile"],
        "price": price,
        "drawdown_52w_pct": round(dd, 1) if dd is not None else None,
        "p_fcf": p_fcf,
        "forward_pe": pe,  # proxy: no existe histórico de PER futuro
        "roic_pct": stm.get("roic_pct"),
        "operating_margin_pct": state.get("operating_margin_pct"),
        "revenue_growth_pct": state.get("revenue_growth_pct"),
        "eps_cagr_pct": stm.get("eps_cagr_pct"),
        "fcf_cagr_pct": stm.get("fcf_cagr_pct"),
        "fcf_years_pos": stm.get("fcf_years_pos"),
        "fcf_years_total": stm.get("fcf_years_total"),
        "fcf_latest": fcf_latest,
        "net_debt_ebitda": stm.get("net_debt_ebitda"),
        "ebitda_negative": stm.get("ebitda_negative"),
        "share_change_pct": stm.get("share_change_pct"),
        "dividend_yield_pct": prices.dividend_yield_pct(t, m),
        "data_warnings": [],
        "sec_verified": True,          # los datos SON las cuentas oficiales de la SEC
        "eps_rev_status": None,        # sin histórico de revisiones de analistas
        "is_cyclical_risk": state.get("is_cyclical_risk"),
    }
    record.update(bs.score_company(record))

    key = (t, state["as_of"])
    dcf = dcf_cache.get(key)
    if key not in dcf_cache:
        hist_g = stm.get("eps_cagr_pct") if stm.get("eps_cagr_pct") is not None else stm.get("fcf_cagr_pct")
        anchor = stm.get("rev_cagr_pct")
        if state["sector_profile"] == "financial":
            dcf = None
        else:
            dcf = bs.compute_conservative_dcf(
                fcf_total=stm.get("fcf_normalized"),
                shares=shares_adj,
                net_cash=stm.get("net_cash"),
                hist_growth_pct=hist_g,
                revenue_anchor_pct=anchor,
                discount_pct=bs.BASE_DISCOUNT_PCT,
                margin_safety_pct=bs.MARGIN_OF_SAFETY_PCT,
                price=None,
            )
        dcf_cache[key] = dcf
    bs.apply_valuation_and_status(record, dcf, price)
    tier = bs.classify_opportunity_tier(record)
    tier = bs.enforce_official_verification(record, tier)
    if tier == "ENTRADA_YA" and record.get("is_cyclical_risk"):
        tier = "MUY_BUENA"
    record["opportunity_tier"] = tier
    record["conviction_score"] = bs.compute_conviction_score(record)
    record["mcap"] = mcap
    record["split_factor"] = factor
    sma10 = prices.sma(t, m, 10)
    record["trend_up"] = bool(sma10 and price >= sma10)
    record["mom_12_1"] = prices.momentum_12_1(t, m)
    record["vol_12m"] = prices.vol_12m(t, m)
    return record


# =====================================================================================
# 5) Métricas y veredicto
# =====================================================================================

def perf_stats(monthly: List[float]) -> Dict[str, Optional[float]]:
    rets = [r for r in monthly if r is not None and not math.isnan(r)]
    n = len(rets)
    if n == 0:
        return {"cagr_pct": None, "vol_pct": None, "max_dd_pct": None, "worst_12m_pct": None, "sharpe": None, "months": 0}
    eq = [1.0]
    for r in rets:
        eq.append(eq[-1] * (1.0 + r))
    years = n / 12.0
    cagr = (eq[-1] ** (1.0 / years) - 1.0) * 100.0 if years > 0 and eq[-1] > 0 else None
    vol = statistics.pstdev(rets) * math.sqrt(12) * 100.0 if n > 1 else None
    peak, mdd = eq[0], 0.0
    for v in eq:
        peak = max(peak, v)
        mdd = min(mdd, v / peak - 1.0)
    worst12 = None
    if n >= 12:
        worst12 = min((eq[i + 12] / eq[i] - 1.0) for i in range(0, n - 11)) * 100.0
    mean_m = statistics.mean(rets)
    sd_m = statistics.pstdev(rets) if n > 1 else 0.0
    sharpe = (mean_m / sd_m * math.sqrt(12)) if sd_m > 1e-6 else None
    return {
        "cagr_pct": round(cagr, 2) if cagr is not None else None,
        "vol_pct": round(vol, 2) if vol is not None else None,
        "max_dd_pct": round(mdd * 100.0, 2),
        "worst_12m_pct": round(worst12, 2) if worst12 is not None else None,
        "sharpe": round(sharpe, 2) if sharpe is not None else None,
        "total_return_pct": round((eq[-1] - 1.0) * 100.0, 1),
        "months": n,
    }


def excess_tstat(a: List[float], b: List[float]) -> Tuple[Optional[float], Optional[float]]:
    diffs = [x - y for x, y in zip(a, b) if x is not None and y is not None]
    if len(diffs) < 12:
        return None, None
    m = statistics.mean(diffs)
    sd = statistics.stdev(diffs)
    t = (m / (sd / math.sqrt(len(diffs)))) if sd > 0 else None
    return round(m * 12 * 100.0, 2), (round(t, 2) if t is not None else None)


def decide_verdict(res: Dict[str, Any]) -> Dict[str, Any]:
    """Reglas explícitas (y publicadas) para decir si la estrategia merece tu dinero."""
    s = res["strategies"]["fuertes"]
    ew = res["benchmarks"]["universo_igual_peso"]
    spy = res["benchmarks"]["sp500"]
    ev = res["events"]["fuertes"]
    reasons: List[str] = []
    checks: Dict[str, bool] = {}

    def gt(a: Optional[float], b: Optional[float], margin: float = 0.0) -> bool:
        return a is not None and b is not None and a >= b + margin

    checks["supera_universo_2pp"] = gt(s["stats"]["cagr_pct"], ew["stats"]["cagr_pct"], 2.0)
    checks["supera_sp500_1pp"] = gt(s["stats"]["cagr_pct"], spy["stats"]["cagr_pct"], 1.0)
    checks["exceso_estadistico_t2"] = (s.get("excess_vs_universe_t") or 0) >= 2.0
    checks["caida_max_aceptable"] = (
        s["stats"]["max_dd_pct"] is not None and spy["stats"]["max_dd_pct"] is not None
        and s["stats"]["max_dd_pct"] >= spy["stats"]["max_dd_pct"] - 12.0
    )
    checks["senales_suficientes"] = (ev.get("n") or 0) >= 60
    checks["acierta_mayoria_12m"] = (ev.get("hit_rate_vs_universe_12m_pct") or 0) >= 52.0

    labels = {
        "supera_universo_2pp": "Gana al universo a partes iguales por ≥2 puntos/año (comparación justa)",
        "supera_sp500_1pp": "Gana al S&P 500 por ≥1 punto/año",
        "exceso_estadistico_t2": "La ventaja es estadísticamente sólida (t ≥ 2), no suerte",
        "caida_max_aceptable": "Su peor caída no es mucho peor que la del S&P 500 (≤12 puntos más)",
        "senales_suficientes": "Hay al menos 60 señales fuertes para poder juzgar",
        "acierta_mayoria_12m": "Más de la mitad de las señales baten al universo a 12 meses",
    }
    for k, ok in checks.items():
        reasons.append(("✅ " if ok else "❌ ") + labels[k])

    if all(checks.values()):
        code, label = "VALIDADA", "Validada por la historia"
    elif checks["supera_universo_2pp"] and checks["senales_suficientes"] and (s.get("excess_vs_universe_t") or 0) >= 1.0:
        code, label = "PROMETEDORA", "Prometedora (ventaja aún no concluyente)"
    else:
        code, label = "NO_VALIDADA", "No validada: la historia no demuestra ventaja"
    return {"code": code, "label": label, "checks": checks, "reasons": reasons}


# =====================================================================================
# 6) Motor principal
# =====================================================================================

def run_backtest(
    companies: Dict[str, Company],
    prices: PriceBook,
    bench: Dict[str, Optional[pd.Series]],
    start: str = BT_START,
    cost_pct: float = BT_COST_PCT,
) -> Dict[str, Any]:
    months = [m for m in prices.months if m >= pd.Period(start, freq="M")]
    # Último mes completo: se descarta el mes en curso
    now_p = pd.Period(datetime.now(timezone.utc).strftime("%Y-%m"), freq="M")
    months = [m for m in months if m < now_p]
    if len(months) < 13:
        raise RuntimeError("Histórico de precios insuficiente para el backtest")

    state_cache: Dict[Tuple[str, str], Optional[Dict[str, Any]]] = {}
    dcf_cache: Dict[Tuple[str, str], Any] = {}

    top10 = top_performers(prices, companies.keys(), months, 10)
    PORTS: Dict[str, Dict[str, Any]] = dict(PORTFOLIOS)
    PORTS.update(build_experiments(top10))

    port_rets: Dict[str, List[Optional[float]]] = {k: [] for k in PORTS}
    port_invested: Dict[str, int] = {k: 0 for k in PORTS}
    port_holdings_n: Dict[str, List[int]] = {k: [] for k in PORTS}
    prev_w: Dict[str, Dict[str, float]] = {k: {} for k in PORTS}
    ew_rets: List[Optional[float]] = []
    bench_rets: Dict[str, List[Optional[float]]] = {k: [] for k in bench}
    dates: List[str] = []
    signals_by_month: Dict[pd.Period, Dict[str, str]] = {}
    sel_by_month: Dict[str, Dict[pd.Period, set]] = {k: {} for k in PORTS}
    detail_by_month: Dict[pd.Period, Dict[str, Dict[str, Any]]] = {}
    tier_counts: Dict[str, int] = {}
    buffett_flags_by_month: Dict[pd.Period, Dict[str, Dict[str, Any]]] = {}
    buffett_v2_by_month: Dict[pd.Period, Dict[str, Dict[str, Any]]] = {}

    def bench_ret(series: Optional[pd.Series], m0: pd.Period, m1: pd.Period) -> Optional[float]:
        if series is None:
            return None
        a, b = series.get(m0), series.get(m1)
        if a is None or b is None or pd.isna(a) or pd.isna(b) or a <= 0:
            return None
        return float(b) / float(a) - 1.0

    for i in range(len(months) - 1):
        m, m_next = months[i], months[i + 1]
        as_of = m.to_timestamp(how="end").strftime("%Y-%m-%d")
        recs: List[Dict[str, Any]] = []
        bflags: Dict[str, Dict[str, Any]] = {}
        bflags2: Dict[str, Dict[str, Any]] = {}
        for t, comp in companies.items():
            if not prices.has(t):
                continue
            st_key = comp.state_at(as_of)
            if st_key is None:
                continue
            ck = (t, st_key)
            if ck not in state_cache:
                try:
                    state_cache[ck] = build_statements(comp, st_key)
                except Exception as exc:
                    print(f"⚠️ {t} {st_key}: {exc}")
                    state_cache[ck] = None
            state = state_cache[ck]
            if state is None or (_days_between(state["fy_end"], as_of) or 9999) > 470:
                continue
            rec = evaluate_company_month(comp, state, prices, m, dcf_cache)
            if rec is not None:
                recs.append(rec)
            if prices.price(t, m) is not None:
                bflags[t] = buffett_flags(state, rec)
                bflags2[t] = buffett_v2_flags(state, rec)
        buffett_flags_by_month[m] = bflags
        buffett_v2_by_month[m] = bflags2

        # Universo a partes iguales (mismo sesgo de supervivencia que la estrategia)
        uni = [prices.ret(r["ticker"], m, m_next) for r in recs]
        uni = [x for x in uni if x is not None]
        ew = statistics.mean(uni) if uni else None
        ew_rets.append(ew)
        spy_r = bench_ret(bench.get("sp500"), m, m_next)
        for k, ser in bench.items():
            bench_rets[k].append(bench_ret(ser, m, m_next))

        month_sig: Dict[str, str] = {}
        month_detail: Dict[str, Dict[str, Any]] = {}
        for r in recs:
            if r.get("opportunity_tier"):
                month_sig[r["ticker"]] = r["opportunity_tier"]
                tier_counts[r["opportunity_tier"]] = tier_counts.get(r["opportunity_tier"], 0) + 1
                if r["opportunity_tier"] in STRONG:
                    month_detail[r["ticker"]] = {
                        "price": round(r["price"], 2),
                        "mcap_b": round(r["mcap"] / 1e9, 1),
                        "p_fcf": round(r["p_fcf"], 1) if r.get("p_fcf") else None,
                        "pe": round(r["forward_pe"], 1) if r.get("forward_pe") else None,
                        "discount_pct": r.get("discount_vs_base_pct"),
                        "drawdown_pct": r.get("drawdown_52w_pct"),
                        "quality": r.get("quality_score"),
                        "roic_pct": round(r["roic_pct"], 1) if r.get("roic_pct") is not None else None,
                        "split_factor": r.get("split_factor"),
                        "trend_up": r.get("trend_up"),
                    }
        signals_by_month[m] = month_sig
        detail_by_month[m] = month_detail

        for key, cfg in PORTS.items():
            picks = [r for r in recs if cfg["filter"](r)]
            picks.sort(key=cfg["sort"])
            picks = picks[: cfg["max_n"]]
            sel_by_month[key][m] = {r["ticker"] for r in picks}
            rets = []
            for r in picks:
                x = prices.ret(r["ticker"], m, m_next)
                rets.append(x if x is not None else 0.0)
            if rets:
                w = {r["ticker"]: 1.0 / len(picks) for r in picks}
                gross = statistics.mean(rets)
                port_invested[key] += 1
            else:
                w = {}
                gross = spy_r if spy_r is not None else 0.0   # sin señales: el dinero sigue en el S&P 500
            names = set(w) | set(prev_w[key])
            turnover = sum(abs(w.get(n, 0.0) - prev_w[key].get(n, 0.0)) for n in names)
            port_rets[key].append(gross - turnover * cost_pct / 100.0)
            port_holdings_n[key].append(len(w))
            prev_w[key] = w
        dates.append(str(m_next))

    # --- Estudio de señales: cada entrada NUEVA y qué pasó a 3/6/12 meses ---
    events: Dict[str, Dict[str, Any]] = {}
    recent_events: List[Dict[str, Any]] = []
    for key, cfg in PORTS.items():
        ex12_uni, ex12_spy, ex6_uni, r12 = [], [], [], []
        hits_uni = hits_spy = n_ev = 0
        for i in range(len(months) - 1):
            m = months[i]
            cur = sel_by_month[key].get(m, set())
            prev = set()
            for back in range(1, 7):  # nueva = no estaba en los 6 meses anteriores
                if i - back >= 0:
                    prev |= sel_by_month[key].get(months[i - back], set())
            for t in sorted(cur - prev):
                n_ev += 1
                fwd: Dict[str, Optional[float]] = {}
                for h in (3, 6, 12):
                    if i + h < len(months):
                        rs = prices.ret(t, m, months[i + h])
                        uni_c = 1.0
                        ok = True
                        for j in range(i, i + h):
                            if ew_rets[j] is None:
                                ok = False
                                break
                            uni_c *= 1.0 + ew_rets[j]
                        spy_c = bench_ret(bench.get("sp500"), m, months[i + h])
                        fwd[f"r{h}"] = rs
                        fwd[f"x{h}_uni"] = (rs - (uni_c - 1.0)) if (rs is not None and ok) else None
                        fwd[f"x{h}_spy"] = (rs - spy_c) if (rs is not None and spy_c is not None) else None
                if fwd.get("x12_uni") is not None:
                    ex12_uni.append(fwd["x12_uni"])
                    hits_uni += 1 if fwd["x12_uni"] > 0 else 0
                if fwd.get("x12_spy") is not None:
                    ex12_spy.append(fwd["x12_spy"])
                    hits_spy += 1 if fwd["x12_spy"] > 0 else 0
                if fwd.get("x6_uni") is not None:
                    ex6_uni.append(fwd["x6_uni"])
                if fwd.get("r12") is not None:
                    r12.append(fwd["r12"])
                if key == "fuertes":
                    recent_events.append({
                        "month": str(m), "ticker": t, "tier": signals_by_month[m].get(t),
                        "ret_12m_pct": round(fwd["r12"] * 100, 1) if fwd.get("r12") is not None else None,
                        "excess_12m_vs_universe_pct": round(fwd["x12_uni"] * 100, 1) if fwd.get("x12_uni") is not None else None,
                        **(detail_by_month.get(m, {}).get(t) or {}),
                    })

        def pct(lst: List[float], fn) -> Optional[float]:
            return round(fn(lst) * 100.0, 2) if lst else None

        events[key] = {
            "n": n_ev,
            "n_with_12m": len(ex12_uni),
            "hit_rate_vs_universe_12m_pct": round(hits_uni / len(ex12_uni) * 100.0, 1) if ex12_uni else None,
            "hit_rate_vs_sp500_12m_pct": round(hits_spy / len(ex12_spy) * 100.0, 1) if ex12_spy else None,
            "avg_excess_12m_vs_universe_pct": pct(ex12_uni, statistics.mean),
            "median_excess_12m_vs_universe_pct": pct(ex12_uni, statistics.median),
            "avg_excess_6m_vs_universe_pct": pct(ex6_uni, statistics.mean),
            "avg_return_12m_pct": pct(r12, statistics.mean),
            "worst_return_12m_pct": pct(r12, min),
            "best_return_12m_pct": pct(r12, max),
            "loss_rate_12m_pct": round(sum(1 for x in r12 if x < 0) / len(r12) * 100.0, 1) if r12 else None,
        }

    def curve(rets: List[Optional[float]]) -> List[Optional[float]]:
        eq, out = 100.0, []
        for r in rets:
            if r is not None:
                eq *= 1.0 + r
            out.append(round(eq, 2))
        return out

    half_idx = next((j for j, d in enumerate(dates) if d >= HALF_SPLIT), len(dates))
    strategies: Dict[str, Any] = {}
    for key, cfg in PORTS.items():
        ex_uni, t_uni = excess_tstat(port_rets[key], ew_rets)
        ex_spy, t_spy = excess_tstat(port_rets[key], bench_rets.get("sp500") or [])
        h1 = excess_tstat(port_rets[key][:half_idx], ew_rets[:half_idx])
        h2 = excess_tstat(port_rets[key][half_idx:], ew_rets[half_idx:])
        robust = (
            t_uni is not None and t_uni >= 2.0 and (ex_spy or -1) > 0
            and h1[0] is not None and h1[0] > 0 and (h1[1] or 0) >= 1.0
            and h2[0] is not None and h2[0] > 0 and (h2[1] or 0) >= 1.0
        )
        strategies[key] = {
            "label": cfg["label"],
            "variant": bool(cfg.get("variant")),
            "first_half": {"period": f"{dates[0] if dates else ''} → {HALF_SPLIT}", "excess_vs_universe_pct_year": h1[0], "t": h1[1]},
            "second_half": {"period": f"{HALF_SPLIT} → {dates[-1] if dates else ''}", "excess_vs_universe_pct_year": h2[0], "t": h2[1]},
            "robust": robust,
            "max_positions": cfg["max_n"],
            "stats": perf_stats(port_rets[key]),
            "months_invested": port_invested[key],
            "avg_positions": round(statistics.mean(port_holdings_n[key]), 1) if port_holdings_n[key] else 0,
            "excess_vs_universe_pct_year": ex_uni,
            "excess_vs_universe_t": t_uni,
            "excess_vs_sp500_pct_year": ex_spy,
            "excess_vs_sp500_t": t_spy,
            "equity": curve(port_rets[key]),
        }
    benchmarks: Dict[str, Any] = {
        "universo_igual_peso": {"label": "Mismo universo a partes iguales", "stats": perf_stats(ew_rets), "equity": curve(ew_rets)},
    }
    for k, sym in BENCH_SYMBOLS.items():
        rets_k = bench_rets.get(k) or []
        valid = [r for r in rets_k if r is not None]
        benchmarks[k] = {
            "label": "S&P 500 (SPY)" if k == "sp500" else "MSCI World (URTH)",
            "symbol": sym,
            "stats": perf_stats(valid),
            "equity": curve(rets_k),
        }

    buffett: Dict[str, Any] = {"rules": BUFFETT_RULES, "validation": BUFFETT_VALIDATION, "registered": "2026-11-29"}
    v2_sin_top = {
        m: {t: f for t, f in fl.items() if t not in ROBUSTNESS_EXCLUDE} for m, fl in buffett_v2_by_month.items()
    }
    for bkey, need_price, blabel, flags_src, max_pos in (
        ("buffett_real", True, "Buffett v1 (15 empresas): reglas iniciales", buffett_flags_by_month, 15),
        ("buffett_sin_precio", False, "Diagnóstico v1: los mismos negocios a cualquier precio", buffett_flags_by_month, 15),
        ("buffett_v2_8", True, "Buffett v2 (la app): 8 empresas, venta solo por 2 fallos", buffett_v2_by_month, 8),
        ("buffett_v2_15", True, "Buffett v2 con 15 empresas", buffett_v2_by_month, 15),
        ("buffett_v2_8_sin_top4", True, "Robustez: Buffett v2 (8) sin Apple, Microsoft, Oracle ni Intuit", v2_sin_top, 8),
        ("buffett_v2_15_sin_top4", True, "Robustez: Buffett v2 (15) sin Apple, Microsoft, Oracle ni Intuit", v2_sin_top, 15),
        ("buffett_v2_8_sin_top10", True, "Robustez: Buffett v2 (8) sin las 10 que más subieron",
         {m: {t: f for t, f in fl.items() if t not in set(top10)} for m, fl in buffett_v2_by_month.items()}, 8),
    ):
        sim = simulate_buffett(months, flags_src,
                               prices, bench.get("sp500"), ew_rets, require_fair_price=need_price,
                               cost_pct=cost_pct, max_positions=max_pos)
        b_rets = sim["rets"]
        ex_u, t_u = excess_tstat(b_rets, ew_rets)
        ex_s, t_s = excess_tstat(b_rets, bench_rets.get("sp500") or [])
        h1 = excess_tstat(b_rets[:half_idx], ew_rets[:half_idx])
        h2 = excess_tstat(b_rets[half_idx:], ew_rets[half_idx:])
        entry = {
            "label": blabel,
            "stats": perf_stats(b_rets),
            "avg_positions": sim["avg_positions"],
            "excess_vs_universe_pct_year": ex_u, "excess_vs_universe_t": t_u,
            "excess_vs_sp500_pct_year": ex_s, "excess_vs_sp500_t": t_s,
            "first_half": {"excess_vs_universe_pct_year": h1[0], "t": h1[1]},
            "second_half": {"excess_vs_universe_pct_year": h2[0], "t": h2[1]},
            "events": sim["events"],
            "buys": sim["buys"],
            "sells": sim["sells"],
            "final_holdings": sim["final_holdings"],
            "equity": curve(b_rets),
        }
        entry["verdict"] = decide_buffett_verdict(entry, benchmarks["sp500"]["stats"])
        sp_c = benchmarks["sp500"]["stats"].get("cagr_pct")
        my_c = entry["stats"].get("cagr_pct")
        entry["vs_index"] = (
            "MEJOR" if (my_c is not None and sp_c is not None and my_c >= sp_c + 1.0)
            else "SIMILAR" if (my_c is not None and sp_c is not None and my_c >= sp_c - 1.0)
            else "PEOR"
        )
        buffett[bkey] = entry
    buffett["app_strategy"] = APP_STRATEGY
    buffett["rules_v2"] = br.RULES

    experiments: List[Dict[str, Any]] = []

    def exp_row(key: str, label: str, rets: List[Optional[float]], exclusion: str, extra: Optional[Dict[str, Any]] = None):
        st = perf_stats([r for r in rets if r is not None]) if any(r is not None for r in rets) else perf_stats([])
        ex_s, t_s = excess_tstat(rets, bench_rets.get("sp500") or [])
        h1 = excess_tstat(rets[:half_idx], (bench_rets.get("sp500") or [])[:half_idx])
        h2 = excess_tstat(rets[half_idx:], (bench_rets.get("sp500") or [])[half_idx:])
        row = {"key": key, "label": label, "exclusion": exclusion, "stats": st,
               "excess_vs_sp500_pct_year": ex_s, "t": t_s,
               "first_half_excess_vs_sp500": h1[0], "second_half_excess_vs_sp500": h2[0],
               "equity": curve(rets)}
        row.update(extra or {})
        experiments.append(row)

    for key, cfg in PORTS.items():
        if not cfg.get("experiment"):
            continue
        exp_row(key, cfg["label"], port_rets[key], cfg["exclusion"], {"avg_positions": strategies[key]["avg_positions"]})
        base = key.split("_sin_")[0]
        if base in LEVERAGED_EXPERIMENTS:
            exp_row(key + "_x1.5", cfg["label"] + f" · con dinero prestado x{LEVERAGE:g}", leverage_rets(port_rets[key]), cfg["exclusion"])
    exp_row("sp500_x1.5", f"S&P 500 con dinero prestado x{LEVERAGE:g}", leverage_rets(bench_rets.get("sp500") or []), "completa")

    recent_events.sort(key=lambda e: e["month"], reverse=True)
    res = {
        "experiments": experiments,
        "experiments_top10_excluded": top10,
        "buffett": buffett,
        "strategies": strategies,
        "benchmarks": benchmarks,
        "events": events,
        "dates": dates,
        "period": {"start": str(months[0]), "end": str(months[-1]), "months": len(months) - 1},
        "tier_counts": tier_counts,
        "recent_strong_events": recent_events[:40],
        "all_strong_events": recent_events,
        "robust_variants": [k for k, v in strategies.items() if v.get("variant") and v.get("robust")],
        "last_month_signals": [
            {"ticker": t, "tier": tier}
            for t, tier in sorted(signals_by_month.get(months[-2], {}).items(), key=lambda x: x[1])
            if tier in ("ENTRADA_YA", "GANGA")
        ][:30],
    }
    res["verdict"] = decide_verdict(res)
    return res


def get_bt_universe() -> List[str]:
    import universe as u

    try:
        base = u._load_us_indices(include_smallcap=False)
    except Exception as exc:
        print(f"⚠️ Universo vivo no disponible ({exc}); uso listas internas")
        base = []
    extra = [t for t in (u.ELITE_CORE + u.US_FALLBACK_EXTRA) if u.detect_region(t) == "EE. UU."]
    out: List[str] = []
    seen = set()
    for t in base + extra:
        t = t.strip().upper()
        if not t or "." in t or t in seen or u.detect_region(t) != "EE. UU.":
            continue
        seen.add(t)
        out.append(t)
    return out[:BT_MAX_TICKERS]


def load_companies(tickers: List[str]) -> Tuple[Dict[str, Company], List[str]]:
    cik_map, err = o10._load_sec_cik_map()
    if not cik_map:
        raise RuntimeError(f"Índice CIK de la SEC no disponible: {err}")
    jobs = {}
    missing: List[str] = []
    for t in tickers:
        cik = cik_map.get(t) or cik_map.get(t.replace("-", ".")) or cik_map.get(t.replace(".", "-"))
        if cik:
            jobs[t] = cik
        else:
            missing.append(t)
    companies: Dict[str, Company] = {}
    failed: List[str] = []
    done = 0
    with ThreadPoolExecutor(max_workers=BT_WORKERS) as ex:
        futs = {ex.submit(fetch_company, t, cik): t for t, cik in jobs.items()}
        for fut in as_completed(futs):
            t = futs[fut]
            done += 1
            try:
                comp = fut.result()
                if comp is not None:
                    companies[t] = comp
                else:
                    failed.append(t)
            except Exception as exc:
                failed.append(t)
                print(f"⚠️ SEC {t}: {str(exc)[:90]}")
            if done % 50 == 0:
                print(f"  SEC: {done}/{len(jobs)} ({len(companies)} válidas)")
    return companies, missing + failed


def main() -> None:
    t0 = time.time()
    print(f"🧪 Backtest Radar Cocodrilo {BACKTEST_VERSION} (escáner {bs.SCANNER_VERSION})")
    tickers = get_bt_universe()
    print(f"Universo EE. UU.: {len(tickers)} empresas")
    companies, skipped = load_companies(tickers)
    print(f"✅ Cuentas SEC válidas: {len(companies)} (omitidas {len(skipped)}) en {round(time.time() - t0)}s")
    sym = sorted(companies.keys())
    prices = download_prices(sym + list(BENCH_SYMBOLS.values()))
    bench = {k: (prices.adj[s] if s in prices.adj.columns else None) for k, s in BENCH_SYMBOLS.items()}
    with_prices = [t for t in sym if prices.has(t)]
    print(f"✅ Precios: {len(with_prices)} empresas con histórico")
    res = run_backtest({t: companies[t] for t in with_prices}, prices, bench)
    payload = {
        "backtest_version": BACKTEST_VERSION,
        "scanner_version": bs.SCANNER_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "elapsed_sec": round(time.time() - t0),
        "universe": {
            "requested": len(tickers),
            "with_sec_data": len(companies),
            "with_prices": len(with_prices),
            "description": "S&P 500 + S&P 400 actuales (solo EE. UU.)",
        },
        "assumptions": {
            "rebalance": "mensual, a partes iguales",
            "cost_per_trade_pct": BT_COST_PCT,
            "min_market_cap_usd": BT_MIN_MCAP_USD,
            "cash_when_no_signal": "S&P 500 (SPY)",
            "discount_rate_pct": bs.BASE_DISCOUNT_PCT,
            "margin_of_safety_pct": bs.MARGIN_OF_SAFETY_PCT,
        },
        "limitations": [
            "Solo empresas de EE. UU. (la SEC no tiene las cuentas europeas ni asiáticas).",
            "Universo de empresas que HOY están en los índices: faltan las quebradas o excluidas (sesgo de supervivencia). "
            "Por eso la comparación principal es contra el mismo universo a partes iguales.",
            "Sin histórico de previsiones ni revisiones de analistas, noticias ni IA: se prueba el motor cuantitativo.",
            "Se usa el PER actual como sustituto del PER futuro.",
            "Precios de cierre mensuales; el resultado real dependerá de cuándo compres y de tu disciplina.",
            "Rentabilidades pasadas no garantizan rentabilidades futuras.",
        ],
        **res,
    }
    OUT_BACKTEST_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_BACKTEST_JSON.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    v = payload["verdict"]
    s = payload["strategies"]["fuertes"]["stats"]
    b = payload["benchmarks"]["sp500"]["stats"]
    u = payload["benchmarks"]["universo_igual_peso"]["stats"]
    print(f"💾 {OUT_BACKTEST_JSON} | Veredicto: {v['code']} | Fuertes CAGR {s['cagr_pct']}% vs S&P {b['cagr_pct']}% vs universo {u['cagr_pct']}%")
    for r in v["reasons"]:
        print("   " + r)
    for bk in ("buffett_real", "buffett_sin_precio", "buffett_v2_8", "buffett_v2_15", "buffett_v2_8_sin_top4", "buffett_v2_15_sin_top4"):
        bb = payload["buffett"][bk]
        print(f"🎩 {bk}: {bb['verdict']['code']} | CAGR {bb['stats']['cagr_pct']}% | vs universo {bb['excess_vs_universe_pct_year']} (t={bb['excess_vs_universe_t']}) | compras {bb['events']['n']}")
        for r in bb["verdict"]["reasons"]:
            print("     " + r)
    print(f"⏱️ {round(time.time() - t0)}s")


if __name__ == "__main__":
    main()
