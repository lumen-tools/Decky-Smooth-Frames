// MangoHud for Flatpak apps (e.g. RetroDECK): a switch in the panel. On, the plugin keeps
// Flathub's MangoHud extension installed and up to date for every runtime version the installed
// Flatpaks use (backend: "lumen-tools mangohud flatpak" block), automatically when it starts. Turned
// on or off here, it says what that did. Same file in all lumen-tools Decky plugins.
import { PanelSection, PanelSectionRow, ToggleField } from "@decky/ui";
import { callable, toaster } from "@decky/api";
import { useEffect, useState } from "react";

interface FlatpakState {
  on: boolean;
  time: number; // seconds since 1970 of the last check, 0 if none yet
  state: string; // ok, changed, offline, error, off
  text: string; // the result, in words
}

const getFlatpakState = callable<[], FlatpakState>("mangohud_flatpak_state");
const setFlatpak = callable<[on: boolean], FlatpakState>("set_mangohud_flatpak");

const COLOR: Record<string, string> = { error: "#d6a01d", offline: "#d6a01d", changed: "#59bf40" };

export function MangoFlatpakSection({ plugin }: { plugin: string }) {
  const [st, setSt] = useState<FlatpakState | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    getFlatpakState().then(setSt).catch(() => {});
  }, []);

  const toggle = async (on: boolean) => {
    setBusy(true);
    setSt((s) => (s ? { ...s, on } : s));
    try {
      const r = await setFlatpak(on);
      setSt(r);
      toaster.toast({ title: plugin, body: r.text });
    } catch (e) {
      toaster.toast({ title: plugin, body: `MangoHud for Flatpak apps: ${e}` });
    } finally {
      setBusy(false);
    }
  };

  const result =
    busy && st?.on
      ? "Checking… (a download can take a minute)"
      : st?.text || (st?.on ? "Checked automatically when the plugin starts." : "");
  return (
    <PanelSection>
      <PanelSectionRow>
        <ToggleField
          label="MangoHud for Flatpak apps"
          description={
            <span>
              For Flatpak apps such as RetroDECK: installs and updates MangoHud there.
              {result && (
                <>
                  <br />
                  <span style={{ color: COLOR[st?.state ?? ""] }}>{result}</span>
                </>
              )}
            </span>
          }
          checked={!!st?.on}
          disabled={!st || busy}
          onChange={toggle}
        />
      </PanelSectionRow>
    </PanelSection>
  );
}
