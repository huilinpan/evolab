import unittest
import freight.shipping as shipping


class Shipping(unittest.TestCase):
    def test_partial(self):
        self.assertEqual(shipping.shipment([["A", 7]], 4), 2)

    def test_separate(self):
        self.assertEqual(shipping.shipment([["A", 3], ["B", 2]], 6), 2)

    def test_nothing(self):
        self.assertEqual(shipping.shipment([], 4), 0)
