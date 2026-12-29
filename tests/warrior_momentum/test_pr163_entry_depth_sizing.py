"""Native risk quantity caps precede exposure checks and never rewrite stops."""
from decimal import Decimal as D
from app.strategies.warrior_momentum.risk import size_execution_position, resolve_entry_quantity_cap


def size(cap=None, exposure_limit=None):
    return size_execution_position(symbol="NVA", reference_price=D("3.44"), risk_per_share=D(".07"),
        account_equity=D("10000"), buying_power=D("10000"), allowed_symbols=frozenset({"NVA"}),
        quantity_cap=cap, exposure_limit=exposure_limit)


def test_native_sizing_caps_quantity_and_recalculates_actual_risk():
    native = size()
    assert native.approved and native.shares == 714
    bounded = size(47, D("200"))
    assert bounded.approved and bounded.shares == 47
    assert bounded.risk_dollars == D("3.29")
    assert bounded.position_dollars == D("161.68")
    assert size(2000).shares == native.shares
    assert not size(0).approved
    assert not size(False).approved


def test_controlled_callback_fails_closed_but_legacy_unchanged():
    assert resolve_entry_quantity_cap(None, "NVA") is None
    assert resolve_entry_quantity_cap(lambda _symbol: None, "NVA") == 0
    assert resolve_entry_quantity_cap(lambda _symbol: -5, "NVA") == 0
    assert resolve_entry_quantity_cap(lambda _symbol: True, "NVA") == 0
    def unavailable(_symbol):
        raise RuntimeError("no depth")
    assert resolve_entry_quantity_cap(unavailable, "NVA") == 0
    assert resolve_entry_quantity_cap(lambda _symbol: 47, "NVA") == 47
