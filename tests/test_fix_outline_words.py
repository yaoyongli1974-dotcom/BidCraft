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


def test_outline_words_scales_nested_children() -> None:
    """Nested chapters (children) must be counted and scaled too."""
    from bidcraft.generation.outline import _scale_target_words
    from bidcraft.schemas import OutlineItem

    items = [
        OutlineItem(
            heading="第一章",
            target_words=1000,
            children=[
                OutlineItem(heading="1.1", target_words=500),
                OutlineItem(heading="1.2", target_words=500),
            ],
        ),
        OutlineItem(heading="第二章", target_words=2000),
    ]
    _scale_target_words(items, 2000)
    assert [i.heading for i in items[0].children] == ["1.1", "1.2"]
    total = (
        items[0].target_words
        + sum(c.target_words for c in items[0].children)
        + items[1].target_words
    )
    assert 1900 <= total <= 2100
