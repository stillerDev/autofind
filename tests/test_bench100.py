import unittest

from tools.bench100 import QUERIES, verdict


class Bench100Tests(unittest.TestCase):
    def test_exactly_one_hundred_unique_probes(self):
        self.assertEqual(len(QUERIES), 100)
        self.assertEqual(len(set(QUERIES)), 100)

    def test_verdict_names_the_faster_engine_and_its_ratio(self):
        self.assertEqual(verdict(0.5, 25.0), ("autofind", "AutoFind 50.0×", 50.0))
        self.assertEqual(verdict(40.0, 2.0), ("kensaku", "Kensaku 20.0×", 20.0))


if __name__ == "__main__":
    unittest.main()
