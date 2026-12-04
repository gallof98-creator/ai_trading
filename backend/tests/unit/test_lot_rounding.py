"""Lot rounding at large quantities (found by the timeframe study, 4 December: a DOGE backtest ended 'internal -1e-05 vs
broker 0'). A fixed tolerance of 1e-6 lots dropped one lot from 4% of quantities of 1e6-1e11 lots and called 10% of exact
multiples "not a multiple of the lot", which the order check refuses."""
import random

from app.domain.models import AssetClass, Instrument

DOGE = Instrument(id="CRYPTO:DOGE/USD", asset_class=AssetClass.CRYPTO, symbol="DOGE/USD", quote_currency="USD", lot_size=0.00001, min_qty=0.00001)
STOCK = Instrument(id="STOCK:X", asset_class=AssetClass.STOCK, symbol="X", quote_currency="USD", lot_size=0.1)


def test_exact_multiples_of_the_lot_stay_exact_and_are_recognised_at_any_size():
    rng = random.Random(1)
    for _ in range(50_000):
        steps = rng.randint(10**6, 10**11)
        q = round(steps * 1e-5, 12)
        assert round(DOGE.round_qty(q) / 1e-5) == steps, q
        assert DOGE.is_lot_multiple(q), q
        assert DOGE.round_qty(q + 0.5e-5) <= q + 0.5e-5          # never rounded up


def test_small_quantities_round_down_as_before():
    assert STOCK.round_qty(0.3) == 0.3 and STOCK.round_qty(0.39) == 0.3 and STOCK.round_qty(-0.39) == -0.3
    assert DOGE.round_qty(0.0000099) == 0.0 and not DOGE.is_lot_multiple(0.000015) and DOGE.is_lot_multiple(0.00003)
