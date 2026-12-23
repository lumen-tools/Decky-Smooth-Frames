# Decky Smooth Frames

Driver-style frame generation for SteamOS devices (Steam Deck, Legion Go S, Steam Machine …), in the spirit of AMD Fluid Motion Frames and
NVIDIA Smooth Motion: one interpolated frame between every two real frames, paced in the middle.
The interpolation itself is done by the open-source
[afmf-linux](https://github.com/serialexperimentslainnnn/afmf-linux) Vulkan layer. The plugin ships
its own build of it with two additions, a **base frame rate limiter** (the counterpart of Radeon
Chill next to AFMF on Windows) and **instant switching** while a game runs, turns it on per game
from the Quick Access Menu and shows whether it is really generating frames. Optional **scaling
with AMD FidelityFX Super Resolution 1 (FSR 1)**, the algorithm behind AMD's Radeon Super
Resolution, renders the game smaller and scales it up before frame generation.

> **Not affiliated with or endorsed by AMD, NVIDIA, Valve or the MAKO project.** It is not AMD's AFMF
> or RSR: afmf-linux is an independent implementation of the same idea, and scaling uses AMD's
> open-source FSR 1 shaders in a modified MAKO Renderer layer. "AMD", "FidelityFX", "FSR",
> "Fluid Motion Frames", "Radeon", "Steam" and "Steam Deck" are trademarks of their owners. afmf-linux is a community project, too, and the
> Steam Deck (RDNA2) is not officially tested by it yet.

**Tested on:** Steam Deck LCD.

## Features

- **Built around the running game**: start a game, open the Quick Access Menu, flip *Smooth Frames*.
  The game's name and its live status sit right under the toggle. Like a game profile in AMD
  Software, turning a game on only prepares it: *Frame Generation* and *Scaling* start off and are
  switched on below. Every game keeps its own settings; a newly enabled game starts from your default
  profile. The plugin writes the Steam launch option for you
  (`<wrapper> <appid> %command%`) and keeps any options you already had.
- **Live status**: reads the layer's own statistics and shows whether frames are really being
  generated (real FPS → output FPS) and plain-language reasons when not (frame rate too low,
  pass-through, layer not loaded, frames only repeated, …).
- **Paced in every game**: the bundled layer carries or safely ignores every structure the
  Vulkan specification (1.4.341) lets a game attach to a present, so generated frames are always
  paced halfway between the real ones. Should a future extension show up, the live status says so.
- **Switches instantly**: once a game has been started with Smooth Frames on, *Frame Generation*
  and the frame rate limit apply immediately while it runs (the layer is loaded and passes frames
  through untouched while frame generation is off), so you can compare real frames against frame
  generation (A/B) without restarting. Switching frame generation off also lifts its limit; for an
  A/B at the same base frame rate use *Compare*: real frames only, still at the limit (e.g. 30 FPS
  against 30 → 60 with frame generation), off again at the next game start. Only the first activation per game and the frame generation
  options need a restart.
- **afmf-linux's frame generation options, named after AFMF 2.1 in AMD Software** (collapsed
  under *Frame Generation Options*): Performance Mode (motion estimated at half or full
  resolution), Search Mode (how far motion is searched) and Fast Motion Response (repeat or blend
  where motion is uncertain). On integrated graphics (Steam Deck and other handhelds), Performance Mode
  *Auto* resolves to *Performance*, as AMD does. Gamescope is detected automatically at
  launch.
- **Frame rate limit** for the game's real (base) frames, like Radeon Chill next to AFMF on
  Windows: half the refresh rate lets frame generation fill every refresh of the screen (default: half the
  highest refresh rate of the display that shows the game, e.g. 30 on the 60 Hz Deck LCD, 45 on the 90 Hz
  Deck OLED, 60 on a 120 Hz handheld or TV). Docked to a VRR monitor you can raise it or
  switch it off. On/off, the frame rate and the **Method**. With MangoHud installed (SteamOS has
  it), **MangoHud's limiter** holds the real frames: *Early* (smoothest frame times) or *Late*
  (lowest latency). The plugin loads MangoHud in front of frame generation (MangoHud joins as the
  implicit layer it is, frame generation as an explicit layer, which the Vulkan loader always
  puts behind implicit layers), so MangoHud only ever sees the real frames; the live status says
  "real frames held by MangoHud" and warns if a game gets more real frames than the limit. Changes
  apply while the game runs (MangoHud re-reads its settings file). Without MangoHud, the layer's
  own pacer holds them: an absolute schedule with a precise wake-up, lined up with the display's
  refreshes.
  afmf-linux's minimum frame rate follows the limit (15 % below it), so a game held at its limit
  keeps generating frames. The limit only applies while Smooth Frames is on.
- **Steam's frame limit and refresh rate are set for you** (*Set Steam's refresh rate*, on by
  default): Steam's own frame limit counts generated frames too and would fight the limit of the
  real frames. While frames are generated, the plugin turns on *Disable Frame Limit* in Steam
  (… → Performance) and sets the refresh rate that fits the frames on screen (e.g. 60 Hz for
  30 → 60 FPS), on the built-in screen of the device. When the game ends,
  Steam's settings go back to what they were. The base FPS slider only offers frame rates that fit
  the screen, like Steam's own slider. With *Set Steam's refresh rate* off, the plugin still keeps Steam's frame limit off, only the refresh rate is then yours to set.
  With VRR on in Steam the switch is greyed out: the screen follows the frame rate by itself, Steam's frame
  limit is turned off and a built-in screen stays at its highest refresh rate. External displays without VRR are
  left alone (a box names the rates that fit).
- **Games with anti-cheat get a notice** (EasyAntiCheat, BattlEye and others, found by their
  files in the game's folder): a yellow box under the toggle, and a message when you turn such a
  game on in the list. Nothing is blocked: Smooth Frames runs in them at your own risk, as an
  anti-cheat could take frame generation for a cheat, above all in online games.
- **Works with the other lumen-tools plugins**: Decky LS and Decky Glass tell each other what they do
  in which game (`~/.local/share/lumen-tools/deck`). Smooth Frames and Decky LS are never on in the
  same game; with a Decky Glass shader in the game, both plugins point out that the shader also runs
  on the generated frames.
- **Frame generation and scaling, each on its own**: under the *Smooth Frames* toggle,
  *Frame Generation* and *Scaling* switch independently: frame generation only, scaling only, or
  both.
- **Scaling with FSR 1** (*Scaling: Off / FSR*, *Mode: Auto / Custom*, *Sharpness*): like AMD's
  Radeon Super Resolution, you lower the resolution in the game's settings and FSR 1 scales it up
  in both of its passes, EASU (upscaling) and RCAS (sharpening), **before** frame generation, so
  the generated frames are made from the full-resolution image. *Auto* scales up to the screen size
  (at most 2×, aspect ratio kept) and follows resolution changes in the game; *Custom* uses a
  *Factor* of 1.0–2.0 in 0.05 steps, at most up to the screen size. Turning scaling on or off and
  changing the mode or factor need a game restart; sharpness applies instantly. The live status
  shows the resolutions, e.g. `Scaling: FSR · 854×534 → 1280×800`.
- **Nothing to install separately**: the layer ships with the plugin and is registered under its
  own name (`VK_LAYER_DECKY_SMOOTH_FRAMES`, enabled by `SMOOTH_FRAMES_ENABLE=1`), so an upstream afmf-linux
  installed by other tools never loads alongside it.

## Install

1. Install [Decky Loader](https://github.com/SteamDeckHomebrew/decky-loader).
2. Download `Decky-Smooth-Frames.zip` from the
   [latest release](https://github.com/lumen-tools/Decky-Smooth-Frames/releases/latest).
3. Decky settings → *Developer mode* on → *Developer* → *Install plugin from ZIP* → pick
   `Decky-Smooth-Frames.zip`.
4. Start a game, open the Quick Access Menu, turn on *Smooth Frames*, then **restart the game** once (the
   layer is loaded when the game starts). Then switch on *Frame Generation* and/or *Scaling*.
   Frame generation and the limit switch instantly in that game.

Or turn a game on before you start it: **Manually activate for game** opens a list of the installed
games (Steam and non-Steam, the most recently played first, with a search). Switch the game on there;
it then needs no restart. The settings appear as usual once the game runs.

**OpenGL games** are not supported: the frame generation layer works only with games that draw with
Vulkan (Proton turns DirectX 9 to 12 into Vulkan, so most Windows games work). For an OpenGL game,
switch its renderer in its graphics menu if it has one; Unity games often take `-force-d3d11` or
`-force-vulkan` after `%command%` in their launch options. Decky Mango Limiter can still limit OpenGL
games.

## Recommended settings

It depends on your screen:

| Your screen | What to set |
|---|---|
| **No VRR** (e.g. Steam Deck) | Nothing else. The plugin sets the refresh rate that fits (e.g. 60 Hz for 30 → 60 FPS), and the sliders only offer frame rates that fit the screen. |
| **VRR on** (e.g. ROG Ally, Legion Go, an external VRR monitor) | Turn on VRR in Steam (… → Performance). Any limit works; keep the frames on screen below the screen's highest refresh rate. |
| **VRR off on purpose** (V-Sync instead) | As on the Deck: the frames on screen must fit the refresh rate exactly (e.g. 60 FPS at 120 Hz, 120 FPS at 240 Hz). On the built-in screen the plugin sets the refresh rate; on an external display set it yourself in Steam, the plugin shows which ones fit. |

In every case:

- **In-game V-Sync off.** On SteamOS, Gamescope already shows every frame without tearing; V-Sync in the game only adds latency.
- **In-game frame limit off.** The plugin (or MangoHud) holds the real frames; two limiters work against each other.
- **"Allow Tearing" off** in Steam (… → Performance).
- **Steam's frame limit:** off while frames are generated (the plugin turns it off for you). With frame generation off (scaling only, or nothing), use Steam's frame limit.

## How it works

```
Steam launch option:  /home/deck/.local/share/decky-smooth-frames/smooth-frames-run <appid> %command%
                         │
                         ├─ reads ~/homebrew/settings/Decky Smooth Frames/env/<appid>.env
                         │    (SMOOTH_FRAMES_ENABLE=1, AFMF_SEARCH_MODE=…, AFMF_PERFORMANCE_MODE=…)
                         ├─ AFMF_MAX_BASE_FPS=<limit> when the limit is on
                         ├─ sets AFMF_GAMESCOPE=1 when the game runs under Gamescope
                         ├─ writes a session marker + the layer's log for the live status
                         └─ exec %command%  →  afmf-linux (Vulkan implicit layer) interpolates

With scaling on, the wrapper starts the game through MAKO's launcher instead:
                         exec engine/bin/mako-launch %command%
                           game → MAKO Renderer layer (FSR 1) → afmf-linux (frame generation) → screen
```

MAKO's launcher limits the implicit layer search to its own layer, so with scaling on, afmf-linux is
added as an explicit layer (`VK_INSTANCE_LAYERS`) right after it. MAKO's own frame generation is
never set up (`frame_generation_provisioned = false`); its configuration lives in
`~/.local/share/decky-smooth-frames/mako/conf.toml`.

The layer manifest only activates with `SMOOTH_FRAMES_ENABLE=1`, so nothing else on the system is
affected. Turning a game off writes `SMOOTH_FRAMES_DISABLE=1` and removes the launch option.

With a base limit set, the wrapper also lowers afmf-linux's minimum frame rate (30 by default)
to 85 % of the limit; otherwise a game held at 30 FPS would sit on that floor and generation would
keep switching off.

### Steam's frame limit and the performance overlay

With frame generation, Steam's limit counts the frames on screen, generated ones included, so it would
cut frame generation instead of holding the real frames, and two limiters would work against each other.
So Smooth Frames turns Steam's limit off (*Disable Frame Limit*, … → Performance) and sets the
refresh rate that fits while frames are generated (same code as Decky Mango Limiter).

With frame generation off, Smooth Frames does not limit the game: use Steam's frame limit then. The performance overlay counts after the generated frames (about 60 with a base limit
of 30 on the LCD, about 90 with 45 on the OLED).

## Flatpak apps (e.g. RetroDECK)

Games that run inside a Flatpak app (RetroDECK, Heroic, …) only get MangoHud from Flathub's MangoHud extension, one
version per Flatpak runtime (24.08, 25.08, …), and Flatpak does not install it with the apps. The plugin takes care
of it automatically: when it starts, it installs or updates MangoHud for every runtime version your Flatpak apps use and
removes versions nothing uses any more. If no Flatpak app needs MangoHud, the newest version stays installed
for apps installed later and the others are removed. All of this happens in your own Flatpak installation (`--user`), which the plugin may change without a password; Flatpak apps installed system-wide use it too. MangoHud versions installed system-wide are left as they are. Nothing else is touched. **Check now** (in the panel, under *MangoHud for Flatpak
apps*) does the same at once and shows below what it did. Decky Mango Limiter, Decky LS and Decky Smooth Frames all do
this; one check is enough for all of them.

By hand, in the desktop mode's terminal:

```
need=$(flatpak list --runtime --columns=application,branch | awk '$1=="org.freedesktop.Platform.GL.default"{sub(/-?extra$/,"",$2); print $2}' | sort -u)
have=$(flatpak list --user --runtime --columns=application,branch | awk '$1=="org.freedesktop.Platform.VulkanLayer.MangoHud"{print $2}' | sort -u)
flatpak remote-add --user --if-not-exists flathub https://dl.flathub.org/repo/flathub.flatpakrepo
for v in $need; do flatpak remote-info --user flathub org.freedesktop.Platform.VulkanLayer.MangoHud//$v >/dev/null 2>&1 && flatpak install --user -y --or-update flathub org.freedesktop.Platform.VulkanLayer.MangoHud//$v; done
for v in $have; do echo "$need" | grep -qx "$v" || flatpak uninstall --user -y org.freedesktop.Platform.VulkanLayer.MangoHud//$v; done
```

In Flatpak apps this covers MangoHud's limit of the real frames; whether frame generation reaches into a Flatpak has not been tested.

## Default profile and game profiles

While no game runs, the panel shows the **default profile**. A game without its own profile takes a copy of it when it
starts, and from then on that copy is the game's own profile: changes made in the game stay there, and later changes to the
default profile do not touch it. The frame
generation options and scaling, which need a game restart, are in effect from the first start that way.

- **Turning a game off** keeps its profile.
- **Delete game profile** (in the running game, or in the list under *Manually activate for game*) deletes one game's
  settings and launch option and turns Smooth Frames off for it, at once also in a running game (scaling stays on
  until the game restarts). Turned on again,
  the game starts from the default profile.
- **Delete all game profiles** does this for every game. The default profile stays; *Reset default profile* sets it back.

## Uninstalling

Press *Delete all game profiles* first (that also cleans the launch options), then uninstall
the plugin; it removes its layer from `~/.local`. If you uninstall the plugin first, the wrapper
stays in place and simply starts games without frame generation.

## Limits

- Vulkan only (Proton DX9–DX12 via DXVK/vkd3d-proton is fine); 64-bit games only; OpenGL games
  are not covered.
- Colour buffer only (no motion vectors): UI and fast motion can show artifacts. Below 30 real
  FPS afmf-linux pauses frame generation (its default floor; the live status says so).
- Changes apply at the next game start, except *Frame Generation*, the frame rate limit and the
  sharpness.
- Scaling needs a resolution below the screen's in the game's settings, and Steam's *Game
  Resolution* (game properties) set to the screen's maximum. HDR output is scaled in SDR
  precision.

## Building

Needs git, CMake ≥ 3.28, Ninja, GCC, glslang, binutils, Node.js and pnpm. The build fetches the
Vulkan headers it needs (1.4.341).

```sh
./scripts/release.sh       # builds the layer and the frontend → release/Decky-Smooth-Frames.zip
```

`scripts/build-layer.sh` alone builds `bin/libafmf-linux.so`: afmf-linux 1.3.1 with
`patches/afmf-linux-1.3.1-smooth-frames.patch` applied.

`scripts/build-engine.sh` builds the scaling engine in `bin/engine`: MAKO Renderer 5.0.0 from
source (64- and 32-bit) with `patches/mako-5.0.0-fsr1.patch`, which replaces MAKO Scaler with
FSR 1 (EASU + RCAS) and makes Steam's frame limit work while scaling. It additionally needs Python 3, `g++-multilib` and X11/XCB headers.

## Credits

- [afmf-linux](https://github.com/serialexperimentslainnnn/afmf-linux) by Lain – the frame generation layer (MIT)
- [MAKO Renderer](https://github.com/eugeniosegala/MAKO) by Eugenio Segala and contributors, built on
  PancakeTAS's [lsfg-vk](https://github.com/PancakeTAS/lsfg-vk) – the scaling engine (GPL-3.0-or-later)
- AMD FidelityFX Super Resolution 1 and FidelityFX Optical Flow – Advanced Micro Devices, Inc. (MIT)
- [Decky Loader](https://github.com/SteamDeckHomebrew/decky-loader), its plugin template and
  `@decky/api` – Steam Deck Homebrew
- [Decky LSFG-VK](https://github.com/xXJSONDeruloXx/decky-lsfg-vk) by Kurt Himebauch – how the list of
  installed games is found (BSD-3-Clause)
- [React Icons](https://github.com/react-icons/react-icons) with Google's Material Design icons

## License

The plugin's own code is BSD-3-Clause (see `LICENSE`), based on the Decky plugin template. The
bundled scaling engine (`bin/engine`) is a modified MAKO Renderer and stays under
**GPL-3.0-or-later**; its source is MAKO's `render-v5.0.0` tag plus `patches/mako-5.0.0-fsr1.patch`
in this repository. Third-party notices in [THIRD_PARTY.md](THIRD_PARTY.md), licence texts in `licenses/`.
