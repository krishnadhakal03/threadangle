import React, { useEffect, useRef, useState } from 'react';
import { api } from '../utils/api';
import ShotPlanScenes from './ShotPlanScenes';
import ShotPlanEvidence, { flaggedClaims } from './ShotPlanEvidence';

// Phase 2 Gate 4 — creative flow step 3: Shot Plan review → approve → render.
//
// Shows the plan header (topic, status, duration), the scene cards
// (ShotPlanScenes), and the approval gate: Approve is server-enforced
// — with an unmatched scene or an unapproved fallback the server
// returns 400 listing the blocking scenes, and the UI shows them.
// Render needs an approved plan and sends a fresh Idempotency-Key so
// a double-click creates one job, not two. While rendering, the
// status endpoint is polled for the batch state.
//
// Nothing here renders a video the user has not approved: the render
// button is disabled until the plan status is "approved".

function newIdempotencyKey() {
  if (typeof crypto !== 'undefined' && crypto.randomUUID) return crypto.randomUUID();
  return `shotplan-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
}

export default function ShotPlanReview({ shotPlanId, dryRun = true }) {
  const [plan, setPlan] = useState(null);
  const [status, setStatus] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [blocking, setBlocking] = useState([]);
  const [renderResult, setRenderResult] = useState(null);
  const [factsAcknowledged, setFactsAcknowledged] = useState(false);
  // #143: explicit opt-out for a requested-but-missing AI hook clip.
  const [noHookAcknowledged, setNoHookAcknowledged] = useState(false);
  const [qa, setQa] = useState(null);
  const [qaNote, setQaNote] = useState('');
  const [exportError, setExportError] = useState('');
  const [exportBlockedDetail, setExportBlockedDetail] = useState('');
  const [overrideReason, setOverrideReason] = useState('');
  const [exporting, setExporting] = useState(false);
  const pollTimer = useRef(null);

  // Issue #145: QA report for a finished render. 404 means "no report
  // yet" — a note, never an error banner.
  const fetchQa = async (id) => {
    try {
      const data = await api.getShotPlanQaReport(id || shotPlanId);
      setQa(data?.qa_report || null);
      setQaNote('');
    } catch (err) {
      if (err?.status === 404) {
        setQa(null);
        setQaNote('No QA report yet.');
      } else {
        setQaNote(`Could not load the QA report: ${err?.message || 'unknown error'}`);
      }
    }
  };

  const refreshStatus = async (id) => {
    try {
      const data = await api.getShotPlanStatus(id || shotPlanId);
      setStatus(data);
      if (data?.status === 'done') fetchQa(id || shotPlanId);
      return data;
    } catch {
      return null;
    }
  };

  useEffect(() => {
    setPlan(null);
    setStatus(null);
    setError('');
    setBlocking([]);
    setRenderResult(null);
    setFactsAcknowledged(false);
    setQa(null);
    setQaNote('');
    setExportError('');
    setExportBlockedDetail('');
    setOverrideReason('');
    if (shotPlanId) refreshStatus(shotPlanId);
    return () => {
      if (pollTimer.current) clearInterval(pollTimer.current);
      pollTimer.current = null;
    };
  }, [shotPlanId]);

  // Poll while the plan is rendering so the batch state is visible
  // without a manual refresh; stop as soon as it leaves "rendering".
  useEffect(() => {
    if (pollTimer.current) clearInterval(pollTimer.current);
    pollTimer.current = null;
    if (plan?.status === 'rendering' && shotPlanId) {
      pollTimer.current = setInterval(() => {
        refreshStatus().then((data) => {
          if (data && data.status !== 'rendering') {
            clearInterval(pollTimer.current);
            pollTimer.current = null;
          }
        });
      }, 5000);
    }
    return () => {
      if (pollTimer.current) clearInterval(pollTimer.current);
      pollTimer.current = null;
    };
  }, [plan?.status, shotPlanId]); // eslint-disable-line react-hooks/exhaustive-deps

  if (!shotPlanId) return null;

  const approve = async () => {
    setBusy(true);
    setError('');
    setBlocking([]);
    try {
      const updated = await api.approveShotPlan(shotPlanId, { acknowledgeNoHook: noHookAcknowledged });
      setPlan(updated);
    } catch (err) {
      // The server's 400 carries the blocking scene list — show it.
      const detail = err?.data?.detail;
      if (detail && typeof detail === 'object' && Array.isArray(detail.blocking_scenes)) {
        setBlocking(detail.blocking_scenes);
        setError(detail.message || 'This plan cannot be approved yet.');
      } else {
        setError(err?.message || 'Could not approve the plan.');
      }
    } finally {
      setBusy(false);
    }
  };

  const render = async () => {
    setBusy(true);
    setError('');
    try {
      const result = await api.renderShotPlan(shotPlanId, newIdempotencyKey());
      setRenderResult(result);
      setPlan((prev) => (prev ? { ...prev, status: 'rendering', generation_id: result.generation_id } : prev));
      await refreshStatus();
    } catch (err) {
      setError(err?.message || 'Could not render the plan.');
    } finally {
      setBusy(false);
    }
  };

  const generationId = status?.generation_id || plan?.generation_id || null;
  const renderDone = status?.status === 'done';
  const exportBlocked = Boolean(qa?.export_blocked) && Boolean(qa?.technical_failed?.length) && !qa?.overridden_by;

  const exportBundle = async () => {
    if (!generationId) return;
    setExporting(true);
    setExportError('');
    try {
      await api.downloadExportBundle(generationId);
      setExportBlockedDetail('');
    } catch (err) {
      if (err?.status === 409) {
        setExportBlockedDetail(err.message);
        fetchQa();
      } else {
        setExportError(err?.message || 'Export failed.');
      }
    } finally {
      setExporting(false);
    }
  };

  const overrideAndExport = async () => {
    if (!overrideReason.trim()) {
      setExportError('Enter a reason to override the QA block.');
      return;
    }
    setExporting(true);
    setExportError('');
    try {
      await api.overrideShotPlanQa(shotPlanId, overrideReason.trim());
      await fetchQa();
      setExportBlockedDetail('');
    } catch (err) {
      setExportError(err?.message || 'Could not record the override.');
      setExporting(false);
      return;
    }
    setExporting(false);
    await exportBundle();
  };

  // #139: flagged claims must be seen and acknowledged BEFORE approval.
  const factsPending = flaggedClaims(plan?.evidence_json).length > 0 && !factsAcknowledged;
  const hookMissing = Boolean(plan?.hook_status?.requested && !plan?.hook_status?.satisfied);
  const canApprove = plan && plan.status !== 'rendering' && plan.status !== 'approved' && !factsPending
    && (!hookMissing || noHookAcknowledged);
  const canRender = plan && plan.status === 'approved';

  return (
    <div className="mb-6 p-4 rounded-xl bg-[#06070A] border border-[#27272A]">
      <div className="flex items-start justify-between gap-3 flex-wrap">
        <div>
          <div className="text-[11px] font-bold text-[#71717A] uppercase tracking-widest">Step 3 — Shot Plan</div>
          <div className="text-sm text-[#E4E4E7] font-semibold mt-1">
            Review every scene, then approve and render
          </div>
          <div className="text-xs text-[#8B97B3] mt-1">
            {plan ? (
              <>
                {plan.topic} · {plan.format} · {plan.scenes?.length || 0} scenes
                {plan.planned_duration_s ? ` · ~${Number(plan.planned_duration_s).toFixed(0)}s planned` : ''}
              </>
            ) : (
              'Loading plan…'
            )}
          </div>
        </div>
        <span className={`flex-shrink-0 text-[11px] font-semibold border rounded-full px-2 py-1 ${
          plan?.status === 'approved'
            ? 'text-emerald-300 bg-emerald-500/10 border-emerald-500/30'
            : plan?.status === 'rendering'
              ? 'text-blue-300 bg-blue-500/10 border-blue-500/30'
              : 'text-[#8B97B3] bg-[#161B22] border-[#30363D]'
        }`}>
          {plan?.status || '…'}
          {status?.batch_status ? ` · batch ${status.batch_status}` : ''}
        </span>
      </div>

      {dryRun && (
        <p className="text-[11px] text-emerald-300/80 mt-2">
          Dry-run: the plan was built from local templates with no AI calls. Live runs use Claude Haiku (ledgered) — see the plan response for the cost.
        </p>
      )}

      <div className="mt-4">
        <ShotPlanScenes shotPlanId={shotPlanId} onPlanChange={setPlan} />
      </div>

      <ShotPlanEvidence
        evidence={plan?.evidence_json}
        acknowledged={factsAcknowledged}
        onAcknowledge={setFactsAcknowledged}
        locked={plan?.status === 'approved' || plan?.status === 'rendering'}
      />

      {hookMissing && plan?.status !== 'approved' && plan?.status !== 'rendering' && (
        <div className="mt-4 rounded-lg border border-amber-500/30 bg-amber-500/10 px-3 py-2.5">
          <p className="text-xs text-amber-300 font-semibold">You asked for an AI hook clip, but scene 1 doesn't have one.</p>
          <p className="text-xs text-amber-200/80 mt-1">
            Either upload your AI hook clip to scene 1 (and approve the upload), or render without it.
            Runway generation is not triggered from this form.
          </p>
          <label className="flex items-start gap-2 mt-2 text-xs text-amber-100" htmlFor="no-hook-ack">
            <input
              id="no-hook-ack"
              type="checkbox"
              checked={noHookAcknowledged}
              onChange={(e) => setNoHookAcknowledged(e.target.checked)}
              className="mt-0.5"
            />
            <span>Render without AI hook clip</span>
          </label>
        </div>
      )}

      {blocking.length > 0 && (
        <div className="mt-4 rounded-lg border border-red-500/30 bg-red-500/10 px-3 py-2.5">
          <p className="text-xs text-red-300 font-semibold">Approval blocked — these scenes still need an asset:</p>
          <ul className="text-xs text-red-300/90 mt-1 list-disc list-inside">
            {blocking.map((b) => (
              <li key={b.scene_id}>
                Scene {b.idx + 1}: {b.asset_status}
                {b.fallback_reason ? ` — ${b.fallback_reason}` : ''}
              </li>
            ))}
          </ul>
        </div>
      )}
      {error && <p className="text-xs text-red-400 mt-3">{error}</p>}
      {renderResult && (
        <p className="text-xs text-emerald-300 mt-3">
          Render {renderResult.duplicate ? 'already queued (duplicate submit returned the original job)' : 'queued'} — batch {renderResult.batch_id}
        </p>
      )}

      {(renderDone || status?.status === 'failed') && (
        <div className="mt-4 rounded-lg border border-[#27272A] bg-[#09090B] px-3 py-3">
          <div className="text-[11px] font-bold text-[#71717A] uppercase tracking-widest">QA &amp; export</div>
          {status?.status === 'failed' && (
            <p className="text-xs text-red-400 mt-2">The render failed — check the status above and re-render.</p>
          )}
          {renderDone && !qa && (
            <p className="text-xs text-[#8B97B3] mt-2">{qaNote || 'Loading QA report…'}</p>
          )}
          {renderDone && qa && (
            <div className="mt-2 text-xs text-[#E4E4E7] space-y-1" data-testid="qa-summary">
              <div>
                Technical checks: {qa.technical_passed} passed
                {qa.technical_failed?.length ? `, failed: ${qa.technical_failed.join(', ')}` : ', none failed'}
                {qa.technical_skipped?.length ? ` (skipped: ${qa.technical_skipped.join(', ')})` : ''}
              </div>
              <div>
                Creative flags: {qa.creative_flags?.length ? (Array.isArray(qa.creative_flags) ? qa.creative_flags.join(', ') : qa.creative_flags) : 'none'}
              </div>
              <div className={exportBlocked ? 'text-red-300' : 'text-emerald-300'}>
                Export {exportBlocked ? 'BLOCKED by QA' : qa.overridden_by ? 'unblocked by override' : 'not blocked'}
                {qa.override_reason ? ` — override reason: ${qa.override_reason}` : ''}
              </div>
              {qa.evaluation_error && <div className="text-amber-300">QA evaluator error: {qa.evaluation_error}</div>}
            </div>
          )}
          {renderDone && (
            <div className="mt-3 flex items-center gap-2 flex-wrap">
              <button
                onClick={exportBundle}
                disabled={exporting || !generationId || exportBlocked}
                className="px-4 py-2 bg-emerald-600 hover:bg-emerald-500 disabled:opacity-40 rounded-lg text-white text-sm font-semibold"
              >
                {exporting ? 'Exporting…' : 'Export bundle (MP4 + thumbnail + metadata)'}
              </button>
              {exportBlocked && (
                <span className="text-[11px] text-red-300">Blocked by a failed technical QA check — override with a reason below to export anyway.</span>
              )}
            </div>
          )}
          {renderDone && (exportBlocked || exportBlockedDetail) && (
            <div className="mt-3">
              {exportBlockedDetail && <p className="text-xs text-red-300">{exportBlockedDetail}</p>}
              <input
                value={overrideReason}
                onChange={(e) => setOverrideReason(e.target.value)}
                placeholder="Override reason (required)"
                className="w-full mt-2 px-3 py-2 bg-[#09090B] border border-[#27272A] rounded-lg text-xs text-[#E4E4E7] placeholder-[#52525B]"
              />
              <button
                onClick={overrideAndExport}
                disabled={exporting || !overrideReason.trim()}
                className="mt-2 px-4 py-2 bg-amber-600 hover:bg-amber-500 disabled:opacity-40 rounded-lg text-white text-sm font-semibold"
              >
                Override QA &amp; export
              </button>
            </div>
          )}
          {exportError && <p className="text-xs text-red-400 mt-2">{exportError}</p>}
        </div>
      )}

      <div className="flex items-center gap-2 mt-4 flex-wrap">
        <button
          onClick={approve}
          disabled={busy || !canApprove}
          className="px-4 py-2 bg-emerald-600 hover:bg-emerald-500 disabled:opacity-40 rounded-lg text-white text-sm font-semibold"
        >
          Approve plan
        </button>
        <button
          onClick={render}
          disabled={busy || !canRender}
          className="px-4 py-2 bg-[#1F6FEB] hover:bg-[#388bfd] disabled:opacity-40 rounded-lg text-white text-sm font-semibold"
        >
          Render approved plan
        </button>
        <button
          onClick={() => refreshStatus()}
          disabled={busy}
          className="px-3 py-2 bg-[#161B22] border border-[#30363D] hover:border-[#484F58] disabled:opacity-40 rounded-lg text-[#C9D1D9] text-sm font-semibold"
        >
          Refresh status
        </button>
        {factsPending && plan?.status !== 'approved' && (
          <span className="text-[11px] text-amber-300">Review the flagged claims above to unlock approval.</span>
        )}
        {!canRender && plan?.status !== 'rendering' && (
          <span className="text-[11px] text-[#71717A]">
            Render unlocks once the plan is approved — and approval needs every scene matched or its fallback approved.
          </span>
        )}
      </div>
    </div>
  );
}
