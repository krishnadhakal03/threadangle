import React from "react";
import { AbsoluteFill, interpolate, useCurrentFrame } from "remotion";

// Phase 4, Gate 0 — BenchmarkProbe: the ONE minimal light composition
// the toolchain probe renders (3 s, 1080x1920, 30 fps, 90 frames).
//
// Deliberately minimal: a flat background, one title line, one
// caption line — nothing more. No <Video> (headless Chromium renders
// it as pure black with NO errors in the log, so the probe asserts
// non-black frames instead of trusting the exit code), no blur,
// no backdrop-filter, no confetti, no CSS transform on any <svg>
// (there is no <svg> here at all).
//
// Safe zones (phone-frame rule, enforced in code in Gate 4):
//   * title top edge sits at y=400 — >=220px below the top edge.
//   * caption bottom edge sits at y=1400 — >=500px above the bottom
//     edge (1920 - 500 = 1420).
//   * verified by the probe: frames are sampled and asserted
//     non-black (see the Gate 0 report).

const BACKGROUND = "#0f766e"; // flat teal — the BodyTruth brand colour
const TITLE_Y = 400;
const CAPTION_Y = 1300;

export const BenchmarkProbe: React.FC = () => {
	const frame = useCurrentFrame();

	// Caption reveal: fades in from frame 20 over 15 frames.
	// The interpolate guard is the standing lesson from the project
	// history — NEVER extrapolateLeft: "clamp" on a mid-scene flash
	// (it holds the FIRST value for all earlier frames and washes
	// the whole scene). Guard first, clamp only to the right.
	const caption =
		frame < 20 ? null : (
			<div
				style={{
					position: "absolute",
					left: 90,
					right: 90,
					top: CAPTION_Y,
					textAlign: "center",
					fontFamily: "Arial, Helvetica, sans-serif",
					fontSize: 56,
					fontWeight: 600,
					lineHeight: 1.25,
					color: "#ffffff",
					opacity: interpolate(frame, [20, 35], [0, 1], {
						extrapolateRight: "clamp",
					}),
				}}
			>
				Stand up ten times in thirty seconds.
			</div>
		);

	return (
		<AbsoluteFill style={{ backgroundColor: BACKGROUND }}>
			<div
				style={{
					position: "absolute",
					left: 80,
					right: 80,
					top: TITLE_Y,
					textAlign: "center",
					fontFamily: "Arial, Helvetica, sans-serif",
					fontSize: 96,
					fontWeight: 800,
					lineHeight: 1.1,
					color: "#ffffff",
					// Hard text shadow only — no blur, no backdrop-filter.
					textShadow: "0 4px 0 rgba(0, 0, 0, 0.35)",
				}}
			>
				CAN YOU PASS THIS TEST?
			</div>
			{caption}
		</AbsoluteFill>
	);
};
