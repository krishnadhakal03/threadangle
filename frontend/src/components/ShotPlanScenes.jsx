import React, { useCallback, useEffect, useState } from 'react';
import { api } from '../utils/api';

// Phase 2 Gate 4 — Shot Plan scene cards.
//
// One card per scene: narration, on-screen text, visual treatment,
// asset-source badge + status, fallback approve button, inline text
// edit, move up/down, and a swap-asset query (source + ref) that
// points the scene at a real asset. Shared by the VideoEditor
// "Scenes" tab and the Dashboard Shot Plan review (step 3) so the
// two surfaces never drift apart.
//
// Asset status is the approval gate: a scene stays "unmatched" until
// the Asset Router (Gate 5) resolves it or the user points it at a
// real asset; a "fallback-proposed" scene blocks plan approval until
// it is approved here or edited to a matched asset.

const STATUS_STYLE = {
  matched: 'bg-emerald-500/10 text-emerald-300 border-emerald-500/30',
  unmatched: 'bg-red-500/10 text-red-300 border-red-500/30',
  'fallback-proposed': 'bg-amber-500/10 text-amber-300 border-amber-500/30',
  'fallback-approved': 'bg-blue-500/10 text-blue-300 border-blue-500/30',
  'upload-pending': 'bg-amber-500/10 text-amber-300 border-amber-500/30',
  failed: 'bg-red-500/10 text-red-300 border-red-500/30',
};

const SOURCE_LABEL = {
  stock: 'Stock',
  'local-image': 'Local image',
  'local-video': 'Local video',
  'motion-plate': 'Motion plate',
  runway: 'Runway AI',
  'user-upload': 'Your upload',
};

// Phase 3, Gate 5 — local tiers render on-device, so they cost $0.00.
// A "Local" badge + per-scene estimated cost is shown on local scenes;
// Runway scenes show their planned credits instead.
const isLocalSource = (src) => src === 'local-image' || src === 'local-video';
const estCostLabel = (scene) => {
  if (isLocalSource(scene.asset_source)) return '$0.00';
  if (scene.asset_source === 'runway' && scene.credits_cost != null) return `${scene.credits_cost} cr`;
  return null;
};

function SceneCard({ scene, hookPending, isFirst, isLast, busy, onSave, onMove, onApproveFallback, onUploadClip, onApproveUpload }) {
  const [narration, setNarration] = useState(scene.narration_text || '');
  const [onScreen, setOnScreen] = useState(scene.on_screen_text || '');
  const [visual, setVisual] = useState(scene.visual_description || '');
  const [keywords, setKeywords] = useState((scene.keywords || []).join(', '));
  const [assetSource, setAssetSource] = useState(scene.asset_source || 'stock');
  const [assetRef, setAssetRef] = useState(scene.asset_ref || '');
  const [error, setError] = useState('');
  const [clipFile, setClipFile] = useState(null);
  const [trimStart, setTrimStart] = useState('');
  const [trimEnd, setTrimEnd] = useState('');

  // Reset the edit buffers when a fresh plan arrives (e.g. after a move).
  useEffect(() => {
    setNarration(scene.narration_text || '');
    setOnScreen(scene.on_screen_text || '');
    setVisual(scene.visual_description || '');
    setKeywords((scene.keywords || []).join(', '));
    setAssetSource(scene.asset_source || 'stock');
    setAssetRef(scene.asset_ref || '');
  }, [scene]);

  const dirty =
    narration !== (scene.narration_text || '') ||
    onScreen !== (scene.on_screen_text || '') ||
    visual !== (scene.visual_description || '') ||
    keywords !== (scene.keywords || []).join(', ');

  const saveText = async () => {
    setError('');
    try {
      await onSave(scene.id, {
        narration_text: narration,
        on_screen_text: onScreen,
        visual_description: visual,
        keywords: keywords.split(',').map((k) => k.trim()).filter(Boolean),
      });
    } catch (err) {
      setError(err?.message || 'Could not save the scene.');
    }
  };

  const saveAsset = async () => {
    setError('');
    try {
      await onSave(scene.id, {
        asset_source: assetSource,
        asset_ref: assetRef.trim() || null,
      });
    } catch (err) {
      setError(err?.message || 'Could not save the asset.');
    }
  };

  const uploadClip = async () => {
    if (!clipFile) return;
    setError('');
    try {
      await onUploadClip(scene.id, clipFile, { trimStart, trimEnd });
      setClipFile(null);
    } catch (err) {
      setError(err?.message || 'Could not upload the clip.');
    }
  };

  const statusCls = STATUS_STYLE[scene.asset_status] || STATUS_STYLE.unmatched;
  return (
    <div className={`rounded-xl border bg-[#161B22] p-4 space-y-3 ${hookPending ? 'border-amber-500/50' : 'border-[#27272A]'}`}>
      {hookPending && (
        <p className="text-xs font-semibold text-amber-300">
          AI hook scene — Upload your AI hook clip here (use the uploader below, then approve the upload).
        </p>
      )}
      <div className="flex items-start justify-between gap-3 flex-wrap">
        <div className="flex items-center gap-2">
          <span className="text-xs font-bold text-white bg-[#1F6FEB] rounded-md px-2 py-1">
            Scene {scene.idx + 1}
          </span>
          <span className="text-[11px] font-semibold uppercase tracking-widest text-[#8B97B3]">
            {scene.part} · {Number(scene.start_s ?? 0).toFixed(1)}s → {Number(scene.end_s ?? 0).toFixed(1)}s
          </span>
          {scene.user_edited && (
            <span className="text-[11px] font-semibold text-amber-300 bg-amber-500/10 border border-amber-500/30 rounded-full px-2 py-0.5">
              Edited by you
            </span>
          )}
          {scene.approved && (
            <span className="text-[11px] font-semibold text-emerald-300 bg-emerald-500/10 border border-emerald-500/30 rounded-full px-2 py-0.5">
              Approved
            </span>
          )}
          {isLocalSource(scene.asset_source) && (
            <span className="text-[11px] font-semibold text-sky-300 bg-sky-500/10 border border-sky-500/30 rounded-full px-2 py-0.5">
              Local · $0.00
            </span>
          )}
        </div>
        <div className="flex items-center gap-2">
          <span className={`text-[11px] font-semibold border rounded-full px-2 py-1 ${statusCls}`}>
            {scene.asset_source ? `${SOURCE_LABEL[scene.asset_source] || scene.asset_source} · ` : ''}
            {scene.asset_status}
          </span>
          {estCostLabel(scene) && !isLocalSource(scene.asset_source) && (
            <span className="text-[11px] font-mono text-[#8B97B3]">est. {estCostLabel(scene)}</span>
          )}
          {scene.visual_score != null && (
            <span className="text-[11px] font-mono text-[#8B97B3]">visual {scene.visual_score}/10</span>
          )}
        </div>
      </div>

      <div>
        <label className="block text-[11px] font-bold text-[#71717A] uppercase tracking-widest mb-1">Narration</label>
        <textarea
          rows={2}
          value={narration}
          onChange={(e) => setNarration(e.target.value)}
          className="w-full bg-[#0D1117] border border-[#30363D] rounded-lg px-3 py-2 text-[#E6EDF3] text-sm outline-none focus:border-[#388bfd]"
        />
      </div>
      <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
        <div>
          <label className="block text-[11px] font-bold text-[#71717A] uppercase tracking-widest mb-1">On-screen text</label>
          <input
            type="text"
            value={onScreen}
            onChange={(e) => setOnScreen(e.target.value)}
            className="w-full bg-[#0D1117] border border-[#30363D] rounded-lg px-3 py-2 text-[#E6EDF3] text-sm outline-none focus:border-[#388bfd]"
          />
        </div>
        <div>
          <label className="block text-[11px] font-bold text-[#71717A] uppercase tracking-widest mb-1">Keywords (comma-separated)</label>
          <input
            type="text"
            value={keywords}
            onChange={(e) => setKeywords(e.target.value)}
            placeholder="chair, stand, test"
            className="w-full bg-[#0D1117] border border-[#30363D] rounded-lg px-3 py-2 text-[#E6EDF3] text-sm outline-none focus:border-[#388bfd]"
          />
        </div>
      </div>
      <div>
        <label className="block text-[11px] font-bold text-[#71717A] uppercase tracking-widest mb-1">Visual</label>
        <textarea
          rows={2}
          value={visual}
          onChange={(e) => setVisual(e.target.value)}
          className="w-full bg-[#0D1117] border border-[#30363D] rounded-lg px-3 py-2 text-[#E6EDF3] text-sm outline-none focus:border-[#388bfd]"
        />
      </div>

      {scene.asset_status === 'fallback-proposed' && (
        <div className="rounded-lg border border-amber-500/30 bg-amber-500/10 px-3 py-2.5">
          <p className="text-xs text-amber-200 font-semibold">Fallback proposed — approval needed</p>
          <p className="text-xs text-amber-200/80 mt-0.5">{scene.fallback_reason || 'No matching asset was found for this scene.'}</p>
          <p className="text-[11px] text-amber-200/60 mt-1">Approving uses the fallback as-is. Editing the scene to a matched asset (below) discards it instead. The plan cannot be approved until every fallback is decided.</p>
        </div>
      )}
      {scene.asset_status === 'unmatched' && (
        <p className="text-xs text-red-300/90">No asset yet — the Asset Router resolves this scene, or point it at a real asset below. The plan cannot be approved while any scene is unmatched.</p>
      )}
      {scene.asset_ref && (
        <p className="text-[11px] text-[#8B97B3] break-all">Asset: {scene.asset_ref}</p>
      )}

      <div className="grid grid-cols-1 md:grid-cols-[1fr_2fr_auto] gap-2 items-end">
        <div>
          <label className="block text-[11px] font-bold text-[#71717A] uppercase tracking-widest mb-1">Asset source</label>
          <select
            value={assetSource}
            onChange={(e) => setAssetSource(e.target.value)}
            className="w-full bg-[#0D1117] border border-[#30363D] rounded-lg px-3 py-2 text-[#E6EDF3] text-sm outline-none"
          >
            <option value="stock">Stock</option>
            <option value="local-image">Local image (SDXL)</option>
            <option value="local-video">Local video (Wan)</option>
            <option value="motion-plate">Motion plate</option>
            <option value="runway">Runway AI</option>
            <option value="user-upload" disabled>Your upload (use the uploader below)</option>
          </select>
        </div>
        <div>
          <label className="block text-[11px] font-bold text-[#71717A] uppercase tracking-widest mb-1">Swap asset (URL or path)</label>
          <input
            type="text"
            value={assetRef}
            onChange={(e) => setAssetRef(e.target.value)}
            placeholder="https://… or /path/to/clip.mp4"
            className="w-full bg-[#0D1117] border border-[#30363D] rounded-lg px-3 py-2 text-[#E6EDF3] text-sm outline-none focus:border-[#388bfd]"
          />
        </div>
        <button
          onClick={saveAsset}
          disabled={busy}
          className="px-3 py-2 bg-[#1F6FEB] hover:bg-[#388bfd] disabled:opacity-50 rounded-lg text-white text-sm font-semibold"
        >
          Set asset
        </button>
      </div>

      <div className="rounded-lg border border-[#30363D] bg-[#0D1117] p-3 space-y-2">
        <label className="block text-[11px] font-bold text-[#71717A] uppercase tracking-widest">Use your own clip for this scene</label>
        <div className="grid grid-cols-1 md:grid-cols-[2fr_1fr_1fr_auto] gap-2 items-end">
          <input
            type="file"
            accept=".mp4,.mov,.webm,video/mp4,video/quicktime,video/webm"
            onChange={(e) => setClipFile(e.target.files?.[0] || null)}
            className="w-full text-xs text-[#C9D1D9] file:mr-2 file:rounded-md file:border-0 file:bg-[#21262D] file:px-2 file:py-1.5 file:text-xs file:text-[#E6EDF3]"
          />
          <input
            type="number" min="0" step="0.1" value={trimStart}
            onChange={(e) => setTrimStart(e.target.value)}
            placeholder="Trim start (s)"
            className="w-full bg-[#0D1117] border border-[#30363D] rounded-lg px-3 py-2 text-[#E6EDF3] text-sm outline-none focus:border-[#388bfd]"
          />
          <input
            type="number" min="0" step="0.1" value={trimEnd}
            onChange={(e) => setTrimEnd(e.target.value)}
            placeholder="Trim end (s)"
            className="w-full bg-[#0D1117] border border-[#30363D] rounded-lg px-3 py-2 text-[#E6EDF3] text-sm outline-none focus:border-[#388bfd]"
          />
          <button
            onClick={uploadClip}
            disabled={busy || !clipFile}
            className="px-3 py-2 bg-[#1F6FEB] hover:bg-[#388bfd] disabled:opacity-50 rounded-lg text-white text-sm font-semibold"
          >
            Upload to scene {scene.idx + 1}
          </button>
        </div>
        <p className="text-[11px] text-[#71717A]">MP4, MOV or WebM, up to 200 MB. The clip is validated and trimmed on upload, and must be approved here before the plan can be approved.</p>
      </div>

      {error && <p className="text-xs text-red-400">{error}</p>}

      <div className="flex items-center gap-2 flex-wrap pt-1">
        <button
          onClick={saveText}
          disabled={busy || !dirty}
          className="px-3 py-1.5 bg-emerald-600 hover:bg-emerald-500 disabled:opacity-40 rounded-lg text-white text-xs font-semibold"
        >
          Save scene text
        </button>
        {scene.asset_status === 'fallback-proposed' && (
          <button
            onClick={() => onApproveFallback(scene.id)}
            disabled={busy}
            className="px-3 py-1.5 bg-amber-600 hover:bg-amber-500 disabled:opacity-50 rounded-lg text-white text-xs font-semibold"
          >
            Approve fallback
          </button>
        )}
        {scene.asset_source === 'user-upload' && scene.asset_status === 'upload-pending' && (
          <button
            onClick={() => onApproveUpload(scene.id)}
            disabled={busy}
            className="px-3 py-1.5 bg-amber-600 hover:bg-amber-500 disabled:opacity-50 rounded-lg text-white text-xs font-semibold"
          >
            Approve uploaded clip
          </button>
        )}
        <span className="flex-1" />
        <button
          onClick={() => onMove(scene.id, 'up')}
          disabled={busy || isFirst}
          className="px-3 py-1.5 bg-[#161B22] border border-[#30363D] hover:border-[#484F58] disabled:opacity-40 rounded-lg text-[#C9D1D9] text-xs font-semibold"
        >
          ↑ Move up
        </button>
        <button
          onClick={() => onMove(scene.id, 'down')}
          disabled={busy || isLast}
          className="px-3 py-1.5 bg-[#161B22] border border-[#30363D] hover:border-[#484F58] disabled:opacity-40 rounded-lg text-[#C9D1D9] text-xs font-semibold"
        >
          ↓ Move down
        </button>
      </div>
    </div>
  );
}

export default function ShotPlanScenes({ shotPlanId, onPlanChange }) {
  const [plan, setPlan] = useState(null);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  // Phase 3, Gate 5 — scene-mode toggle: which scenes render
  // locally (on-device SDXL/Wan, $0.00) vs in the cloud (Runway).
  // Stock / motion-plate scenes are neither, so they show under
  // "All" only.
  const [modeFilter, setModeFilter] = useState('all');

  const load = useCallback(async () => {
    if (!shotPlanId) return;
    setLoading(true);
    setError('');
    try {
      const data = await api.getShotPlan(shotPlanId);
      setPlan(data);
      if (onPlanChange) onPlanChange(data);
    } catch (err) {
      setError(err?.message || 'Could not load the shot plan.');
    } finally {
      setLoading(false);
    }
  }, [shotPlanId]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    load();
  }, [load]);

  const mutate = async (fn) => {
    setBusy(true);
    try {
      const updated = await fn();
      // Scene endpoints return the scene; plan endpoints return the plan.
      if (updated && Array.isArray(updated.scenes)) {
        setPlan(updated);
        if (onPlanChange) onPlanChange(updated);
      } else {
        await load();
      }
    } finally {
      setBusy(false);
    }
  };

  const saveScene = (sceneId, payload) =>
    mutate(() => api.updateShotPlanScene(shotPlanId, sceneId, payload));
  const moveScene = (sceneId, direction) =>
    mutate(() => api.moveShotPlanScene(shotPlanId, sceneId, { direction }));
  const approveFallback = (sceneId) =>
    mutate(() => api.approveShotPlanFallback(shotPlanId, sceneId));
  const uploadClip = (sceneId, file, trim) =>
    mutate(() => api.uploadShotPlanSceneClip(shotPlanId, sceneId, file, trim));
  const approveUpload = (sceneId) =>
    mutate(() => api.approveShotPlanUpload(shotPlanId, sceneId));

  if (!shotPlanId) return null;
  if (loading && !plan) {
    return <p className="text-sm text-[#8B97B3]">Loading shot plan…</p>;
  }
  if (error && !plan) {
    return (
      <div className="rounded-xl border border-red-500/30 bg-red-500/10 px-4 py-3">
        <p className="text-sm text-red-300">{error}</p>
        <button onClick={load} className="mt-2 text-xs font-semibold text-red-200 underline">Retry</button>
      </div>
    );
  }
  if (!plan) return null;

  const blocking = (plan.scenes || []).filter((s) =>
    s.asset_status === 'unmatched' || s.asset_status === 'fallback-proposed',
  );
  const scenes = plan.scenes || [];
  const localCount = scenes.filter((s) => isLocalSource(s.asset_source)).length;
  const cloudCount = scenes.filter((s) => s.asset_source === 'runway').length;
  const visibleScenes = scenes.filter((s) =>
    modeFilter === 'local'
      ? isLocalSource(s.asset_source)
      : modeFilter === 'cloud'
        ? s.asset_source === 'runway'
        : true,
  );
  const modeBtn = (mode, label, count) => (
    <button
      key={mode}
      onClick={() => setModeFilter(mode)}
      disabled={busy}
      className={`px-2.5 py-1 rounded-lg text-xs font-semibold border ${
        modeFilter === mode
          ? 'bg-[#1F6FEB] border-[#1F6FEB] text-white'
          : 'bg-[#161B22] border-[#30363D] text-[#C9D1D9] hover:border-[#484F58]'
      } disabled:opacity-40`}
    >
      {label} ({count})
    </button>
  );
  return (
    <div className="space-y-3">
      <div className="flex items-center gap-2 flex-wrap">
        <span className="text-[11px] font-bold text-[#71717A] uppercase tracking-widest">Scene mode</span>
        {modeBtn('all', 'All scenes', scenes.length)}
        {modeBtn('local', 'Local (on-device)', localCount)}
        {modeBtn('cloud', 'Cloud (Runway)', cloudCount)}
        <span className="text-[11px] text-[#8B97B3]">
          {modeFilter === 'local'
            ? 'Local scenes render on the laptop GPU — $0.00 each.'
            : modeFilter === 'cloud'
              ? 'Cloud scenes render via Runway — see per-scene credits.'
              : 'Local = on-device SDXL/Wan ($0.00) · Cloud = Runway (credits).'}
        </span>
      </div>
      {blocking.length > 0 && (
        <p className="text-xs text-amber-300 bg-amber-500/10 border border-amber-500/30 rounded-lg px-3 py-2">
          {blocking.length} scene{blocking.length !== 1 ? 's' : ''} still need{blocking.length === 1 ? 's' : ''} an asset decision before this plan can be approved.
        </p>
      )}
      {visibleScenes.length === 0 && scenes.length > 0 && (
        <p className="text-xs text-[#8B97B3]">No {modeFilter === 'local' ? 'local' : 'cloud'} scenes in this plan.</p>
      )}
      {visibleScenes.map((scene) => (
        <SceneCard
          key={scene.id}
          scene={scene}
          hookPending={Boolean(plan.hook_status?.requested && !plan.hook_status?.satisfied && scene === scenes[0])}
          isFirst={scene === scenes[0]}
          isLast={scene === scenes[scenes.length - 1]}
          busy={busy}
          onSave={saveScene}
          onMove={moveScene}
          onApproveFallback={approveFallback}
          onUploadClip={uploadClip}
          onApproveUpload={approveUpload}
        />
      ))}
      {error && <p className="text-xs text-red-400">{error}</p>}
    </div>
  );
}
