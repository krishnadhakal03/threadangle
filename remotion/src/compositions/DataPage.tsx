import React from "react";
import {DotGrid, Fade, Pop, Rule, Tick, Source, GOLD, txt} from "../components/common";

// Data page (MythVsData / TestFormat stat page). Props-driven; every
// reveal frame is derived by the backend from real word timings.
// Safe zone: all content sits between y=255 and y=1390 (>=220 from the
// top, <=1420 from the top = >=500 above the bottom).

export type DataPageProps = {
	kicker: string;
	stat: string;
	headline: string;
	rows: {label: string; revealFrame: number}[];
	source: string;
	statRevealFrame: number;
	headlineRevealFrame: number;
	durationInFrames: number;
};

export const dataPageDefaults: DataPageProps = {
	kicker: "THE DATA",
	stat: "60%",
	headline: "lower risk",
	rows: [
		{label: "First point", revealFrame: 60},
		{label: "Second point", revealFrame: 90},
		{label: "Third point", revealFrame: 120},
	],
	source: "",
	statRevealFrame: 20,
	headlineRevealFrame: 40,
	durationInFrames: 150,
};

const statSize = (s: string) => (s.length <= 3 ? 380 : s.length <= 5 ? 280 : 190);

export const DataPage: React.FC<DataPageProps> = ({
	kicker,
	stat,
	headline,
	rows,
	source,
	statRevealFrame,
	headlineRevealFrame,
}) => {
	const rowTops = [1000, 1105, 1210];
	const lastReveal = Math.max(headlineRevealFrame, ...rows.map((r) => r.revealFrame));
	return (
		<div style={{position: "absolute", inset: 0}}>
			<DotGrid />
			<div style={{position: "absolute", left: 90, top: 255}}>
				<Rule at={2} width={900} />
			</div>
			{kicker ? (
				<div style={{position: "absolute", left: 0, width: 1080, top: 320}}>
					<Fade at={4} style={{...txt(44, GOLD), letterSpacing: 3}}>
						{kicker}
					</Fade>
				</div>
			) : null}
			{stat ? (
				<div style={{position: "absolute", left: 0, width: 1080, top: 410}}>
					{/* Full value at the reveal frame — never a count-up. */}
					<Pop at={statRevealFrame} style={{...txt(statSize(stat), GOLD), lineHeight: 1}}>
						{stat}
					</Pop>
				</div>
			) : null}
			{headline ? (
				<div style={{position: "absolute", left: 60, width: 960, top: 820}}>
					<Fade at={headlineRevealFrame} style={txt(60)}>
						{headline}
					</Fade>
				</div>
			) : null}
			{rows.slice(0, 3).map((r, i) => (
				<div key={i} style={{position: "absolute", left: 90, top: rowTops[i], width: 900}}>
					<Fade
						at={r.revealFrame}
						rise={40}
						style={{
							display: "flex",
							alignItems: "center",
							gap: 24,
							background: "rgba(255,255,255,0.07)",
							borderLeft: `8px solid ${GOLD}`,
							borderRadius: 18,
							padding: "20px 28px",
						}}
					>
						<Tick at={r.revealFrame + 4} size={52} />
						<div style={{...txt(42), textAlign: "left", flex: 1}}>{r.label}</div>
					</Fade>
				</div>
			))}
			{source ? (
				<div style={{position: "absolute", left: 40, width: 1000, top: 1360}}>
					<Source at={lastReveal + 8}>{source}</Source>
				</div>
			) : null}
		</div>
	);
};
