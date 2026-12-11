import React from "react";
import {Composition} from "remotion";
import {BenchmarkProbe} from "./compositions/BenchmarkProbe";
import {DataPage, dataPageDefaults} from "./compositions/DataPage";
import {HookFirst, hookFirstDefaults} from "./compositions/HookFirst";
import {EndCard, endCardDefaults} from "./compositions/EndCard";

// Task #140 — three props-driven templates for motion-plate scenes
// (opt-in per video) plus the original BenchmarkProbe. Duration comes
// from the `durationInFrames` prop via calculateMetadata.

const fromProps = ({props}: {props: {durationInFrames: number}}) => ({
	durationInFrames: Math.max(1, Math.round(props.durationInFrames)),
});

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
			<Composition
				id="DataPage"
				component={DataPage}
				durationInFrames={dataPageDefaults.durationInFrames}
				fps={30}
				width={1080}
				height={1920}
				defaultProps={dataPageDefaults}
				calculateMetadata={fromProps}
			/>
			<Composition
				id="HookFirst"
				component={HookFirst}
				durationInFrames={hookFirstDefaults.durationInFrames}
				fps={30}
				width={1080}
				height={1920}
				defaultProps={hookFirstDefaults}
				calculateMetadata={fromProps}
			/>
			<Composition
				id="EndCard"
				component={EndCard}
				durationInFrames={endCardDefaults.durationInFrames}
				fps={30}
				width={1080}
				height={1920}
				defaultProps={endCardDefaults}
				calculateMetadata={fromProps}
			/>
		</>
	);
};
