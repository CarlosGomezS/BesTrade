"""Tests del backtest (sin red): datos sintéticos con el formato real de SEC CompanyFacts y de yfinance.

Ejecutar: python -m unittest scanner/test_backtest.py -v
"""

from __future__ import annotations

import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd

SCANNER_DIR = Path(__file__).resolve().parent
if str(SCANNER_DIR) not in sys.path:
    sys.path.insert(0, str(SCANNER_DIR))

try:
    import yfinance  # noqa: F401
except ImportError:  # pragma: no cover
    stub = types.ModuleType("yfinance")
    stub.Ticker = object
    sys.modules["yfinance"] = stub

import backtest as bt  # noqa: E402
import buffett_scanner as bs  # noqa: E402


def _fact(end: str, filed: str, val: float, form: str = "10-K", start: str | None = None, duration: bool = True) -> dict:
    d = {"end": end, "filed": filed, "val": val, "form": form, "fy": int(end[:4]), "fp": "FY"}
    if duration:
        d["start"] = start or f"{int(end[:4]) - 1}-{end[5:]}"
        # inicio = día siguiente al cierre anterior
        d["start"] = (pd.Timestamp(d["start"]) + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    return d


def make_facts(
    years: range = range(2010, 2026),
    rev0: float = 10e9,
    growth: float = 0.06,
    op_margin: float = 0.25,
    shares: float = 1e9,
    split_year: int | None = None,
    split_ratio: float = 4.0,
    overrides: dict | None = None,
) -> dict:
    """Empresa sintética con cierre fiscal 31-dic y 10-K publicado el 1 de marzo siguiente."""
    overrides = overrides or {}
    g: dict = {}

    def add(tag: str, unit: str, item: dict) -> None:
        g.setdefault(tag, {"units": {unit: []}})["units"][unit].append(item)

    def year_vals(i: int, y: int) -> dict:
        rev = rev0 * (1 + growth) ** i
        vals = {
            "RevenueFromContractWithCustomerExcludingAssessedTax": rev,
            "OperatingIncomeLoss": rev * op_margin,
            "NetIncomeLoss": rev * op_margin * 0.78,
            "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest": rev * op_margin * 0.98,
            "IncomeTaxExpenseBenefit": rev * op_margin * 0.2,
            "NetCashProvidedByUsedInOperatingActivities": rev * op_margin * 0.95,
            "PaymentsToAcquirePropertyPlantAndEquipment": rev * 0.04,
            "ShareBasedCompensation": rev * 0.005,
            "DepreciationDepletionAndAmortization": rev * 0.03,
        }
        return {tag: overrides.get((tag, y), v) for tag, v in vals.items()}, rev

    for i, y in enumerate(years):
        end = f"{y}-12-31"
        filed = f"{y + 1}-03-01"
        vals, rev = year_vals(i, y)
        prev_vals = year_vals(i - 1, y - 1)[0] if i > 0 else {}
        for tag, v in vals.items():
            add(tag, "USD", _fact(end, filed, v))
            # Cada 10-K repite el año anterior como comparativo (mismo valor)
            if tag in prev_vals:
                add(tag, "USD", _fact(f"{y - 1}-12-31", filed, prev_vals[tag]))
            # Un 10-Q que NUNCA debe usarse
            add(tag, "USD", _fact(f"{y}-06-30", f"{y}-08-01", v * 10, form="10-Q", start=f"{y}-01-01"))
        sh = shares
        if split_year is not None and y < split_year:
            sh = shares / split_ratio  # antes del split había menos acciones
        add("WeightedAverageNumberOfDilutedSharesOutstanding", "shares", _fact(end, filed, sh))
        for tag, v in {
            "StockholdersEquity": rev * 0.8,
            "CashAndCashEquivalentsAtCarryingValue": rev * 0.15,
            "LongTermDebtNoncurrent": rev * 0.2,
        }.items():
            add(tag, "USD", _fact(end, filed, v, duration=False))
    return {"facts": {"us-gaap": g}}


def make_prices(tickers_paths: dict, start: str = "2012-01", end: str = "2026-10", splits: dict | None = None) -> bt.PriceBook:
    idx = pd.period_range(start, end, freq="M")
    close = pd.DataFrame({t: list(p)[: len(idx)] for t, p in tickers_paths.items()}, index=idx)
    adj = close.copy()
    divs = pd.DataFrame(0.0, index=idx, columns=close.columns)
    spl = pd.DataFrame(0.0, index=idx, columns=close.columns)
    for t, (month, ratio) in (splits or {}).items():
        spl.at[pd.Period(month, freq="M"), t] = ratio
    return bt.PriceBook(close, adj, divs, spl)


class TestPointInTime(unittest.TestCase):
    def test_extract_pit_only_annual_10k_and_no_lookahead(self):
        facts = make_facts(overrides={("RevenueFromContractWithCustomerExcludingAssessedTax", 2020): 99e9})
        us = facts["facts"]["us-gaap"]
        ser = bt.extract_pit(us, bt.DURATION_TAGS["revenue"], "USD", duration=True)
        self.assertNotIn("2020-06-30", ser)                    # 10-Q excluido
        # El ingreso de 2020 se publicó el 2021-03-01: antes de esa fecha no se conoce
        self.assertIsNone(bt.pit_value(ser, "2020-12-31", "2021-02-28"))
        self.assertEqual(bt.pit_value(ser, "2020-12-31", "2021-03-01"), 99e9)

    def test_restatement_uses_value_known_at_the_time(self):
        facts = make_facts()
        us = facts["facts"]["us-gaap"]
        # Corrección (10-K/A) del ingreso de 2018 publicada en 2020: antes de 2020 manda el original
        us["RevenueFromContractWithCustomerExcludingAssessedTax"]["units"]["USD"].append(
            _fact("2018-12-31", "2020-05-01", 1.0, form="10-K/A")
        )
        ser = bt.extract_pit(us, bt.DURATION_TAGS["revenue"], "USD", duration=True)
        orig = bt.pit_value(ser, "2018-12-31", "2019-12-31")
        self.assertGreater(orig, 1e9)
        self.assertEqual(bt.pit_value(ser, "2018-12-31", "2020-06-01"), 1.0)

    def test_company_states_and_known_fy(self):
        comp = bt.Company("ACME", make_facts(), sic="7372")
        self.assertEqual(comp.profile, "tech")
        self.assertEqual(comp.state_at("2016-02-15"), "2015-03-01")
        self.assertEqual(comp.known_fy_ends("2016-02-15")[0], "2014-12-31")
        self.assertEqual(comp.known_fy_ends("2016-03-02")[0], "2015-12-31")
        self.assertEqual(len(comp.known_fy_ends("2020-06-30")), 4)

    def test_build_statements_matches_scanner_metrics(self):
        comp = bt.Company("ACME", make_facts(), sic="3714")
        st = bt.build_statements(comp, "2020-03-01")
        self.assertEqual(st["fy_end"], "2019-12-31")
        stm = st["stm"]
        self.assertEqual(stm["fcf_years_pos"], 4)
        self.assertAlmostEqual(stm["rev_cagr_pct"], 6.0, places=4)
        self.assertAlmostEqual(st["operating_margin_pct"], 25.0, places=6)
        self.assertGreater(stm["roic_pct"], 10.0)
        self.assertLess(stm["net_debt_ebitda"], 1.0)
        self.assertFalse(st["is_cyclical_risk"])
        # Cuentas demasiado viejas -> sin estado
        self.assertIsNone(bt.build_statements(comp, "2028-01-01"))

    def test_sic_profiles(self):
        self.assertEqual(bt.sic_to_profile("6022")[2], "financial")
        self.assertEqual(bt.sic_to_profile("5331")[2], "retail")
        self.assertEqual(bt.sic_to_profile("7372")[2], "tech")
        self.assertEqual(bt.sic_to_profile(None)[2], "general")


class TestPricesAndSplits(unittest.TestCase):
    def test_split_factor_keeps_market_cap_continuous(self):
        # Split 4:1 en agosto de 2020. Precio ajustado: antes del split se divide entre 4.
        n = len(pd.period_range("2012-01", "2026-10", freq="M"))
        prices = make_prices({"SPLT": [25.0] * n}, splits={"SPLT": ("2020-08", 4.0)})
        comp = bt.Company("SPLT", make_facts(split_year=2020), sic="3714")
        st_2019 = bt.build_statements(comp, "2020-03-01")   # acciones pre-split (250M)
        st_2021 = bt.build_statements(comp, "2022-03-01")   # acciones post-split (1.000M)
        f19 = prices.split_factor_after("SPLT", st_2019["shares_filed"])
        f21 = prices.split_factor_after("SPLT", st_2021["shares_filed"])
        self.assertEqual(f19, 4.0)
        self.assertEqual(f21, 1.0)
        self.assertAlmostEqual(st_2019["shares"] * f19, st_2021["shares"] * f21)

    def test_download_prices_parses_yfinance_format_with_duplicates(self):
        idx = pd.to_datetime(["2020-01-01", "2020-02-01", "2020-02-14", "2020-03-01"])
        cols = pd.MultiIndex.from_product([["Adj Close", "Close", "Dividends", "Stock Splits", "Volume"], ["AAA", "BBB"]])
        df = pd.DataFrame(float("nan"), index=idx, columns=cols)
        for t in ("AAA", "BBB"):
            df[("Close", t)] = [10.0, 11.0, float("nan"), 12.0]
            df[("Adj Close", t)] = [9.0, 10.0, float("nan"), 11.0]
            df[("Dividends", t)] = [0.0, 0.1, 0.2, 0.0]
            df[("Stock Splits", t)] = [0.0, 0.0, 0.0, 0.0]
        df[("Stock Splits", "BBB")] = [0.0, 0.0, 2.0, 0.0]
        import yfinance as yf
        with patch.object(yf, "download", return_value=df), patch.object(bt.time, "sleep", lambda s: None):
            pb = bt.download_prices(["AAA", "BBB"])
        feb = pd.Period("2020-02", freq="M")
        self.assertEqual(pb.price("AAA", feb), 11.0)                     # fila duplicada sin precio ignorada
        self.assertAlmostEqual(float(pb.divs.at[feb, "AAA"]), 0.3)       # dividendos del mes sumados
        self.assertEqual(pb.split_factor_after("BBB", "2019-12-31"), 2.0)
        self.assertEqual(pb.split_factor_after("AAA", "2019-12-31"), 1.0)
        self.assertAlmostEqual(pb.ret("AAA", feb, pd.Period("2020-03", freq="M")), 0.1)


class TestStatsAndVerdict(unittest.TestCase):
    def test_perf_stats(self):
        st = bt.perf_stats([0.01] * 12)
        self.assertAlmostEqual(st["cagr_pct"], 12.68, places=2)
        self.assertEqual(st["max_dd_pct"], 0.0)
        st2 = bt.perf_stats([0.10, -0.50, 0.20])
        self.assertAlmostEqual(st2["max_dd_pct"], -50.0, places=6)
        self.assertEqual(bt.perf_stats([])["months"], 0)

    def test_excess_tstat(self):
        ex, t = bt.excess_tstat([0.02, 0.01] * 12, [0.01, 0.005] * 12)
        self.assertGreater(ex, 0)
        self.assertGreater(t, 2)
        self.assertEqual(bt.excess_tstat([0.01] * 5, [0.0] * 5), (None, None))

    def _res(self, cagr, ew, spy, t, n, hit, dd=-30.0, spy_dd=-25.0):
        return {
            "strategies": {"fuertes": {"stats": {"cagr_pct": cagr, "max_dd_pct": dd}, "excess_vs_universe_t": t}},
            "benchmarks": {
                "universo_igual_peso": {"stats": {"cagr_pct": ew}},
                "sp500": {"stats": {"cagr_pct": spy, "max_dd_pct": spy_dd}},
            },
            "events": {"fuertes": {"n": n, "hit_rate_vs_universe_12m_pct": hit}},
        }

    def test_verdict_rules(self):
        self.assertEqual(bt.decide_verdict(self._res(16, 12, 13, 2.5, 120, 58))["code"], "VALIDADA")
        self.assertEqual(bt.decide_verdict(self._res(15, 12, 16, 1.4, 90, 51))["code"], "PROMETEDORA")
        self.assertEqual(bt.decide_verdict(self._res(10, 12, 13, -0.5, 200, 45))["code"], "NO_VALIDADA")
        # Pocas señales nunca validan
        self.assertNotEqual(bt.decide_verdict(self._res(20, 12, 13, 3.0, 20, 70))["code"], "VALIDADA")
        # Caída máxima mucho peor que el S&P 500 impide VALIDADA
        self.assertNotEqual(bt.decide_verdict(self._res(20, 12, 13, 3.0, 120, 70, dd=-60, spy_dd=-25))["code"], "VALIDADA")


class TestEndToEnd(unittest.TestCase):
    def test_run_backtest_synthetic_universe(self):
        months = pd.period_range("2012-01", "2026-10", freq="M")
        n = len(months)
        # BARATA: gran negocio que cae un 40% en 2019 (P/FCF bajo) y luego se recupera con fuerza
        cheap = []
        for i, m in enumerate(months):
            base = 40.0 * (1.008 ** i)
            if pd.Period("2019-01", freq="M") <= m <= pd.Period("2019-12", freq="M"):
                base *= 0.55
            cheap.append(base)
        # CARA: mismo negocio, siempre carísima (P/FCF > 60) -> nunca debe dar señal
        expensive = [400.0 * (1.006 ** i) for i in range(n)]
        flat = [30.0] * n
        spy = [100.0 * (1.007 ** i) for i in range(n)]
        urth = [60.0 * (1.006 ** i) for i in range(n)]
        prices = make_prices({"CHEAP": cheap, "EXPN": expensive, "FLAT": flat, "SPY": spy, "URTH": urth})
        comps = {
            "CHEAP": bt.Company("CHEAP", make_facts(shares=1e9, op_margin=0.30, growth=0.08), sic="3714"),
            "EXPN": bt.Company("EXPN", make_facts(shares=1e9, op_margin=0.30, growth=0.08), sic="3714"),
            "FLAT": bt.Company("FLAT", make_facts(shares=1e9, op_margin=0.02, growth=-0.03), sic="3714"),
        }
        bench = {"sp500": prices.adj["SPY"], "msci_world": prices.adj["URTH"]}
        with patch.object(bt, "datetime") as dt_mock:
            dt_mock.now.return_value = pd.Timestamp("2026-11-15", tz="UTC").to_pydatetime()
            dt_mock.strptime = __import__("datetime").datetime.strptime
            res = bt.run_backtest(comps, prices, bench, start="2014-01")

        self.assertIn(res["verdict"]["code"], ("VALIDADA", "PROMETEDORA", "NO_VALIDADA"))
        self.assertEqual(len(res["dates"]), len(res["strategies"]["fuertes"]["equity"]))
        # Ninguna señal para la cara ni para la mediocre
        hits = {e["ticker"] for e in res["recent_strong_events"]}
        self.assertIn("CHEAP", hits)
        self.assertNotIn("EXPN", hits)
        self.assertNotIn("FLAT", hits)
        self.assertGreater(res["events"]["fuertes"]["n"], 0)
        self.assertGreater(res["strategies"]["fuertes"]["months_invested"], 0)
        # Sin señales el dinero está en el S&P 500 -> en los meses sin señal la estrategia = SPY menos costes
        st = res["strategies"]["fuertes"]["stats"]
        self.assertIsNotNone(st["cagr_pct"])
        self.assertEqual(res["benchmarks"]["sp500"]["stats"]["months"], res["period"]["months"])
        # Variantes predefinidas evaluadas por mitades, con diagnóstico de cada señal fuerte
        for k in ("v_fuertes_tendencia", "v_amplia_tendencia", "v_calidad_precio_justo", "v_calidad_tendencia"):
            self.assertIn(k, res["strategies"])
            self.assertIsInstance(res["strategies"][k]["robust"], bool)
            self.assertIn("first_half", res["strategies"][k])
        ev = [e for e in res["all_strong_events"] if e["ticker"] == "CHEAP"][0]
        self.assertEqual(ev["split_factor"], 1.0)
        self.assertLess(ev["p_fcf"], 15)
        self.assertIsInstance(res["robust_variants"], list)
        self.assertEqual(res["buffett"]["app_strategy"], "buffett_v2_8")
        keys = {e["key"] for e in res["experiments"]}
        for k in ("x_mom20", "x_mom20_sin_top4", "x_mom20_sin_top10", "x_cal_mom_sin_top10_x1.5", "x_baja_vol", "sp500_x1.5"):
            self.assertIn(k, keys)
        self.assertLessEqual(len(res["experiments_top10_excluded"]), 10)
        for bk in ("buffett_v2_8_sin_top4", "buffett_v2_15_sin_top4", "buffett_v2_8_sin_top10"):
            self.assertIn(bk, res["buffett"])
            self.assertFalse(set(b["ticker"] for b in res["buffett"][bk]["buys"]) & set(bt.ROBUSTNESS_EXCLUDE))
        self.assertIn(res["buffett"]["buffett_v2_8"]["vs_index"], ("MEJOR", "SIMILAR", "PEOR"))
        self.assertIn("CHEAP", [b["ticker"] for b in res["buffett"]["buffett_v2_8"]["buys"]])
        self.assertNotIn("FLAT", [b["ticker"] for b in res["buffett"]["buffett_v2_8"]["buys"]])
        for bk in ("buffett_real", "buffett_sin_precio", "buffett_v2_8", "buffett_v2_15"):
            self.assertIn(res["buffett"][bk]["verdict"]["code"], ("VALIDADA", "PROMETEDORA", "NO_VALIDADA"))
            self.assertEqual(len(res["buffett"][bk]["equity"]), len(res["dates"]))
        self.assertIn("CHEAP", [b["ticker"] for b in res["buffett"]["buffett_real"]["buys"]])
        self.assertNotIn("FLAT", [b["ticker"] for b in res["buffett"]["buffett_real"]["buys"]])


class TestScannerSizing(unittest.TestCase):
    def test_position_sizing_follows_backtest_verdict(self):
        rec = {"opportunity_tier": "ENTRADA_YA", "oro_puro": False}
        self.assertEqual(bs.recommended_position_pct(rec, "VALIDADA"), 3.0)
        self.assertEqual(bs.recommended_position_pct(rec, "PROMETEDORA"), 1.5)
        self.assertEqual(bs.recommended_position_pct(rec, "NO_VALIDADA"), 0.0)
        self.assertEqual(bs.recommended_position_pct({"opportunity_tier": "BUENA"}, "VALIDADA"), 0.0)
        self.assertEqual(bs.recommended_position_pct({"opportunity_tier": "GANGA", "oro_puro": True}, "VALIDADA"), 4.0)

    def test_load_backtest_verdict(self):
        import json
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "backtest.json"
            self.assertEqual(bs.load_backtest_verdict(p), "PENDIENTE")
            p.write_text(json.dumps({"verdict": {"code": "VALIDADA"}}), encoding="utf-8")
            self.assertEqual(bs.load_backtest_verdict(p), "VALIDADA")
            p.write_text(json.dumps({"verdict": {"code": "RARO"}}), encoding="utf-8")
            self.assertEqual(bs.load_backtest_verdict(p), "PENDIENTE")

    def test_official_verification_and_country_risk(self):
        rec = {"sec_verified": None}
        self.assertEqual(bs.enforce_official_verification(rec, "ENTRADA_YA"), "MUY_BUENA")
        self.assertEqual(bs.enforce_official_verification({"sec_verified": None}, "GANGA"), "MUY_BUENA")
        self.assertEqual(bs.enforce_official_verification({"sec_verified": True}, "GANGA"), "GANGA")
        self.assertEqual(bs.enforce_official_verification({"sec_verified": None}, "BUENA"), "BUENA")
        self.assertIn("Sin verificación oficial", " ".join(rec["oracle_flags"]))
        self.assertEqual(bs.country_risk_premium_pct("China", "CNY"), 3.0)
        self.assertEqual(bs.country_risk_premium_pct("Ireland", "CNY"), 3.0)   # caso PDD
        self.assertEqual(bs.country_risk_premium_pct("United States", "USD"), 0.0)
        cheap_dcf = bs.compute_conservative_dcf(1e9, 1e8, 0.0, 8.0, 6.0, discount_pct=10.0)
        risky_dcf = bs.compute_conservative_dcf(1e9, 1e8, 0.0, 8.0, 6.0, discount_pct=13.0)
        self.assertLess(risky_dcf["intrinsic_base"], cheap_dcf["intrinsic_base"])
        self.assertEqual(risky_dcf["discount_rate_pct"], 13.0)

    def test_roic_above_100_not_full_points(self):
        base = {
            "sector_profile": "general", "operating_margin_pct": 25.0, "fcf_years_pos": 4, "fcf_years_total": 4,
            "net_debt_ebitda": 0.2, "eps_cagr_pct": 12.0, "share_change_pct": -3.0, "dividend_yield_pct": 1.0,
        }
        normal = bs.score_company(dict(base, roic_pct=40.0))
        silly = bs.score_company(dict(base, roic_pct=250.0))
        self.assertEqual(normal["score_breakdown"]["roic"], 100)
        self.assertEqual(silly["score_breakdown"]["roic"], 56)
        self.assertLess(silly["quality_score"], normal["quality_score"])


class TestBuffettReal(unittest.TestCase):
    def _flags(self, wonderful=True, fair=True, broken=False, q=95):
        return {"wonderful": wonderful, "fair": fair, "broken": broken, "quality": q, "disc": 5.0}

    def test_buy_hold_and_sell_only_on_broken_thesis(self):
        months = list(pd.period_range("2014-01", "2016-12", freq="M"))
        n = len(months) + 40
        prices = make_prices({"GOOD": [10 * 1.02 ** i for i in range(n)], "BAD": [10.0] * n, "SPY": [100.0] * n},
                             start="2014-01", end=str(pd.period_range("2014-01", periods=n, freq="M")[-1]))
        flags = {}
        for i, m in enumerate(months):
            flags[m] = {"GOOD": self._flags(fair=(i == 0)),          # solo barata el primer mes
                        "BAD": self._flags(broken=(i >= 6))}          # su tesis se rompe en el mes 6
        sim = bt.simulate_buffett(months, flags, prices, prices.adj["SPY"], [0.0] * len(months), cost_pct=0.0)
        bought = [b["ticker"] for b in sim["buys"]]
        self.assertEqual(sorted(bought), ["BAD", "GOOD"])
        self.assertIn("GOOD", sim["final_holdings"])                  # se mantiene aunque ya no esté barata
        self.assertEqual([x["ticker"] for x in sim["sells"]], ["BAD"])
        self.assertEqual(sim["sells"][0]["reason"], "tesis rota")
        st = bt.perf_stats(sim["rets"])
        self.assertGreater(st["cagr_pct"], 0)

    def test_no_buy_if_not_fair_price(self):
        months = list(pd.period_range("2014-01", "2014-12", freq="M"))
        prices = make_prices({"PRICY": [10.0] * 30, "SPY": [100.0] * 30}, start="2014-01", end="2016-06")
        flags = {m: {"PRICY": self._flags(fair=False)} for m in months}
        self.assertEqual(bt.simulate_buffett(months, flags, prices, prices.adj["SPY"], [0.0] * 12)["buys"], [])
        self.assertEqual(len(bt.simulate_buffett(months, flags, prices, prices.adj["SPY"], [0.0] * 12,
                                                 require_fair_price=False)["buys"]), 1)

    def test_buffett_flags_rules(self):
        comp = bt.Company("ACME", make_facts(op_margin=0.30, growth=0.08), sic="3714")
        st = bt.build_statements(comp, "2020-03-01")
        self.assertGreaterEqual(len(st["roic_years"]), 3)
        rec_ok = {"passes_quality": True, "quality_score": 95, "discount_vs_base_pct": 10.0, "p_fcf": 30.0}
        f = bt.buffett_flags(st, rec_ok)
        self.assertTrue(f["wonderful"]) ; self.assertTrue(f["fair"]) ; self.assertFalse(f["broken"])
        self.assertFalse(bt.buffett_flags(st, dict(rec_ok, discount_vs_base_pct=-20.0))["fair"])
        self.assertTrue(bt.buffett_flags(st, dict(rec_ok, discount_vs_base_pct=-20.0, p_fcf=18.0))["fair"])
        weak = bt.build_statements(bt.Company("WEAK", make_facts(op_margin=0.05, growth=0.02), sic="3714"), "2020-03-01")
        fw = bt.buffett_flags(weak, rec_ok)
        self.assertFalse(fw["wonderful"]) ; self.assertTrue(fw["broken"])


class TestExperiments(unittest.TestCase):
    def test_leverage_and_momentum(self):
        self.assertAlmostEqual(bt.leverage_rets([0.02])[0], 1.5 * 0.02 - 0.5 * 0.04 / 12)
        self.assertEqual(bt.leverage_rets([-0.9])[0], -1.0)          # nunca más de -100%
        self.assertIsNone(bt.leverage_rets([None])[0])
        n = len(pd.period_range("2012-01", "2026-10", freq="M"))
        pb = make_prices({"UP": [100 * 1.02 ** i for i in range(n)], "FLAT": [50.0] * n})
        m = pd.Period("2015-06", freq="M")
        self.assertAlmostEqual(pb.momentum_12_1("UP", m), 1.02 ** 11 - 1, places=9)
        self.assertAlmostEqual(pb.momentum_12_1("FLAT", m), 0.0)
        self.assertAlmostEqual(pb.vol_12m("FLAT", m), 0.0)
        self.assertIsNone(pb.momentum_12_1("UP", pd.Period("2012-06", freq="M")))
        months = list(pd.period_range("2014-01", "2026-10", freq="M"))
        self.assertEqual(bt.top_performers(pb, ["UP", "FLAT"], months, 1), ["UP"])
        ex = bt.build_experiments(["UP"])
        self.assertFalse(ex["x_mom20_sin_top10"]["filter"]({"ticker": "UP", "mom_12_1": 0.5}))
        self.assertTrue(ex["x_mom20"]["filter"]({"ticker": "UP", "mom_12_1": 0.5}))
        self.assertFalse(ex["x_mom20_sin_top4"]["filter"]({"ticker": "AAPL", "mom_12_1": 0.5}))


class TestAlertWording(unittest.TestCase):
    def test_no_buy_order_until_validated(self):
        not_ok = bs.strong_alert_wording("NO_VALIDADA")
        self.assertNotIn("ENTRAR YA", not_ok["header"] + not_ok["item"] + not_ok["push"])
        self.assertIn("NO demuestra", not_ok["footer"])
        self.assertEqual(not_ok["validated"], "")
        self.assertNotIn("ENTRAR YA", bs.strong_alert_wording("PENDIENTE")["push"])
        ok = bs.strong_alert_wording("VALIDADA")
        self.assertIn("ENTRAR YA", ok["header"])
        self.assertTrue(ok["validated"])
        rec = {"ticker": "ACME", "name": "Acme", "region": "EE. UU.", "price": 10.0, "currency": "USD",
               "drawdown_52w_pct": -30.0, "quality_score": 95, "roic_pct": 20.0, "net_debt_ebitda": 0.1,
               "p_fcf": 9.0, "forward_pe": 9.0, "dcf": None, "status": "OPORTUNIDAD"}
        with patch.object(bs, "load_backtest_verdict", return_value="NO_VALIDADA"), \
                patch.object(bs, "get_fx_rate", return_value=1.0):
            msg = bs.build_urgent_telegram_alert([rec])
        self.assertIn("IDEA A ESTUDIAR", msg)
        self.assertNotIn("ALERTA MÁXIMA: ENTRAR YA", msg)


if __name__ == "__main__":
    unittest.main()
