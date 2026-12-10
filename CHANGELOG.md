# Changelog

All notable changes to @brainfish-ai/motorprint will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.1] - 2024-12-10

### Added
- **F6 (hop-click) signal** for computer-use agent detection: fires when a mouse press is released under 5 ms later and the last cursor move before the press was a single jump of 150 px or more. This pattern is characteristic of agents that issue a `mousemove X Y` command followed immediately by a `click` command.
  - On 48 held-out real agent sessions (Grok Bot running form filling, navigation, reading and search tasks):
    - Shipped weights + F1 + F6: **48/48 detected (100%, 95% Wilson CI 92.6 to 100%)**, all at the first click
    - Shipped weights alone: 17/48 detected (35.4%)
  - Human test false positive rate unchanged: worst per-dataset session FPR remains 0.5435% (KeyRecs), pooled 0.196% over 2,547 ten-second segments

### Changed
- Demo verdict and label now reflect rule hits in addition to motion score
- Fixed bundle size text in README badges

### Technical Details
- The `hopClick` signal is now available in the `signals` field of `BotScore`
- Any signal continues to set `isBot` to true
- Full evaluation details available in `tune/agent/out-full/REPORT.md`

## [0.1.0] - 2024-11-26

Initial release of @brainfish-ai/motorprint.

### Features
- On-device bot detection using pointer, click, scroll and typing dynamics
- ~5.4 KB gzipped (minified ESM, model included)
- ~85 µs per window in Node
- Vanilla `createBotDetector({ onScore })` API
- React `useBotScore()` hook
- 38 → 32 → 16 → 1 ReLU MLP with 80% pruning (398 non-zero weights)
- Int8 quantized weights
- Trained on 421 real people from 6 openly licensed datasets (5,657 sessions)
- 0.33% false positive rate on held-out real users (3s windows)
- 0.00% session-level FPR (904 sessions)
- ROC-AUC 0.9999 on test set, 0.973 on held-out bot styles
- Provenance signals: `teleportClick`, `pressure0`, `keylessInsert`
- Threshold calibrated at 0.704 on validation users only

[0.1.1]: https://github.com/brainfish-ai/motorprint/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/brainfish-ai/motorprint/releases/tag/v0.1.0
