import { Config } from "@remotion/cli/config";

// Phase 4, Gate 0 — toolchain probe config.
//
// Standing render lessons (project history, enforced here):
//   * jpeg frames + concurrency 1: muted jpeg chunks are what kept
//     renders alive on a RAM-limited box; a full render that OOMs
//     Chrome helps nobody.
//   * overwrite: the probe re-renders into the same output path.
//   * TMPDIR is NOT set here — the render command sets it to the
//     workspace temp dir (never system /tmp); see
//     docs/PHASE4_REMOTION_BENCHMARK.md.
Config.setVideoImageFormat("jpeg");
Config.setConcurrency(1);
Config.setOverwriteOutput(true);
