import React from 'react';

// #139 — verified-facts panel, shown inside the Shot Plan review BEFORE
// approval. Renders the Evidence Director verdict for every claim
// (sourced / needs-source / unverifiable-cut-candidate). Flagged claims
// carry the user's real options; this component never cuts, softens or
// cites anything itself — the verdicts come from the server unchanged,
// and a source is only ever shown if the user supplied it.

const VERDICT_STYLE = {
  sourced: 'text-emerald-300 bg-emerald-500/10 border-emerald-500/30',
  'needs-source': 'text-amber-300 bg-amber-500/10 border-amber-500/30',
  'unverifiable-cut-candidate': 'text-red-300 bg-red-500/10 border-red-500/30',
};

const VERDICT_LABEL = {
  sourced: 'sourced',
  'needs-source': 'needs source',
  'unverifiable-cut-candidate': 'cut candidate',
};

export function flaggedClaims(evidence) {
  return (Array.isArray(evidence) ? evidence : []).filter((e) => e && e.verdict !== 'sourced');
}

export default function ShotPlanEvidence({ evidence, acknowledged, onAcknowledge, locked }) {
  if (!Array.isArray(evidence)) return null;
  const flagged = flaggedClaims(evidence);

  return (
    <div className="mt-4 rounded-lg border border-[#27272A] bg-[#09090B] px-3 py-3" data-testid="verified-facts">
      <div className="text-[11px] font-bold text-[#71717A] uppercase tracking-widest">Verified facts</div>
      {evidence.length === 0 ? (
        <p className="text-xs text-[#8B97B3] mt-1">No factual claims were found in this script.</p>
      ) : (
        <>
          <p className="text-xs text-[#8B97B3] mt-1">
            {evidence.length - flagged.length}/{evidence.length} claims sourced from the Sources you supplied.
            Nothing is cut or cited automatically.
          </p>
          <ul className="mt-2 space-y-2">
            {evidence.map((e, i) => (
              <li key={i} className="text-xs text-[#E4E4E7]">
                <div className="flex items-start gap-2">
                  <span className={`flex-shrink-0 text-[10px] font-semibold border rounded-full px-2 py-0.5 ${VERDICT_STYLE[e.verdict] || ''}`}>
                    {VERDICT_LABEL[e.verdict] || e.verdict}
                  </span>
                  <span>
                    “{e.claim_text}”
                    {typeof e.beat_idx === 'number' ? <span className="text-[#71717A]"> · beat {e.beat_idx + 1}</span> : null}
                  </span>
                </div>
                {e.verdict === 'sourced' && e.source && (
                  <div className="ml-1 mt-0.5 text-emerald-300/80">Source: {e.source}</div>
                )}
                {e.flagged && (
                  <div className="ml-1 mt-0.5 text-[#A1A1AA]">
                    {e.verdict === 'unverifiable-cut-candidate'
                      ? 'Cannot be sourced as stated. Cut it (edit that scene’s narration), soften the wording, or add a source to Sources and re-generate the plan.'
                      : 'No source supplied. Add a source to Sources and re-generate the plan, soften the wording, or cut it (edit that scene’s narration).'}
                  </div>
                )}
              </li>
            ))}
          </ul>
          {flagged.length > 0 && (
            <label className="flex items-start gap-2 mt-3 text-xs text-amber-200 cursor-pointer">
              <input
                type="checkbox"
                className="mt-0.5"
                checked={!!acknowledged}
                disabled={locked}
                onChange={(ev) => onAcknowledge(ev.target.checked)}
              />
              <span>
                I have reviewed the {flagged.length} flagged claim{flagged.length === 1 ? '' : 's'} and want to keep them
                as written (unsourced). Approval stays locked until this is ticked.
              </span>
            </label>
          )}
        </>
      )}
    </div>
  );
}
