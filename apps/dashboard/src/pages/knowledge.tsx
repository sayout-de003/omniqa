import { type FormEvent, useState } from "react";
import { ep } from "../api/endpoints";
import { useAction, useCan, useList } from "../api/hooks";
import type { Annotation, BusinessRule, Question } from "../api/types";
import { AiTag, Button, Check, Code, ConfidenceTag, Confirm, Dialog, Empty, FormError, ListTable, More, PageHeader, Panel, SelectField, Status, Tag, TextArea, TextField } from "../components/ui";
import { words } from "../lib/format";
import { useProjectId } from "./project";

const origins: Record<string, string> = { user_specified: "Decided by a person", source_derived: "Read in the code", observed: "Seen in the application", inferred: "Assumed", unverified: "Not checked" };

/** What the project's people know and OmniQA cannot see. Answers here steer every later test. */
export function Knowledge() {
  const id = useProjectId();
  const can = useCan();
  const [status, setStatus] = useState("proposed");
  const [q, setQ] = useState("");
  const [answering, setAnswering] = useState<Question | null>(null);
  const [adding, setAdding] = useState<"rule" | "note" | null>(null);
  const open = useList<Question>(ep.questions(id), { status: "open" }, { every: 20_000 });
  const answered = useList<Question>(ep.questions(id), { status: "answered" });
  const rules = useList<BusinessRule>(ep.rules(id), { status: status === "all" ? "" : status, q });
  const notes = useList<Annotation>(ep.annotations(id));
  const act = useAction();
  const decide = can("scenarios:approve"), write = can("scenarios:write");
  return (
    <>
      <PageHeader title="Rules and questions" meta="What must always hold in this application. Tests use it, and your Claude reads it before it starts."
        actions={write && <><Button onClick={() => setAdding("note")}>Add a note</Button><Button look="primary" onClick={() => setAdding("rule")}>Add a rule</Button></>} />
      <div className="grid gap-4">
        <Panel title="Questions for you" flush>
          <ListTable q={open} label="Questions for you" empty={<Empty title="No open questions">When a tester cannot know what is right, it asks here. Each question is asked once.</Empty>} columns={[
            { head: "Question", wide: true, cell: (x) => <><p className="font-medium">{x.text}</p>{x.why && <p className="text-muted">{x.why}</p>}</> },
            { head: "Actions", cell: (x) => decide && <div className="flex gap-1"><Button onClick={() => setAnswering(x)}>Answer</Button><Button look="quiet" onClick={() => act.mutate({ path: ep.questionAction(x.id, "skip") })}>Skip</Button></div> },
          ]} />
        </Panel>
        <Panel title="Rules" flush>
          <div className="grid gap-3 border-b border-line p-4 sm:grid-cols-2">
            <SelectField label="Show" value={status} onChange={(e) => setStatus(e.target.value)}><option value="proposed">Waiting for a decision</option><option value="confirmed">Confirmed</option><option value="rejected">Rejected</option><option value="outdated">Outdated</option><option value="all">All</option></SelectField>
            <TextField label="Search rules" type="search" value={q} onChange={(e) => setQ(e.target.value)} />
          </div>
          <ListTable q={rules} label="Rules" empty={<Empty title="No rules">Rules come from the code, from the running application, from Claude and from you.</Empty>} columns={[
            { head: "Rule", wide: true, cell: (r) => <><p>{r.statement}</p><Basis r={r} />{r.conflicts.length > 0 && <p className="text-bad">Another rule contradicts this one.</p>}</> },
            { head: "From", cell: (r) => <>{origins[r.provenance] ?? words(r.provenance)} {r.source_refs.some((x) => x.kind === "agent") && r.provenance === "inferred" && <AiTag />}</> },
            { head: "Last test", cell: (r) => <Status value={r.last_result} /> },
            { head: "State", cell: (r) => <Status value={r.status} /> },
            { head: "Actions", cell: (r) => decide && <div className="flex gap-1">
              {r.status !== "confirmed" && <Button onClick={() => act.mutate({ path: ep.ruleAction(id, r.id, "confirm") })}>Confirm</Button>}
              {r.status !== "rejected" && <Button look="quiet" onClick={() => act.mutate({ path: ep.ruleAction(id, r.id, "reject") })}>Reject</Button>}</div> },
          ]} />
        </Panel>
        <Panel title="Notes" flush>
          <ListTable q={notes} label="Notes" empty={<Empty title="No notes">Say what is intended or risky. Claude also leaves notes for its next test.</Empty>} columns={[
            { head: "Note", wide: true, cell: (n) => <p className="whitespace-pre-line">{n.text}</p> },
            { head: "Kind", cell: (n) => <Tag>{words(n.kind)}</Tag> },
            { head: "Actions", cell: (n) => can(n.finding_id ? "findings:write" : "scenarios:write") && <Confirm look="quiet" label="Delete" title="Delete this note?" text="Later tests no longer know it." confirm="Delete note" onConfirm={() => act.mutate({ method: "DELETE", path: ep.annotation(id, n.id) })} /> },
          ]} />
        </Panel>
        {answered.items.length > 0 && <Panel title="Answered questions">
          <dl className="grid gap-3">{answered.items.map((x) => <div key={x.id}><dt className="font-medium">{x.text}</dt><dd className="whitespace-pre-line">{x.answer} {decide && <Button look="quiet" aria-label={`Change the answer to: ${x.text}`} onClick={() => setAnswering(x)}>Change</Button>}</dd></div>)}</dl><More q={answered} />
        </Panel>}
      </div>
      <Dialog title="Answer a question" open={answering !== null} onClose={() => setAnswering(null)}>{answering && <Answer q={answering} done={() => setAnswering(null)} />}</Dialog>
      <Dialog title={adding === "rule" ? "Add a rule" : "Add a note"} open={adding !== null} onClose={() => setAdding(null)}>{adding && <Add kind={adding} projectId={id} done={() => setAdding(null)} />}</Dialog>
    </>
  );
}

function Basis({ r }: { r: BusinessRule }) {
  const x = r.source_refs[0];
  if (!x || (!x.path && !x.basis)) return null;
  return <p className="text-muted">{x.path && <Code>{x.path}{x.line_start ? `:${x.line_start}` : ""}</Code>} {x.basis} {r.status === "proposed" && r.provenance === "inferred" && <span className="inline-flex gap-1.5">Confidence: <ConfidenceTag value={r.confidence} /></span>}</p>;
}

function Answer({ q, done }: { q: Question; done: () => void }) {
  const a = useAction({ quiet: true, done: "Answer saved", onSuccess: done });
  const [text, setText] = useState(q.answer);
  const [asRule, setAsRule] = useState(false);
  const submit = (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    a.mutate({ path: ep.questionAction(q.id, "answer"), body: { answer: text, rule: asRule ? new FormData(e.currentTarget).get("rule") : "" } });
  };
  return (
    <form className="grid gap-4" onSubmit={submit}>
      <p className="font-medium">{q.text}</p>
      {q.options.length > 0 && <div className="flex flex-wrap gap-2">{q.options.map((o) => <Button key={o} onClick={() => setText(o)}>{o}</Button>)}</div>}
      <TextArea label="Your answer" required maxLength={4000} value={text} onChange={(e) => setText(e.target.value)} />
      <Check label="Also save it as a rule" hint="Tests then treat a violation as a real defect." checked={asRule} onChange={(e) => setAsRule(e.target.checked)} />
      {asRule && <TextArea label="The rule in one sentence" name="rule" required maxLength={2000} placeholder="An order is never free." />}
      <FormError error={a.error} />
      <div><Button type="submit" look="primary" busy={a.isPending}>Save answer</Button></div>
    </form>
  );
}

function Add({ kind, projectId, done }: { kind: "rule" | "note"; projectId: string; done: () => void }) {
  const a = useAction({ quiet: true, done: "Saved", onSuccess: done });
  const submit = (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    const f = new FormData(e.currentTarget);
    a.mutate(kind === "rule" ? { path: ep.rules(projectId), body: { definition: { type: "statement" }, statement: f.get("text") } }
      : { path: ep.annotations(projectId), body: { kind: f.get("kind"), text: f.get("text") } });
  };
  return (
    <form className="grid gap-4" onSubmit={submit}>
      {kind === "note" && <SelectField label="Kind" name="kind"><option value="intended">This is intended</option><option value="risk">This is risky</option><option value="note">Something else</option></SelectField>}
      <TextArea label={kind === "rule" ? "What must always hold, in one sentence" : "Note"} name="text" required maxLength={2000} hint="No passwords. Your Claude reads this." />
      <FormError error={a.error} />
      <div><Button type="submit" look="primary" busy={a.isPending}>Save</Button></div>
    </form>
  );
}
