import unittest

from shop_common.money import to_cents


class MoneyTest(unittest.TestCase):
    def test_rounds_half_up(self) -> None:
        self.assertEqual(to_cents("12.345"), 1235)
