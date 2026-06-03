import unittest

from app import importer


class TransactionDedupKeyTest(unittest.TestCase):
    def test_price_is_part_of_transaction_dedup_key(self):
        base = importer._tx_dedup_key(
            1, "2026-01-02", "buy", 100.0, 64, 0.132159, 756.66, "VGT buy"
        )
        different_price = importer._tx_dedup_key(
            1, "2026-01-02", "buy", 100.0, 64, 0.132159, 700.00, "VGT buy"
        )

        self.assertNotEqual(base, different_price)

    def test_tiny_price_rounding_difference_is_still_duplicate(self):
        base = importer._tx_dedup_key(
            1, "2026-01-02", "buy", 100.0, 64, 0.132159, 756.6600001, "VGT buy"
        )
        same = importer._tx_dedup_key(
            1, "2026-01-02", "buy", 100.0, 64, 0.132159, 756.6600002, "VGT buy"
        )

        self.assertEqual(base, same)


if __name__ == "__main__":
    unittest.main()
