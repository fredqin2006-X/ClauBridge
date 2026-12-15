"""Run one isolated set of release checks. The two roots import different management modules."""
from collections import Counter
from pathlib import Path
import sys
import unittest


HERE = Path(__file__).resolve().parent
SUITES = {
    'gateway': (HERE.parent / 'gateway', {'test_gateway': 75}),
    'windows': (HERE, {'test_desktop': 18, 'test_management': 14, 'test_subscription': 4}),
}


def modules(suite):
    for case in suite:
        if isinstance(case, unittest.TestSuite):
            yield from modules(case)
        else:
            yield type(case).__module__


if __name__ == '__main__':
    folder, minimums = SUITES[sys.argv[1]]
    suite = unittest.TestLoader().discover(str(folder), pattern='test_*.py')
    counts = Counter(modules(suite))
    expected = suite.countTestCases()
    print(f'Release checks ({expected}) {counts}', flush=True)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if (not result.wasSuccessful() or result.skipped or result.expectedFailures
            or result.testsRun != expected):
        raise SystemExit('All discovered release tests must pass')
    for name, minimum in minimums.items():
        if counts[name] < minimum:
            raise SystemExit(f'Incomplete release suite for {name}, expected at least {minimum}')
