"""A wash count following a dash is not the upper price of a range."""
import unittest

from pilot_product_evidence import text_prices


class PriceQuantitySeparatorTests(unittest.TestCase):
    def test_pack_price_followed_by_washes_or_volume_is_retained(self):
        for text in ('9.99 EUR - 63 lavages', '9,99 € – 38 washes',
                     '9.99 EUR — 1.5 L', '9.99 EUR - 1500 ml'):
            prices, _ = text_prices(text)
            self.assertEqual(set(prices), {'EUR 9.99'}, text)

    def test_actual_price_ranges_and_unit_only_prices_are_still_not_exact_pack_prices(self):
        for text in ('9.99 EUR - 12.99 EUR', '9.99-12.99 EUR', '9.99 EUR / L - 63 lavages'):
            self.assertEqual(text_prices(text)[0], {}, text)


if __name__ == '__main__':
    unittest.main()
