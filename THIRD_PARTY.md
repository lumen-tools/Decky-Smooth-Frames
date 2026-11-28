# Third-party software

## afmf-linux (bundled, modified)

`bin/libafmf-linux.so` is built from afmf-linux 1.3.1
(https://github.com/serialexperimentslainnnn/afmf-linux) with three changes in
`patches/afmf-linux-1.3.1-smooth-frames.patch`: a base frame rate limiter, a control file that
turns generation on and off and changes the limit while a game runs, and handling of every
structure that may extend a present, so frames stay paced in every game (`scripts/build-layer.sh`
reproduces the build). The licence texts ship in `bin/` and are copied to the plugin's data
folder (`licenses/`).

- afmf-linux: MIT License, Copyright (c) 2026 Lain <lain@digitalexperiments.dev>
- AMD FidelityFX Optical Flow shaders vendored by afmf-linux: MIT License,
  Copyright (c) Advanced Micro Devices, Inc. (see `NOTICE.fidelityfx.md` and
  `LICENSE.fidelityfx.txt` shipped with afmf-linux)

## MAKO Renderer (bundled in `bin/engine`, modified)

The scaling engine is MAKO Renderer 5.0.0 (https://github.com/eugeniosegala/MAKO), built from
source by `scripts/build-engine.sh`.

- License: GPL-3.0-or-later (`bin/engine/licenses/MAKO-LICENSE.md`), with the MAKO project's
  third-party notices (`bin/engine/licenses/MAKO-THIRD_PARTY_NOTICES.md`).
- Modified by lumen-tools, 2026: MAKO Scaler's reconstruction is replaced by AMD FidelityFX Super
  Resolution 1 in two passes (EASU, then RCAS); Steam's frame limit (a longer refresh cycle or a
  lowered display refresh) is held for the game while MAKO keeps it off Gamescope's WSI layer, and
  reported in the log when `MAKO_REPORT_REFRESH_CYCLE=1` is set; and a `frame_generation_compare` setting keeps the base frame
  rate limit while frame generation is off. The complete change is
  `patches/mako-5.0.0-fsr1.patch` (also shipped as `bin/engine/licenses/mako-5.0.0-fsr1.patch`).
- Corresponding source: MAKO's tag `render-v5.0.0` (commit
  `61f9dc4dca37bdd46bf3c7d0c833ee5301bc8e9b`) plus that patch; `scripts/build-engine.sh` builds
  it. `mako-launch` and the layer manifests are taken unmodified from the release archive
  `MAKO-Renderer-v5.0.0-linux.tar.xz`
  (SHA-256 `c59eda9681aab614474fc74a99194fe6445190fcea500eed89367e09b299fb9f`).
- Only scaling is used; MAKO's own frame generation, its Lossless Scaling support and its user
  interface are not part of this plugin.

## AMD FidelityFX Super Resolution 1

`ffx_a.h` and `ffx_fsr1.h` (FSR 1 v1.20210629) are included in the patch above: MIT License,
Copyright (c) 2021 Advanced Micro Devices, Inc. (`bin/engine/licenses/AMD-FSR1-LICENSE.txt`).
AMD, FidelityFX and FSR are trademarks of Advanced Micro Devices, Inc.; this plugin is not
affiliated with or endorsed by AMD.

## Decky plugin template

BSD 3-Clause License, Copyright (c) 2022-2024 Steam Deck Homebrew.

## Libraries in the frontend bundle

- @decky/api, @decky/ui: LGPL-2.1 (linked as libraries)
- react-icons: MIT
- tslib: 0BSD
