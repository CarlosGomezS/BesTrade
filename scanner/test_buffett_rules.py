"""Tests de las reglas Buffett v2 (las mismas que usa la app y la prueba histórica)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

SCANNER_DIR = Path(__file__).resolve().parent
if str(SCANNER_DIR) not in sys.path:
    sys.path.insert(0, str(SCANNER_DIR))

import buffett_rules as br  # noqa: E402


def base(**kw):
    """Empresa «tipo Microsoft»: maravillosa y a precio razonable."""
    d = {
        "sector_profile": "tech",
        "roic_years": [30, 28, 27, 29],
        "fcf_years_values": [60e9, 55e9, 50e9, 45e9],
        "op_margin_years": [42, 41, 40, 42],
        "rev_cagr_pct": 12.0,
        "rev_yoy_pct": 13.0,
        "net_debt_ebitda": -0.5,
        "ebitda_negative": False,
        "quality_score": 96,
        "passes_quality": True,
        "price": 100.0,
        "discount_vs_base_pct": 15.0,
        "p_fcf": 30.0,
        "dcf_base": 117.6,
    }
    d.update(kw)
    return d


class TestWonderful(unittest.TestCase):
    def test_microsoft_like_is_buy(self):
        ev = br.evaluate(base())
        self.assertTrue(ev["buffett_wonderful"])
        self.assertTrue(ev["buffett_fair"])
        self.assertEqual(ev["buffett_label"], br.LABEL_BUY)
        self.assertEqual(ev["buffett_thesis"], br.THESIS_OK)
        self.assertTrue(all(c["ok"] for c in ev["buffett_checks"]))

    def test_costco_like_low_margin_high_roic_is_accepted(self):
        ev = br.evaluate(base(op_margin_years=[3.6, 3.4, 3.3, 3.5], roic_years=[24, 22, 21, 23]))
        self.assertTrue(ev["buffett_wonderful"])
        # Margen bajo pero estable: su suelo de venta se adapta (no vende por tener margen 3,5%)
        self.assertEqual(ev["buffett_thesis"], br.THESIS_OK)

    def test_low_margin_without_high_roic_is_rejected(self):
        ev = br.evaluate(base(op_margin_years=[6, 6, 6, 6], roic_years=[16, 16, 17, 16]))
        self.assertFalse(ev["buffett_wonderful"])

    def test_roic_median_and_floor(self):
        # Un año raro al 12% no expulsa (mediana alta, ningún año < 10%)
        self.assertTrue(br.evaluate(base(roic_years=[25, 12, 24, 26]))["buffett_wonderful"])
        # Un año al 8% sí
        self.assertFalse(br.evaluate(base(roic_years=[25, 8, 24, 26]))["buffett_wonderful"])
        # Mediana < 15
        self.assertFalse(br.evaluate(base(roic_years=[14, 13, 16, 12]))["buffett_wonderful"])
        # Menos de 3 años de datos
        self.assertFalse(br.evaluate(base(roic_years=[30, 30]))["buffett_wonderful"])

    def test_other_filters(self):
        self.assertFalse(br.evaluate(base(sector_profile="financial"))["buffett_wonderful"])
        self.assertFalse(br.evaluate(base(fcf_years_values=[5, -1, 4, 3]))["buffett_wonderful"])
        self.assertFalse(br.evaluate(base(op_margin_years=[40, 25, 38, 41]))["buffett_wonderful"])   # inestable
        self.assertFalse(br.evaluate(base(net_debt_ebitda=2.5))["buffett_wonderful"])
        self.assertFalse(br.evaluate(base(rev_cagr_pct=2.0))["buffett_wonderful"])
        self.assertFalse(br.evaluate(base(quality_score=75))["buffett_wonderful"])
        self.assertFalse(br.evaluate(base(passes_quality=False))["buffett_wonderful"])
        self.assertFalse(br.evaluate({})["buffett_wonderful"])   # sin datos nunca aprueba


class TestFairPrice(unittest.TestCase):
    def test_margin_of_safety_10pct(self):
        self.assertFalse(br.evaluate(base(discount_vs_base_pct=5.0, p_fcf=30.0))["buffett_fair"])
        self.assertTrue(br.evaluate(base(discount_vs_base_pct=10.0, p_fcf=30.0))["buffett_fair"])

    def test_p_fcf_depends_on_growth(self):
        self.assertTrue(br.evaluate(base(discount_vs_base_pct=-20.0, p_fcf=21.0, rev_cagr_pct=6.0))["buffett_fair"])
        self.assertFalse(br.evaluate(base(discount_vs_base_pct=-20.0, p_fcf=21.0, rev_cagr_pct=4.0))["buffett_fair"])
        self.assertTrue(br.evaluate(base(discount_vs_base_pct=-20.0, p_fcf=14.0, rev_cagr_pct=4.0))["buffett_fair"])

    def test_expensive_wonderful_goes_to_wishlist_with_buy_price(self):
        ev = br.evaluate(base(price=100.0, discount_vs_base_pct=-40.0, dcf_base=71.4, p_fcf=40.0, rev_cagr_pct=12.0))
        self.assertEqual(ev["buffett_label"], br.LABEL_WISH)
        # Precio de compra = el mayor de: DCF x 0,9 (64,3) y FCF/acción x 22 (2,5 x 22 = 55)
        self.assertAlmostEqual(ev["buffett_buy_below"], 64.26, places=2)


class TestThesis(unittest.TestCase):
    def test_single_isolated_failure_is_review_not_sell(self):
        ev = br.evaluate(base(fcf_years_values=[-1e9, 55e9, 50e9, 45e9]))
        self.assertEqual(ev["buffett_thesis"], br.THESIS_REVIEW)
        self.assertNotEqual(ev["buffett_label"], br.LABEL_BUY)

    def test_same_failure_two_years_is_sell(self):
        ev = br.evaluate(base(fcf_years_values=[-1e9, -2e9, 50e9, 45e9]))
        self.assertEqual(ev["buffett_thesis"], br.THESIS_SELL)
        self.assertIn("2 años seguidos", " ".join(ev["buffett_thesis_reasons"]))

    def test_two_simultaneous_failures_is_sell(self):
        ev = br.evaluate(base(roic_years=[8, 28, 27, 29], net_debt_ebitda=3.5))
        self.assertEqual(ev["buffett_thesis"], br.THESIS_SELL)

    def test_failure_plus_falling_sales_is_sell(self):
        self.assertEqual(br.evaluate(base(roic_years=[8, 28, 27, 29], rev_yoy_pct=-4.0))["buffett_thesis"], br.THESIS_SELL)
        self.assertEqual(br.evaluate(base(roic_years=[8, 28, 27, 29], rev_yoy_pct=3.0))["buffett_thesis"], br.THESIS_REVIEW)
        # Ventas cayendo sin ningún otro fallo: nada
        self.assertEqual(br.evaluate(base(rev_yoy_pct=-4.0))["buffett_thesis"], br.THESIS_OK)

    def test_rank_key(self):
        a = {"quality_score": 95, "discount_vs_base_pct": 10}
        b = {"quality_score": 95, "discount_vs_base_pct": 30}
        c = {"quality_score": 99, "discount_vs_base_pct": -5}
        self.assertEqual(sorted([a, b, c], key=br.rank_key), [c, b, a])


class TestScannerBuffettIntegration(unittest.TestCase):
    def test_monthly_summary_and_sizing(self):
        import types
        from datetime import datetime, timezone
        try:
            import yfinance  # noqa: F401
        except ImportError:  # pragma: no cover
            sys.modules["yfinance"] = types.ModuleType("yfinance")
        import buffett_scanner as bs
        self.assertTrue(bs.is_monthly_summary_day(datetime(2026, 12, 7, 21, 15, tzinfo=timezone.utc)))    # 1er lunes
        self.assertFalse(bs.is_monthly_summary_day(datetime(2026, 12, 14, 21, 15, tzinfo=timezone.utc)))  # 2º lunes
        self.assertFalse(bs.is_monthly_summary_day(datetime(2026, 12, 2, 21, 15, tzinfo=timezone.utc)))   # miércoles
        buy = {"buffett_label": "COMPRAR"}
        self.assertEqual(bs.buffett_position_pct(buy, {"code": "NO_VALIDADA", "vs_index": "SIMILAR"}), 2.5)
        self.assertEqual(bs.buffett_position_pct(buy, {"code": "NO_VALIDADA", "vs_index": "PEOR"}), 1.25)
        self.assertEqual(bs.buffett_position_pct(buy, {"code": "PENDIENTE", "vs_index": None}), 1.25)
        self.assertEqual(bs.buffett_position_pct({"buffett_label": "LISTA_DESEOS"}, {"code": "VALIDADA"}), 0.0)

    def test_finalize_label_sec_rules(self):
        import buffett_scanner as bs
        us_unverified = {"buffett_label": "COMPRAR", "region": "EE. UU.", "sec_verified": None}
        bs.finalize_buffett_label(us_unverified)
        self.assertEqual(us_unverified["buffett_label"], "LISTA_DESEOS")
        us_ok = {"buffett_label": "COMPRAR", "region": "EE. UU.", "sec_verified": True}
        bs.finalize_buffett_label(us_ok)
        self.assertEqual(us_ok["buffett_label"], "COMPRAR")
        eu = {"buffett_label": "COMPRAR", "region": "Europa", "sec_verified": None}
        bs.finalize_buffett_label(eu)
        self.assertEqual(eu["buffett_label"], "COMPRAR")
        self.assertTrue(eu["buffett_no_sec"])
        self.assertIn("Sin cruce SEC", " ".join(eu["oracle_flags"]))

    def test_buffett_messages(self):
        import buffett_scanner as bs
        from unittest.mock import patch
        r = {"ticker": "ACME", "name": "Acme", "region": "EE. UU.", "currency": "USD", "price": 100.0,
             "buffett_buy_below": 110.0, "roic_years": [30, 28, 27], "op_margin_years": [40, 39, 41],
             "fcf_years_values": [5, 4, 3], "rev_cagr_pct": 10.0, "quality_score": 95, "p_fcf": 20.0,
             "dcf": {"intrinsic_base": 125.0, "implied_growth_pct": 6.0}, "discount_vs_base_pct": 20.0,
             "max_position_pct": 2.5, "buffett_label": "COMPRAR", "buffett_thesis": "OK"}
        sell = dict(r, ticker="BAD", name="Bad Co", buffett_thesis="VENDER", buffett_thesis_reasons=["ROIC por debajo del 10% (2 años seguidos)"])
        with patch.object(bs, "get_fx_rate", return_value=1.0):
            msg = bs.build_buffett_alert([r], [sell])
            rep = bs.build_buffett_telegram_report([r, dict(r, ticker="WISH", buffett_label="LISTA_DESEOS")], 0, 2, [sell])
        self.assertIn("NUEVA COMPRA", msg)
        self.assertIn("VENDER si la tienes", msg)
        self.assertIn("2 años seguidos", msg)
        self.assertIn("Sin stop", msg)
        self.assertNotIn("ENTRAR YA", msg + rep)
        self.assertIn("LISTA DE DESEOS", rep)
        self.assertIn("TESIS ROTA", rep)
        many = [dict(r, ticker=f"T{i}", quality_score=80 + i) for i in range(12)]
        with patch.object(bs, "get_fx_rate", return_value=1.0):
            big = bs.build_buffett_alert(many, [])
        self.assertEqual(big.count("NUEVA COMPRA"), 8)
        self.assertIn("…y 4 más en la app", big)
        self.assertIn("T11", big)   # las de mejor calidad primero


if __name__ == "__main__":
    unittest.main()
