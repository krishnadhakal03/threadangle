import React from "react";
import {DotGrid, Fade, Pop, Rule, GOLD, txt} from "../components/common";

// CTA end card. Content band y=300..1300.

export type EndCardProps = {
	headline: string;
	subline: string;
	revealFrame: number;
	durationInFrames: number;
};

export const endCardDefaults: EndCardProps = {
	headline: "FOLLOW FOR MORE",
	subline: "New test every week",
	revealFrame: 10,
	durationInFrames: 90,
};

export const EndCard: React.FC<EndCardProps> = ({headline, subline, revealFrame}) => (
	<div style={{position: "absolute", inset: 0}}>
		<DotGrid />
		<div style={{position: "absolute", left: 90, top: 255}}>
			<Rule at={2} width={900} />
		</div>
		<div style={{position: "absolute", left: 60, width: 960, top: 520}}>
			<Pop at={revealFrame} style={{...txt(headline.length > 30 ? 90 : 120, GOLD), lineHeight: 1.1}}>
				{headline}
			</Pop>
		</div>
		{subline ? (
			<div style={{position: "absolute", left: 80, width: 920, top: 1000}}>
				<Fade at={revealFrame + 14} style={txt(56)}>
					{subline}
				</Fade>
			</div>
		) : null}
	</div>
);
