import { type FormEvent, type MouseEvent, useCallback, useEffect, useRef, useState } from "react";
import { type ApiError, request, send } from "../api/client";
import { ep } from "../api/endpoints";
import { useCan } from "../api/hooks";
import type { Live } from "../api/types";
import { keyInput, type LiveInput, place, queued } from "../lib/live-input";
import { words } from "../lib/format";
import { useToast } from "./toast";
import { Button, control, Note, Panel, SelectField } from "./ui";

const FAST = 300, SLOW = 1500;
const DOUBLE_CLICK = 220;
const MOST = 50;
const EMPTY: Live = { jobs: [], job_id: null, number: 0, frame: null, held: null };

/** Asks for the newest picture again and again. The server sends one only when it has changed. */
function useLive(runId: string, wanted: string | null) {
  const [live, setLive] = useState<Live>(EMPTY);
  const [problem, setProblem] = useState("");
  useEffect(() => {
    const stop = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    let job: string | null = wanted, number = 0;
    const ask = async () => {
      let next = SLOW;
      try {
        const v = await send(ep.runLive(runId), { signal: stop.signal }, { job_id: job, after: number }).then((r) => r.json() as Promise<Live>);
        if (stop.signal.aborted) return;
        // No picture means that the one on screen is still the newest, unless another test is shown now.
        setLive((old) => ({ ...v, frame: v.frame ?? (v.job_id === old.job_id ? old.frame : null) }));
        setProblem("");
        [job, number] = [v.job_id, v.number];
        if (v.job_id) next = FAST;
      } catch (e) {
        if (stop.signal.aborted) return;
        setProblem((e as ApiError).message);
      }
      timer = setTimeout(() => void ask(), next);
    };
    void ask();
    return () => { stop.abort(); clearTimeout(timer); };
  }, [runId, wanted]);
  return { live, problem, setHeld: useCallback((held: Live["held"]) => setLive((v) => ({ ...v, held })), []) };
}

/** Sends inputs one request after another, so that they arrive in order. */
function useInputs(runId: string, jobId: string | null, failed: (e: ApiError) => void) {
  const waiting = useRef<LiveInput[]>([]);
  const busy = useRef(false);
  const said = useRef(failed);
  said.current = failed;
  return useCallback((input: LiveInput) => {
    waiting.current = queued(waiting.current, input);
    if (busy.current || !jobId) return;
    busy.current = true;
    void (async () => {
      try {
        while (waiting.current.length) {
          const inputs = waiting.current.slice(0, MOST);
          waiting.current = waiting.current.slice(MOST);
          await request("POST", ep.runLiveInput(runId), { job_id: jobId, inputs });
        }
      } catch (e) {
        waiting.current = [];
        said.current(e as ApiError);
      } finally {
        busy.current = false;
      }
    })();
  }, [runId, jobId]);
}

export function LiveView({ runId }: { runId: string }) {
  const can = useCan()("runs:execute");
  const toast = useToast();
  const [wanted, setWanted] = useState<string | null>(null);
  const { live, problem, setHeld } = useLive(runId, wanted);
  const [changing, setChanging] = useState(false);
  const { frame, jobs, job_id: jobId } = live;
  const mine = live.held === "you";
  const put = useInputs(runId, jobId, (e) => toast(e.message, "bad"));
  const change = async (what: "take" | "release") => {
    setChanging(true);
    try {
      await request("POST", what === "take" ? ep.runLiveTake(runId) : ep.runLiveRelease(runId), { job_id: jobId });
      setHeld(what === "take" ? "you" : null);
    } catch (e) {
      toast((e as ApiError).message, "bad");
    }
    setChanging(false);
  };
  return (
    <Panel title="Live" actions={can && frame?.control && (mine ? <Button look="primary" id="live-release" busy={changing} onClick={() => void change("release")}>Give it back</Button>
      : <Button busy={changing} disabled={live.held !== null} onClick={() => void change("take")}>Take over</Button>)}>
      <div className="grid gap-3">
        {jobs.length > 1 && <SelectField className="max-w-72" label="Watch" value={jobId ?? ""} disabled={mine} onChange={(e) => setWanted(e.target.value)}>{jobs.map((j, i) => <option key={j.job_id} value={j.job_id}>{i + 1}. {words(j.operation)}</option>)}</SelectField>}
        {live.held === "someone" && <Note>Somebody else has taken over this test.</Note>}
        {mine && <p className="text-muted">The test waits for you. Click and type in the picture. Shift+Escape gets you out of it.</p>}
        {problem && <p role="status" className="text-muted">{problem}</p>}
        {mine && frame && <AddressBar url={frame.url} put={put} />}
        {frame?.data ? <Picture frame={frame} mine={mine} put={put} />
          : <p className="text-muted">{jobs.length ? "The picture is on its way." : "Nothing to see right now. You see the browser or app here while OmniQA works in it. Work without a screen, such as API tests, has no picture."}</p>}
        {!mine && frame?.url && <p className="truncate font-mono text-xs text-muted" title={frame.url}>{frame.url}</p>}
      </div>
    </Panel>
  );
}

function AddressBar({ url, put }: { url: string; put: (i: LiveInput) => void }) {
  const go = (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    const text = String(new FormData(e.currentTarget).get("address")).trim();
    if (text) put({ kind: "goto", text });
  };
  return (
    <form className="flex flex-wrap gap-2" onSubmit={go}>
      <Button onClick={() => put({ kind: "back" })}>Back</Button><Button onClick={() => put({ kind: "reload" })}>Reload</Button>
      <input key={url} name="address" aria-label="Address" defaultValue={url} maxLength={2000} className={`${control} min-w-40 flex-1 font-mono text-xs`} /><Button type="submit">Go</Button>
    </form>
  );
}

function Picture({ frame, mine, put }: { frame: NonNullable<Live["frame"]>; mine: boolean; put: (i: LiveInput) => void }) {
  const box = useRef<HTMLDivElement>(null);
  const click = useRef<{ input: LiveInput; timer: ReturnType<typeof setTimeout> } | null>(null);
  /** A click waits a moment, because a second one makes it a double click. Anything else sends it first. */
  const settle = useCallback(() => {
    if (!click.current) return;
    clearTimeout(click.current.timer);
    put(click.current.input);
    click.current = null;
  }, [put]);
  const act = useCallback((i: LiveInput) => { settle(); put(i); }, [settle, put]);
  const at = (e: { clientX: number; clientY: number }) => place(e, box.current!.getBoundingClientRect());

  useEffect(() => {
    const el = box.current;
    if (!mine || !el) return;
    el.focus();
    // React listens to the wheel passively, and then the page would scroll as well.
    const wheel = (e: WheelEvent) => {
      e.preventDefault();
      const unit = e.deltaMode === 1 ? 16 : 1;
      act({ kind: "wheel", ...place(e, el.getBoundingClientRect()), dx: e.deltaX * unit, dy: e.deltaY * unit });
    };
    el.addEventListener("wheel", wheel, { passive: false });
    return () => el.removeEventListener("wheel", wheel);
  }, [mine, act]);
  useEffect(() => () => { if (click.current) clearTimeout(click.current.timer); }, []);

  const picture = <img src={`data:${frame.mime_type};base64,${frame.data}`} alt={mine ? "" : "What the test is doing now"} draggable={false} className="block w-full select-none" />;
  if (!mine) return <div className="overflow-hidden rounded-md border border-line">{picture}</div>;
  const press = (e: MouseEvent, button: "left" | "right" | "middle") => {
    e.preventDefault();
    box.current?.focus();
    const same = click.current?.input.button === button ? click.current.input : null;
    if (same) clearTimeout(click.current!.timer);
    else settle();
    const input: LiveInput = { kind: "click", ...at(e), button, count: Math.min(3, (same?.count ?? 0) + 1) };
    click.current = { input, timer: setTimeout(settle, DOUBLE_CLICK) };
  };
  return (
    <div ref={box} role="application" aria-label="The app under test. Clicks and keys go to it. Shift+Escape leaves it." tabIndex={0}
      className="cursor-crosshair overflow-hidden rounded-md border-2 border-accent"
      onClick={(e) => press(e, "left")} onContextMenu={(e) => press(e, "right")} onAuxClick={(e) => { if (e.button === 1) press(e, "middle"); }}
      onMouseMove={(e) => { if (!click.current) put({ kind: "move", ...at(e) }); }}
      onPaste={(e) => { e.preventDefault(); const text = e.clipboardData.getData("text/plain").slice(0, 2000); if (text) act({ kind: "text", text }); }}
      onKeyDown={(e) => {
        if (e.key === "Escape" && e.shiftKey) { e.preventDefault(); return document.getElementById("live-release")?.focus(); }
        const input = e.nativeEvent.isComposing ? null : keyInput(e);
        if (!input) return;
        e.preventDefault();
        act(input);
      }}>{picture}</div>
  );
}
