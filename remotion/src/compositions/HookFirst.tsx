import React from "react";
import {DotGrid, Fade, Pop, Rule, GOLD, txt} from "../components/common";

// Hook scene: big headline pop + subline fade. Content band y=300..1300.

export type HookFirstProps = {
	headline: string;
	subline: string;
	revealFrame: number;
	durationInFrames: number;
};

export const hookFirstDefaults: HookFirstProps = {
	headline: "CAN YOU PASS THIS TEST?",
	subline: "Most people can't.",
	revealFrame: 10,
	durationInFrames: 90,
};

export const HookFirst: React.FC<HookFirstProps> = ({headline, subline, revealFrame}) => (
	<div style={{position: "absolute", inset: 0}}>
		<DotGrid />
		<div style={{position: "absolute", left: 90, top: 255}}>
			<Rule at={2} width={900} />
		</div>
		<div style={{position: "absolute", left: 60, width: 960, top: 420}}>
			<Pop at={revealFrame} style={{...txt(headline.length > 40 ? 96 : 128, GOLD), lineHeight: 1.1}}>
				{headline}
			</Pop>
		</div>
		{subline ? (
			<div style={{position: "absolute", left: 80, width: 920, top: 1020}}>
				<Fade at={revealFrame + 14} style={txt(58)}>
					{subline}
				</Fade>
			</div>
		) : null}
	</div>
);
