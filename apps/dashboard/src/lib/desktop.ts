/** The door to the OmniQA app for Mac and Windows. It exists only when the dashboard is open inside that app.
 *  See apps/desktop/preload.js. */
import { useEffect, useState } from "react";

export type DroppedApp = { path: string; name: string; kind: "desktop" };
export type DesktopState = {
  version: string; platform: string; computer: string; server: string; agentId: string | null;
  agent: { state: "off" | "starting" | "running" | "failed" | "refused"; detail: string };
  browser: { state: "missing" | "downloading" | "ready" | "failed"; percent: number; detail: string };
  folders: string[]; desktop: boolean; mobile: boolean; android: boolean; ios: boolean;
  claude: { connected: boolean; keyId: string | null };
};
export type DesktopBridge = {
  state: () => Promise<DesktopState>;
  onChange: (hear: (s: DesktopState) => void) => () => void;
  pair: (given: { id: string; name: string; token: string }) => Promise<DesktopState>;
  unpair: () => Promise<DesktopState>;
  retry: () => Promise<DesktopState>;
  log: () => Promise<string>;
  chooseFolder: () => Promise<string | null>;
  removeFolder: (folder: string) => Promise<DesktopState>;
  chooseApp: () => Promise<DroppedApp | null>;
  droppedApp: (file: File) => Promise<DroppedApp>;
  allow: (what: "desktop" | "mobile", on: boolean) => Promise<DesktopState>;
  findClaude: () => Promise<boolean>;
  connectClaude: (given: { key: string; keyId: string }) => Promise<DesktopState | null>;
  disconnectClaude: () => Promise<DesktopState>;
  askClaude: (question: string, folder?: string) => Promise<boolean>;
};
declare global {
  interface Window { omniqaDesktop?: DesktopBridge }
}

export const bridge = () => window.omniqaDesktop;

/** The app's state, kept up to date. Null in a normal browser, and until the app has answered. */
export function useDesktop(): DesktopState | null {
  const [state, setState] = useState<DesktopState | null>(null);
  useEffect(() => {
    const door = bridge();
    if (!door) return;
    let gone = false;
    const hear = (s: DesktopState) => { if (!gone) setState(s); };
    door.state().then(hear, () => undefined);
    const stop = door.onChange(hear);
    return () => { gone = true; stop(); };
  }, []);
  return state;
}
