"""The sandbox has no network and no packages, so the libraries are replaced here."""

import sys
import types
import unittest
from unittest import mock

httpx = types.ModuleType("httpx")
httpx.post = mock.Mock()
events = types.ModuleType("shop_common.events")
events.publish = mock.Mock()
money = types.ModuleType("shop_common.money")
money.to_cents = lambda amount: round(float(amount) * 100)
sys.modules.update(
    {
        "httpx": httpx,
        "shop_common": types.ModuleType("shop_common"),
        "shop_common.events": events,
        "shop_common.money": money,
    }
)

from orders.service import place_order  # noqa: E402


class PlaceOrderTest(unittest.TestCase):
    def test_total_and_event(self) -> None:
        self.assertEqual(place_order("sku-1", 2, "1.50"), {"total_cents": 300})
        events.publish.assert_called_once()
