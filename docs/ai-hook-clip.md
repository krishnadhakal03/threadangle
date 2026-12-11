# AI hook clip — state of play (#143)

Max ONE AI hook clip per video, on the hook scene (scene 0 / "Scene 1" in
the UI) only. This is not an every-beat AI-clip switch.

## Working path: supplied clip ($0)

1. On the form, tick **AI hook clip**. This means "I will supply the clip";
   it does not generate anything. It stores `form_options.ai_hook_clip` and
   marks scene 0 as the hero candidate (`hero_scenes=[0]`), budget stays 0.
2. Generate the shot plan. The clip itself can come from anywhere free,
   e.g. Muse's media tools.
3. In the review, upload the clip to scene 1 (per-scene upload, #138) and
   approve the upload. The render trims/crop-fills to 1080x1920; assembly
   stream-loops short clips; captions are burned over all scenes.
4. Plan detail exposes `hook_status`
   (`{requested, scene_idx, scene_source, satisfied}`; satisfied = scene 0
   source is `user-upload` or `runway`).
5. If the hook was requested and not satisfied, `POST .../approve` returns
   409. To render anyway, send `{"acknowledge_no_hook": true}` (UI: "Render
   without AI hook clip"); this stores `form_options.no_hook_acknowledged`.
6. Export bundle `metadata.json` has `hook_clip: {requested, source,
   scene_idx}`; source is `user-upload` | `runway` | `none`
   (requested-but-missing is `none` with `requested: true`).

## Runway

- Preview path: `generate-from-preview` returns 410 for non-stock scenes
  (`_PREVIEW_RUNWAY_DISABLED_MSG`); the stock path is live. Deliberate,
  left as is.
- Shot-plan generation (`_generate_hero_clip`) exists but is gated on a
  credit budget + hero approval + `RUNWAYML_API_KEY`, and fails visibly.
  It has NOT been verified live (no spend). The form cannot select it:
  there is no budget field.

## Wan: not adopted

Wan was laptop-GPU gated; its benchmark never passed and the laptop is
being returned. Recorded output shape: 832x480, 16 fps, ~2.06 s. No Wan
flag is enabled.
