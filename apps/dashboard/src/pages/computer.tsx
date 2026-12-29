import { useQuery, useQueryClient } from "@tanstack/react-query";
import { type ReactNode, useEffect, useState } from "react";
import { ApiError, request } from "../api/client";
import { ep } from "../api/endpoints";
import { refresh, useCan, useList, useSession } from "../api/hooks";
import type { Agent } from "../api/types";
import { useToast } from "../components/toast";
import { Button, Code, Confirm, Empty, Facts, Loading, Note, PageHeader, Panel, Pre, Status, TextField } from "../components/ui";
import { pair } from "../lib/computer";
import { bridge, type DesktopBridge, type DesktopState, useDesktop } from "../lib/desktop";

/** What Claude Code may do in OmniQA. It can start tests, but not approve them, read secrets or manage people. */
export const CLAUDE_MAY = ["projects:read", "projects:write", "environments:manage", "scenarios:write", "runs:execute", "reports:read"];

export function Computer() {
  const state = useDesktop();
  const door = bridge();
  return (
    <>
      <PageHeader title="This computer" />
      {!door ? <GetTheApp /> : !state ? <Loading /> : <Connected door={door} state={state} />}
    </>
  );
}

type Downloads = { version: string; files: { name: string; label: string; size?: number }[] };
const SAFE = /^[A-Za-z0-9._-]+\.(dmg|exe)$/;
function GetTheApp() {
  const q = useQuery<Downloads | null>({
    queryKey: ["downloads"], retry: false,
    queryFn: async () => {
      const r = await fetch("/downloads/latest.json");
      const v = r.ok && r.headers.get("content-type")?.includes("json") ? ((await r.json()) as Downloads) : null;
      return Array.isArray(v?.files) ? { ...v, files: v.files.filter((f) => SAFE.test(f.name)) } : null;
    },
  });
  return (
    <div className="grid gap-4">
      <Panel title="Get the OmniQA app">
        <div className="grid justify-items-start gap-3">
          <p className="max-w-prose">With the app, tests run on your own computer: websites, also on localhost, and the apps you drag in. Your own Claude Code can work with OmniQA after one click.</p>
          {q.isPending ? <Loading rows={1} /> : q.data?.files.length ? <><div className="flex flex-wrap gap-2">{q.data.files.map((f) => <a key={f.name} href={`/downloads/${f.name}`} download className="inline-flex min-h-8 items-center rounded-md border border-control px-3 no-underline hover:bg-raised">{f.label}</a>)}</div><p className="text-muted">Version {q.data.version}</p></>
            : <Note>This OmniQA offers no download yet. Ask the person who runs it.</Note>}
        </div>
      </Panel>
      <Panel title="Your computer will warn you once">
        <ul className="grid max-w-prose list-disc gap-2 pl-5">
          <li>The app is not signed with a paid certificate, so Mac and Windows do not know who made it. Only open it when you downloaded it from this page.</li>
          <li><strong>Mac:</strong> drag OmniQA to Applications and open it. When macOS stops it, open System Settings, then Privacy &amp; Security, and choose Open Anyway.</li>
          <li><strong>Windows:</strong> open the installer. When SmartScreen appears, choose More info, then Run anyway.</li>
        </ul>
      </Panel>
    </div>
  );
}

function Connected({ door, state }: { door: DesktopBridge; state: DesktopState }) {
  const agents = useList<Agent>(ep.agents, { limit: 200 }, { every: 10_000 });
  const me = agents.items.find((a) => a.id === state.agentId && !a.revoked_at);
  const paired = state.agentId !== null && (agents.isPending || me !== undefined);
  return (
    <div className="grid gap-4 xl:grid-cols-2">
      <Tester door={door} state={state} paired={paired} online={me?.online ?? false} />
      <Claude door={door} state={state} />
      {paired && <><Folders door={door} state={state} /><Control door={door} state={state} /></>}
    </div>
  );
}

/** Something that goes through the app. Its errors are written for people. */
function useDoor() {
  const toast = useToast();
  const client = useQueryClient();
  const [busy, setBusy] = useState(false);
  const run = async (act: () => Promise<unknown>) => {
    setBusy(true);
    try {
      await act();
      void refresh(client);
    } catch (e) {
      toast((e as Error).message, "bad");
    }
    setBusy(false);
  };
  return { busy, run };
}

const states: Record<DesktopState["agent"]["state"], [string, string]> = {
  off: ["not_connected", "Not running"], starting: ["running", "Starting"], running: ["ready", "Ready for tests"], failed: ["failed", "Stopped"], refused: ["blocked", "Removed in OmniQA"],
};
function Tester({ door, state, paired, online }: { door: DesktopBridge; state: DesktopState; paired: boolean; online: boolean }) {
  const can = useCan()("integrations:manage");
  const { busy, run } = useDoor();
  const [log, setLog] = useState<string | null>(null);
  const [value, label] = states[state.agent.state];
  const remove = async () => {
    // Someone may have removed it already. Then only this side is left.
    await request("DELETE", ep.agent(state.agentId!)).catch((e) => { if ((e as ApiError).status !== 404) throw e; });
    await door.unpair();
  };
  return (
    <Panel title="Tests on this computer">
      {!paired ? (!can ? <p>Someone who may manage integrations has to connect this computer.</p> : (
        <form className="grid gap-4" onSubmit={(e) => { e.preventDefault(); const name = String(new FormData(e.currentTarget).get("name")).trim(); void run(() => pair(door, name)); }}>
          <p>Connect it to run tests here, in a browser of their own. Your own browser and its sign-ins stay untouched. The first time, about 200 MB are downloaded.</p>
          <TextField label="Name of this computer" name="name" required maxLength={120} defaultValue={state.computer} />
          <div><Button type="submit" look="primary" busy={busy}>Connect this computer</Button></div>
        </form>)) : (
        <div className="grid gap-4">
          <Facts items={[["Tester", <Status value={value} label={state.agent.state === "running" && !online ? "Connecting" : label} />], ["Browser", state.browser.state === "ready" ? "Ready" : state.browser.state === "failed" ? "Download failed" : state.browser.state === "downloading" ? <span role="status">Downloading, {state.browser.percent}%</span> : "Not there yet"], ["App", `Version ${state.version}`]]} />
          {(state.agent.detail || state.browser.detail) && <Note>{state.agent.detail || state.browser.detail}</Note>}
          <div className="flex flex-wrap gap-2">
            {(state.browser.state === "failed" || state.agent.state === "failed" || state.agent.state === "off") && <Button look="primary" busy={busy} onClick={() => void run(door.retry)}>Try again</Button>}
            <Button onClick={() => void run(async () => setLog(log === null ? await door.log() : null))}>{log === null ? "Show its log" : "Hide its log"}</Button>
            {can && <Confirm look="quiet" label="Disconnect" title="Disconnect this computer?" text="Tests that need this computer stop working. Shared folders and permissions are forgotten." confirm="Disconnect" onConfirm={() => void run(remove)} />}
          </div>
          {log !== null && <Pre label="Log of the tester">{log || "Nothing yet."}</Pre>}
        </div>)}
    </Panel>
  );
}

function Claude({ door, state }: { door: DesktopBridge; state: DesktopState }) {
  const can = useCan();
  const { org } = useSession();
  const { busy, run } = useDoor();
  const [found, setFound] = useState<boolean | null>(null);
  const look = () => { setFound(null); door.findClaude().then(setFound, () => setFound(false)); };
  useEffect(look, [door]);
  const scopes = CLAUDE_MAY.filter((s) => org.permissions.includes(s));
  const connect = async () => {
    const key = await request<{ id: string; token: string }>("POST", ep.apiKeys, { name: `Claude Code on ${state.computer}`.slice(0, 80), scopes, expires_in_days: 365 });
    let done: DesktopState | null = null;
    try {
      done = await door.connectClaude({ key: key.token, keyId: key.id });
    } finally {
      if (!done) await request("DELETE", ep.apiKey(key.id)); // nobody uses it
    }
  };
  const disconnect = async () => {
    const id = state.claude.keyId;
    await door.disconnectClaude();
    if (id) await request("DELETE", ep.apiKey(id)).catch((e) => { if ((e as ApiError).status !== 404) throw e; });
  };
  return (
    <Panel title="Your Claude Code">
      <div className="grid gap-4">
        {state.claude.connected ? <>
          <Status value="ready" label="Connected" />
          <p>Open Claude Code anywhere on this computer and tell it what to do, for example <em>“Use OmniQA to test the checkout of my shop”</em>. Or use the Ask Claude button of a project.</p>
          <div><Confirm look="quiet" label="Disconnect" title="Disconnect Claude Code?" text="Its key stops working right away. Your projects and results stay." confirm="Disconnect" busy={busy} onConfirm={() => void run(disconnect)} /></div>
        </> : found === null ? <Loading rows={1} /> : !found ? <Empty title="Claude Code was not found" action={<Button onClick={look}>Look again</Button>}>Install it from claude.com/claude-code and sign in there with your own account. Then come back.</Empty>
          : !can("apikeys:manage") ? <p>Someone who may manage API keys has to allow this for your role.</p> : <>
            <p>Claude Code thinks: it reads your app through OmniQA, writes tests and explains bugs. OmniQA does the clicking. You use your own Claude account, and OmniQA never sees its sign-in.</p>
            <div><Button look="primary" busy={busy} onClick={() => void run(connect)}>Connect Claude Code</Button></div></>}
      </div>
    </Panel>
  );
}

function Folders({ door, state }: { door: DesktopBridge; state: DesktopState }) {
  const { busy, run } = useDoor();
  return (
    <Panel title="Source code" actions={<Button busy={busy} onClick={() => void run(door.chooseFolder)}>Share a folder</Button>}>
      {!state.folders.length ? <Empty title="No folders shared">With the code of your app, OmniQA can point to the file and line of a bug.</Empty> : <ul className="grid gap-2">{state.folders.map((f) => (
        <li key={f} className="flex items-center justify-between gap-3"><Code>{f}</Code><Button look="quiet" busy={busy} aria-label={`Stop sharing ${f}`} onClick={() => void run(() => door.removeFolder(f))}>Stop sharing</Button></li>))}</ul>}
    </Panel>
  );
}

function Control({ door, state }: { door: DesktopBridge; state: DesktopState }) {
  const { busy, run } = useDoor();
  const row = (what: "desktop" | "mobile", title: string, text: ReactNode) => (
    <li className="flex items-start justify-between gap-3"><div><p className="font-medium">{title}</p><p className="text-muted">{text}</p></div>
      <Button busy={busy} aria-label={`${state[what] ? "Stop" : "Allow"}: ${title}`} onClick={() => void run(() => door.allow(what, !state[what]))}>{state[what] ? "Stop" : "Allow"}</Button></li>
  );
  const phones = [state.android && "Android", state.ios && "iPhone simulators"].filter(Boolean).join(" and ");
  return (
    <Panel title="Other apps">
      <ul className="grid gap-4">
        {row("desktop", "Apps on this computer", <>Tests move the pointer and type, only in the apps that you add. Move the mouse to stop one.{state.platform === "darwin" && " macOS also asks you to allow Accessibility and Screen Recording."}</>)}
        {row("mobile", "Phones and simulators", phones ? `Found: ${phones}. Use a test device: tests install and remove your app.` : "Needs Android Studio, or Xcode on a Mac.")}
      </ul>
    </Panel>
  );
}
