import unittest

from pricecalc import total_cents


class PriceTests(unittest.TestCase):
    def test_quantity_and_empty_order(self):
        self.assertEqual(total_cents(1250, 3), 3750)
        self.assertEqual(total_cents(1250, 0), 0)


if __name__ == "__main__":
    unittest.main()
