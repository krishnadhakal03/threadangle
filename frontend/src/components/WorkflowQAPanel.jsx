import React, { useMemo, useState } from 'react';

export default function WorkflowQAPanel({ title, items, qaReport }) {
  const [checked, setChecked] = useState({});
  const completed = useMemo(
    () => items.filter((item) => checked[item.id]).length,
    [checked, items],
  );
  const report = useMemo(
    () => items.map((item) => `${checked[item.id] ? '[x]' : '[ ]'} ${item.label}`).join('\n'),
    [checked, items],
  );

  const copyReport = async () => {
    try {
      await navigator.clipboard.writeText(`${title}\n${report}`);
    } catch {
      // Clipboard is optional for local QA.
    }
  };

  const technical = qaReport?.technical ?? [];
  const creative = qaReport?.creative ?? [];
  const creativeFlags = creative.filter((check) => check.status === 'flag');
  const exportStatus = !qaReport
    ? null
    : qaReport.overridden_by
      ? `Export ready — overridden by ${qaReport.overridden_by}: ${qaReport.override_reason}`
      : qaReport.export_blocked
        ? `Export blocked by ${(qaReport.blocked_by ?? []).join(', ') || 'a failed technical check'}`
        : 'Export ready';

  return (
    <section className="rounded-lg border border-[#21262D] bg-[#0D1117] p-4">
      <div className="mb-3 flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <h2 className="text-lg font-bold text-white">{title}</h2>
          <p className="text-xs text-[#8B949E]">{completed}/{items.length} checks completed. Local manual QA only.</p>
        </div>
        <button
          type="button"
          onClick={copyReport}
          className="inline-flex items-center justify-center rounded-lg border border-[#30363D] bg-[#161B22] px-3 py-2 text-xs font-semibold text-[#C9D1D9] hover:border-[#58A6FF] hover:text-white"
        >
          Copy QA Report
        </button>
      </div>
      <div className="grid gap-2 md:grid-cols-2">
        {items.map((item) => (
          <label key={item.id} className="flex items-start gap-2 rounded-lg border border-[#30363D] bg-[#010409] p-3 text-sm leading-5 text-[#C9D1D9]">
            <input
              type="checkbox"
              checked={Boolean(checked[item.id])}
              onChange={(event) => setChecked((current) => ({ ...current, [item.id]: event.target.checked }))}
              className="mt-1"
            />
            <span>{item.label}</span>
          </label>
        ))}
      </div>

      {qaReport && (
        <div className="mt-4 border-t border-[#21262D] pt-4">
          <h3 className="text-base font-bold text-white">Automated QA report</h3>
          <p className={`mt-1 text-sm font-semibold ${qaReport.export_blocked ? 'text-[#F85149]' : 'text-[#3FB950]'}`}>
            {exportStatus}
          </p>
          {qaReport.overridden_by && (
            <p className="mt-1 text-xs text-[#8B949E]">
              Override recorded {qaReport.override_at ?? ''} — visible in the report and the job log.
            </p>
          )}

          <h4 className="mt-3 text-sm font-semibold text-[#C9D1D9]">Technical checks (block export when they fail)</h4>
          <ul className="mt-1 grid gap-2 md:grid-cols-2">
            {technical.map((check) => (
              <li key={check.id} className="rounded-lg border border-[#30363D] bg-[#010409] p-3 text-sm leading-5 text-[#C9D1D9]">
                <span className="font-semibold text-white">{check.id} — {check.name}: </span>
                <span className={check.status === 'pass' ? 'text-[#3FB950]' : check.status === 'fail' ? 'text-[#F85149]' : 'text-[#8B949E]'}>
                  {check.status}
                </span>
                <span className="block text-xs text-[#8B949E]">{check.detail}</span>
              </li>
            ))}
          </ul>

          <h4 className="mt-3 text-sm font-semibold text-[#C9D1D9]">Creative checks (review notes — never block export)</h4>
          {creativeFlags.length === 0 ? (
            <p className="mt-1 text-sm text-[#3FB950]">No creative flags.</p>
          ) : (
            <ul className="mt-1 grid gap-2 md:grid-cols-2">
              {creativeFlags.map((check) => (
                <li key={check.id} className="rounded-lg border border-[#30363D] bg-[#010409] p-3 text-sm leading-5 text-[#C9D1D9]">
                  <span className="font-semibold text-white">{check.id} — {check.name}</span>
                  <span className="block text-xs text-[#8B949E]">{check.detail}</span>
                </li>
              ))}
            </ul>
          )}

          <p className="mt-3 text-xs text-[#8B949E]">{qaReport.disclaimer}</p>
        </div>
      )}
    </section>
  );
}
