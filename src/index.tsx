import {
  ButtonItem,
  DropdownItem,
  PanelSection,
  PanelSectionRow,
  Router,
  SliderField,
  ToggleField,
  staticClasses,
} from "@decky/ui";
import { callable, definePlugin, toaster } from "@decky/api";
import { useCallback, useEffect, useRef, useState } from "react";
import { MdSlowMotionVideo } from "react-icons/md";

// ---------------------------------------------------------------------------------------------
// backend
// ---------------------------------------------------------------------------------------------

// afmf-linux's three options, named after AFMF 2.1 in AMD Software
interface Profile {
  fg: boolean;
  search_mode: "auto" | "standard" | "high";
  performance_mode: "auto" | "quality" | "performance";
  fast_motion: "repeat" | "blend";
  // base frame rate limit (0 = off)
  limit: number;
  // scaling with FSR 1, as in AMD's RSR
  scaling: "off" | "fsr";
  scale_mode: "auto" | "custom";
  scale_factor: number; // hundredths, 100-200 = 1.00-2.00
  sharpness: number; // percent
}

interface LayerStatus {
  installed: boolean;
  version: string | null;
  wrapper: string;
  deck_model: "lcd" | "oled" | null;
  error: string | null;
}

interface GameState {
  appid: string;
  enabled: boolean;
  profile: Profile;
  // Compare (A/B) is on for the running session
  compare: boolean;
  // Steam's own frame limit is on: frame generation and the limit pause in this game
  steam_paused?: boolean;
}

interface GameEntry {
  appid: string;
  name: string;
  enabled: boolean;
}

type LiveState =
  | "no_session"
  | "off"
  | "no_live"
  | "starting"
  | "not_loaded"
  | "loaded"
  | "passthrough"
  | "active"
  | "partial"
  | "below_min"
  | "idle"
  | "stale"
  | "repeating"
  | "live_off"
  | "compare"
  | "unpaced"
  | "scaling_only"
  | "error";

interface Live {
  state: LiveState;
  age?: number;
  // Steam's frame limit in force (0 = off) and the screen's refresh rate
  steam_limit?: number;
  refresh_hz?: number; // the refresh rate gamescope reports (0: unknown)
  steam_cycle_limit?: number; // Steam's frame limit as gamescope applies it (0: off or unknown)
  panel_hz?: number;
  layer?: boolean;
  problem?: string | null;
  reason?: string | null;
  resolution?: string;
  real_fps?: number;
  output_fps?: number;
  generated_pct?: number;
  governor_step?: number;
  no_image_pct?: number;
  min_fps?: number;
  limit?: number;
  restart_needed?: boolean;
  // Steadyframe Limiter's limit for this game (0: none); it limits while frame generation is off
  steadyframe_limit?: number;
  external?: boolean; // an external display is connected
  anti_cheat?: boolean; // the game's folder holds anti-cheat files
  scaling?: {
    active: boolean;
    pending?: boolean;
    method?: string;
    source?: number[];
    output?: number[];
    reason?: string | null;
  };
}

const getStatus = callable<[], LayerStatus>("get_status");
const repairLayer = callable<[], { ok: boolean; error?: string }>("repair_layer");
const getGame = callable<[string], GameState>("get_game");
const setGameEnabled = callable<[string, string, boolean], GameState>("set_game_enabled");
const setGameProfile = callable<[string, Profile], GameState>("set_game_profile");
const resetGameProfile = callable<[string], GameState>("reset_game_profile");
const setCompare = callable<[string, boolean], GameState>("set_compare");
const forgetGame = callable<[string], boolean>("forget_game");
const listGames = callable<[], GameEntry[]>("list_games");
const getLaunchMigration = callable<[], { needed: boolean; old_wrapper_name: string; appids: string[] }>(
  "get_launch_migration",
);
const setLaunchMigrationDone = callable<[], boolean>("set_launch_migration_done");
const getLiveStatus = callable<[string], Live>("get_live_status");
const setSteamPaused = callable<[string, boolean], GameState>("set_steam_paused");

// ---------------------------------------------------------------------------------------------
// Steam launch options
// ---------------------------------------------------------------------------------------------

const SHORTCUT_APP_TYPE = 1073741824;

interface RunningApp {
  appid: string;
  name: string;
  shortcut: boolean;
}

function currentApp(): RunningApp | null {
  const app = Router.MainRunningApp;
  if (!app || !app.appid) return null;
  return {
    appid: String(app.appid),
    name: app.display_name || `App ${app.appid}`,
    shortcut: Number(app.app_type) === SHORTCUT_APP_TYPE,
  };
}

function isShortcut(appid: string): boolean {
  try {
    const ov = appStore.GetAppOverviewByAppID(Number(appid));
    return Number(ov?.app_type) === SHORTCUT_APP_TYPE;
  } catch {
    return false;
  }
}

function readLaunchOptions(appid: string, shortcut: boolean): Promise<string> {
  return new Promise((resolve, reject) => {
    let done = false;
    let reg: { unregister: () => void } | null = null;
    const finish = (value: string | null, err?: string) => {
      if (done) return;
      done = true;
      // the callback may fire synchronously, before `reg` is assigned
      setTimeout(() => reg?.unregister(), 0);
      if (value === null) reject(new Error(err ?? "Could not read launch options"));
      else resolve(value);
    };
    reg = SteamClient.Apps.RegisterForAppDetails(Number(appid), (details) => {
      const opts = shortcut ? details?.strShortcutLaunchOptions : details?.strLaunchOptions;
      finish(opts ?? "");
    });
    setTimeout(() => finish(null, "Timed out reading launch options"), 4000);
  });
}

function writeLaunchOptions(appid: string, shortcut: boolean, value: string) {
  if (shortcut) SteamClient.Apps.SetShortcutLaunchOptions(Number(appid), value);
  else SteamClient.Apps.SetAppLaunchOptions(Number(appid), value);
}

function escapeRe(s: string) {
  return s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function stripWrapper(opts: string, wrapper: string): string {
  // "<wrapper> <appid> " directly in front of %command%, wherever the user put it
  const re = new RegExp(`\\s*${escapeRe(wrapper)}\\s+\\d+(?=\\s+%command%)`, "g");
  let out = opts.replace(re, " ").replace(/\s{2,}/g, " ").trim();
  if (out === "%command%") out = "";
  return out;
}

// Other tools that put frame generation or a MAKO layer into a game: only one per game.
const OTHER_TOOLS: { match: string; name: string }[] = [
  { match: "ls-deck-run", name: "LS Deck" },
  { match: "mako-run", name: "MAKO" },
  { match: "mako-launch", name: "MAKO" },
  { match: "lsfg-vk", name: "lsfg-vk" },
  { match: "~/lsfg", name: "lsfg-vk" },
];

function otherTool(opts: string): string | null {
  return OTHER_TOOLS.find((t) => opts.includes(t.match))?.name ?? null;
}

function addWrapper(opts: string, wrapper: string, appid: string): string {
  const clean = stripWrapper(opts, wrapper);
  const part = `${wrapper} ${appid} %command%`;
  if (clean.includes("%command%")) return clean.replace("%command%", part);
  return clean ? `${part} ${clean}` : part;
}

function hasWrapper(opts: string, wrapper: string): boolean {
  return opts.includes(wrapper);
}

async function applyLaunchOptions(appid: string, wrapper: string, enable: boolean): Promise<boolean> {
  const shortcut = isShortcut(appid);
  const before = await readLaunchOptions(appid, shortcut);
  const next = enable ? addWrapper(before, wrapper, appid) : stripWrapper(before, wrapper);
  if (next !== before) writeLaunchOptions(appid, shortcut, next);
  await new Promise((r) => setTimeout(r, 400));
  const after = await readLaunchOptions(appid, shortcut);
  return hasWrapper(after, wrapper) === enable;
}

// ---------------------------------------------------------------------------------------------
// live status presentation
// ---------------------------------------------------------------------------------------------

// ---------------------------------------------------------------------------------------------
// Steam's frame limit and refresh rate (same code in Steadyframe Limiter, Decky Smooth Frames and
// LS Deck). Steam's own frame limit counts every frame on screen, generated ones too, so with frame
// generation it fights the limit of the real frames: while it is on, frame generation and the limit
// pause in that game. The refresh rate is set with one click, into the profile Steam uses now.
// ---------------------------------------------------------------------------------------------

function fits(fps: number, hz: number): boolean {
  if (fps <= 0 || hz <= 0 || fps > hz * 1.005) return false;
  const n = hz / fps;
  const r = Math.round(n);
  return r >= 1 && r <= 12 && Math.abs(n - r) / r < 0.005;
}

// The highest refresh rate the fps fits (each frame waits least for the next refresh), or 0.
function suggestRefresh(fps: number, rates: number[]): number {
  return rates.filter((hz) => fits(fps, hz)).reduce((a, b) => Math.max(a, b), 0);
}

function nearestFitting(fps: number, rates: number[], count = 3): number[] {
  const all: number[] = [];
  for (const hz of rates)
    for (let n = 1; n <= 12; n++) {
      const f = Math.round((hz / n) * 100) / 100;
      if (f < 20) break;
      if (Number.isInteger(f) && !all.includes(f)) all.push(f);
    }
  return all
    .sort((a, b) => Math.abs(a - fps) - Math.abs(b - fps))
    .slice(0, count)
    .sort((a, b) => a - b);
}
// --- Steam's performance settings (begin)
// Steam keeps the frame limit and the refresh rate globally or per game (Quick Access → Performance).
// The plugin reads them to see whether Steam's own frame limit is on, and sets the refresh rate with
// one click, into the profile Steam uses right now. SteamClient.System.Perf is not documented by
// Valve; the messages are protobufs, written and read here by hand with the field numbers from
// SteamDB's collection of Steam's protobufs (CMsgSystemPerfState, CMsgSystemPerfUpdateSettings,
// CMsgSystemPerfSettingsPerApp, CMsgSystemPerfLimits).

type PbValue = bigint | Uint8Array;

function readVarint(b: Uint8Array, at: number): [bigint, number] {
  let value = 0n;
  let shift = 0n;
  let i = at;
  while (i < b.length) {
    const x = b[i++];
    value |= BigInt(x & 0x7f) << shift;
    if (!(x & 0x80)) break;
    shift += 7n;
  }
  return [value, i];
}

function decodePb(b: Uint8Array): Map<number, PbValue[]> {
  const out = new Map<number, PbValue[]>();
  let i = 0;
  while (i < b.length) {
    let key: bigint;
    [key, i] = readVarint(b, i);
    const field = Number(key >> 3n);
    const wire = Number(key & 7n);
    let value: PbValue;
    if (wire === 0) {
      [value, i] = readVarint(b, i);
    } else if (wire === 2) {
      let len: bigint;
      [len, i] = readVarint(b, i);
      value = b.slice(i, i + Number(len));
      i += Number(len);
    } else if (wire === 1) {
      i += 8;
      continue;
    } else if (wire === 5) {
      i += 4;
      continue;
    } else {
      break;
    }
    if (!out.has(field)) out.set(field, []);
    out.get(field)!.push(value);
  }
  return out;
}

function writeVarint(v: bigint): number[] {
  const out: number[] = [];
  let rest = v;
  do {
    let x = Number(rest & 0x7fn);
    rest >>= 7n;
    if (rest > 0n) x |= 0x80;
    out.push(x);
  } while (rest > 0n);
  return out;
}

function pbField(field: number, value: bigint | number[]): number[] {
  if (typeof value === "bigint") return [...writeVarint(BigInt(field << 3)), ...writeVarint(value)];
  return [...writeVarint(BigInt((field << 3) | 2)), ...writeVarint(BigInt(value.length)), ...value];
}

interface PerfState {
  fpsLimitEnabled: boolean; // Steam's own frame limit is on (off: "Disable Frame Limit")
  raw: string; // the per-app fields Steam sent, for the Details view
  fpsLimit: number;
  hz: number; // the refresh rate Steam sets for the built-in display
  externalHz: number;
  hzMin: number;
  hzMax: number;
  externalHzMin: number;
  externalHzMax: number;
  profile: bigint; // the game id of the profile Steam uses now (0: the global one)
}

// Steam hands the message over as an ArrayBuffer; a base64 text is accepted as well.
function toBytes(data: ArrayBuffer | Uint8Array | string): Uint8Array {
  if (typeof data === "string") return Uint8Array.from(atob(data), (c) => c.charCodeAt(0));
  return data instanceof Uint8Array ? data : new Uint8Array(data);
}

function parsePerfState(data: ArrayBuffer | Uint8Array | string): PerfState {
  const state = decodePb(toBytes(data));
  const num = (m: Map<number, PbValue[]> | undefined, f: number) => {
    const v = m?.get(f)?.[0];
    return typeof v === "bigint" ? Number(v) : 0;
  };
  const sub = (m: Map<number, PbValue[]> | undefined, f: number) => {
    const v = m?.get(f)?.[0];
    return v instanceof Uint8Array ? decodePb(v) : undefined;
  };
  const limits = sub(state, 1);
  const perApp = sub(sub(state, 2), 2);
  const profile = state.get(4)?.[0];
  return {
    // is_fps_limit_enabled; protobuf leaves out false values, so a missing field means off (the
    // frame limit value stays set while "Disable Frame Limit" is on and says nothing)
    fpsLimitEnabled: num(perApp, 10) !== 0,
    raw: perApp ? [...perApp.keys()].sort((a, b) => a - b).map((k) => `${k}=${num(perApp, k)}`).join(" ") : "none",
    fpsLimit: num(perApp, 2),
    hz: num(perApp, 13),
    externalHz: num(perApp, 17),
    hzMin: num(limits, 11),
    hzMax: num(limits, 12),
    externalHzMin: num(limits, 19),
    externalHzMax: num(limits, 20),
    profile: typeof profile === "bigint" ? profile : 0n,
  };
}

// CMsgSystemPerfUpdateSettings { gameid = profile, settings_delta { per_app { display_(external_)refresh_manual_hz } } }
function refreshUpdate(profile: bigint, hz: number, external: boolean): string {
  const perApp = pbField(external ? 17 : 13, BigInt(hz));
  const settings = pbField(2, perApp);
  const msg = [...pbField(1, profile), ...pbField(3, settings)];
  return btoa(String.fromCharCode(...msg));
}

// An update that changes nothing: Steam answers with its current state. Steam only reports its
// settings when they change, so without this the plugin would not know them until then.
function emptyUpdate(): string {
  return btoa(String.fromCharCode(...pbField(3, [])));
}
// --- Steam's performance settings (end)

// Sets the refresh rate in the profile Steam uses now. False if Steam's interface is not there.
let currentProfile = 0n;
function applyRefresh(hz: number, external: boolean): boolean {
  try {
    const api = (SteamClient as any)?.System?.Perf;
    if (!api?.UpdateSettings) return false;
    api.UpdateSettings(refreshUpdate(currentProfile, hz, external));
    return true;
  } catch {
    return false;
  }
}

// Followed from the moment the plugin loads, also while the Quick Access Menu is closed.
let perfState: PerfState | null = null;
const perfListeners = new Set<(s: PerfState) => void>();
let perfReg: { unregister?: () => void } | null = null;
let pauseTimer: number | null = null;
let pausedApp: string | null = null;
let fallbackLimit = false; // Steam's frame limit seen another way (the live status), when Steam does not report it

function syncSteamPause() {
  const app = Router.MainRunningApp?.appid ? String(Router.MainRunningApp.appid) : null;
  // Steam's settings decide; the fallback only counts when Steam has not reported them
  const want = app && (perfState ? perfState.fpsLimitEnabled : fallbackLimit) ? app : null;
  if (want === pausedApp) return;
  if (pausedApp) setSteamPaused(pausedApp, false).catch(() => {});
  if (want) setSteamPaused(want, true).catch(() => {});
  pausedApp = want;
}

function startWatching() {
  const api = (SteamClient as any)?.System?.Perf;
  try {
    perfReg =
      api?.RegisterForStateChanges?.((data: ArrayBuffer | string) => {
        try {
          perfState = parsePerfState(data);
          currentProfile = perfState.profile;
          perfListeners.forEach((f) => f(perfState!));
          syncSteamPause();
        } catch {
          // keep the last state
        }
      }) ?? null;
  } catch {
    perfReg = null;
  }
  try {
    if (perfReg) api?.UpdateSettings?.(emptyUpdate());
  } catch {
    // the state then comes with the next change in Steam's settings
  }
  pauseTimer = window.setInterval(syncSteamPause, 1000);
}

function stopWatching() {
  perfReg?.unregister?.();
  if (pauseTimer) window.clearInterval(pauseTimer);
  if (pausedApp) setSteamPaused(pausedApp, false).catch(() => {});
  pausedApp = null;
}

function usePerf(): PerfState | null {
  const [s, set] = useState<PerfState | null>(perfState);
  useEffect(() => {
    perfListeners.add(set);
    return () => {
      perfListeners.delete(set);
    };
  }, []);
  return s;
}

// A problem the user must see at once: Steam's own frame limit is on, or the refresh rate does
// not fit the frame rate on screen.
function Warning({ tone, title, children }: { tone: "red" | "yellow"; title: string; children?: React.ReactNode }) {
  const color = tone === "red" ? "#d9453a" : "#d6a01d";
  return (
    <div
      style={{
        border: `2px solid ${color}`,
        background: tone === "red" ? "rgba(217, 69, 58, 0.18)" : "rgba(214, 160, 29, 0.18)",
        borderRadius: "6px",
        padding: "8px 10px",
        margin: "4px 0",
      }}
    >
      <div style={{ fontSize: "14px", fontWeight: 700, color: "#ffffff", marginBottom: "4px" }}>⚠ {title}</div>
      <div style={{ fontSize: "12px", lineHeight: "16px", color: "#e6e8ea" }}>{children}</div>
    </div>
  );
}

// The warnings and the one-click refresh rate for the running game. `output`: frames per second on
// screen (real × multiplier), 0 when the plugin does not set the frame rate. `steamLimit` and
// `refreshHz` come from the live status, for when Steam does not report its settings.
function SteamPerfWarnings({
  active,
  output,
  model,
  external,
  steamLimit,
  refreshHz,
  onUseBase,
  baseFor,
}: {
  active: boolean;
  output: number;
  model: "lcd" | "oled" | null | undefined;
  external: boolean;
  steamLimit?: number;
  refreshHz?: number;
  onUseBase?: (base: number) => void;
  baseFor?: (output: number) => number | null;
}) {
  const perf = usePerf();
  const [requested, setRequested] = useState<{ hz: number; at: number } | null>(null);
  const [revert, setRevert] = useState<{ hz: number; until: number } | null>(null);
  const [, setTick] = useState(0);
  const limitSeen = active && !!steamLimit && steamLimit > 0;
  useEffect(() => {
    fallbackLimit = limitSeen;
    syncSteamPause();
  }, [limitSeen]);
  useEffect(() => {
    if (!revert) return undefined;
    const t = window.setInterval(() => {
      setTick((n) => n + 1);
      if (Date.now() >= revert.until) {
        applyRefresh(revert.hz, true);
        setRevert(null);
      }
    }, 500);
    return () => window.clearInterval(t);
  }, [revert]);
  if (!active) return null;

  const otherLimiters = (
    <PanelSectionRow>
      <div style={{ fontSize: "12px", color: "#b8bcbf" }}>Turn off other frame limiters for this game, e.g. Steam's frame limit or the game's own.</div>
    </PanelSectionRow>
  );

  if (perf ? perf.fpsLimitEnabled : limitSeen) {
    const fps = perf?.fpsLimit || steamLimit || 0;
    return (
      <PanelSectionRow>
        <Warning tone="red" title={`Steam's Frame Limit is on${fps ? ` (${fps} FPS)` : ""}`}>
          Frame generation and the frame rate limit are paused in this game: Steam's limit counts generated frames too and works
          against the limit of the real frames. Open … → Performance and turn on <b>Disable Frame Limit</b>. Your settings stay.
        </Warning>
      </PanelSectionRow>
    );
  }

  const range = (lo: number, hi: number) => Array.from({ length: Math.max(0, hi - lo + 1) }, (_, i) => lo + i);
  const rates =
    perf && external && perf.externalHzMin > 0 && perf.externalHzMax >= perf.externalHzMin
      ? range(perf.externalHzMin, perf.externalHzMax)
      : perf && !external && perf.hzMin > 0 && perf.hzMax >= perf.hzMin
        ? range(perf.hzMin, perf.hzMax)
        : model === "oled"
          ? range(45, 90)
          : range(40, 60);
  // The refresh rate now: Steam's setting, else the live status; 0 if neither says.
  const currentHz = (perf ? (external ? perf.externalHz : perf.hz) : 0) || refreshHz || 0;
  if (revert)
    return (
      <>
        <PanelSectionRow>
          <div style={{ fontSize: "12px" }}>
            The external display now runs at {currentHz} Hz. Going back to {revert.hz} Hz in{" "}
            {Math.max(0, Math.ceil((revert.until - Date.now()) / 1000))} s.
          </div>
        </PanelSectionRow>
        <PanelSectionRow>
          <ButtonItem layout="below" onClick={() => setRevert(null)}>
            Keep {currentHz} Hz
          </ButtonItem>
        </PanelSectionRow>
      </>
    );
  if (output <= 0) return otherLimiters;
  if (currentHz > 0 && fits(output, currentHz))
    return (
      <>
        <PanelSectionRow>
          <div style={{ fontSize: "12px", color: "#5ba32b" }}>
            {output} FPS on screen fit {currentHz} Hz: every frame stays on screen equally long.
            {perf && (perf.profile !== 0n ? " Saved in this game's Steam profile." : " Saved in Steam's global profile.")}
          </div>
        </PanelSectionRow>
        {otherLimiters}
      </>
    );
  const fitting = rates.filter((r) => fits(output, r)).sort((a, b) => b - a).slice(0, 3);
  const hz = currentHz > 0 ? suggestRefresh(output, rates) : 0;
  const failed = !!requested && currentHz !== requested.hz && Date.now() - requested.at > 2500;
  const setRefresh = (target: number) => {
    const previous = currentHz;
    if (!applyRefresh(target, external)) {
      setRequested({ hz: target, at: 0 });
      return;
    }
    setRequested({ hz: target, at: Date.now() });
    if (external && previous > 0 && previous !== target) setRevert({ hz: previous, until: Date.now() + 15000 });
  };
  const where = !perf
    ? ""
    : perf.profile !== 0n
      ? "It is saved in this game's Steam profile."
      : "It is saved in Steam's global profile, for every game without its own; turn on Use per-game profile in Steam (… → Performance) to keep it for this game only.";
  const bases = fitting.length > 0 || !baseFor ? [] : nearestFitting(output, rates).map(baseFor).filter((b): b is number => !!b);
  // the buttons: the one fitting rate when the current one is known, else every fitting rate
  const buttons = currentHz > 0 ? (hz > 0 ? [hz] : []) : fitting;
  return (
    <>
      <PanelSectionRow>
        {fitting.length === 0 ? (
          <Warning tone="yellow" title={`${output} FPS fit none of the refresh rates`}>
            The {external ? "display" : "Deck"} has no VRR, so frames can't look even at {output} FPS on screen.
            {bases.length > 0 && " Pick a fitting frame rate below."}
          </Warning>
        ) : currentHz > 0 ? (
          <Warning tone="red" title={`Refresh rate ${currentHz} Hz does not fit ${output} FPS`}>
            The {external ? "display" : "Deck"} has no VRR: {output} FPS on screen only look even at a refresh rate it divides evenly. Set{" "}
            {hz} Hz. {where}
          </Warning>
        ) : (
          <div style={{ fontSize: "12px", color: "#b8bcbf" }}>
            {output} FPS on screen look even at {fitting.join(" or ")} Hz (the {external ? "display" : "Deck"} has no VRR). The current
            refresh rate could not be read: set one of these.
          </div>
        )}
      </PanelSectionRow>
      {!failed &&
        buttons.map((r) => (
          <PanelSectionRow key={r}>
            <ButtonItem layout="below" onClick={() => setRefresh(r)}>
              Set Refresh Rate to {r} Hz
            </ButtonItem>
          </PanelSectionRow>
        ))}
      {failed && (
        <PanelSectionRow>
          <div style={{ fontSize: "12px", color: "#d6a01d" }}>Set the Refresh Rate to {requested?.hz} Hz by hand: … button → Performance.</div>
        </PanelSectionRow>
      )}
      {onUseBase &&
        [...new Set(bases)].map((b) => (
          <PanelSectionRow key={b}>
            <ButtonItem layout="below" onClick={() => onUseBase(b)}>
              Use {b} FPS
            </ButtonItem>
          </PanelSectionRow>
        ))}
      {otherLimiters}
    </>
  );
}

type Tone = "green" | "yellow" | "red" | "grey" | "blue";
const TONE_COLOR: Record<Tone, string> = {
  green: "#5ba32b",
  yellow: "#d6a01d",
  red: "#d9453a",
  grey: "#8b929a",
  blue: "#1a9fff",
};

function describe(live: Live | null, enabled: boolean, launchOk: boolean): { tone: Tone; title: string; detail?: string } {
  if (!live) return { tone: "grey", title: "Loading status…" };
  if (live.state === "live_off" && enabled && live.scaling?.active)
    return { tone: "green", title: "Scaling active – frame generation off", detail: "Frame generation switches on instantly while the game runs." };
  if (live.state === "live_off" || (!enabled && live.state !== "no_session" && live.state !== "off"))
    return {
      tone: "grey",
      title: enabled ? "Frame generation off" : "Off",
      detail: "Real frames only, no frame limit. Turn it back on to compare – it switches instantly while the game runs.",
    };
  const fps =
    live.real_fps !== undefined ? `${live.real_fps} real FPS → ~${live.output_fps} FPS` : undefined;
  switch (live.state) {
    case "no_session":
      if (enabled && !launchOk)
        return { tone: "red", title: "Launch option missing", detail: "Turn the toggle off and on again." };
      return enabled
        ? { tone: "yellow", title: "Enabled – restart required", detail: "Smooth Frames loads when the game starts. Quit and relaunch it." }
        : { tone: "grey", title: "Off" };
    case "off":
      return enabled
        ? { tone: "yellow", title: "Enabled – restart required", detail: "This session was started without Smooth Frames." }
        : { tone: "grey", title: "Off", detail: "Will not load on the next launch." };
    case "scaling_only":
      return { tone: "green", title: "Scaling active – frame generation off" };
    case "compare":
      return {
        tone: "blue",
        title: "Compare: real frames only",
        detail: `${live.real_fps} real FPS, still limited to ${live.limit} FPS. Switch Compare off to see frame generation again.`,
      };
    case "no_live":
      return { tone: "blue", title: "Loaded", detail: "No statistics from the layer for this session." };
    case "starting":
      return { tone: "grey", title: "Game starting…" };
    case "not_loaded":
      return {
        tone: "red",
        title: "Layer not loaded",
        detail: "No output from afmf-linux. Likely causes: layer not installed, 32-bit game, or a game that does not render with Vulkan (e.g. OpenGL).",
      };
    case "loaded":
      return { tone: "yellow", title: "Layer loaded – waiting for frames…" };
    case "passthrough":
      return { tone: "red", title: "Pass-through – no frame generation", detail: live.reason ? `Reason: ${live.reason}` : undefined };
    case "active":
      return { tone: "green", title: "Active – generating frames", detail: fps };
    case "partial": {
      let why = "";
      if ((live.governor_step ?? 0) >= 2) why = ` GPU busy: only every ${live.governor_step}. frame gets a generated frame.`;
      else if ((live.no_image_pct ?? 0) > 20) why = " Not enough free swapchain images.";
      return { tone: "yellow", title: `Partially active (${live.generated_pct}%)`, detail: (fps ?? "") + "." + why };
    }
    case "below_min":
      return {
        tone: "yellow",
        title: "Paused – frame rate too low",
        detail: `${live.real_fps} real FPS is below ${live.min_fps}. Frame generation resumes once the game runs faster.`,
      };
    case "idle":
      return {
        tone: "yellow",
        title: "Loaded, but no generated frames",
        detail: (live.no_image_pct ?? 0) > 20 ? "No free swapchain images for generated frames." : fps,
      };
    case "stale":
      return { tone: "grey", title: "No new frames", detail: "Game paused, in a menu or in the background." };
    case "unpaced":
      return {
        tone: "red",
        title: "Generating frames, but not paced",
        detail:
          "Generated frames reach the screen together with the real ones, so motion is not smoother – only latency rises. Please report this game with its log.",
      };
    case "repeating":
      return {
        tone: "red",
        title: "Repeating frames only",
        detail:
          "The layer cannot interpolate here and only shows frames twice, so motion is not smoother." +
          (live.problem ? ` (${live.problem})` : ""),
      };
    default:
      return { tone: "red", title: "Could not read status", detail: live.problem ?? undefined };
  }
}

// MAKO's reasons for not scaling, in plain words
const SCALING_REASON: Record<string, string> = {
  "gamescope-presentation-target-no-headroom":
    "the game outputs at the screen's resolution. Lower it in the game's settings; if it already is, try windowed or exclusive fullscreen.",
  "variable-surface-no-headroom":
    "the game outputs at the screen's resolution. Lower it in the game's settings; if it already is, try windowed or exclusive fullscreen.",
  "variable-surface-memory-budget": "not enough graphics memory for the larger image.",
  "gamescope-presentation-target-unavailable": "the screen size could not be read from Gamescope. Restart the game.",
  "gamescope-wsi-surface-unproven": "the screen size could not be read from Gamescope. Restart the game.",
  "application-extent-mismatch": "the game picked its own window size. Try another display mode in the game.",
  "application-extent-override-no-source-presentation-split":
    "the game picked its own window size. Try another display mode in the game.",
  "factor-not-upscaling": "a factor of 1.0 does not scale.",
  "swapchain-shape-unsupported": "the game's output format is not supported.",
  "swapchain-format-unsupported": "the game's output format is not supported.",
  "queue-presentation-unsupported": "the game's output format is not supported.",
  "queue-commands-unsupported": "the game's output format is not supported.",
  "process-unsupported": "not supported for this program.",
};

function scalingReason(reason?: string | null): string {
  if (!reason) return " – the game may not render with Vulkan.";
  return `: ${SCALING_REASON[reason] ?? reason}`;
}

function ScalingLine({ scaling }: { scaling: NonNullable<Live["scaling"]> }) {
  if (!scaling.active) {
    if (scaling.pending) return <div style={{ opacity: 0.8 }}>Scaling: starting…</div>;
    return (
      <div style={{ color: TONE_COLOR.yellow }}>
        Scaling not active{scalingReason(scaling.reason)}
      </div>
    );
  }
  const size =
    scaling.source?.[0] && scaling.output?.[0]
      ? ` · ${scaling.source[0]}×${scaling.source[1]} → ${scaling.output[0]}×${scaling.output[1]}`
      : "";
  return <div style={{ opacity: 0.8 }}>Scaling: FSR{size}</div>;
}

function GameLine({ app, live, enabled, launchOk }: { app: RunningApp; live: Live | null; enabled: boolean; launchOk: boolean }) {
  const d = describe(live, enabled, launchOk);
  const restart = enabled && live?.restart_needed && live.state !== "no_session" && live.state !== "off";
  return (
    <div>
      <div style={{ fontWeight: "bold", color: "#dcdedf" }}>
        {app.name}
        {app.shortcut && <span style={{ opacity: 0.6, fontWeight: "normal" }}> (Non-Steam)</span>}
      </div>
      <div style={{ display: "flex", alignItems: "center", gap: "6px", marginTop: "2px" }}>
        <span
          style={{
            width: "8px",
            height: "8px",
            borderRadius: "50%",
            background: TONE_COLOR[d.tone],
            boxShadow: d.tone === "green" ? `0 0 6px ${TONE_COLOR.green}` : undefined,
            flexShrink: 0,
          }}
        />
        <span>{d.title}</span>
      </div>
      {d.detail && <div style={{ opacity: 0.8 }}>{d.detail}</div>}
      {live?.scaling && (enabled || live.scaling.active) && <ScalingLine scaling={live.scaling} />}
      {!enabled && live?.scaling?.active && (
        <div style={{ color: TONE_COLOR.yellow }}>Scaling stays active until the game restarts.</div>
      )}
      {restart && <div style={{ color: TONE_COLOR.yellow }}>Restart the game to apply your changes.</div>}
    </div>
  );
}

// ---------------------------------------------------------------------------------------------
// settings (afmf-linux's options, named after AFMF 2.1)
// ---------------------------------------------------------------------------------------------

function limitText(v: number): string {
  if (v <= 0) return "Off – the game's real (base) frames are not limited. Applies instantly.";
  return `Limits the game's real (base) frames to ${v} FPS. Frame generation doubles them: ${v} → ${v * 2} FPS on screen. Applies instantly, only while Smooth Frames is on.`;
}

function LimitControl({
  value,
  fallback,
  onChange,
  disabled,
}: {
  value: number;
  fallback: number;
  onChange: (v: number, slider: boolean) => void;
  disabled?: boolean;
}) {
  const [v, setV] = useState(value);
  useEffect(() => setV(value), [value]);
  const enabled = v > 0;
  return (
    <>
      <PanelSectionRow>
        <ToggleField
          label="Frame Rate Limit"
          description={limitText(v)}
          checked={enabled}
          disabled={disabled}
          onChange={(on) => {
            const next = on ? fallback : 0;
            setV(next);
            onChange(next, false);
          }}
        />
      </PanelSectionRow>
      {enabled && (
        <PanelSectionRow>
          <SliderField
            label="Base FPS"
            value={v}
            min={10}
            max={120}
            step={1}
            showValue={true}
            editableValue={true}
            valueSuffix=" FPS"
            disabled={disabled}
            onChange={(n) => {
              setV(n);
              onChange(n, true);
            }}
          />
        </PanelSectionRow>
      )}
    </>
  );
}

function GameSettings({
  profile,
  onChange,
  onReset,
  deck,
  compare,
  running,
  onCompare,
  disabled,
}: {
  disabled?: boolean;
  profile: Profile;
  onChange: (p: Profile) => void;
  onReset: () => void;
  deck: LayerStatus["deck_model"];
  compare: boolean;
  running: boolean;
  onCompare: (on: boolean) => void;
}) {
  const [p, set] = useProfileEditor(profile, onChange);
  const [showOptions, setShowOptions] = useState(false);
  // half the built-in refresh rate when the limit is switched back on
  const fallback = deck === "oled" ? 45 : 30;

  return (
    <>
      <PanelSectionRow>
        <ToggleField
          label="Frame Generation"
          description={
            p.fg
              ? "Doubles the frame rate. Switches instantly while the game runs."
              : "Off – real frames only. Switches instantly while the game runs."
          }
          checked={p.fg}
          disabled={disabled}
          onChange={(v) => set("fg", v)}
        />
      </PanelSectionRow>
      {p.fg && <LimitControl value={p.limit} fallback={fallback} disabled={disabled} onChange={(v, slider) => set("limit", v, slider)} />}
      {p.fg && (
        <PanelSectionRow>
          <ToggleField
            label="Compare"
            description={
              p.limit <= 0
                ? "Needs a frame rate limit, so real frames and frame generation run at the same base frame rate."
                : !running
                  ? "A/B while the game runs: real frames only, still limited to the frame rate limit."
                  : compare
                    ? `Real frames only at ${p.limit} FPS. Switch off for frame generation: ${p.limit} → ${p.limit * 2} FPS.`
                    : `Real frames only, still limited to ${p.limit} FPS. Off again at the next game start.`
            }
            checked={compare && p.limit > 0}
            disabled={disabled || p.limit <= 0 || (!running && !compare)}
            onChange={onCompare}
          />
        </PanelSectionRow>
      )}
      {p.fg && (
        <PanelSectionRow>
          <ToggleField label="Frame Generation Options" checked={showOptions} onChange={setShowOptions} />
        </PanelSectionRow>
      )}
      {p.fg && showOptions && (
        <>
          <PanelSectionRow>
            <DropdownItem
              label="Search Mode"
              description="How far motion is searched. High helps with fast camera pans but costs more. Auto: Standard with Performance Mode, High with Quality."
              rgOptions={[
                { data: "auto", label: "Auto" },
                { data: "standard", label: "Standard" },
                { data: "high", label: "High" },
              ]}
              selectedOption={p.search_mode}
              onChange={(o) => set("search_mode", o.data)}
            />
          </PanelSectionRow>
          <PanelSectionRow>
            <DropdownItem
              label="Performance Mode"
              description="Motion is estimated at half (Performance) or full (Quality) resolution. Auto uses Performance on the Steam Deck."
              rgOptions={[
                { data: "auto", label: "Auto" },
                { data: "quality", label: "Quality" },
                { data: "performance", label: "Performance" },
              ]}
              selectedOption={p.performance_mode}
              onChange={(o) => set("performance_mode", o.data)}
            />
          </PanelSectionRow>
          <PanelSectionRow>
            <DropdownItem
              label="Fast Motion Response"
              description="Where motion is uncertain: Repeat Frame shows the previous frame there, Blended Frame mixes both frames."
              rgOptions={[
                { data: "repeat", label: "Repeat Frame" },
                { data: "blend", label: "Blended Frame" },
              ]}
              selectedOption={p.fast_motion}
              onChange={(o) => set("fast_motion", o.data)}
            />
          </PanelSectionRow>
          <PanelSectionRow>
            <ButtonItem layout="below" onClick={onReset}>
              Reset to defaults
            </ButtonItem>
          </PanelSectionRow>
        </>
      )}
    </>
  );
}

// Factor as in Lossless Scaling: 1.0, 1.25, 1.5 …
function formatFactor(hundredths: number): string {
  return (hundredths / 100).toFixed(hundredths % 10 === 0 ? 1 : 2);
}

// Scaling with FSR 1, as in AMD's RSR: the game renders smaller, FSR 1 scales it to the screen
// before frame generation. Auto fills the screen; Custom uses a factor of 1.0-2.0.
function ScalingSettings({ profile, onChange }: { profile: Profile; onChange: (p: Profile) => void }) {
  const [p, set] = useProfileEditor(profile, onChange);
  const on = p.scaling !== "off";
  const custom = p.scale_mode === "custom";
  return (
    <>
      <PanelSectionRow>
        <DropdownItem
          label="Scaling"
          description={
            on
              ? "Lower the resolution in the game's settings: FSR 1 scales it up before frame generation. Restart the game after turning it on or off."
              : "Off – the game is shown at its own resolution. Restart the game after turning it on."
          }
          rgOptions={[
            { data: "off", label: "Off" },
            { data: "fsr", label: "FSR" },
          ]}
          selectedOption={p.scaling}
          onChange={(o) => set("scaling", o.data)}
        />
      </PanelSectionRow>
      {on && (
        <>
          <PanelSectionRow>
            <DropdownItem
              label="Mode"
              description={
                custom
                  ? "The game's resolution × the factor, at most the screen size. Restart the game after changing it."
                  : "Scales the game's resolution up to the screen size (at most 2×), keeping its aspect ratio."
              }
              rgOptions={[
                { data: "auto", label: "Auto" },
                { data: "custom", label: "Custom" },
              ]}
              selectedOption={p.scale_mode}
              onChange={(o) => set("scale_mode", o.data)}
            />
          </PanelSectionRow>
          {custom && (
            <PanelSectionRow>
              <SliderField
                label={`Factor  ${formatFactor(p.scale_factor)}`}
                value={p.scale_factor}
                min={100}
                max={200}
                step={5}
                notchCount={5}
                notchLabels={[
                  { notchIndex: 0, label: "1.0", value: 100 },
                  { notchIndex: 1, label: "1.25", value: 125 },
                  { notchIndex: 2, label: "1.5", value: 150 },
                  { notchIndex: 3, label: "1.75", value: 175 },
                  { notchIndex: 4, label: "2.0", value: 200 },
                ]}
                onChange={(n) => set("scale_factor", n, true)}
              />
            </PanelSectionRow>
          )}
          <PanelSectionRow>
            <SliderField
              label="Sharpness"
              value={p.sharpness}
              min={0}
              max={100}
              step={5}
              showValue={true}
              valueSuffix=" %"
              onChange={(n) => set("sharpness", n, true)}
            />
          </PanelSectionRow>
        </>
      )}
    </>
  );
}

// Local copy of the profile for one section. Dropdowns and toggles save at once, sliders after
// a short pause; a pending save is sent when the section closes, and the game's saved profile
// never overwrites a change that is still on its way.
function useProfileEditor(profile: Profile, onChange: (p: Profile) => void) {
  const [p, setP] = useState<Profile>(profile);
  const cur = useRef<Profile>(profile);
  const pending = useRef(false);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const latest = useRef(onChange);
  latest.current = onChange;
  useEffect(() => {
    if (pending.current) return;
    cur.current = profile;
    setP(profile);
  }, [profile]);
  const flush = useCallback(() => {
    if (timer.current) clearTimeout(timer.current);
    timer.current = null;
    if (!pending.current) return;
    pending.current = false;
    latest.current(cur.current);
  }, []);
  useEffect(() => flush, [flush]);
  const patch = useCallback(
    (changes: Partial<Profile>, slider = false) => {
      cur.current = { ...cur.current, ...changes };
      setP(cur.current);
      pending.current = true;
      if (timer.current) clearTimeout(timer.current);
      if (slider) timer.current = setTimeout(flush, 350);
      else flush();
    },
    [flush],
  );
  const set = <K extends keyof Profile>(k: K, v: Profile[K], slider = false) =>
    patch({ [k]: v } as Partial<Profile>, slider);
  return [p, set, patch] as const;
}

const FG_KEYS: (keyof Profile)[] = ["fg", "search_mode", "performance_mode", "fast_motion", "limit"];
const SCALING_KEYS: (keyof Profile)[] = ["scaling", "scale_mode", "scale_factor", "sharpness"];

// ---------------------------------------------------------------------------------------------
// main panel
// ---------------------------------------------------------------------------------------------

function Content() {
  const [status, setStatus] = useState<LayerStatus | null>(null);
  const [app, setApp] = useState<RunningApp | null>(currentApp());
  const [game, setGame] = useState<GameState | null>(null);
  const [conflict, setConflict] = useState<string | null>(null);
  const [launchOk, setLaunchOk] = useState(true);
  const [toggling, setToggling] = useState(false);
  const [live, setLive] = useState<Live | null>(null);
  const [games, setGames] = useState<GameEntry[]>([]);
  const enabledCount = games.filter((g) => g.enabled).length;
  const [cleaning, setCleaning] = useState(false);
  // the two sections save independently: each sends only its own keys on top of the latest profile
  const gameRef = useRef<GameState | null>(null);
  gameRef.current = game;
  // the newest profile, including saves still on their way (two sections can save at once)
  const sentProfile = useRef<Profile | null>(null);
  const saveSeq = useRef(0);
  const saveKeys = (keys: (keyof Profile)[]) => async (p: Profile) => {
    const cur = gameRef.current;
    if (!app || !cur) return;
    const merged = { ...(sentProfile.current ?? cur.profile) } as Record<string, unknown>;
    for (const k of keys) merged[k] = p[k];
    sentProfile.current = merged as unknown as Profile;
    const seq = ++saveSeq.current;
    try {
      const g = await setGameProfile(app.appid, merged as unknown as Profile);
      if (seq === saveSeq.current) setGame(g); // else a newer save is on its way: its answer counts
    } finally {
      if (seq === saveSeq.current) sentProfile.current = null;
    }
  };

  const refreshStatus = useCallback(async () => setStatus(await getStatus()), []);
  const refreshGames = useCallback(async () => setGames(await listGames()), []);

  useEffect(() => {
    refreshStatus();
    refreshGames();
  }, []);

  // follow the running game
  useEffect(() => {
    const id = setInterval(() => {
      const a = currentApp();
      setApp((prev) => (prev?.appid === a?.appid ? prev : a));
    }, 1500);
    return () => clearInterval(id);
  }, []);

  // the running game's settings, and whether its launch option is in place
  useEffect(() => {
    setGame(null);
    setLive(null);
    if (!app) return;
    let cancelled = false;
    (async () => {
      const g = await getGame(app.appid);
      if (cancelled) return;
      setGame(g);
      setConflict(null);
      if (status) {
        try {
          const opts = await readLaunchOptions(app.appid, app.shortcut);
          if (cancelled) return;
          if (g.enabled) setLaunchOk(hasWrapper(opts, status.wrapper));
          setConflict(otherTool(opts));
        } catch {
          /* keep the last value */
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [app?.appid, status?.wrapper]);

  // live status every 2 s while the panel is open
  useEffect(() => {
    if (!app) return;
    let stop = false;
    const tick = async () => {
      try {
        const l = await getLiveStatus(app.appid);
        if (!stop) setLive(l);
      } catch {
        /* ignore */
      }
    };
    tick();
    const id = setInterval(tick, 2000);
    return () => {
      stop = true;
      clearInterval(id);
    };
  }, [app?.appid]);

  const toggleGame = async (on: boolean) => {
    if (!app || !status) return;
    setToggling(true);
    try {
      const ok = await applyLaunchOptions(app.appid, status.wrapper, on);
      setGame(await setGameEnabled(app.appid, app.name, on));
      // the layer re-reads its control file within 250 ms
      setTimeout(async () => setLive(await getLiveStatus(app.appid)), 400);
      setLaunchOk(on ? ok : true);
      if (on && !ok) toaster.toast({ title: "Smooth Frames", body: "Could not set the launch option." });
      refreshGames();
    } catch (e) {
      toaster.toast({ title: "Smooth Frames", body: String(e) });
    } finally {
      setToggling(false);
    }
  };

  const removeAll = async () => {
    if (!status) return;
    setCleaning(true);
    for (const g of games) {
      try {
        await applyLaunchOptions(g.appid, status.wrapper, false);
      } catch {
        /* app may be uninstalled: forget it anyway */
      }
      await forgetGame(g.appid);
    }
    setCleaning(false);
    if (app) setGame(await getGame(app.appid));
    refreshGames();
    toaster.toast({ title: "Smooth Frames", body: "Smooth Frames removed from all games." });
  };

  const doRepair = async () => {
    const r = await repairLayer();
    toaster.toast({ title: "Smooth Frames", body: r.ok ? "Frame generation layer reinstalled." : `Failed: ${r.error}` });
    await refreshStatus();
  };

  const layerReady = !!status?.installed;
  const enabled = !!game?.enabled;
  const perf = usePerf();
  const steamLimitOn = enabled && !!perf?.fpsLimitEnabled;
  const prof = game?.profile;
  // frames per second on screen: real × 2 with frame generation, real only in Compare
  const output = enabled && prof && prof.fg && prof.limit > 0 ? (game?.compare ? prof.limit : prof.limit * 2) : 0;

  return (
    <>
      <PanelSection>
        {status && !layerReady && (
          <PanelSectionRow>
            <ButtonItem
              layout="below"
              label="Frame generation layer missing"
              description={status.error ?? "The plugin could not set up its layer."}
              onClick={doRepair}
            >
              Repair
            </ButtonItem>
          </PanelSectionRow>
        )}
        <PanelSectionRow>
          <ToggleField
            label="Smooth Frames"
            description={
              app ? (
                <GameLine app={app} live={layerReady ? live : null} enabled={enabled} launchOk={launchOk} />
              ) : (
                "Start a game to turn Smooth Frames on for it."
              )
            }
            checked={enabled}
            disabled={!app || !layerReady || toggling || !game || (!enabled && !!conflict)}
            onChange={toggleGame}
          />
        </PanelSectionRow>
        {app && live?.anti_cheat && (
          <PanelSectionRow>
            <div style={{ fontSize: "12px", color: TONE_COLOR.yellow }}>
              This game uses anti-cheat. Using frame generation or scaling in online games is at your own risk.
            </div>
          </PanelSectionRow>
        )}
        {app && conflict && (
          <PanelSectionRow>
            <div style={{ color: TONE_COLOR.yellow }}>
              {enabled
                ? `${conflict} is also in this game's launch options. Use only one per game.`
                : `${conflict} is on for this game. Turn it off there first – only one per game.`}
            </div>
          </PanelSectionRow>
        )}
        {app && enabled && (
          <SteamPerfWarnings
            active={!!live && live.state !== "no_session" && !!prof?.fg}
            output={output}
            model={status?.deck_model}
            external={!!live?.external}
            steamLimit={live?.steam_cycle_limit}
            refreshHz={live?.refresh_hz}
            baseFor={(o) => (game?.compare ? o : o % 2 === 0 ? o / 2 : null)}
            onUseBase={(b) => prof && saveKeys(FG_KEYS)({ ...prof, limit: b })}
          />
        )}
        {app && enabled && prof && !prof.fg && !!live?.steadyframe_limit && (
          <PanelSectionRow>
            <div style={{ fontSize: "12px", color: TONE_COLOR.green }}>
              Frame generation is off: Steadyframe Limiter holds this game at {live.steadyframe_limit} FPS. With frame generation on,
              Smooth Frames limits the real frames and Steadyframe steps back.
            </div>
          </PanelSectionRow>
        )}
        {app && game?.enabled && (
          <GameSettings
            disabled={steamLimitOn}
            deck={status?.deck_model ?? null}
            profile={game.profile}
            onChange={saveKeys(FG_KEYS)}
            onReset={async () => setGame(await resetGameProfile(app.appid))}
            compare={game.compare}
            running={!!live && !["no_session", "off", "error"].includes(live.state)}
            onCompare={async (on) => {
              try {
                setGame(await setCompare(app.appid, on));
                setTimeout(async () => setLive(await getLiveStatus(app.appid)), 400);
              } catch (e) {
                toaster.toast({ title: "Smooth Frames", body: String(e) });
              }
            }}
          />
        )}
      </PanelSection>

      {app && game?.enabled && (
        <PanelSection title="Scaling">
          <ScalingSettings profile={game.profile} onChange={saveKeys(SCALING_KEYS)} />
          {!game.profile.fg && game.profile.scaling === "off" && (
            <PanelSectionRow>
              <div style={{ color: TONE_COLOR.yellow }}>Nothing is active yet: turn on Frame Generation or Scaling.</div>
            </PanelSectionRow>
          )}
        </PanelSection>
      )}

      {enabledCount > 0 && (
        <PanelSection>
          <PanelSectionRow>
            <ButtonItem
              layout="below"
              disabled={cleaning}
              description={`Smooth Frames is on in ${enabledCount} game${enabledCount === 1 ? "" : "s"}. This turns it off everywhere and cleans up the launch options – do this before uninstalling the plugin.`}
              onClick={removeAll}
            >
              {cleaning ? "Removing…" : "Remove Smooth Frames from all games"}
            </ButtonItem>
          </PanelSectionRow>
        </PanelSection>
      )}
    </>
  );
}

// Games enabled under the plugin's earlier name (Decky-AFMF) call its wrapper: point them at ours.
async function migrateLaunchOptions() {
  try {
    const m = await getLaunchMigration();
    if (!m.needed) return;
    const status = await getStatus();
    const old = new RegExp(`\\S*/${escapeRe(m.old_wrapper_name)}\\s+\\d+(?=\\s+%command%)`, "g");
    for (const appid of m.appids) {
      try {
        const shortcut = isShortcut(appid);
        const opts = await readLaunchOptions(appid, shortcut);
        if (!opts.includes(m.old_wrapper_name)) continue;
        const cleaned = opts.replace(old, " ").replace(/\s{2,}/g, " ").trim();
        writeLaunchOptions(appid, shortcut, addWrapper(cleaned, status.wrapper, appid));
      } catch {
        /* app no longer installed */
      }
    }
    await setLaunchMigrationDone();
  } catch (e) {
    console.error("Smooth Frames: launch option migration failed", e);
  }
}

export default definePlugin(() => {
  migrateLaunchOptions();
  startWatching();
  return {
  name: "Decky Smooth Frames",
  titleView: <div className={staticClasses.Title}>Smooth Frames</div>,
  content: <Content />,
  icon: <MdSlowMotionVideo />,
  onDismount() {
    stopWatching();
  },
  };
});
