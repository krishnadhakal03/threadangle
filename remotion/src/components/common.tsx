// Shared building blocks (generalised from the v4 fire-drill prototype).
// Rules: flat colours + hard shadows only — no blur, no backdrop-filter,
// no <Video>, no CSS transform on an <svg> (inner elements only).
// Safe zone (1080x1920): all text between y=220 and y=1420.
import React from "react";
import {interpolate, staticFile, useCurrentFrame, Easing, continueRender, delayRender} from "remotion";

export const NAVY = "#0B1530";
export const GOLD = "#F5B942";
export const FONT = "NotoExtraBold";

// load font once
const handle = delayRender("font");
new FontFace(FONT, `url(${staticFile("fonts/NotoSans-ExtraBold.ttf")})`, {weight: "800"})
  .load()
  .then((f) => {
    document.fonts.add(f);
    continueRender(handle);
  })
  .catch(() => continueRender(handle));

export const easeOut = Easing.out(Easing.cubic);
export const easeBack = Easing.out(Easing.back(1.6));

/** 0→1 progress between a and b (frames), clamped on the right only; <a gives 0 */
export const prog = (f: number, a: number, b: number, ease = easeOut) =>
  f <= a ? 0 : interpolate(f, [a, b], [0, 1], {extrapolateRight: "clamp", easing: ease});

/** Fade in at `at`, optional fade OUT via `until` (frame at which fully gone). */
export const Fade: React.FC<{at: number; dur?: number; until?: number; rise?: number; children: React.ReactNode; style?: React.CSSProperties}> = ({at, dur = 8, until, rise = 24, children, style}) => {
  const f = useCurrentFrame();
  if (f < at) return null;
  const inP = prog(f, at, at + dur);
  let op = inP;
  if (until !== undefined) op = Math.min(op, interpolate(f, [until - 8, until], [1, 0], {extrapolateLeft: "clamp", extrapolateRight: "clamp"}));
  if (op <= 0) return null;
  return <div style={{position: "relative", opacity: op, transform: `translateY(${(1 - inP) * rise}px)`, ...style}}>{children}</div>;
};

/** Pop-in: scales from 0.6 with overshoot, at full value */
export const Pop: React.FC<{at: number; children: React.ReactNode; style?: React.CSSProperties}> = ({at, children, style}) => {
  const f = useCurrentFrame();
  if (f < at) return null;
  const p = prog(f, at, at + 9, easeBack);
  return <div style={{position: "relative", opacity: Math.min(1, p * 2.5), transform: `scale(${0.6 + 0.4 * p})`, ...style}}>{children}</div>;
};

/** Navy gradient + drifting dot grid (CSS gradients only, no blur) */
export const DotGrid: React.FC = () => {
  const f = useCurrentFrame();
  const d = (f * 0.6) % 60;
  return (
    <div style={{position: "absolute", inset: 0, background: `linear-gradient(180deg, #080F22 0%, ${NAVY} 45%, #14213F 100%)`}}>
      <div style={{position: "absolute", inset: 0, backgroundImage: "radial-gradient(circle, rgba(245,185,66,0.22) 3px, transparent 4px)", backgroundSize: "60px 60px", backgroundPosition: `${d}px ${d * 0.7}px`}} />
    </div>
  );
};

/** Gold tick that draws itself */
export const Tick: React.FC<{at: number; size?: number}> = ({at, size = 56}) => {
  const f = useCurrentFrame();
  const p = prog(f, at, at + 10, Easing.out(Easing.quad));
  return (
    <svg width={size} height={size} viewBox="0 0 40 40" style={{display: "block"}}>
      <path d="M6 21 L16 31 L34 9" fill="none" stroke={GOLD} strokeWidth={6} strokeLinecap="round" strokeLinejoin="round" strokeDasharray={50} strokeDashoffset={50 * (1 - p)} />
    </svg>
  );
};

/** Gold rule drawing in left→right */
export const Rule: React.FC<{at: number; width: number; thick?: number; dur?: number}> = ({at, width, thick = 6, dur = 14}) => {
  const f = useCurrentFrame();
  const p = prog(f, at, at + dur);
  return <div style={{width: width * p, height: thick, background: GOLD, borderRadius: thick / 2}} />;
};

export const txt = (size: number, color = "#fff"): React.CSSProperties => ({fontFamily: FONT, fontWeight: 800, fontSize: size, color, textAlign: "center", lineHeight: 1.1, textShadow: "0 4px 0 rgba(0,0,0,0.35)"});

export const Source: React.FC<{at: number; children: string}> = ({at, children}) => (
  <Fade at={at} dur={10} rise={8} style={{textAlign: "center", fontFamily: FONT, fontWeight: 800, fontSize: 26, whiteSpace: "nowrap", color: "#9FB0D0", letterSpacing: 0.5}}>{children}</Fade>
);
