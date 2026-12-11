import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

import numpy as np

from sign_commands import ActivationGate, ActionRegistry, Templates


class CommandTests(unittest.TestCase):
    def test_stability_release_and_frame_gap(self):
        gate = ActivationGate()
        for t in (0, .2, .4, .6):
            self.assertIsNone(gate.update("N", t))
        self.assertEqual(gate.update("N", .9), "N")
        self.assertIsNone(gate.update("T", 1.1))
        self.assertIsNone(gate.update("T", 4))
        for t in (4.2, 4.4, 4.8):
            self.assertIsNone(gate.update(None, t))
        for t in (5, 5.3, 5.6):
            self.assertIsNone(gate.update("T", t))
        self.assertEqual(gate.update("T", 5.9), "T")

    def test_templates_persist_and_reject_ambiguous_or_other_profiles(self):
        points = np.arange(63).reshape(21, 3).tolist()
        hand = {"world_landmarks": points, "handedness": "Right"}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "templates.json"
            templates = Templates(path)
            for _ in range(3):
                templates.add("LSP", "N", hand)
            templates = Templates(path)
            self.assertEqual(templates.recognize("LSP", hand), "N")
            self.assertIsNone(templates.recognize("LSE", hand))
            for _ in range(3):
                templates.add("LSP", "T", hand)
            self.assertIsNone(templates.recognize("LSP", hand))

    def test_actions_are_replaceable(self):
        light = Mock()
        registry = ActionRegistry({"light": light})
        registry.bindings["N"] = "light"
        registry.execute("N")
        light.assert_called_once_with()
        registry.execute("Z")
        light.assert_called_once_with()

    def test_default_app_bindings_only_include_available_handlers(self):
        calculator = Mock()
        registry = ActionRegistry({"calculator": calculator})
        self.assertEqual(registry.bindings["C"], "calculator")
        self.assertNotIn("F", registry.bindings)
        registry.execute("C")
        calculator.assert_called_once_with()

    def test_palm_frame_templates_recognize_hand_rotated_off_angle(self):
        # Build a realistic non-collinear 3D hand pose.
        base = np.zeros((21, 3), dtype=float)
        base[5] = [-0.04, 0.08, 0.0]   # index MCP
        base[9] = [0.00, 0.09, 0.0]    # middle MCP
        base[17] = [0.04, 0.07, 0.0]   # pinky MCP
        for idx in range(1, 21):
            if idx not in (5, 9, 17):
                base[idx] = [(idx % 5 - 2) * 0.02, 0.03 + idx * 0.006, 0.01 * (idx % 3)]

        def rotate_y(pts, degrees):
            rad = np.deg2rad(degrees)
            rot = np.array([
                [np.cos(rad), 0.0, np.sin(rad)],
                [0.0, 1.0, 0.0],
                [-np.sin(rad), 0.0, np.cos(rad)],
            ])
            return (pts @ rot.T).tolist()

        frontal = {"world_landmarks": base.tolist(), "handedness": "Right"}
        side_45 = {"world_landmarks": rotate_y(base, 45), "handedness": "Right"}
        side_90 = {"world_landmarks": rotate_y(base, 90), "handedness": "Right"}

        with tempfile.TemporaryDirectory() as directory:
            templates = Templates(Path(directory) / "templates.json")
            for _ in range(3):
                templates.add("LSP", "P", frontal)
            self.assertEqual(templates.recognize("LSP", side_45), "P")
            self.assertEqual(templates.recognize("LSP", side_90), "P")
