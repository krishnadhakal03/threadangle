import React, { useState } from 'react';
import { api } from '../utils/api';

// Phase 2 Gate 1 — creative flow step 1: Hook Picker.
//
// Topic input → 5 scored hook cards side by side → pick (or edit +
// pick). The picked hook fills the Video Studio script's hook field
// via onPickHook. Scores come from the deterministic Appendix B rubric
// (clarity / curiosity gap / specificity / speakability / BodyTruth
// fit, each 0–2, total /10) — they measure the hook's own properties,
// never a prediction of YouTube performance.
//
// When dryRun is on (the server default), generation uses free
// template hooks and makes no AI call; the UI labels that honestly.
const SCORE_LABELS = [
  ['clarity', 'Clarity'],
  ['curiosity_gap', 'Curiosity'],
  ['specificity', 'Specificity'],
  ['speakability', 'Speakability'],
  ['bodytruth_fit', 'BodyTruth fit'],
];

export default function HookPicker({ defaultTopic = '', dryRun = true, onPickHook }) {
  const [topic, setTopic] = useState(defaultTopic);
  const [hookSet, setHookSet] = useState(null);
  const [generating, setGenerating] = useState(false);
  const [pickingIdx, setPickingIdx] = useState(null);
  const [error, setError] = useState('');
  const [editingIdx, setEditingIdx] = useState(null);
  const [editedText, setEditedText] = useState('');

  const generate = async () => {
    const cleanTopic = (topic || '').trim();
    if (!cleanTopic) {
      setError('Enter a topic first — e.g. "chair-stand test".');
      return;
    }
    setError('');
    setGenerating(true);
    try {
      const data = await api.generateHooks({ topic: cleanTopic, dry_run: dryRun });
      setHookSet(data);
      setEditingIdx(null);
    } catch (err) {
      setError(err?.message || 'Could not generate hooks.');
    } finally {
      setGenerating(false);
    }
  };

  const pick = async (idx, textOverride) => {
    if (!hookSet) return;
    setError('');
    setPickingIdx(idx);
    try {
      const payload = { picked_hook_idx: idx };
      if (textOverride !== undefined) payload.edited_text = textOverride;
      const updated = await api.pickHook(hookSet.id, payload);
      setHookSet(updated);
      setEditingIdx(null);
      if (onPickHook) onPickHook(updated.picked_hook?.text || textOverride);
    } catch (err) {
      setError(err?.message || 'Could not pick that hook.');
    } finally {
      setPickingIdx(null);
    }
  };

  return (
    <div className="mb-6 p-4 rounded-xl bg-[#06070A] border border-[#27272A]">
      <div className="flex items-start justify-between gap-3">
        <div>
          <div className="text-[11px] font-bold text-[#71717A] uppercase tracking-widest">Step 1 — Hooks</div>
          <div className="text-sm text-[#E4E4E7] font-semibold mt-1">Pick a hook before you write the script</div>
          <div className="text-xs text-[#8B97B3] mt-1">
            Five BodyTruth hooks, scored side by side. Pick one to fill the Hook field below — or edit a hook first, then pick it.
          </div>
        </div>
        {hookSet?.dry_run && (
          <span className="flex-shrink-0 text-[11px] font-semibold text-emerald-300 bg-emerald-500/10 border border-emerald-500/30 rounded-full px-2 py-1">
            Free preview — no AI cost
          </span>
        )}
      </div>

      <div className="flex gap-2 mt-3">
        <input
          value={topic}
          onChange={(e) => setTopic(e.target.value)}
          onKeyDown={(e) => { if (e.key === 'Enter') generate(); }}
          placeholder="Topic — e.g. chair-stand test"
          className="flex-1 bg-[#05060A] border border-[#27272A] rounded-xl px-3 py-2 text-sm text-[#E4E4E7] focus:border-[#3B82F6] outline-none"
        />
        <button
          type="button"
          onClick={generate}
          disabled={generating || !topic.trim()}
          className="px-4 py-2 rounded-xl bg-[#3B82F6] hover:bg-[#2563EB] text-white text-sm font-semibold disabled:opacity-40"
        >
          {generating ? 'Generating…' : 'Generate 5 hooks'}
        </button>
      </div>
      {error && <div className="text-xs text-red-300 mt-2">{error}</div>}

      {hookSet && (
        <div className="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-5 gap-3 mt-4">
          {hookSet.hooks.map((hook, idx) => {
            const isPicked = hookSet.picked_hook_idx === idx;
            const isEditing = editingIdx === idx;
            const total = hook.scores?.total;
            return (
              <div
                key={idx}
                className={`p-3 rounded-xl border flex flex-col ${isPicked ? 'bg-[#10213F] border-[#2D4F8F] ring-1 ring-[#2D4F8F]/40' : 'bg-[#09090B] border-[#27272A]'}`}
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="text-[10px] font-bold uppercase tracking-wider text-[#8B97B3]">{hook.type.replace(/_/g, ' ')}</span>
                  <span className={`text-xs font-bold px-2 py-0.5 rounded-full ${total >= 8 ? 'bg-emerald-500/15 text-emerald-300' : total >= 5 ? 'bg-amber-500/15 text-amber-300' : 'bg-red-500/15 text-red-300'}`}>
                    {total}/10
                  </span>
                </div>
                {isEditing ? (
                  <textarea
                    value={editedText}
                    onChange={(e) => setEditedText(e.target.value)}
                    rows={4}
                    className="w-full bg-[#05060A] border border-[#27272A] rounded-lg p-2 text-sm text-[#E4E4E7] focus:border-[#3B82F6] outline-none mt-2"
                  />
                ) : (
                  <div className="text-sm text-white font-medium leading-snug mt-2 flex-1">“{hook.text}”</div>
                )}
                <div className="text-[11px] text-[#8B97B3] mt-2 flex-1">{hook.why_it_works}</div>
                <div className="mt-2 space-y-0.5">
                  {SCORE_LABELS.map(([key, label]) => (
                    <div key={key} className="flex justify-between text-[11px]">
                      <span className="text-[#71717A]">{label}</span>
                      <span className="text-[#A1A1AA] font-semibold">{hook.scores?.[key] ?? '–'}/2</span>
                    </div>
                  ))}
                </div>
                <div className="flex gap-2 mt-3">
                  {isEditing ? (
                    <>
                      <button
                        type="button"
                        onClick={() => pick(idx, editedText.trim())}
                        disabled={pickingIdx !== null || !editedText.trim()}
                        className="flex-1 px-2 py-1.5 rounded-lg bg-[#3B82F6] hover:bg-[#2563EB] text-white text-xs font-semibold disabled:opacity-40"
                      >
                        Save &amp; pick
                      </button>
                      <button
                        type="button"
                        onClick={() => setEditingIdx(null)}
                        className="px-2 py-1.5 rounded-lg border border-[#3F3F46] text-[#A1A1AA] text-xs font-semibold"
                      >
                        Cancel
                      </button>
                    </>
                  ) : (
                    <>
                      <button
                        type="button"
                        onClick={() => pick(idx)}
                        disabled={pickingIdx !== null}
                        className={`flex-1 px-2 py-1.5 rounded-lg text-xs font-semibold disabled:opacity-40 ${isPicked ? 'bg-emerald-600 text-white' : 'bg-[#3B82F6] hover:bg-[#2563EB] text-white'}`}
                      >
                        {pickingIdx === idx ? 'Picking…' : isPicked ? '✓ Picked' : 'Pick'}
                      </button>
                      <button
                        type="button"
                        onClick={() => { setEditingIdx(idx); setEditedText(hook.text); }}
                        disabled={pickingIdx !== null}
                        className="px-2 py-1.5 rounded-lg border border-[#3F3F46] text-[#A1A1AA] hover:text-white text-xs font-semibold disabled:opacity-40"
                      >
                        Edit
                      </button>
                    </>
                  )}
                </div>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
