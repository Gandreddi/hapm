import unittest

from stock.store import available, reserve


class StoreTest(unittest.TestCase):
    def test_reserving_lowers_the_stock(self) -> None:
        before = available("sku-1")
        reserve("sku-1", 2)
        self.assertEqual(available("sku-1"), before - 2)

    def test_too_much_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            reserve("sku-1", 1000)
