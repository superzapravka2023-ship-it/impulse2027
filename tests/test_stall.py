import unittest
from decimal import Decimal as D
from stall import stall_exit_due

class StallRule(unittest.TestCase):
    def test_early_no_exit(self):
        self.assertFalse(stall_exit_due(0, 3, None, D('-0.5')))
    def test_stalled_exits(self):
        self.assertTrue(stall_exit_due(0, 50, None, D('-0.2')))
    def test_moved_enough_stays(self):
        self.assertFalse(stall_exit_due(0, 50, None, D('0.15')))
    def test_confirmed_ladder_never_stalls(self):
        self.assertFalse(stall_exit_due(0, 300, '0.30', D('-0.1')))
    def test_before_deadline_no_exit(self):
        self.assertFalse(stall_exit_due(0, 30, None, D('-0.2')))

if __name__ == '__main__':
    unittest.main()
