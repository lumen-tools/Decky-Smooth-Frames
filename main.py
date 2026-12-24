"""
Decky Smooth Frames backend.

Installs the plugin's own build of the open-source afmf-linux Vulkan layer
(https://github.com/serialexperimentslainnnn/afmf-linux, MIT) into the user's home, keeps the
settings and writes the small wrapper script that Steam's launch options call. No root needed.

The bundled build adds one thing to afmf-linux 1.3.1: AFMF_MAX_BASE_FPS, a limiter for the game's
real frames (the plugin's own pacer, lined up with the display's refreshes), plus a
control file to switch generation and the limit while a game runs
(patches/afmf-linux-1.3.1-smooth-frames.patch). It is registered under its own layer name and its
own enable variable, so an upstream afmf-linux installed by other tools never loads alongside it.

Layout:
  ~/.local/lib/decky-smooth-frames/libafmf-linux.so
  ~/.local/share/vulkan/implicit_layer.d/decky-smooth-frames.json   (dormant unless SMOOTH_FRAMES_ENABLE=1)
  DECKY_PLUGIN_SETTINGS_DIR/settings.json                  UI state, single source of truth
  DECKY_PLUGIN_SETTINGS_DIR/env/<appid>.env, default.env   generated from settings.json
  ~/.local/share/decky-smooth-frames/smooth-frames-run     wrapper used in launch options
  DECKY_PLUGIN_RUNTIME_DIR/licenses/                       afmf-linux + FidelityFX licence texts
"""

import asyncio
import copy
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time

import decky

# --- lumen-tools shared status (begin) ---
# The Decky plugins by lumen-tools (Decky Mango Limiter, Decky Smooth Frames,
# Decky LS, Decky Glass) tell each other what they do in which game, so that nothing runs twice.
# Every plugin writes ~/.local/share/lumen-tools/deck/<plugin>.json and reads the files of the others:
#   {"plugin": "ls-deck", "name": "Decky LS", "time": <seconds since 1970>,
#    "games": {"<appid>": {"frame_generation": true, "limit": 30, "output": 60, "scaling": false}}, ...}
# "limit": the plugin holds this game's real frames at that rate (0: it does not limit them);
# "output": frames per second on screen. A file older than SHARED_MAX_AGE seconds belongs to a
# plugin that is not running and is ignored. This block is the same in every plugin.
import json as _json

SHARED_DIR = os.path.join(decky.DECKY_USER_HOME, ".local", "share", "lumen-tools", "deck")
SHARED_MAX_AGE = 30  # seconds; every plugin rewrites its file at least every 10 seconds


def shared_write(plugin, name, games, **extra):
    data = {"plugin": plugin, "name": name, "time": int(time.time()), "games": games, **extra}
    path = os.path.join(SHARED_DIR, plugin + ".json")
    os.makedirs(SHARED_DIR, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        _json.dump(data, fh)
    _shared_own(os.path.dirname(SHARED_DIR), SHARED_DIR, tmp)
    os.replace(tmp, path)


def _shared_own(*paths):
    """Decky may run the backend as root: the shared files belong to the user."""
    if os.geteuid() != 0:
        return
    st = os.stat(decky.DECKY_USER_HOME)
    for p in paths:
        try:
            os.chown(p, st.st_uid, st.st_gid)
        except OSError:
            pass


def shared_read(own):
    """The files of the other plugins that are running now."""
    out = []
    try:
        names = os.listdir(SHARED_DIR)
    except OSError:
        return out
    for f in names:
        if not f.endswith(".json") or f == own + ".json":
            continue
        try:
            with open(os.path.join(SHARED_DIR, f), encoding="utf-8") as fh:
                data = _json.load(fh)
            if time.time() - float(data.get("time", 0)) < SHARED_MAX_AGE and isinstance(data.get("games"), dict):
                out.append(data)
        except (OSError, ValueError, TypeError, AttributeError):
            pass
    return out


def shared_game(own, appid):
    """What the other running plugins do in this game: [{"plugin", "name", "frame_generation", "limit", ...}]."""
    out = []
    for data in shared_read(own):
        g = data["games"].get(str(appid))
        if isinstance(g, dict):
            out.append({"plugin": data.get("plugin", ""), "name": data.get("name", ""), **g})
    return out


def shared_remove(plugin):
    try:
        os.remove(os.path.join(SHARED_DIR, plugin + ".json"))
    except OSError:
        pass

# Anti-cheat: a game whose folder holds EasyAntiCheat, BattlEye or similar files gets a notice in the
# plugins (Vulkan layers like these are common on Linux, but no anti-cheat promises to allow them).
# Nothing is blocked: the user decides.
ANTI_CHEAT_MARKERS = ("easyanticheat", "battleye", "beservice.exe", "beservice_x64.exe", "start_protected_game.exe",
                      "eaanticheat.gameservicelauncher.exe", "anticheat", "nprotect", "xigncode", "gameguard", "vgk.sys",
                      "mhypbase.dll")
_STEAM_ROOTS = (os.path.join(decky.DECKY_USER_HOME, ".local", "share", "Steam"),
                os.path.join(decky.DECKY_USER_HOME, ".steam", "steam"))
_anti_cheat_cache = {}


def steam_install_dir(appid):
    """The folder a Steam game is installed in (from the Steam libraries' appmanifest files), or None."""
    libraries = []
    for root in _STEAM_ROOTS:
        try:
            with open(os.path.join(root, "steamapps", "libraryfolders.vdf"), encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    parts = line.strip().split('"')
                    if len(parts) >= 4 and parts[1].lower() == "path":
                        libraries.append(parts[3].replace("\\\\", "\\"))
        except OSError:
            pass
        libraries.append(root)
    seen = set()
    for lib in libraries:
        real = os.path.realpath(lib)
        if real in seen:
            continue
        seen.add(real)
        try:
            with open(os.path.join(lib, "steamapps", f"appmanifest_{int(appid)}.acf"), encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    parts = line.strip().split('"')
                    if len(parts) >= 4 and parts[1].lower() == "installdir":
                        path = os.path.join(lib, "steamapps", "common", parts[3])
                        return path if os.path.isdir(path) else None
        except (OSError, ValueError):
            pass
    return None


# A game's own frame generation, shipped as DLLs next to the game: under Proton it shows real and
# generated frames itself, so a limiter outside the game (e.g. Steam's) holds the frames on
# screen, not the real ones. The plugins then point to the game's own frame limit.
FRAME_GENERATION_FILES = {
    "amd_fidelityfx_dx12.dll": "fsr", "amd_fidelityfx_loader_dx12.dll": "fsr",
    "amd_fidelityfx_framegeneration_dx12.dll": "fsr", "ffx_frameinterpolation_x64.dll": "fsr",
    "ffx_fsr3_x64.dll": "fsr", "amd_fidelityfx_vk.dll": "fsr", "libxess_fg.dll": "xess",
}


def _scan_game(appid):
    """Anti-cheat and frame generation files in the game's folder (up to 3 levels deep), once a minute."""
    appid = str(appid)
    hit = _anti_cheat_cache.get(appid)
    if hit and time.time() - hit[1] < 60:
        return hit[0]
    found = {"anti_cheat": False, "frame_generation": ""}
    top = steam_install_dir(appid)
    if top:
        base = top.rstrip(os.sep).count(os.sep)
        for root, dirs, files in os.walk(top):
            if root.count(os.sep) - base >= 3:
                dirs[:] = []
            for n in dirs + files:
                low = n.lower()
                if low in ANTI_CHEAT_MARKERS:
                    found["anti_cheat"] = True
                if low in FRAME_GENERATION_FILES and not found["frame_generation"]:
                    found["frame_generation"] = FRAME_GENERATION_FILES[low]
    _anti_cheat_cache[appid] = (found, time.time())
    return found


def has_anti_cheat(appid):
    """True if the game's folder (up to 3 levels deep) holds files of a known anti-cheat."""
    return _scan_game(appid)["anti_cheat"]


def game_frame_generation(appid):
    """"fsr" or "xess" if the game ships its own frame generation as DLLs, else ""."""
    return _scan_game(appid)["frame_generation"]

# Steam's launch options of every game, from localconfig.vdf of every Steam account on the Deck:
# lets a plugin find the games that still carry its launch option, whatever its own settings say
# (Steam writes the file with some delay; shortcuts are not in it).
def _lt_vdf_tokens(text):
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c in "{}":
            yield c == "{"  # True: open, False: close
            i += 1
        elif c == '"':
            j, out = i + 1, []
            while j < n and text[j] != '"':
                if text[j] == "\\" and j + 1 < n:
                    j += 1
                out.append(text[j])
                j += 1
            yield "".join(out)
            i = j + 1
        elif c == "/" and text.startswith("//", i):
            i = text.find("\n", i)
            i = n if i < 0 else i
        else:
            i += 1


def steam_launch_options():
    """{appid: launch options} of every Steam game that has some."""
    found, seen = {}, set()
    for root in _STEAM_ROOTS:
        userdata = os.path.join(root, "userdata")
        try:
            users = os.listdir(userdata)
        except OSError:
            continue
        for user in users:
            path = os.path.join(userdata, user, "config", "localconfig.vdf")
            real = os.path.realpath(path)
            if real in seen or not os.path.isfile(path):
                continue
            seen.add(real)
            try:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    tokens = list(_lt_vdf_tokens(fh.read()))
            except OSError:
                continue
            stack, i = [], 0
            while i < len(tokens):
                t = tokens[i]
                nxt = tokens[i + 1] if i + 1 < len(tokens) else None
                if t is False:
                    if stack:
                        stack.pop()
                    i += 1
                elif isinstance(t, str) and nxt is True:
                    stack.append(t)
                    i += 2
                elif isinstance(t, str) and isinstance(nxt, str):
                    if t.lower() == "launchoptions" and nxt and stack and stack[-1].isdigit():
                        found[stack[-1]] = nxt
                    i += 2
                else:
                    i += 1
    return found


def games_with_launch_option_part(marker):
    """App ids whose launch options contain marker (e.g. a plugin's wrapper name)."""
    return sorted((a for a, o in steam_launch_options().items() if marker in o), key=int)


def plugin_running(plugin):
    """Whether another lumen-tools plugin wrote its shared status in the last 30 s."""
    return any(d.get("plugin") == plugin for d in shared_read(""))

# --- lumen-tools shared status (end) ---


# --- lumen-tools installed games (begin) ---
# The installed Steam games for "Manually activate for game" (same block in all lumen-tools Decky
# plugins). The approach is adapted from Decky LSFG-VK by Kurt Himebauch (BSD-3-Clause,
# https://github.com/xXJSONDeruloXx/decky-lsfg-vk): the games come from the appmanifest files of
# every Steam library, and Proton, the Steam Linux Runtimes and other tools are left out. Non-Steam
# games are added by the frontend (Steam's shortcuts).
NOT_GAMES = {
    "858280", "961940", "1054830", "1113280", "1245040", "1420170", "1493710", "1580130", "1887720",
    "2180100", "2348590", "2805730", "3658110", "4628710", "4628740", "4427310",  # Proton
    "1070560", "1391110", "1628350", "4183110", "4185400", "4690330",  # Steam Linux Runtime
    "228980",  # Steamworks Common Redistributables
    "3029110", "3127680",  # Lepton, FEX
    "993090",  # Lossless Scaling (a tool here, not a game)
}


def steam_libraries():
    """Every Steam library folder (Steam's own and the ones in libraryfolders.vdf), each once."""
    found = []
    for root in _STEAM_ROOTS:
        found.append(root)
        for vdf in (os.path.join(root, "steamapps", "libraryfolders.vdf"),
                    os.path.join(root, "config", "libraryfolders.vdf")):
            try:
                with open(vdf, encoding="utf-8", errors="replace") as fh:
                    for m in re.finditer(r'(?m)^\s*"path"\s+"((?:\\.|[^"])*)"', fh.read()):
                        found.append(m.group(1).replace('\\"', '"').replace("\\\\", "\\"))
            except OSError:
                pass
    seen, out = set(), []
    for path in found:
        real = os.path.realpath(path)
        if real not in seen and os.path.isdir(os.path.join(path, "steamapps")):
            seen.add(real)
            out.append(path)
    return out


def installed_games():
    """The installed Steam games: [{"appid", "name"}], tools left out."""
    games = {}
    for lib in steam_libraries():
        folder = os.path.join(lib, "steamapps")
        try:
            names = os.listdir(folder)
        except OSError:
            continue
        for n in names:
            m = re.fullmatch(r"appmanifest_(\d+)\.acf", n)
            if not m or m.group(1) in NOT_GAMES or m.group(1) in games:
                continue
            name = ""
            try:
                with open(os.path.join(folder, n), encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        parts = line.strip().split('"')
                        if len(parts) >= 4 and parts[1].lower() == "name":
                            name = parts[3]
                            break
            except OSError:
                continue
            games[m.group(1)] = {"appid": m.group(1), "name": name or f"App {m.group(1)}"}
    return sorted(games.values(), key=lambda g: g["name"].lower())
# --- lumen-tools installed games (end) ---

# --- lumen-tools mangohud flatpak (begin) ---
# MangoHud for Flatpak apps (e.g. RetroDECK, Heroic). The system's Vulkan layers do not reach into a
# Flatpak: there MangoHud comes from Flathub's extension org.freedesktop.Platform.VulkanLayer.MangoHud,
# one per runtime version (24.08, 25.08 ...), and Flatpak does not install it with the apps. Kept up
# to date automatically when the plugin starts ("Check now" in the panel runs it at once): for every runtime
# version the installed Flatpaks use (the versions of their graphics drivers,
# org.freedesktop.Platform.GL.default, "-extra" variants included) MangoHud is installed or updated;
# MangoHud versions no Flatpak uses any more are removed. Without any Flatpak app needing it, the newest
# version on Flathub is kept installed and all others are removed. Everything happens in the user's own
# Flatpak installation (~/.local/share/flatpak, "--user"): the plugin may change that without a password,
# a system-wide installation needs one (in Game Mode nobody can give it: "Deploy not allowed for user").
# Flatpak apps installed system-wide (RetroDECK ...) load extensions from the user's installation too.
# MangoHud versions installed system-wide are left as they are. Nothing else is touched.
# Same block in all lumen-tools Decky plugins (Mango Limiter, Decky LS, Smooth Frames).
import fcntl as _fp_fcntl

FLATPAK_MANGOHUD = "org.freedesktop.Platform.VulkanLayer.MangoHud"
FLATPAK_STATE_FILE = os.path.join(SHARED_DIR, "mangohud-flatpak.json")
FLATPAK_LOCK_FILE = os.path.join(SHARED_DIR, "mangohud-flatpak.lock")
FLATPAK_RECENT = 30 * 60  # seconds: another plugin's automatic check this recent is not repeated
FLATPAK_FLATHUB = "https://dl.flathub.org/repo/flathub.flatpakrepo"  # added to the user's installation if missing


def _flatpak_exe():
    return shutil.which("flatpak") or ("/usr/bin/flatpak" if os.path.exists("/usr/bin/flatpak") else None)


def _flatpak(*args, timeout=900):
    """(exit code, output) of a flatpak command. Decky's own libraries are kept out of it. Always as the
    user (also when Decky runs the backend as root), so "--user" means the user's own installation."""
    env = dict(os.environ, LC_ALL="C", LANG="C", LD_LIBRARY_PATH="")
    as_user = {}
    if os.geteuid() == 0:
        st = os.stat(decky.DECKY_USER_HOME)
        as_user = {"user": st.st_uid, "group": st.st_gid}
        env["HOME"] = decky.DECKY_USER_HOME
        env.pop("XDG_DATA_HOME", None)
    try:
        r = subprocess.run([_flatpak_exe(), *args], capture_output=True, text=True, timeout=timeout, env=env,
                           **as_user)
        return r.returncode, (r.stdout + "\n" + r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as err:
        return -1, str(err)


def flatpak_mangohud_load():
    try:
        with open(FLATPAK_STATE_FILE, encoding="utf-8") as fh:
            data = _json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _flatpak_mangohud_save(data):
    os.makedirs(SHARED_DIR, exist_ok=True)
    tmp = FLATPAK_STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        _json.dump(data, fh)
    _shared_own(os.path.dirname(SHARED_DIR), SHARED_DIR, tmp)
    os.replace(tmp, FLATPAK_STATE_FILE)


def flatpak_mangohud_state():
    """{"time", "state", "text"}: the last result."""
    data = flatpak_mangohud_load()
    return {"time": int(data.get("time") or 0), "state": str(data.get("state") or ""), "text": str(data.get("text") or "")}


def _offline(out):
    low = out.lower()
    return any(w in low for w in ("resolve", "connect", "network", "timed out", "timeout", "unable to load summary",
                                  "could not load summary", "temporary failure"))


def _flatpak_commit(ref):
    rc, out = _flatpak("info", "--user", "--show-commit", ref, timeout=60)
    return out.strip() if rc == 0 else ""


def _flatpak_user_flathub():
    """Makes sure the user's installation knows Flathub. None when it does, else the error output."""
    rc, out = _flatpak("remotes", "--user", "--columns=name", timeout=60)
    if rc == 0 and "flathub" in out.split():
        return None
    rc, out = _flatpak("remote-add", "--user", "--if-not-exists", "flathub", FLATPAK_FLATHUB, timeout=300)
    return None if rc == 0 else (out or str(rc))


def _flatpak_mangohud_run():
    """Installs, updates and removes MangoHud for Flatpak apps. {"state", "text"} for the panel."""
    if not _flatpak_exe():
        return {"state": "ok", "text": "Flatpak is not installed on this device: nothing to do."}
    rc, out = _flatpak("list", "--runtime", "--columns=application,branch,installation", timeout=120)
    if rc != 0:
        return {"state": "error", "text": f"Flatpak could not list what is installed: {out.splitlines()[-1] if out else rc}"}
    need, have = set(), set()  # have: MangoHud versions in the user's installation (the only ones changed)
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        if parts[0] == "org.freedesktop.Platform.GL.default":
            need.add(re.sub(r"-?extra$", "", parts[1]))  # apps of either installation
        elif parts[0] == FLATPAK_MANGOHUD and len(parts) >= 3 and parts[2] == "user":
            have.add(parts[1])
    need.discard("")
    err = _flatpak_user_flathub()
    if err:
        return {"state": "offline" if _offline(err) else "error",
                "text": "Flathub could not be set up for the user: nothing changed. "
                        + ("Try again later." if _offline(err) else err.splitlines()[-1])}
    newest_only = False
    if not need:
        # No Flatpak app needs MangoHud right now: the newest version on Flathub is kept installed
        # (ready for a Flatpak app installed later, also after this plugin is removed), all others go.
        rc, out = _flatpak("remote-ls", "--user", "flathub", "--runtime", "--columns=application,branch", timeout=300)
        if rc != 0:
            return {"state": "offline" if _offline(out) else "error",
                    "text": "Flathub could not be reached: nothing changed. Try again later."}
        branches = [p[1] for p in (line.split() for line in out.splitlines()) if len(p) >= 2 and p[0] == FLATPAK_MANGOHUD]
        if not branches:
            return {"state": "error", "text": "Flathub lists no MangoHud for Flatpak apps: nothing changed."}
        need = {max(branches, key=lambda b: [int(x) if x.isdigit() else 0 for x in re.split(r"[.-]", b)])}
        newest_only = True
    installed, updated, current, none, removed, failed = [], [], [], [], [], []
    offline = False
    for v in sorted(need):
        ref = f"{FLATPAK_MANGOHUD}//{v}"
        rc, out = _flatpak("remote-info", "--user", "flathub", ref, timeout=120)
        if rc != 0:
            if _offline(out):
                offline = True
            else:
                none.append(v)  # Flathub has no MangoHud for this runtime version
            continue
        before = _flatpak_commit(ref) if v in have else ""
        rc, out = _flatpak("install", "--user", "-y", "--noninteractive", "--or-update", "flathub", ref)
        if rc != 0:
            if _offline(out):
                offline = True
            else:
                failed.append(f"{v} ({out.splitlines()[-1] if out else rc})")
            continue
        if v not in have:
            installed.append(v)
        elif _flatpak_commit(ref) != before:
            updated.append(v)
        else:
            current.append(v)
    for v in sorted(have - need):
        rc, out = _flatpak("uninstall", "--user", "-y", "--noninteractive", f"{FLATPAK_MANGOHUD}//{v}")
        if rc == 0:
            removed.append(v)
        else:
            failed.append(f"removing {v} ({out.splitlines()[-1] if out else rc})")
    parts = []
    if installed:
        parts.append("Installed MangoHud " + ", ".join(installed) + ".")
    if updated:
        parts.append("Updated MangoHud " + ", ".join(updated) + ".")
    if removed:
        parts.append("Removed MangoHud " + ", ".join(removed) + " (no Flatpak app uses it any more).")
    if newest_only:
        parts.insert(0, "No Flatpak app needs MangoHud right now: the newest version is kept ready for later.")
    if current and not (installed or updated or removed):
        parts.append("All versions fit: MangoHud " + ", ".join(current) + " is installed and up to date. Nothing had to be done.")
    elif current:
        parts.append("Already up to date: " + ", ".join(current) + ".")
    if none:
        parts.append("Flathub has no MangoHud for " + ", ".join(none) + " (skipped).")
    if offline:
        parts.append("Flathub could not be reached: try again later.")
    if failed:
        parts.append("Could not change: " + "; ".join(failed) + ".")
    state = "error" if failed else "offline" if offline else "changed" if (installed or updated or removed) else "ok"
    return {"state": state, "text": " ".join(parts) or "Nothing had to be done."}


def flatpak_mangohud_check(force=False):
    """Runs the check once at a time across all lumen-tools plugins. Automatic (not forced): skipped
    when another plugin checked within FLATPAK_RECENT (the last result is returned)."""
    os.makedirs(SHARED_DIR, exist_ok=True)
    with open(FLATPAK_LOCK_FILE, "a", encoding="utf-8") as lock:
        _shared_own(FLATPAK_LOCK_FILE)
        _fp_fcntl.flock(lock, _fp_fcntl.LOCK_EX)
        try:
            data = flatpak_mangohud_load()
            if not force and time.time() - float(data.get("time") or 0) < FLATPAK_RECENT:
                return flatpak_mangohud_state()
            result = _flatpak_mangohud_run()
            _flatpak_mangohud_save({"time": int(time.time()), **result})
            return flatpak_mangohud_state()
        finally:
            _fp_fcntl.flock(lock, _fp_fcntl.LOCK_UN)
# --- lumen-tools mangohud flatpak (end) ---

LAYER_VERSION = "1.3.1"
LAYER_NAME = "VK_LAYER_DECKY_SMOOTH_FRAMES"
LAYER_ENABLE_VAR = "SMOOTH_FRAMES_ENABLE"
LAYER_DISABLE_VAR = "SMOOTH_FRAMES_DISABLE"
BUNDLE_DIR = os.path.join(decky.DECKY_PLUGIN_DIR, "bin")  # shipped inside the plugin ZIP

HOME = decky.DECKY_USER_HOME
LIB_DIR = os.path.join(HOME, ".local", "lib", "decky-smooth-frames")
LIB_PATH = os.path.join(LIB_DIR, "libafmf-linux.so")
MANIFEST_DIR = os.path.join(HOME, ".local", "share", "vulkan", "implicit_layer.d")
MANIFEST_PATH = os.path.join(MANIFEST_DIR, "decky-smooth-frames.json")

SETTINGS_DIR = decky.DECKY_PLUGIN_SETTINGS_DIR
RUNTIME_DIR = decky.DECKY_PLUGIN_RUNTIME_DIR
LOG_DIR = decky.DECKY_PLUGIN_LOG_DIR
SETTINGS_PATH = os.path.join(SETTINGS_DIR, "settings.json")
ENV_DIR = os.path.join(SETTINGS_DIR, "env")
# Steam splits launch options at spaces, and Decky may name the plugin's folders after the plugin
# ("Decky Smooth Frames"): the wrapper therefore lives at a fixed path without spaces.
WRAPPER_PATH = os.path.join(HOME, ".local", "share", "decky-smooth-frames", "smooth-frames-run")

# Settings of the plugin's earlier name (up to 1.0.0), taken over once on first start.
OLD_SETTINGS_PATHS = [
    os.path.join(decky.DECKY_HOME, "settings", name, "settings.json") for name in ("Decky-AFMF", "decky-afmf")
]
OLD_WRAPPER_NAME = "decky-afmf-run"
LICENSE_DIR = os.path.join(RUNTIME_DIR, "licenses")
CONTROL_DIR = os.path.join(HOME, ".local", "share", "decky-smooth-frames", "control")  # <appid>: "<on> <limit>"
STATUS_DIR = os.path.join(LOG_DIR, "games")  # <appid>.session and <appid>.log per launch
STATUS_LOG_MAX = 4 * 1024 * 1024

# Scaling: MAKO Renderer 5.0.0 (GPL-3.0-or-later) with FSR 1 instead of MAKO Scaler, built by
# scripts/build-engine.sh. Loaded only for games with scaling on, through its own launcher; that
# launcher limits the implicit layer search to MAKO, so the frame generation layer then comes in
# as an explicit layer below MAKO: the game -> FSR 1 -> frame generation -> screen.
DATA_DIR = os.path.join(HOME, ".local", "share", "decky-smooth-frames")
ENGINE_BUNDLE_DIR = os.path.join(BUNDLE_DIR, "engine")
ENGINE_DIR = os.path.join(DATA_DIR, "engine")
LAUNCHER = os.path.join(ENGINE_DIR, "bin", "mako-launch")
MAKO_CONF_PATH = os.path.join(DATA_DIR, "mako", "conf.toml")
RUNTIME_STATE_DIR = os.path.join(DATA_DIR, "mako", "runtime-state")  # MAKO: next to its configuration
EXPLICIT_DIR = os.path.join(DATA_DIR, "explicit_layer.d")
EXPLICIT_MANIFEST_PATH = os.path.join(EXPLICIT_DIR, "decky-smooth-frames.json")

def _deck_model():
    """'lcd', 'oled' or None, from the DMI product name (Jupiter / Galileo)."""
    try:
        with open("/sys/devices/virtual/dmi/id/board_vendor", "r") as fh:
            vendor = fh.read().strip()
        with open("/sys/devices/virtual/dmi/id/product_name", "r") as fh:
            product = fh.read().strip()
    except OSError:
        return None
    if vendor != "Valve":
        return None
    return {"Jupiter": "lcd", "Galileo": "oled"}.get(product)


DECK_MODEL = _deck_model()
# The Steam Deck's own refresh range (LCD 40-60 Hz, OLED 45-90 Hz).
DECK_RATES = {"lcd": (40, 60), "oled": (45, 90)}.get(DECK_MODEL or "")

# ---------------------------------------------------------------------------------------------
# lumen-tools display (same block in Decky LS, Smooth Frames and Mango Limiter)
# The display that shows the game is checked whenever it matters (nothing is learned or stored),
# on any SteamOS device: a handheld's built-in screen, a dock, a TV or a Steam Machine.
#   built-in screen: the refresh rates from its EDID (the Deck: its known range)
#   external display: the refresh rate gamescope runs it at now (the mode the user chose; the
#                     plugins never change an external display's refresh rate), else its EDID
# Steam's own report of the built-in screen's range still wins in the frontend once it is there.
# ---------------------------------------------------------------------------------------------

DRM_DIR = "/sys/class/drm"


def _edid_rates(edid: bytes):
    """(lowest, highest) refresh rate in an EDID, or None. Highest: the fastest detailed timing or
    the range limits' top (VRR); lowest: the range limits' bottom, else the highest."""
    if len(edid) < 128 or edid[:8] != b"\x00\xff\xff\xff\xff\xff\xff\x00":
        return None
    rates, lo, hi = [], 0, 0

    def descriptor(d):
        nonlocal lo, hi
        clock = (d[0] | d[1] << 8) * 10000
        if clock:
            h = (d[2] | (d[4] & 0xF0) << 4) + (d[3] | (d[4] & 0x0F) << 8)
            v = (d[5] | (d[7] & 0xF0) << 4) + (d[6] | (d[7] & 0x0F) << 8)
            if h and v and not d[17] & 0x80:  # interlaced modes left out
                rates.append(round(clock / (h * v)))
        elif d[3] == 0xFD:  # display range limits
            lo = d[5] + (255 if d[4] & 0x03 == 0x03 else 0)
            hi = d[6] + (255 if d[4] & 0x02 else 0)

    for off in (54, 72, 90, 108):
        descriptor(edid[off:off + 18])
    for i in range(1, min(edid[126], len(edid) // 128 - 1) + 1):
        block = edid[128 * i:128 * (i + 1)]
        if block[0] == 0x02 and block[2] >= 4:  # CTA extension: its detailed timings
            for off in range(block[2], 110, 18):
                if not (block[off] or block[off + 1]):
                    break
                descriptor(block[off:off + 18])
    top = max(rates + [hi]) if rates or hi else 0
    if not 10 <= top <= 1000:
        return None
    bottom = lo if 10 <= lo <= top else top
    return bottom, top


def _connectors():
    """(name, external) of every connected display, e.g. ("card1-eDP-1", False)."""
    out = []
    try:
        names = sorted(os.listdir(DRM_DIR))
    except OSError:
        return out
    for name in names:
        if "-" not in name or "Writeback" in name:
            continue
        try:
            with open(os.path.join(DRM_DIR, name, "status"), encoding="utf-8") as fh:
                if fh.read().strip() != "connected":
                    continue
        except OSError:
            continue
        out.append((name, "eDP" not in name and "LVDS" not in name and "DSI" not in name))
    return out


def _connector_rates(name):
    try:
        with open(os.path.join(DRM_DIR, name, "edid"), "rb") as fh:
            return _edid_rates(fh.read())
    except OSError:
        return None


# The refresh rates gamescope can really switch the built-in screen to (without VRR). gamescope's own
# display configs list them per panel, and Steam's refresh rate slider gets the same list from
# gamescope. They need not be a range: the Legion Go S LCD has 52-70 and 102-120 Hz, nothing in
# between (gamescope scripts/00-gamescope/displays/lenovo.legiongos.lcd.lua). A rate outside the list
# (e.g. 80 Hz) left gamescope at the lowest one (52 Hz). Read from the same files gamescope reads,
# matched to the panel by its EDID like gamescope does (vendor, model, product, data string).
GAMESCOPE_SCRIPT_DIRS = ("/usr/share/gamescope", "/etc/gamescope",
                         os.path.join(decky.DECKY_USER_HOME, ".config", "gamescope"))


def _edid_identity(edid: bytes) -> dict:
    v = edid[8] << 8 | edid[9]
    ident = {"vendor": "".join(chr(((v >> s) & 0x1F) + 64) for s in (10, 5, 0)),
             "product": edid[10] | edid[11] << 8, "model": "", "data_string": ""}
    for off in (54, 72, 90, 108):
        d = edid[off:off + 18]
        if len(d) == 18 and d[0] == 0 and d[1] == 0 and d[3] in (0xFC, 0xFE):
            text = d[5:18].split(b"\n")[0].decode("ascii", "replace").strip()
            ident["model" if d[3] == 0xFC else "data_string"] = text
    return ident


def _lua_fields(text: str, key: str) -> dict:
    out = {}
    for m in re.finditer(key + r'\s*(?:==|=)\s*(?:"([^"]*)"|(0[xX][0-9A-Fa-f]+|\d+))', text):
        out[m.group(1)] = m.group(2) if m.group(2) is not None else int(m.group(3), 0)
    return out


def _lua_displays(text: str):
    """(refresh rates, [panel match fields]) of each known display in a gamescope config file."""
    text = re.sub(r"--[^\n]*", "", text)  # comments
    tables = {m.group(1): [int(x) for x in re.findall(r"\d+", m.group(2))]
              for m in re.finditer(r"local\s+(\w+)\s*=\s*\{([\d\s,]*)\}", text)}
    for block in re.split(r"known_displays\.\w+\s*=", text)[1:]:
        m = re.search(r"dynamic_refresh_rates\s*=\s*(?:\{([\d\s,]*)\}|(\w+))", block)
        if not m:
            continue
        rates = [int(x) for x in re.findall(r"\d+", m.group(1))] if m.group(1) is not None else tables.get(m.group(2))
        if not rates:
            continue
        matches = [_lua_fields(e.group(1), r"\b(vendor|model|product|data_string)")
                   for e in re.finditer(r"\{([^{}]*\bvendor\s*=[^{}]*)\}", block)]
        matches += [_lua_fields(e.group(0), r"display\.(vendor|model|product|data_string)")
                    for e in re.finditer(r"display\.vendor\s*==[^\n]*", block)]
        yield sorted(set(rates)), [f for f in matches if f]


def gamescope_rates(edid: bytes) -> list:
    """The refresh rates gamescope lists for this panel ([]: none listed). Later files win, as in
    gamescope (alphabetical order, /etc and the user's config after /usr/share)."""
    if len(edid) < 128:
        return []
    ident = _edid_identity(edid)
    found = []
    for base in GAMESCOPE_SCRIPT_DIRS:
        files = []
        for root, _dirs, names in os.walk(base):
            files += [os.path.join(root, n) for n in names if n.endswith(".lua")]
        for path in sorted(files):
            try:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
            except OSError:
                continue
            for rates, matches in _lua_displays(text):
                if any(all(ident.get(k) == v for k, v in m.items()) for m in matches):
                    found = [r for r in rates if 10 <= r <= 1000]
    return found


def builtin_rates() -> list:
    """The built-in screen's refresh rates ([] without one, e.g. a Steam Machine, or unreadable):
    the ones gamescope lists for the panel, else the range in its EDID (the Deck: its known range)."""
    if DECK_RATES:
        lo, hi = DECK_RATES
        return list(range(lo, hi + 1))
    for name, external in _connectors():
        if external:
            continue
        try:
            with open(os.path.join(DRM_DIR, name, "edid"), "rb") as fh:
                edid = fh.read()
        except OSError:
            continue
        listed = gamescope_rates(edid)
        if listed:
            return listed
        r = _edid_rates(edid)
        if r:
            return list(range(r[0], r[1] + 1))
    return []


_display_cache = {"at": 0.0, "info": None}


def display_info() -> dict:
    """The display that shows the game, checked now (at most every 2 s: it is asked often).
    external: not the built-in screen (also a Steam Machine's TV); rates: its refresh rates (an
    external display: the one it runs at); max_hz: the highest (0: unknown); builtin_rates: the
    built-in screen's, for Steam's settings."""
    if _display_cache["info"] is None or time.time() - _display_cache["at"] > 2:
        _display_cache["info"] = _display_info()
        _display_cache["at"] = time.time()
    return copy.deepcopy(_display_cache["info"])


def _display_info() -> dict:
    builtin = builtin_rates()
    ext = [name for name, external in _connectors() if external]
    if not ext:
        return {"external": False, "rates": builtin, "max_hz": builtin[-1] if builtin else 0,
                "builtin_rates": builtin}
    hz = _xprop_root("GAMESCOPE_DISPLAY_REFRESH_RATE_FEEDBACK") or 0
    if not 10 <= hz <= 1000:
        hz = max((r[1] for r in map(_connector_rates, ext) if r), default=0)
    return {"external": True, "rates": [hz] if hz else [], "max_hz": hz, "builtin_rates": builtin}


# PCI device ids of AMD's integrated graphics (APUs) in SteamOS handhelds and mini PCs: Raven,
# Picasso, Renoir, Lucienne, Cezanne, Van Gogh (Deck LCD, Z2 A), Sephiroth (Deck OLED), Rembrandt
# (Z2 Go), Mendocino, Raphael, Phoenix (Z1 Extreme, Z1), Hawk Point, Strix Point (Z2 Extreme),
# Krackan Point, Strix Halo, Granite Ridge.
AMD_APU_IDS = {
    0x15DD, 0x15D8, 0x1636, 0x164C, 0x1638, 0x163F, 0x1435, 0x1681, 0x1506, 0x164E,
    0x15BF, 0x15C8, 0x150E, 0x1114, 0x1586, 0x13C0,
}


def _is_integrated_gpu() -> bool:
    """Whether games render on integrated graphics (an APU), as on every Steam Deck, Legion Go S,
    ROG Ally or MSI Claw. A known AMD APU device id, else a single AMD or Intel GPU that drives the
    built-in screen (eDP): on a handheld or laptop that is the integrated one."""
    if DECK_MODEL is not None:
        return True
    drm = "/sys/class/drm"
    try:
        names = os.listdir(drm)
    except OSError:
        return False
    gpus, own = [], []  # own: AMD or Intel, whose GPUs on a handheld are integrated
    for card in (n for n in names if re.fullmatch(r"card\d+", n)):
        try:
            with open(os.path.join(drm, card, "device", "vendor"), "r") as fh:
                vendor = int(fh.read().strip(), 16)
            with open(os.path.join(drm, card, "device", "device"), "r") as fh:
                device = int(fh.read().strip(), 16)
        except (OSError, ValueError):
            continue
        gpus.append(card)
        if vendor == 0x1002 and device in AMD_APU_IDS:
            return True
        if vendor in (0x1002, 0x8086):
            own.append(card)
    return len(gpus) == 1 and len(own) == 1 and any(n.startswith(own[0] + "-eDP") for n in names)


IS_INTEGRATED_GPU = _is_integrated_gpu()

# afmf-linux's three options (named after AFMF 2.1 in AMD Software), with AMD's defaults, plus the base
# frame rate limit (the Radeon Chill counterpart). 0 = off.
DEFAULT_PROFILE = {
    # switching a game on only prepares it: frame generation and scaling are each switched on
    # by hand, like AFMF and RSR in a game profile of AMD Software
    "fg": False,                  # Frame Generation on/off
    "search_mode": "auto",        # Auto / Standard / High
    "performance_mode": "auto",   # Auto / Quality / Performance
    "fast_motion": "blend",       # Fast Motion Response: Repeat Frame / Blended Frame
    # half the built-in refresh rate (60 Hz LCD Deck -> 30, 90 Hz OLED -> 45, 120 Hz -> 60), set by
    # default_profile() from the screen's highest refresh rate; 0 while it is not known yet
    "limit": 0,
    # how MangoHud's limiter, in front of frame generation, holds the real frames:
    # early = waits before a frame is shown (smoothest), late = after it (lowest latency)
    "limit_method": "early",
    # Scaling, as in AMD's RSR: the game renders smaller, FSR 1 scales it up before frame generation
    "scaling": "off",             # Off / FSR
    "scale_mode": "auto",         # Auto: up to the screen size / Custom: the factor below
    "scale_factor": 150,          # hundredths: 1.00-10.00 in 0.05 steps, shown like Lossless Scaling's factor
    "sharpness": 90,              # percent; 90 % = RCAS 0.2 stops, Gamescope's default
}


def default_profile() -> dict:
    """DEFAULT_PROFILE with the limit for this screen: half its highest refresh rate, so frame
    generation fills it (0 while the screen's refresh rates are not known)."""
    p = copy.deepcopy(DEFAULT_PROFILE)
    p["limit"] = display_info()["max_hz"] // 2
    return p


CHOICES = {
    "performance_mode": ("auto", "performance", "quality"),
    "search_mode": ("auto", "standard", "high"),
    "fast_motion": ("blend", "repeat"),
    "scaling": ("off", "fsr"),
    "scale_mode": ("auto", "custom"),
    "limit_method": ("early", "late"),
}
INTS = {"limit": (0, 240), "scale_factor": (100, 1000), "sharpness": (0, 100)}
BOOLS = ("fg",)
# only at the next game start: they decide which layers load or how large the game renders
RESTART_KEYS = ("search_mode", "performance_mode", "fast_motion", "scaling", "scale_mode", "scale_factor")
# MAKO's highest factor. With Auto, MAKO caps it at Gamescope's output size (aspect ratio kept),
# recomputed whenever the game creates its swapchain, so in-game resolution changes follow.
AUTO_SCALE_FACTOR = 1000


# ---------------------------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------------------------

def _atomic_write(path: str, data: bytes, mode: int = 0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.chmod(tmp, mode)
        os.replace(tmp, path)  # new inode: a game that has the old .so mapped keeps running
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def sanitize_profile(raw) -> dict:
    """Whitelist every key and value: these end up in a file the wrapper exports into games."""
    out = copy.deepcopy(DEFAULT_PROFILE)  # stored profiles carry every key; new ones: default_profile()
    if not isinstance(raw, dict):
        return out
    if "limit" not in raw and "limit_internal" in raw:  # settings from 0.3.0
        raw = {**raw, "limit": raw["limit_internal"]}
    for key, allowed in CHOICES.items():
        if raw.get(key) in allowed:
            out[key] = raw[key]
    for key, (lo, hi) in INTS.items():
        val = raw.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            val = int(round(val))
            if key == "limit":
                out[key] = 0 if val <= 0 else max(10, min(hi, val))
            elif key == "scale_factor":
                if val <= 20:  # 1.3.0 test builds stored tenths
                    val *= 10
                out[key] = max(lo, min(hi, int(round(val / 5)) * 5))
            else:
                out[key] = max(lo, min(hi, val))
    for key in BOOLS:
        if isinstance(raw.get(key), bool):
            out[key] = raw[key]
    return out


def valid_appid(appid) -> str:
    s = str(appid).strip()
    if not s.isdigit() or len(s) > 20:
        raise ValueError(f"invalid app id: {appid!r}")
    return s


# MangoHud (installed on the system, not bundled) holds the real frames when it is there: the
# wrapper loads it in front of frame generation (MangoHud is an implicit layer, frame generation
# then joins as an explicit one, which the Vulkan loader always puts behind implicit layers), and
# the bundled layer only keeps the limit for its floor (AFMF_EXTERNAL_LIMIT). Its settings are one
# file per game, re-read by MangoHud while the game runs. Without MangoHud the bundled layer's own
# pacer holds the real frames, as before.
MANGOHUD_DIR = os.path.join(HOME, ".local", "share", "decky-smooth-frames", "mangohud")
MANGOHUD_LAYER_DIRS = [
    "/usr/share/vulkan/implicit_layer.d",
    "/etc/vulkan/implicit_layer.d",
    "/usr/local/share/vulkan/implicit_layer.d",
    os.path.join(HOME, ".local/share/vulkan/implicit_layer.d"),
]


def mangohud_layer():
    """The manifest of an installed MangoHud Vulkan layer, or None."""
    for d in MANGOHUD_LAYER_DIRS:
        try:
            for f in sorted(os.listdir(d)):
                if "mangohud" in f.lower() and f.endswith(".json"):
                    return os.path.join(d, f)
        except OSError:
            continue
    return None


def mangohud_conf_path(appid: str) -> str:
    return os.path.join(MANGOHUD_DIR, f"{appid}.conf")


def mangohud_conf_text(limit: int, method: str) -> str:
    return (
        "# Decky Smooth Frames: MangoHud's limiter for the real frames. Written by the plugin.\n"
        "no_display\n"
        f"fps_limit={int(limit)}\n"
        f"fps_limit_method={method}\n"
    )


def write_in_place(path: str, text: str) -> bool:
    """Writes the file in place (not by replacing it): MangoHud watches it for changes."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            if fh.read() == text:
                return False
    except OSError:
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return True


def scaling_only_limit(profile: dict, enabled: bool = True) -> int:
    """The limit while the game is only scaled (frame generation off, scaling on), else 0: the
    layer then holds the game's frames as in Compare ("0 <limit>"), without generating any."""
    p = sanitize_profile(profile)
    return p["limit"] if enabled and not p["fg"] and p["scaling"] != "off" else 0


def profile_to_env(profile: dict, appid: str, enabled: bool = True, mangohud: bool = False) -> str:
    """Render one profile as KEY=value lines (no quoting needed: values are whitelisted)."""
    lines = ["# Generated by Decky Smooth Frames. Edits are overwritten; use the plugin instead."]
    p = sanitize_profile(profile)
    scaling = enabled and p["scaling"] != "off"
    if not enabled:
        lines.append(f"{LAYER_DISABLE_VAR}=1")
        return "\n".join(lines) + "\n"
    # An enabled game always loads the layer, also with frame generation off: it then passes every
    # frame through untouched (control file "0 0"), and frame generation can be switched on live.
    perf = p["performance_mode"]
    if perf == "auto" and IS_INTEGRATED_GPU:
        # AMD's "Auto" means Performance on integrated graphics (AFMF 2 release notes);
        # afmf-linux's own auto only looks at the resolution.
        perf = "performance"
    lines += [
        f"{LAYER_ENABLE_VAR}=1",
        # never stack two interpolators in one game: an upstream afmf-linux, the layer of this
        # plugin's earlier version (Decky-AFMF) and lsfg-vk stay out
        "DISABLE_AFMF=1",
        "DECKY_AFMF_DISABLE=1",
        "DISABLE_LSFGVK=1",
        f"AFMF_SEARCH_MODE={p['search_mode']}",
        f"AFMF_PERFORMANCE_MODE={perf}",
        f"AFMF_FAST_MOTION_RESPONSE={p['fast_motion']}",
        # info log + statistics every STATS_INTERVAL presents: what the live status reads
        "AFMF_LOG=2",
        "AFMF_PROFILE=1",
        f"AFMF_STATS_INTERVAL={STATS_INTERVAL}",
        "SMOOTH_FRAMES_STATUS=1",
        f"SMOOTH_FRAMES_LIMIT={p['limit']}",
        # written to the control file at each launch: a new session never starts in Compare
        f"SMOOTH_FRAMES_CONTROL={'1 ' + str(p['limit']) if p['fg'] else '0 ' + str(scaling_only_limit(p))}",
        # re-read by the layer while the game runs: the toggle and the limit apply at once
        f"AFMF_CONTROL_FILE={os.path.join(CONTROL_DIR, appid)}",
    ]
    if mangohud:
        lines += [
            "SMOOTH_FRAMES_MANGOHUD=1",
            f"SMOOTH_FRAMES_MANGOHUD_CONF={mangohud_conf_path(appid)}",
            # MangoHud holds the real frames; the layer keeps the limit only for its floor
            "AFMF_EXTERNAL_LIMIT=1",
        ]
    if scaling:
        lines.append("SMOOTH_FRAMES_SCALING=1")
    return "\n".join(lines) + "\n"


def profile_to_mako(appid: str, profile: dict) -> str:
    """MAKO profile for one game: scaling only, MAKO's own frame generation never provisioned."""
    p = sanitize_profile(profile)
    return "\n".join([
        "[[profile]]",
        f"name = {json.dumps(appid)}",
        "frame_generation_provisioned = false",
        "frame_generation_enabled = false",
        "scaling_enabled = true",
        # MAKO Scaler's slot, which this build fills with FSR 1 (EASU + RCAS)
        'scaling_method = "mako"',
        f"scaling_factor = {(AUTO_SCALE_FACTOR if p['scale_mode'] == 'auto' else p['scale_factor']) / 100:.2f}",
        # never render above the screen: Auto means "up to the screen size"
        "scaling_supersampling = false",
        f"scaling_sharpness = {p['sharpness'] / 100:.2f}",
    ]) + "\n"


WRAPPER_TEMPLATE = r"""#!/bin/sh
# smooth-frames-run - generated by the Decky Smooth Frames plugin.
# Steam launch option:  __WRAPPER__ <appid> %command%
# Reads the game's settings, exports only the layer's variables, then runs the game unchanged.
ENV_DIR='__ENV_DIR__'
STATUS_DIR='__STATUS_DIR__'
LAUNCHER='__LAUNCHER__'
MAKO_CONF='__MAKO_CONF__'
EXPLICIT_DIR='__EXPLICIT_DIR__'

appid="$1"
case "$appid" in
  ''|*[!0-9]*) appid=default ;;   # called without an app id: keep every argument
  *) shift ;;
esac

if [ "$#" -eq 0 ]; then
  echo "smooth-frames-run: no command given (the launch option must end in %command%)" >&2
  exit 1
fi

f="$ENV_DIR/$appid.env"
[ -f "$f" ] || f="$ENV_DIR/default.env"

status=0
limit=0
scale=0
control=
mangohud=0
mangoconf=
if [ -f "$f" ]; then
  while IFS='=' read -r k v || [ -n "$k" ]; do
    case "$k" in
      AFMF_*|SMOOTH_FRAMES_ENABLE|SMOOTH_FRAMES_DISABLE|DECKY_AFMF_DISABLE|DISABLE_AFMF|DISABLE_LSFGVK) export "$k=$v" ;;
      SMOOTH_FRAMES_STATUS) status="$v" ;;
      SMOOTH_FRAMES_LIMIT) limit="$v" ;;
      SMOOTH_FRAMES_SCALING) scale="$v" ;;
      SMOOTH_FRAMES_CONTROL) control="$v" ;;
      SMOOTH_FRAMES_MANGOHUD) mangohud="$v" ;;
      SMOOTH_FRAMES_MANGOHUD_CONF) mangoconf="$v" ;;
    esac
  done < "$f"
fi

on=0
[ "${SMOOTH_FRAMES_ENABLE:-0}" = 1 ] && [ "${SMOOTH_FRAMES_DISABLE:-0}" != 1 ] && on=1

case "$limit" in ''|*[!0-9]*) limit=0 ;; esac
case "$control" in '0 '[0-9]*|'1 '[0-9]*) ;; *) control='' ;; esac
# a new session starts from the saved settings, never in Compare
if [ "$on" = 1 ] && [ -n "$control" ] && [ -n "${AFMF_CONTROL_FILE:-}" ]; then
  printf '%s\n' "$control" > "$AFMF_CONTROL_FILE.tmp" 2>/dev/null && mv -f "$AFMF_CONTROL_FILE.tmp" "$AFMF_CONTROL_FILE"
fi
[ "$on" = 1 ] || limit=0
if [ "$on" = 1 ]; then
  # the layer keeps its minimum-fps floor 15 % under this limit, also when it changes live
  [ "$limit" -gt 0 ] && export AFMF_MAX_BASE_FPS="$limit"
fi

# Gamescope (Steam Deck Game Mode) keeps more images in flight: give the layer enough spares.
gamescope=0
if [ "$on" = 1 ] && [ -z "${AFMF_GAMESCOPE:-}" ]; then
  if [ -n "${GAMESCOPE_WAYLAND_DISPLAY:-}" ] || [ "${XDG_CURRENT_DESKTOP:-}" = gamescope ]; then
    export AFMF_GAMESCOPE=1
    gamescope=1
  fi
fi

scaling=0
[ "$scale" = 1 ] && [ -x "$LAUNCHER" ] && scaling=1

# MangoHud's limiter holds the real frames, in front of frame generation. MangoHud is an implicit
# layer (MANGOHUD=1); the Vulkan loader always puts implicit layers closest to the game, so frame
# generation joins as an explicit layer behind it: game -> MangoHud -> frame generation -> screen.
# With scaling, MAKO's launcher orders MangoHud in front of itself (MAKO_MANGOHUD_REAL_FRAMES).
mango=0
if [ "$on" = 1 ] && [ "$mangohud" = 1 ] && [ -n "$mangoconf" ]; then
  mango=1
  export MANGOHUD=1 MANGOHUD_CONFIGFILE="$mangoconf"
  unset DISABLE_MANGOHUD MANGOHUD_CONFIG SMOOTH_FRAMES_ENABLE
  if [ "$scaling" = 1 ]; then
    export MAKO_MANGOHUD_REAL_FRAMES=1
  else
    export VK_LAYER_PATH="$EXPLICIT_DIR${VK_LAYER_PATH:+:$VK_LAYER_PATH}"
    export VK_INSTANCE_LAYERS="__LAYER_NAME__${VK_INSTANCE_LAYERS:+:$VK_INSTANCE_LAYERS}"
  fi
elif [ "$scaling" = 1 ] && [ "${MANGOHUD:-0}" = 1 ]; then
  # MangoHud requested from outside (e.g. Decky Mango Limiter): MAKO's launcher keeps it, in front
  export MAKO_MANGOHUD_REAL_FRAMES=1
fi

# Session marker for the plugin's live status. exec keeps this PID for the game (or Proton).
export SMOOTH_FRAMES_APPID="$appid"
if mkdir -p "$STATUS_DIR" 2>/dev/null; then
  {
    echo "pid=$$"
    echo "start=$(date +%s)"
    echo "on=$on"
    echo "status=$status"
    echo "gamescope=$gamescope"
    echo "limit=$limit"
    echo "scaling=$scaling"
    echo "mangohud=$mango"
  } > "$STATUS_DIR/$appid.session" 2>/dev/null
  if { [ "$on" = 1 ] && [ "$status" = 1 ]; } || [ "$scaling" = 1 ]; then
    # The layer logs to stderr; a plain file (no pipe) cannot stall or kill the game.
    : > "$STATUS_DIR/$appid.log" 2>/dev/null && exec 2>>"$STATUS_DIR/$appid.log"
  fi
fi

if [ "$scaling" = 1 ]; then
  # FSR 1 in MAKO's layer, which renders the game smaller and scales it up. MAKO's launcher keeps
  # only its own implicit layers, so frame generation joins as an explicit layer after it:
  # game -> FSR 1 -> frame generation -> screen.
  export MAKO_CONFIG="$MAKO_CONF"
  export MAKO_PROFILE_FALLBACK="$appid"
  if [ "$on" = 1 ]; then
    export VK_LAYER_PATH="$EXPLICIT_DIR${VK_LAYER_PATH:+:$VK_LAYER_PATH}"
    export VK_INSTANCE_LAYERS="__LAYER_NAME__${VK_INSTANCE_LAYERS:+:$VK_INSTANCE_LAYERS}"
  fi
  exec "$LAUNCHER" "$@"
fi

exec "$@"
"""


# ---------------------------------------------------------------------------------------------
# settings
# ---------------------------------------------------------------------------------------------

class Store:
    """Settings live with each enabled game; a new game starts from the device defaults."""

    def __init__(self):
        # games: {appid: {name, enabled, profile, changed, own, since}}. Every game has its own profile:
        # a game turned on for the first time takes the default profile when it starts, and that copy is
        # its own from then on. Until then own is False and profile follows the default profile.
        # default_profile: what the user changed in it; the rest are the plugin's own defaults, which
        # follow the screen.
        self.data = {"games": {}, "steam_auto": True, "default_profile": {}}
        # deleted while the game runs: written as off until it ends, so it stops at once
        self.leaving = {}
        self.migrated_from_old_name = False
        # Compare (A/B): real frames only at the same limit, for the running session only
        self.compare = {}  # appid -> session start

    def compare_active(self, appid: str) -> bool:
        start = self.compare.get(appid)
        g = self.data["games"].get(appid)
        if not start or not g or not (g["enabled"] and g["profile"]["fg"] and g["profile"]["limit"] > 0):
            return False
        sess = _read_session(appid)
        return bool(sess and sess["start"] == start and _pid_is_session(sess["pid"], appid))

    def load(self):
        path = SETTINGS_PATH
        if not os.path.isfile(path):
            for old in OLD_SETTINGS_PATHS:
                if os.path.isfile(old):
                    path = old
                    self.migrated_from_old_name = True
                    decky.logger.info(f"taking over settings from {old}")
                    break
        try:
            with open(path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except FileNotFoundError:
            return
        except Exception as err:  # noqa: BLE001
            decky.logger.error(f"settings.json unreadable, using defaults: {err}")
            return
        # up to 0.3.1 games without their own settings followed a global profile: freeze it into them
        old_default = raw.get("default")
        games = {}
        for appid, g in (raw.get("games") or {}).items():
            if not str(appid).isdigit() or not isinstance(g, dict):
                continue
            own = g.get("custom", True) if "custom" in g else True
            profile = g.get("profile") if own or old_default is None else old_default
            changed = g.get("changed")
            since = g.get("since", 0)
            if isinstance(profile, dict) and "fg" not in profile:
                # before 1.3.0 switching a game on meant frame generation on: keep it that way
                profile = {**profile, "fg": True}
            games[str(appid)] = {
                "name": str(g.get("name") or "")[:200],
                "enabled": bool(g.get("enabled", True)),
                "profile": sanitize_profile(profile),
                "changed": float(changed) if isinstance(changed, (int, float)) else 0.0,
                # up to 1.6.6 every game had its own settings from the moment it was turned on
                "own": g.get("own", True) is not False,
                "since": since if isinstance(since, (int, float)) else 0,
            }
        self.data["games"] = games
        stored = raw.get("default_profile")
        if isinstance(stored, dict):
            clean = sanitize_profile({**default_profile(), **stored})
            self.data["default_profile"] = {k: clean[k] for k in stored if k in clean}
        # the plugin sets Steam's frame limit and refresh rate while frames are generated
        self.data["steam_auto"] = raw.get("steam_auto", True) is not False
        # launch options still pointing at the old wrapper are rewritten by the frontend
        self.data["launch_options_migrated"] = bool(raw.get("launch_options_migrated", False)) and not self.migrated_from_old_name

    def save(self):
        _atomic_write(SETTINGS_PATH, json.dumps(self.data, indent=2, ensure_ascii=False).encode("utf-8"))
        self.write_env_files()

    def effective_profile(self, appid: str) -> dict:
        g = self.data["games"].get(appid)
        return g["profile"] if g else self.default_profile()

    def default_profile(self) -> dict:
        return sanitize_profile({**default_profile(), **self.data["default_profile"]})

    def set_default_profile(self, profile):
        """profile: the whole edited profile; None: back to the plugin's own defaults."""
        self.settle()  # games started meanwhile keep the default profile they started with
        base = default_profile()
        new = sanitize_profile(profile) if profile is not None else base
        self.data["default_profile"] = {k: v for k, v in new.items() if v != base[k]}
        self.settle()

    def settle(self) -> bool:
        """A game without its own profile that was started since it was turned on now has one: the
        default profile as it was then. The others follow the default profile."""
        changed = False
        for appid, g in self.data["games"].items():
            if g["own"]:
                continue
            sess = _read_session(appid)
            if g["enabled"] and sess and sess["on"] and sess["start"] >= int(g["since"]):
                g["own"] = changed = True
            elif g["profile"] != self.default_profile():
                g["profile"] = self.default_profile()
                changed = True
        return changed

    def turn_on(self, appid: str, name: str, enabled: bool, running: bool):
        """running: turned on in the running game, which takes the default profile at once."""
        games = self.data["games"]
        g = games.get(appid)
        if g is None:
            if not enabled:
                return
            g = games[appid] = {"name": "", "enabled": False, "profile": self.default_profile(), "changed": 0.0,
                                "own": False, "since": 0}
            old = self.leaving.pop(appid, None)
            if old:
                # deleted and turned on again in the same session: a restart only if the default
                # profile differs in something that is read at the game's start
                differs = any(old["profile"][k] != g["profile"][k] for k in RESTART_KEYS)
                g["changed"] = time.time() if differs else old["changed"]
        g["name"] = str(name or g["name"])[:200]
        if enabled and not g["enabled"]:
            g["since"] = int(time.time())
        g["enabled"] = bool(enabled)
        if enabled and running:
            g["own"] = True
        if not enabled:
            self.compare.pop(appid, None)
            if not g["own"]:
                del games[appid]  # never started: there is no profile to keep

    def delete(self, appid: str):
        """The game's profile is gone and the plugin is off for it."""
        g = self.data["games"].pop(appid, None)
        self.compare.pop(appid, None)
        if g and self._runs(appid):
            self.leaving[appid] = {**g, "enabled": False}

    @staticmethod
    def _runs(appid: str) -> bool:
        sess = _read_session(appid)
        return bool(sess and _pid_is_session(sess["pid"], appid))

    def written_games(self) -> dict:
        """The games the configuration files are written for."""
        self.leaving = {a: g for a, g in self.leaving.items() if a not in self.data["games"] and self._runs(a)}
        return {**self.leaving, **self.data["games"]}

    def write_env_files(self):
        games = self.written_games()
        os.makedirs(ENV_DIR, exist_ok=True)
        # The wrapper falls back to default.env for an unknown app id: off.
        off = profile_to_env({}, "0", enabled=False)
        wanted = {"default.env": off}
        mango = mangohud_layer() is not None
        for appid, g in games.items():
            wanted[f"{appid}.env"] = profile_to_env(g["profile"], appid, g["enabled"], mango)
        for name, content in wanted.items():
            _write_if_changed(os.path.join(ENV_DIR, name), content.encode("utf-8"))
        os.makedirs(CONTROL_DIR, exist_ok=True)
        for appid, g in games.items():
            # the limit belongs to frame generation and to scaling only: otherwise the game runs untouched
            on = g["enabled"] and g["profile"]["fg"]
            if on and self.compare_active(appid):
                # Compare: no generated frames, the limit stays
                control = f"0 {g['profile']['limit']}\n"
            else:
                # scaling only: no generated frames, the limit holds the game's frames
                control = f"1 {g['profile']['limit']}\n" if on else f"0 {scaling_only_limit(g['profile'], g['enabled'])}\n"
            # MangoHud's limit: the real frames while frame generation (or Compare) runs, or the
            # game's frames while it is only scaled
            if mango:
                limit = int(control.split()[1])
                write_in_place(mangohud_conf_path(appid), mangohud_conf_text(limit, g["profile"]["limit_method"]))
            path = os.path.join(CONTROL_DIR, appid)
            try:
                with open(path, "r") as fh:
                    if fh.read() == control:
                        continue
            except OSError:
                pass
            _atomic_write(path, control.encode())
        # MAKO's configuration: games with scaling on (the layer re-reads it while the game runs)
        parts = ["# Generated by Decky Smooth Frames. Edits are overwritten; use the plugin instead.",
                 "version = 2", "", "[global]", "allow_fp16 = true"]
        for appid, g in sorted(games.items()):
            if g["enabled"] and g["profile"]["scaling"] != "off":
                parts += ["", profile_to_mako(appid, g["profile"]).rstrip("\n")]
        mako = ("\n".join(parts) + "\n").encode("utf-8")
        try:
            with open(MAKO_CONF_PATH, "rb") as fh:
                same = fh.read() == mako
        except OSError:
            same = False
        if not same:
            _atomic_write(MAKO_CONF_PATH, mako)
        # Games removed from the plugin: keep a file that turns the layer off in case Steam still
        # has the old launch option somewhere.
        for name in os.listdir(ENV_DIR):
            if name.endswith(".env") and name not in wanted:
                _write_if_changed(os.path.join(ENV_DIR, name), off.encode())
        self.tell_others()

    def tell_others(self):
        """Smooth Frames' part of the shared status: where it generates frames and holds the real ones."""
        games = {}
        for appid, g in self.data["games"].items():
            if not g["enabled"]:
                continue
            p = g["profile"]
            fg = p["fg"]
            compare = fg and self.compare_active(appid)
            limit = p["limit"] if fg else scaling_only_limit(p)
            games[appid] = {
                "frame_generation": fg and not compare,
                "limit": limit,
                "output": limit if compare or not fg else limit * 2,
                "scaling": p["scaling"] != "off",
            }
        try:
            shared_write("smooth-frames", "Decky Smooth Frames", games)
        except OSError as err:
            decky.logger.error(f"shared status: {err}")


def write_wrapper():
    script = (
        WRAPPER_TEMPLATE.replace("__ENV_DIR__", ENV_DIR)
        .replace("__STATUS_DIR__", STATUS_DIR)
        .replace("__LAUNCHER__", LAUNCHER)
        .replace("__MAKO_CONF__", MAKO_CONF_PATH)
        .replace("__EXPLICIT_DIR__", EXPLICIT_DIR)
        .replace("__LAYER_NAME__", LAYER_NAME)
        .replace("__WRAPPER__", WRAPPER_PATH)
    )
    _atomic_write(WRAPPER_PATH, script.encode("utf-8"), mode=0o755)


# ---------------------------------------------------------------------------------------------
# layer install
# ---------------------------------------------------------------------------------------------

def _sha256_file(path: str):
    try:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def install_bundled_layer() -> dict:
    """Copy the layer shipped in the plugin to ~/.local and register it (only when it changed)."""
    src = os.path.join(BUNDLE_DIR, "libafmf-linux.so")
    if not os.path.isfile(src):
        raise RuntimeError(f"bundled layer missing: {src}")
    src_hash = _sha256_file(src)
    if _sha256_file(LIB_PATH) != src_hash:
        with open(src, "rb") as fh:
            blob = fh.read()
        if blob[:4] != b"\x7fELF":
            raise RuntimeError("bundled libafmf-linux.so is not an ELF library")
        _atomic_write(LIB_PATH, blob, mode=0o644)  # new inode: running games keep the old one
        decky.logger.info(f"layer installed to {LIB_PATH}")
    manifest = {
        "file_format_version": "1.0.0",
        "layer": {
            "name": LAYER_NAME,
            "type": "GLOBAL",
            "library_path": LIB_PATH,
            "api_version": "1.4.341",
            "implementation_version": "5",
            "description": f"afmf-linux {LAYER_VERSION} with base frame rate limiter (Decky Smooth Frames)",
            "functions": {"vkNegotiateLoaderLayerInterfaceVersion": "vkNegotiateLoaderLayerInterfaceVersion"},
            # dormant in every process that did not ask for it
            "enable_environment": {LAYER_ENABLE_VAR: "1"},
            "disable_environment": {LAYER_DISABLE_VAR: "1"},
        },
    }
    data = (json.dumps(manifest, indent=2) + "\n").encode("utf-8")
    try:
        with open(MANIFEST_PATH, "rb") as fh:
            same = fh.read() == data
    except OSError:
        same = False
    if not same:
        _atomic_write(MANIFEST_PATH, data)
    # the same layer for games with scaling, loaded explicitly below MAKO's layer
    explicit = copy.deepcopy(manifest)
    del explicit["layer"]["enable_environment"]
    _write_if_changed(EXPLICIT_MANIFEST_PATH, (json.dumps(explicit, indent=2) + "\n").encode("utf-8"))
    install_engine()
    os.makedirs(LICENSE_DIR, exist_ok=True)
    for name in ("afmf-linux.LICENSE", "LICENSE.fidelityfx.txt", "NOTICE.fidelityfx.md"):
        path = os.path.join(BUNDLE_DIR, name)
        if os.path.isfile(path):
            shutil.copyfile(path, os.path.join(LICENSE_DIR, name))
    return {"version": LAYER_VERSION, "sha256": src_hash}


def _write_if_changed(path: str, data: bytes, mode: int = 0o644):
    try:
        with open(path, "rb") as fh:
            if fh.read() == data:
                return
    except OSError:
        pass
    _atomic_write(path, data, mode)


def install_engine():
    """Copy the scaling engine shipped in the plugin to ~/.local/share/decky-smooth-frames/engine."""
    if not os.path.isfile(os.path.join(ENGINE_BUNDLE_DIR, "bin", "mako-launch")):
        raise RuntimeError(f"bundled scaling engine missing: {ENGINE_BUNDLE_DIR}")
    for root, _dirs, files in os.walk(ENGINE_BUNDLE_DIR):
        for name in files:
            src = os.path.join(root, name)
            rel = os.path.relpath(src, ENGINE_BUNDLE_DIR)
            dst = os.path.join(ENGINE_DIR, rel)
            if _sha256_file(dst) == _sha256_file(src):
                continue
            with open(src, "rb") as fh:
                blob = fh.read()
            _atomic_write(dst, blob, mode=0o755 if rel.startswith("bin" + os.sep) else 0o644)


def engine_installed() -> bool:
    return os.access(LAUNCHER, os.X_OK) and os.path.isfile(os.path.join(ENGINE_DIR, "lib", "libmako-render.so"))


def remove_layer():
    shutil.rmtree(ENGINE_DIR, ignore_errors=True)
    for path in (MANIFEST_PATH, LIB_PATH, EXPLICIT_MANIFEST_PATH):
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
    try:
        os.rmdir(LIB_DIR)
    except OSError:
        pass


def layer_status() -> dict:
    installed = os.path.isfile(MANIFEST_PATH) and os.path.isfile(LIB_PATH) and engine_installed()
    return {
        "installed": installed,
        "version": LAYER_VERSION if installed else None,
        "wrapper": WRAPPER_PATH,
        "deck_model": DECK_MODEL,
        "display": display_info(),  # checked now: the display that shows the game
        "mangohud": mangohud_layer() is not None,
    }


# ---------------------------------------------------------------------------------------------
# live status: is the layer really generating frames in the running game?
# ---------------------------------------------------------------------------------------------

STATS_RE = re.compile(
    r"\[AFMF info\] swapchain (\S+): (\d+) presents, (\d+) generated, (\d+) no free image; "
    r"([\d.]+) ms between presents \((\d+) real fps\).*?governor step (\d+)"
)
CREATED_RE = re.compile(r"\[AFMF info\] swapchain (\S+) created: (\d+)x(\d+).*?generation (on|off)")
PASS_RE = re.compile(r"\[AFMF info\] swapchain (\S+): pass-through \((.*)\)")
LAYER_MARK = "[AFMF info] layer active on instance"
READY_MARK = "[AFMF info] interpolation ready"
# The layer then shows the previous frame again instead of an interpolated one: more frames,
# no smoother motion. Must not be reported as working.
REPEAT_MARK = "repeating frames"
# The presentation thread cannot carry the game's present chain: frames go out inline, the
# generated one right before the real one, so it never gets its half of the interval.
UNPACED_MARK = "without pacing"
PROBLEM_RE = re.compile(r"\[AFMF (error|warn)\] (.*)")
TAIL_BYTES = 256 * 1024
# Presents per statistics line of the layer: every 2 s at 30 real fps, 1 s at 60.
STATS_INTERVAL = 60
LAYER_MIN_FPS = 30  # afmf-linux default for AFMF_MIN_FPS; the layer keeps it 15 % under the base limit


def read_control(appid: str):
    """(on, limit) as the layer reads it now, or None."""
    try:
        with open(os.path.join(CONTROL_DIR, appid), "r") as fh:
            parts = fh.read().split()
        return parts[0] == "1", int(parts[1])
    except (OSError, IndexError, ValueError):
        return None


def floor_for(limit: int) -> int:
    return limit * 85 // 100 if limit > 0 and LAYER_MIN_FPS * 100 > limit * 85 else LAYER_MIN_FPS


def _read_session(appid: str):
    path = os.path.join(STATUS_DIR, appid + ".session")
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            data = dict(line.strip().split("=", 1) for line in fh if "=" in line)
    except OSError:
        return None
    try:
        pid = int(data.get("pid", "0"))
        start = int(data.get("start", "0"))
    except ValueError:
        return None
    return {
        "pid": pid,
        "start": start,
        "on": data.get("on") == "1",
        "status": data.get("status") == "1",
        "limit": int(data["limit"]) if data.get("limit", "").isdigit() else 0,
        "scaling": data.get("scaling") == "1",
        "mangohud": data.get("mangohud") == "1",
    }


def _pid_is_session(pid: int, appid: str) -> bool:
    """True while the process the wrapper exec'd into is alive (guards against PID reuse)."""
    if pid <= 1:
        return False
    try:
        with open(f"/proc/{pid}/environ", "rb") as fh:
            env = fh.read()
    except OSError:
        return False
    return f"SMOOTH_FRAMES_APPID={appid}".encode() in env.split(b"\0")


def _tail(path: str) -> str:
    try:
        size = os.path.getsize(path)
        if size > STATUS_LOG_MAX:
            # The wrapper opened it with O_APPEND, so the game keeps writing at the new end.
            os.truncate(path, 0)
            return ""
        with open(path, "rb") as fh:
            if size > TAIL_BYTES:
                fh.seek(size - TAIL_BYTES)
            return fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _lock_held(path: str) -> bool:
    """MAKO holds an exclusive lock on <record>.lock while the swapchain context lives."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except OSError:
        return True
    finally:
        os.close(fd)


def scaling_status(appid: str, since: int):
    """What MAKO's layer reports for this game's swapchain: active scaler and resolutions."""
    try:
        names = os.listdir(RUNTIME_STATE_DIR)
    except OSError:
        return None
    best = None
    for name in names:
        if not name.endswith(".json"):
            continue
        path = os.path.join(RUNTIME_STATE_DIR, name)
        try:
            with open(path, "r", encoding="utf-8") as fh:
                rec = json.load(fh)
        except (OSError, ValueError):
            continue
        pid = rec.get("pid")
        if not isinstance(pid, int) or not _lock_held(path + ".lock"):
            continue
        mine = _pid_is_session(pid, appid) or (
            not os.path.exists(f"/proc/{pid}") and rec.get("updated_unix_ms", 0) >= since * 1000)
        spatial = rec.get("spatial_scaling")
        if not mine or not isinstance(spatial, dict):
            continue
        if best is None or spatial.get("active") or rec.get("updated_unix_ms", 0) > best[0]:
            best = (rec.get("updated_unix_ms", 0), spatial)
    if best is None:
        return None
    sp = best[1]
    return {
        "active": bool(sp.get("active")),
        "method": sp.get("active_method"),
        "source": [sp.get("source_width"), sp.get("source_height")],
        "output": [sp.get("presentation_width"), sp.get("presentation_height")],
        "reason": sp.get("inactive_reason") or sp.get("fallback_reason"),
    }


class LiveTracker:
    """Remembers what scrolled out of a truncated log and when the last statistics arrived."""

    def __init__(self):
        self.cache = {}

    def status(self, appid: str, compare: bool = False) -> dict:
        now = time.time()
        sess = _read_session(appid)
        if not sess or not _pid_is_session(sess["pid"], appid):
            return {"state": "no_session"}
        age = max(0, int(now - sess["start"]))
        ctrl = read_control(appid)
        limit = ctrl[1] if ctrl else sess["limit"]
        # mangohud: MangoHud holds this session's real frames (in front of frame generation)
        base = {"age": age, "limit": limit, "start": sess["start"], "mangohud": sess.get("mangohud", False)}
        if sess["scaling"]:
            base["scaling"] = scaling_status(appid, sess["start"]) or {"active": False, "pending": age < 30}
        min_fps = floor_for(limit)
        if not sess["on"]:
            return {**base, "state": "scaling_only" if sess["scaling"] else "off"}
        if ctrl and not ctrl[0] and not (compare and ctrl[1] > 0):
            # layer loaded, generation switched off from the plugin while the game runs
            return {**base, "state": "live_off"}
        if not sess["status"]:
            return {**base, "state": "no_live"}

        c = self.cache.get(appid)
        if not c or c["start"] != sess["start"]:
            c = {"start": sess["start"], "layer": False, "swapchain": None, "passthrough": None,
                 "last_stats": None, "prev_stats": None, "stats_seen": 0.0, "problem": None,
                 "pending_repeat": False, "unpaced": False}
            self.cache[appid] = c

        text = _tail(os.path.join(STATUS_DIR, appid + ".log"))
        stats = []
        for line in text.splitlines():
            if LAYER_MARK in line:
                c["layer"] = True
            if READY_MARK in line:
                c["pending_repeat"] = False
            m = CREATED_RE.search(line)
            if m:
                c["layer"] = True
                c["swapchain"] = {"handle": m.group(1), "w": int(m.group(2)), "h": int(m.group(3)),
                                  "gen": m.group(4) == "on", "repeat": c["pending_repeat"]}
                c["pending_repeat"] = False
                if m.group(4) == "on":
                    c["passthrough"] = None
                continue
            m = PASS_RE.search(line)
            if m:
                c["layer"] = True
                c["passthrough"] = m.group(2)
                continue
            m = STATS_RE.search(line)
            if m:
                c["layer"] = True
                stats.append({
                    "handle": m.group(1), "presents": int(m.group(2)), "generated": int(m.group(3)),
                    "no_image": int(m.group(4)), "real_fps": int(m.group(6)), "governor": int(m.group(7)),
                })
                continue
            m = PROBLEM_RE.search(line)
            if m:
                c["layer"] = True
                c["problem"] = m.group(2)[:200]
                if REPEAT_MARK in line:
                    c["pending_repeat"] = True
                if UNPACED_MARK in line:
                    c["unpaced"] = True

        if stats:
            last = stats[-1]
            if last != c["last_stats"]:
                same = [s for s in stats[:-1] if s["handle"] == last["handle"]]
                c["prev_stats"] = same[-1] if same else (
                    c["last_stats"] if c["last_stats"] and c["last_stats"]["handle"] == last["handle"] else None)
                c["last_stats"] = last
                c["stats_seen"] = now

        out = {**base, "layer": c["layer"], "problem": c["problem"]}
        if c["swapchain"]:
            out["resolution"] = f"{c['swapchain']['w']}x{c['swapchain']['h']}"
        last = c["last_stats"]
        if last is None:
            if c["passthrough"] or (c["swapchain"] and not c["swapchain"]["gen"]):
                return {**out, "state": "passthrough", "reason": c["passthrough"]}
            if c["layer"]:
                return {**out, "state": "loaded"}
            return {**out, "state": "starting" if age < 25 else "not_loaded"}

        prev = c["prev_stats"]
        if prev and last["presents"] > prev["presents"]:
            d_pres = last["presents"] - prev["presents"]
            d_gen = max(0, last["generated"] - prev["generated"])
            d_noimg = max(0, last["no_image"] - prev["no_image"])
        else:
            d_pres, d_gen, d_noimg = last["presents"], last["generated"], last["no_image"]
        ratio = d_gen / d_pres if d_pres else 0.0
        real = last["real_fps"]
        out.update({
            "real_fps": real,
            "output_fps": round(real * (1.0 + ratio)),
            "generated_pct": round(100 * ratio),
            "governor_step": last["governor"],
            "no_image_pct": round(100 * d_noimg / d_pres) if d_pres else 0,
        })
        # STATS_INTERVAL presents per statistics line: at 30 fps that is 2 s
        stale_after = max(5.0, 2.5 * STATS_INTERVAL / max(real, 1))
        if now - c["stats_seen"] > stale_after:
            return {**out, "state": "stale"}
        if compare and ctrl and not ctrl[0]:
            return {**out, "state": "compare", "output_fps": real, "generated_pct": 0}
        if c["swapchain"] and c["swapchain"].get("repeat") and c["swapchain"]["handle"] == last["handle"]:
            return {**out, "state": "repeating"}
        if c["unpaced"] and ratio >= 0.05:
            return {**out, "state": "unpaced"}
        if ratio >= 0.9:
            return {**out, "state": "active"}
        if ratio >= 0.05:
            return {**out, "state": "partial"}
        if min_fps > 0 and real < min_fps * 1.1:
            return {**out, "state": "below_min", "min_fps": min_fps}
        return {**out, "state": "idle"}


# ---------------------------------------------------------------------------------------------
# plugin API (called from the frontend)
# ---------------------------------------------------------------------------------------------


# ---------------------------------------------------------------------------------------------
# Steam's frame limit and refresh rate while frames are generated: taken over 1:1 from Decky
# Mango Limiter 1.0.3 (same author, confirmed on the Deck). The frontend (src/steam.tsx) sets
# Steam's settings; the backend reads gamescope and sets the screen's refresh rate directly.
# ---------------------------------------------------------------------------------------------

def external_display():
    """True while an external display is connected (the Deck then shows games there)."""
    try:
        for name in os.listdir("/sys/class/drm"):
            if "-" not in name or "eDP" in name or "Writeback" in name:
                continue
            with open(os.path.join("/sys/class/drm", name, "status"), encoding="utf-8") as fh:
                if fh.read().strip() == "connected":
                    return True
    except OSError:
        pass
    return False


_x_env_cache = {"at": 0.0, "env": None}


def _x_env():
    """Cached for a minute (it scans /proc)."""
    if _x_env_cache["env"] is None or time.time() - _x_env_cache["at"] > 60:
        _x_env_cache["env"] = _x_env_scan()
        _x_env_cache["at"] = time.time()
    return _x_env_cache["env"]


def _x_env_scan():
    """DISPLAY and XAUTHORITY of the running Steam client: gamescope's X server lets only clients
    with its key reach the root window, and Decky's backend does not have them in its environment."""
    env = dict(os.environ, DISPLAY=":0", LD_LIBRARY_PATH="")
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return env
    for pid in pids:
        try:
            with open(f"/proc/{pid}/comm", encoding="utf-8") as fh:
                if fh.read().strip() != "steam":
                    continue
            with open(f"/proc/{pid}/environ", "rb") as fh:
                pairs = [kv.split(b"=", 1) for kv in fh.read().split(b"\0") if b"=" in kv]
        except OSError:
            continue
        found = {k.decode(errors="replace"): v.decode(errors="replace") for k, v in pairs}
        if found.get("DISPLAY"):
            # also gamescope's Wayland socket, for gamescopectl
            for key in ("DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR", "GAMESCOPE_WAYLAND_DISPLAY"):
                if found.get(key):
                    env[key] = found[key]
            break
    return env


def _xprop_root(atom):
    """A number from a property of gamescope's root window (None if not set or not readable)."""
    try:
        r = subprocess.run(["xprop", "-root", atom], capture_output=True, text=True, env=_x_env(), timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"=\s*(\d+)", r.stdout)
    return int(m.group(1)) if r.returncode == 0 and m else None


_gs_last = {"hz": 0, "at": 0.0}


def enforce_gamescope(hz):
    """Makes the screen run at hz. Seen on the Deck: Steam took the refresh rate (its menu, its
    state), but gamescope kept the screen at the rate of Steam's last frame limit. gamescope does
    not take the screen's refresh rate from Steam's settings but from the "app refresh cycle" Steam
    hands it (gamescope's set_app_target_refresh_cycle: the highest refresh rate that is a multiple
    of it), and Steam did not hand it a new one. gamescope's own command for exactly that,
    debug_set_fps_limit, sets it directly (through gamescopectl, which comes with gamescope). Its
    frame cap then equals the refresh rate, at or above the frames on screen, so it never limits.
    Only when the screen runs at another rate; at most every 5 s for the same rate."""
    if not hz:
        return []
    output = _xprop_root("GAMESCOPE_DISPLAY_REFRESH_RATE_FEEDBACK")
    if output == hz:
        _gs_last["hz"] = hz
        return []
    if _gs_last["hz"] == hz and time.time() - _gs_last["at"] < 5:
        return []
    _gs_last.update(hz=hz, at=time.time())
    try:
        r = subprocess.run(["gamescopectl", "debug_set_fps_limit", str(int(hz))], capture_output=True, text=True,
                           env=_x_env(), timeout=5)
        out = (r.stdout + r.stderr).strip().replace("\n", " ")[:300]
        return [f"screen {output} Hz -> gamescopectl debug_set_fps_limit {hz} (exit {r.returncode}{': ' + out if out else ''})"]
    except (OSError, subprocess.TimeoutExpired) as e:
        return [f"gamescopectl failed: {e}"]


def gamescope_state():
    """What gamescope really does: the refresh rate Steam asked it for and its frame limit."""
    return {"refresh": _xprop_root("GAMESCOPE_DYNAMIC_REFRESH"), "fps_limit": _xprop_root("GAMESCOPE_FPS_LIMIT"),
            # the refresh rate the screen really runs at now (gamescope publishes it after a switch)
            "output": _xprop_root("GAMESCOPE_DISPLAY_REFRESH_RATE_FEEDBACK")}


class Plugin:
    store: Store

    async def _main(self):
        asyncio.get_running_loop().create_task(self._mangohud_flatpak_auto())
        self.store = Store()
        self.store.load()
        self.store.settle()
        self._lock = asyncio.Lock()
        self.live = LiveTracker()
        self.layer_error = None
        try:
            install_bundled_layer()
        except Exception as err:  # noqa: BLE001
            self.layer_error = str(err)
            decky.logger.error(f"layer install failed: {err}")
        try:
            write_wrapper()
            self.store.save()
        except Exception as err:  # noqa: BLE001
            decky.logger.error(f"startup write failed: {err}")
        self.telling = asyncio.get_running_loop().create_task(self._tell())
        decky.logger.info("Decky Smooth Frames ready")

    async def _tell(self):
        """Every 10 s: the shared status (the other plugins see Smooth Frames runs) and the files that
        decide what runs in which game."""
        while True:
            await asyncio.sleep(10)
            try:
                await self._run(self.store.write_env_files)
            except Exception as err:  # noqa: BLE001
                decky.logger.error(f"shared status: {err}")

    async def _unload(self):
        task = getattr(self, "telling", None)
        if task:
            task.cancel()
        shared_remove("smooth-frames")

    async def _uninstall(self):
        # Decky also calls this when a plugin is updated (the old version is uninstalled before
        # the new one starts), so the settings must stay as they are. Only the layer goes: the
        # new version installs it again on start. Without it, games that still have the launch
        # option start normally, since the wrapper and its env files stay in place.
        shared_remove("smooth-frames")
        try:
            remove_layer()
        except Exception as err:  # noqa: BLE001
            decky.logger.error(f"uninstall cleanup failed: {err}")

    # --- MangoHud for Flatpak apps (lumen-tools mangohud flatpak block)
    async def _mangohud_flatpak_auto(self):
        """Once after the plugin starts (when the network is likely up): the automatic check."""
        await asyncio.sleep(90)
        try:
            r = await asyncio.get_running_loop().run_in_executor(None, flatpak_mangohud_check)
            decky.logger.info("MangoHud for Flatpak apps: %s", r.get("text"))
        except Exception as err:  # noqa: BLE001
            decky.logger.error(f"MangoHud for Flatpak apps: {err}")

    async def mangohud_flatpak_state(self) -> dict:
        return flatpak_mangohud_state()

    async def check_mangohud_flatpak(self) -> dict:
        """The "Check now" button: checks at once."""
        r = await asyncio.get_running_loop().run_in_executor(None, lambda: flatpak_mangohud_check(force=True))
        decky.logger.info("MangoHud for Flatpak apps (checked by hand): %s", r.get("text"))
        return r

    async def _run(self, fn, *args):
        return await asyncio.get_running_loop().run_in_executor(None, fn, *args)

    # --- layer ---------------------------------------------------------------------------------
    async def get_status(self) -> dict:
        st = await self._run(layer_status)
        st["error"] = self.layer_error
        return st

    async def get_launch_migration(self) -> dict:
        """Games whose launch options may still call the wrapper of the plugin's earlier name."""
        if self.store.data.get("launch_options_migrated"):
            return {"needed": False, "old_wrapper_name": OLD_WRAPPER_NAME, "appids": []}
        return {"needed": True, "old_wrapper_name": OLD_WRAPPER_NAME, "appids": list(self.store.data["games"])}

    async def set_launch_migration_done(self) -> bool:
        self.store.data["launch_options_migrated"] = True
        await self._run(self.store.save)
        return True

    async def repair_layer(self) -> dict:
        async with self._lock:
            try:
                await self._run(install_bundled_layer)
                self.layer_error = None
                return {"ok": True}
            except Exception as err:  # noqa: BLE001
                self.layer_error = str(err)
                return {"ok": False, "error": str(err)}

    # --- profiles ------------------------------------------------------------------------------
    def _game_view(self, appid: str) -> dict:
        g = self.store.data["games"].get(appid)
        return {
            "appid": appid,
            "enabled": bool(g and g["enabled"]),
            "own": bool(g and g["own"]),
            "profile": self.store.effective_profile(appid),
            "compare": self.store.compare_active(appid),
        }

    async def set_compare(self, appid, on: bool) -> dict:
        """Compare (A/B): real frames only at the frame rate limit, for the running session."""
        appid = valid_appid(appid)
        if on:
            g = self.store.data["games"].get(appid)
            sess = _read_session(appid)
            if not g or not g["enabled"] or not g["profile"]["fg"] or g["profile"]["limit"] <= 0:
                raise ValueError("Compare needs frame generation and a frame rate limit")
            if not sess or not _pid_is_session(sess["pid"], appid) or not sess["on"]:
                raise ValueError("start the game with Smooth Frames first")
            self.store.compare[appid] = sess["start"]
        else:
            self.store.compare.pop(appid, None)
        await self._run(self.store.write_env_files)
        return self._game_view(appid)

    async def installed_games(self) -> list:
        """The installed Steam games, for "Manually activate for game"."""
        return await self._run(installed_games)

    async def game_check(self, appid) -> dict:
        """Before a game is turned on from the list: whether it uses anti-cheat (for a notice)."""
        appid = valid_appid(appid)
        return {"anti_cheat": await self._run(has_anti_cheat, appid)}

    async def mango_limits(self, appid) -> bool:
        """Whether Decky Mango Limiter limits this game now (its shared status). Its launch option
        alone does not say so: it stays when the limit is turned off in the running game."""
        appid = valid_appid(appid)
        return any(e.get("plugin") == "mango-limiter" and (e.get("limit") or 0) > 0
                   for e in await self._run(shared_game, "smooth-frames", appid))

    async def get_game(self, appid) -> dict:
        if self.store.settle():
            await self._run(self.store.save)
        return self._game_view(valid_appid(appid))

    async def set_game_enabled(self, appid, name: str, enabled: bool, running: bool = False) -> dict:
        """running: switched in the running game (its panel), not in the list before its start."""
        appid = valid_appid(appid)
        self.store.settle()
        self.store.turn_on(appid, name, bool(enabled), bool(running))
        await self._run(self.store.save)
        return self._game_view(appid)

    async def get_default_profile(self) -> dict:
        return self.store.default_profile()

    async def set_default_profile(self, profile) -> dict:
        """The profile a game without its own takes when it starts. None: the plugin's defaults."""
        self.store.set_default_profile(profile)
        await self._run(self.store.save)
        return self.store.default_profile()

    async def set_game_profile(self, appid, profile: dict) -> dict:
        appid = valid_appid(appid)
        g = self.store.data["games"].get(appid)
        if g is None:
            raise ValueError("game is not enabled")
        new = sanitize_profile(profile)
        if new != g["profile"]:
            # the limit applies live through the control file; the other options at the next start
            # anything that decides the layers or the game's size
            if any(new[k] != g["profile"][k] for k in RESTART_KEYS):
                g["changed"] = time.time()
            g["profile"] = new
            g["own"] = True
            if not new["fg"] or new["limit"] <= 0:
                self.store.compare.pop(appid, None)  # nothing left to compare against
            await self._run(self.store.save)
        return self._game_view(appid)

    async def delete_game(self, appid) -> dict:
        """Deletes the game's profile and turns the plugin off for it."""
        appid = valid_appid(appid)
        self.store.delete(appid)
        await self._run(self.store.save)
        return self._game_view(appid)

    async def list_games(self) -> list:
        if self.store.settle():
            await self._run(self.store.save)
        games = [
            {"appid": a, "name": g["name"], "enabled": g["enabled"], "own": g["own"]}
            for a, g in sorted(self.store.data["games"].items(), key=lambda kv: kv[1]["name"].lower())
        ]
        # games whose launch options in Steam still call the wrapper, also if the plugin's list
        # lost them: "Delete all game profiles" cleans them up too
        known = {g["appid"] for g in games}
        for appid in await self._run(games_with_launch_option_part, "smooth-frames-run"):
            if appid not in known:
                games.append({"appid": appid, "name": "", "enabled": True, "own": False})
        return games

    # --- Steam's frame limit and refresh rate, set by the frontend to fit the frames on screen
    async def log(self, message: str) -> None:
        """A line from the frontend in the plugin's log."""
        decky.logger.info("frontend: %s", str(message)[:2000])

    async def get_steam_auto(self) -> bool:
        return self.store.data.get("steam_auto", True)

    async def set_steam_auto(self, on: bool) -> bool:
        self.store.data["steam_auto"] = bool(on)
        await self._run(self.store.save)
        return self.store.data["steam_auto"]

    async def steam_target(self, appid: str) -> dict:
        """What Steam's Performance settings should do for the running game: the frames per second
        on screen there (0: no frame generation running, or no limit), whether the frontend may set
        them, and whether an external display is in use (its refresh rates are left alone)."""
        appid = valid_appid(appid)
        return {"limit": await self._run(self._screen_fps, appid), "auto": self.store.data.get("steam_auto", True),
                "external": await self._run(external_display)}

    async def gamescope_state(self) -> dict:
        return await self._run(gamescope_state)

    async def enforce_gamescope(self, hz: int) -> list:
        done = await self._run(enforce_gamescope, int(hz or 0))
        if done:
            decky.logger.info("gamescope set: %s", ", ".join(done))
        return done

    def _screen_fps(self, appid: str) -> int:
        """Frames per second on screen while Smooth Frames limits the running game: the limit x 2
        with frame generation, the limit alone in Compare and with scaling only (as in the shared
        status). 0 without a limit."""
        g = self.store.data["games"].get(appid)
        if not g or not g["enabled"]:
            return 0
        p = g["profile"]
        # scaling only: the plugin's limit holds the game, so Steam's limit goes off as well
        only = scaling_only_limit(p, g["enabled"])
        if (not p["fg"] and not only) or p["limit"] <= 0:
            return 0
        sess = _read_session(appid)
        if not sess or not sess["on"] or not _pid_is_session(sess["pid"], appid):
            return 0
        if only:
            return only if sess.get("scaling") else 0
        return p["limit"] if self.store.compare_active(appid) else p["limit"] * 2

    async def get_live_status(self, appid) -> dict:
        appid = valid_appid(appid)
        try:
            st = await self._run(self.live.status, appid, self.store.compare_active(appid))
            g = self.store.data["games"].get(appid)
            # settings changed after this session started: the running game still has the old ones
            if st.get("state") not in ("no_session", "error") and g and g["changed"] > st.get("start", 0) + 1:  # start has 1 s resolution
                st["restart_needed"] = True
            st["anti_cheat"] = await self._run(has_anti_cheat, appid)
            st["external"] = await self._run(external_display)
            # Decky Glass' shader in this game (it also runs on every generated frame)
            st["shader"] = next((g.get("shader") for g in await self._run(shared_game, "smooth-frames", appid)
                                 if g.get("plugin") == "deckglass" and g.get("shader")), "")
            return st
        except Exception as err:  # noqa: BLE001
            decky.logger.error(f"live status failed: {err}")
            return {"state": "error", "problem": str(err)}

    async def get_wrapper_path(self) -> str:
        return WRAPPER_PATH

    async def get_log_path(self, appid) -> str:
        return os.path.join(STATUS_DIR, valid_appid(appid) + ".log")
