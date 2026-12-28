import { useState } from "react";
import { ep } from "../api/endpoints";
import { useAction, useList } from "../api/hooks";
import type { Issue, Tracker } from "../api/types";
import { outside } from "../lib/leave";
import { useTrackerProjects } from "../pages/integrations";
import { Button, Confirm, Dialog, Empty, FormError, Load, Panel, SelectField, Status, TextField, TextLink, Time } from "./ui";

const states: Record<Issue["remote_state"], string> = { open: "observed", done: "completed", declined: "rejected" };

/** The issues in Jira or Linear that belong to a finding. */
export function Issues({ findingId, write }: { findingId: string; write: boolean }) {
  const q = useList<Issue>(ep.findingIssues(findingId));
  const trackers = useList<Tracker>(ep.trackers);
  const [adding, setAdding] = useState(false);
  const act = useAction();
  const sync = useAction({ done: "Compared with the tracker" });
  const name = (id: string) => trackers.items.find((t) => t.id === id)?.name ?? "Tracker";
  const free = trackers.items.filter((t) => !q.items.some((i) => i.integration_id === t.id));
  return (
    <Panel title="Issues" actions={write && free.length > 0 && q.isSuccess && <Button onClick={() => setAdding(true)}>Add issue</Button>}>
      <Load q={{ ...q, data: q.isSuccess ? q.items : undefined }} rows={2}>{(items) => items.length ? <ul className="grid gap-4">{items.map((i) => {
        const url = outside(i.url);
        return (
          <li key={i.id} className="grid gap-1">
            <p className="flex flex-wrap items-center gap-x-3">{url ? <a className="text-accent underline underline-offset-2" href={url} target="_blank" rel="noreferrer">{i.key}</a> : i.key}<Status value={states[i.remote_state]} label={i.remote_status || i.remote_state} /></p>
            <p className="text-muted">{name(i.integration_id)}, compared <Time value={i.synced_at} /></p>{i.last_error && <p className="text-bad">{i.last_error}</p>}
            {write && <div className="flex gap-1"><Button look="quiet" busy={sync.isPending} onClick={() => sync.mutate({ path: ep.issueSync(i.id) })}>Compare now</Button><Confirm look="quiet" label="Remove link" title={`Remove the link to ${i.key}?`} text="The issue stays in the tracker. OmniQA no longer follows its status." confirm="Remove link" onConfirm={() => act.mutate({ method: "DELETE", path: ep.issue(i.id) })} /></div>}
          </li>);
      })}</ul> : trackers.isSuccess && !trackers.items.length ? <p className="text-muted">Connect Jira or Linear under <TextLink to="/settings/integrations">Integrations</TextLink> to turn findings into issues.</p> : <Empty title="No issue yet" />}</Load>
      <Dialog title="Add issue" open={adding} onClose={() => setAdding(false)}><AddIssue findingId={findingId} trackers={free} done={() => setAdding(false)} /></Dialog>
    </Panel>
  );
}

function AddIssue({ findingId, trackers, done }: { findingId: string; trackers: Tracker[]; done: () => void }) {
  const [chosen, setChosen] = useState("");
  const [link, setLink] = useState(false);
  const a = useAction<Issue>({ quiet: true, done: "Issue added", onSuccess: done });
  const t = trackers.find((x) => x.id === chosen) ?? trackers[0];
  const projects = useTrackerProjects(t && !link ? t.id : null);
  if (!t) return null;
  return (
    <form className="grid gap-4" onSubmit={(e) => { e.preventDefault(); const f = new FormData(e.currentTarget); a.mutate({ path: ep.findingIssues(findingId), body: { tracker_id: t.id, ...(link ? { key: String(f.get("key")).trim() } : { project: f.get("project") || null }) } }); }}>
      {trackers.length > 1 && <SelectField label="Tracker" value={t.id} onChange={(e) => setChosen(e.target.value)}>{trackers.map((x) => <option key={x.id} value={x.id}>{x.name}</option>)}</SelectField>}
      <SelectField label="What to do" value={link ? "link" : "new"} onChange={(e) => setLink(e.target.value === "link")}><option value="new">Create a new issue</option><option value="link">Link an issue that exists</option></SelectField>
      {link ? <TextField label="Issue key" name="key" required maxLength={80} placeholder="SHOP-123" /> : <>
        <p>The issue gets the finding’s title, description, steps and address, and a link back here. Everyone who can open the project in {t.name} can read it. Screenshots are not copied.</p>
        <Load q={{ ...projects, data: projects.isSuccess ? projects.items : undefined }} rows={1}>{(all) => <SelectField key={t.id} label="Project" name="project" required defaultValue={t.default_project ?? ""}><option value="">Choose…</option>{all.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}</SelectField>}</Load></>}
      <FormError error={a.error} /><Button type="submit" look="primary" busy={a.isPending}>{link ? "Link issue" : "Create issue"}</Button>
    </form>
  );
}
