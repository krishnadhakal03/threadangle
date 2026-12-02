import React from "react";
import { Composition } from "remotion";
import { BenchmarkProbe } from "./compositions/BenchmarkProbe";

// Phase 4, Gate 0 — the ONLY composition in this package.
// Gate 4 templates (HookFirst / TestFormat / MythVsData) arrive
// only if the Gate 1 benchmark adopts Remotion.

export const RemotionRoot: React.FC = () => {
	return (
		<>
			<Composition
				id="BenchmarkProbe"
				component={BenchmarkProbe}
				durationInFrames={90}
				fps={30}
				width={1080}
				height={1920}
				defaultProps={{}}
			/>
		</>
	);
};
