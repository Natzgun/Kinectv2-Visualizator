"""Dynamic hand-motion gesture detection (swipes) from 2D landmark trajectories."""

from collections import deque

DYNAMIC_GESTURES = ("Swipe Up", "Swipe Down", "Swipe Left", "Swipe Right", "Push", "Pull")

GESTURE_SYMBOLS = {
    "Swipe Up": "↑",
    "Swipe Down": "↓",
    "Swipe Left": "←",
    "Swipe Right": "→",
    "Push": "⊕",
    "Pull": "⊖",
}


def hand_anchor(hand):
    """Return a stable ``(x, y)`` palm center in normalized image coordinates."""
    landmarks = hand.get("landmarks") or ()
    if len(landmarks) < 10:
        raise ValueError("Hand landmarks are incomplete")
    wrist = landmarks[0]
    middle_mcp = landmarks[9]
    return (float(wrist[0] + middle_mcp[0]) * 0.5, float(wrist[1] + middle_mcp[1]) * 0.5)


class DynamicGestureDetector:
    """Detect directional hand swipes over a short sliding time window."""

    def __init__(self, window_s=0.55, min_distance=0.16, axis_ratio=1.6,
                 min_depth_delta=0.18, cooldown_s=1.2, max_gap_s=0.4):
        self.window_s = window_s
        self.min_distance = min_distance
        self.axis_ratio = axis_ratio
        self.min_depth_delta = min_depth_delta
        self.cooldown_s = cooldown_s
        self.max_gap_s = max_gap_s
        self.samples = deque()
        self.last_time = None
        self.last_handedness = None
        self.last_fired_at = float("-inf")

    def reset(self):
        self.samples.clear()
        self.last_time = None
        self.last_handedness = None

    def update(self, hand, now):
        """Feed one hand observation at ``now`` (seconds). Return gesture name or ``None``."""
        if hand is None:
            if self.last_time is not None and now - self.last_time > self.max_gap_s:
                self.reset()
            return None

        handedness = hand.get("handedness")
        if (self.last_time is not None and now - self.last_time > self.max_gap_s) or (
            self.last_handedness is not None and handedness != self.last_handedness
        ):
            self.samples.clear()

        try:
            x, y = hand_anchor(hand)
        except ValueError:
            return None
        depth = hand.get("wrist_depth_m")
        depth = float(depth) if depth is not None else None
        self.last_time = now
        self.last_handedness = handedness
        self.samples.append((now, x, y, depth))

        cutoff = now - self.window_s
        while self.samples and self.samples[0][0] < cutoff:
            self.samples.popleft()

        if len(self.samples) < 3 or now - self.last_fired_at < self.cooldown_s:
            return None

        _, start_x, start_y, start_depth = self.samples[0]
        dx = x - start_x
        dy = y - start_y
        abs_dx, abs_dy = abs(dx), abs(dy)

        gesture = None
        if abs_dx >= self.min_distance and abs_dx >= self.axis_ratio * abs_dy:
            gesture = "Swipe Right" if dx > 0 else "Swipe Left"
        elif abs_dy >= self.min_distance and abs_dy >= self.axis_ratio * abs_dx:
            # Image Y grows downward, so moving upward decreases Y.
            gesture = "Swipe Down" if dy > 0 else "Swipe Up"
        elif (depth is not None and start_depth is not None and
              abs(depth - start_depth) >= self.min_depth_delta and
              max(abs_dx, abs_dy) < self.min_distance):
            # Decreasing depth means moving closer to the Kinect (Push).
            gesture = "Push" if depth < start_depth else "Pull"

        if gesture is not None:
            self.last_fired_at = now
            self.samples.clear()
        return gesture
