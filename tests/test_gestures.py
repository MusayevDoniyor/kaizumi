"""Hand-gesture logic on synthetic MediaPipe-style landmarks (no camera needed).

Landmarks use MediaPipe's normalised image coordinates (x right, y down).
"""

import math
import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from actions import vision_gesture as vg  # noqa: E402


def make_hand(thumb=False, index=False, middle=False, ring=False, pinky=False,
              pinch=False, rotate_deg=0.0, mirror=False, scale=1.0):
    """Upright palm-facing hand with the chosen fingers straight; others curled."""
    p = {0: (0.50, 0.90)}                                    # wrist
    p.update({1: (0.40, 0.86), 2: (0.35, 0.80), 3: (0.30, 0.76)})
    p[4] = (0.24, 0.71) if thumb else (0.49, 0.75)           # thumb tip out / across palm
    bases = {5: 0.42, 9: 0.48, 13: 0.54, 17: 0.60}
    for (mcp, x), straight in zip(bases.items(), (index, middle, ring, pinky)):
        y = 0.70
        p[mcp] = (x, y)
        if straight:
            p[mcp + 1], p[mcp + 2], p[mcp + 3] = (x, y - 0.07), (x, y - 0.13), (x, y - 0.19)
        else:
            p[mcp + 1], p[mcp + 2], p[mcp + 3] = (x, y - 0.06), (x, y - 0.02), (x, y + 0.04)
    if pinch:
        p[4] = p[8]
    pts = []
    for i in range(21):
        x, y = p[i]
        dx, dy = (x - 0.5) * scale, (y - 0.9) * scale
        a = math.radians(rotate_deg)
        dx, dy = dx * math.cos(a) - dy * math.sin(a), dx * math.sin(a) + dy * math.cos(a)
        x, y = 0.5 + dx, 0.6 + dy
        if mirror:
            x = 1.0 - x
        pts.append(SimpleNamespace(x=x, y=y, z=0.0))
    return pts


class GestureClassificationTest(unittest.TestCase):

    def name(self, **kw):
        return vg._classify_hand(make_hand(**kw))

    def test_basic_gestures(self):
        self.assertEqual(self.name(), "fist")
        self.assertEqual(self.name(thumb=True, index=True, middle=True, ring=True, pinky=True),
                         "open hand")
        self.assertEqual(self.name(index=True), "pointing")
        self.assertEqual(self.name(index=True, middle=True), "peace sign")
        self.assertEqual(self.name(thumb=True), "thumb up")
        self.assertEqual(self.name(index=True, middle=True, ring=True), "three fingers")

    def test_fist_is_not_counted_as_one_finger(self):
        # The old thumb check counted the thumb on one hand side regardless of the thumb.
        for mirror in (False, True):
            with self.subTest(mirror=mirror):
                self.assertEqual(vg._finger_count(make_hand(mirror=mirror)), 0)

    def test_left_and_right_hands_agree(self):
        for kw in ({}, {"index": True}, {"thumb": True, "index": True, "middle": True,
                                         "ring": True, "pinky": True}):
            with self.subTest(**kw):
                self.assertEqual(vg._classify_hand(make_hand(**kw)),
                                 vg._classify_hand(make_hand(mirror=True, **kw)))

    def test_counts_survive_rotation(self):
        for angle in (-60, -30, 30, 60, 90):
            with self.subTest(angle=angle):
                self.assertEqual(vg._finger_count(make_hand(rotate_deg=angle)), 0)
                self.assertEqual(vg._finger_count(make_hand(
                    rotate_deg=angle, thumb=True, index=True, middle=True, ring=True,
                    pinky=True)), 5)

    def test_pinch_independent_of_distance_to_camera(self):
        for scale in (0.5, 1.0, 1.6):
            with self.subTest(scale=scale):
                self.assertTrue(vg._is_pinch(make_hand(index=True, pinch=True, scale=scale)))
                self.assertFalse(vg._is_pinch(make_hand(thumb=True, index=True, scale=scale)))
        self.assertEqual(self.name(index=True, pinch=True), "pinch / grab")

    def test_names_match_arcade_vocabulary(self):
        from vision.arcade import GESTURES
        produced = {self.name(), self.name(index=True), self.name(index=True, middle=True),
                    self.name(thumb=True, index=True, middle=True, ring=True, pinky=True)}
        self.assertTrue(produced <= GESTURES | {"pinch / grab"})


class StabilizerTest(unittest.TestCase):

    def test_single_bad_frame_is_ignored(self):
        s = vg._Stabilizer(frames=3)
        out = [s.update(x) for x in ["fist", "fist", "fist", "open hand", "fist"]]
        self.assertEqual(out, [None, None, "fist", "fist", "fist"])

    def test_new_label_needs_consecutive_frames(self):
        s = vg._Stabilizer(frames=2)
        for _ in range(2):
            s.update("fist")
        self.assertEqual(s.update("open hand"), "fist")
        self.assertEqual(s.update("open hand"), "open hand")


class AirMouseTest(unittest.TestCase):

    def test_screen_edges_are_reachable_and_mirrored(self):
        m = vg._AirMouse()
        self.assertEqual(m.position(0.9, 0.1, 1920, 1080), (0, 0))   # right of image -> left
        m.reset()
        self.assertEqual(m.position(0.1, 0.9, 1920, 1080), (1919, 1079))

    def test_movement_is_smoothed(self):
        m = vg._AirMouse()
        m.position(0.5, 0.5, 1000, 1000)
        x, _ = m.position(0.15, 0.5, 1000, 1000)        # sudden jump to the far edge
        self.assertGreater(x, 500)
        self.assertLess(x, 999)

    def test_held_pinch_clicks_once(self):
        m = vg._AirMouse()
        clicks = [m.click(p, t * 0.04) for t, p in enumerate([False] + [True] * 25)]
        self.assertEqual(sum(clicks), 1)

    def test_second_pinch_clicks_again_after_gap(self):
        m = vg._AirMouse()
        self.assertTrue(m.click(True, 0.0))
        self.assertFalse(m.click(False, 0.1))
        self.assertFalse(m.click(True, 0.2))     # too soon: debounce
        m.click(False, 0.5)
        self.assertTrue(m.click(True, 0.6))


class VolumeTest(unittest.TestCase):

    def test_volume_scale(self):
        self.assertEqual(vg._volume_percent(make_hand(index=True, pinch=True)), 0)
        wide = vg._volume_percent(make_hand(thumb=True, index=True))
        self.assertGreater(wide, 30)
        self.assertEqual(vg._volume_percent(make_hand(thumb=True, index=True, scale=0.5)), wide)


if __name__ == "__main__":
    unittest.main()
