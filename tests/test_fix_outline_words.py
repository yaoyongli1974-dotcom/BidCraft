from __future__ import annotations

from bidcraft.generation.outline import build_outline
from bidcraft.rules.loader import load_package
from bidcraft.schemas import FactLedger


def test_outline_words_scales_package_targets() -> None:
    """Total words must actually drive chapter targets in package mode."""
    ledger = FactLedger(project={"name": "测试项目"})
    package = load_package("weakcurrent-cabling")

    scaled = build_outline(ledger, package, mode="package", total_words=3000)
    total = sum(item.target_words for item in scaled.items)
    assert 2900 <= total <= 3100

    default = build_outline(ledger, package, mode="package")
    assert sum(item.target_words for item in default.items) > 30000
