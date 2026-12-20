#!/usr/bin/env -S uv run
"""
StackerDrift (uscope/planner/plugins.py) converges on a focus plane away
from the planned Z
"""

import types
import unittest
from unittest import mock

from uscope.planner import plugins


def best_closest(focus_z):
    def choose(stack):
        zs = [z for z, _im in stack]
        i = min(range(len(zs)), key=lambda i: abs(zs[i] - focus_z))
        return zs[i], i

    return choose


def run_stacks(focus_z, step, reference=-27.4, number=7, stacks=20):
    stacker = types.SimpleNamespace(reference=reference,
                                    drift_offset=0.0,
                                    step=step,
                                    total_number=number)
    drift = object.__new__(plugins.StackerDrift)
    drift.stacker = stacker
    drift.log = lambda s: None
    with mock.patch.object(plugins, "choose_best_image",
                           best_closest(focus_z)):
        for _ in range(stacks):
            start = reference - step * (number - 1) / 2
            drift.stack = [(start + stacker.drift_offset + i * step, None)
                           for i in range(number)]
            drift.process_stack()
    return stacker.drift_offset


class TestStackerDrift(unittest.TestCase):
    def test_focus_above(self):
        for step in (-0.00625, 0.00625):
            with self.subTest(step=step):
                self.assertAlmostEqual(run_stacks(-27.35, step),
                                       0.05,
                                       delta=0.00625)

    def test_focus_below(self):
        for step in (-0.00625, 0.00625):
            with self.subTest(step=step):
                self.assertAlmostEqual(run_stacks(-27.45, step),
                                       -0.05,
                                       delta=0.00625)

    def test_in_focus(self):
        self.assertEqual(run_stacks(-27.4, -0.00625), 0.0)


if __name__ == "__main__":
    unittest.main()
