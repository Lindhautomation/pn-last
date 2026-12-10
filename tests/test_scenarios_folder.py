"""Every scenario in scenarios/ must parse, keep the safety limits (with the flags its
header names) and dry-run without errors."""
import glob
import os
import unittest

from pnlast import facit
from pnlast.engine import Engine, Stop, StepLog
from pnlast.scenario import check_limits, load
from pnlast.senders import MemorySender

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FILES = sorted(glob.glob(os.path.join(HERE, "scenarios", "*.toml")))


class ScenarioFolder(unittest.TestCase):
    def test_there_are_scenarios(self):
        self.assertGreaterEqual(len(FILES), 6)

    def test_all_valid_and_dry_run(self):
        for path in FILES:
            with self.subTest(os.path.basename(path)):
                text = open(path, encoding="utf-8").read()
                sc = load(path)
                errs = check_limits(sc, allow_high="--allow-high" in text,
                                    allow_disruptive="--allow-disruptive" in text)
                self.assertEqual(errs, [])
                log = StepLog(None)
                self.assertEqual(Engine(sc, MemorySender(), log, Stop(), 100).run(), "completed")
                facit.build(log.records, sc.name)


if __name__ == "__main__":
    unittest.main()
