/** Connects the computer that the OmniQA app runs on, and waits until it can do what a test needs. */
import { request } from "../api/client";
import { ep } from "../api/endpoints";
import type { Agent, Page } from "../api/types";
import type { DesktopBridge } from "./desktop";

const EVERY = 1500;
const PATIENCE = 120_000; // counted from the moment the browser is there
const agents = () => request<Page<Agent>>("GET", ep.agents, undefined, { limit: 200 }).then((p) => p.items);

export async function pair(door: DesktopBridge, name: string): Promise<string> {
  const made = await request<{ id: string; token: string }>("POST", ep.agentRegister, { name });
  await door.pair({ id: made.id, name, token: made.token });
  return made.id;
}

/** The id of this computer in this organization. It is connected when it was not, or was removed. */
export async function connected(door: DesktopBridge): Promise<string> {
  const { agentId, computer } = await door.state();
  if (agentId && (await agents()).some((a) => a.id === agentId && !a.revoked_at)) return agentId;
  return pair(door, computer || "My computer");
}

export type Need = { operation?: string; folder?: string };
/** The tester starts again when it gets a new permission or folder, and OmniQA hears of it some seconds later. */
export async function ready(door: DesktopBridge, id: string, need: Need, say: (text: string) => void, stop: AbortSignal): Promise<void> {
  let until = Date.now() + PATIENCE;
  for (;;) {
    stop.throwIfAborted();
    const s = await door.state();
    if (s.browser.state === "failed") throw new Error(`The browser for the tests could not be downloaded. ${s.browser.detail}`);
    if (s.agent.state === "refused") throw new Error(s.agent.detail);
    if (s.browser.state !== "ready") {
      until = Date.now() + PATIENCE;
      say(`Downloading the browser for the tests: ${s.browser.percent}%. This happens once.`);
    } else {
      say("Waiting for this computer to be ready");
      const me = (await agents()).find((a) => a.id === id);
      if (me?.online && s.agent.state === "running" && (!need.operation || me.operations.includes(need.operation)) && (!need.folder || me.local_paths.includes(need.folder))) return;
      if (Date.now() > until) throw new Error(`This computer did not get ready. ${s.agent.detail || "Look under This computer."}`);
    }
    await new Promise((r) => setTimeout(r, EVERY));
  }
}
