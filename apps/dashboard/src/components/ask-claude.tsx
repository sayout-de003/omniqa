import { useState } from "react";
import { bridge, useDesktop } from "../lib/desktop";
import { Button, ButtonLink, Check, Dialog, SelectField, TextArea } from "./ui";

/** Opens the person's own Claude Code with a question. Only inside the OmniQA app, because a web page cannot open it. */
export function AskClaude({ question, look }: { question: string; look?: "primary" | "plain" }) {
  const computer = useDesktop();
  const [open, setOpen] = useState(false);
  const [text, setText] = useState(question);
  const [folder, setFolder] = useState("");
  const [seen, setSeen] = useState(false);
  const [problem, setProblem] = useState("");
  const door = bridge();
  if (!door || !computer) return null;
  const ask = async () => {
    setProblem("");
    try {
      if (await door.askClaude(text, folder || undefined)) setOpen(false);
    } catch (e) {
      setProblem((e as Error).message);
    }
  };
  return (
    <>
      <Button look={look} onClick={() => { setText(question); setOpen(true); }}>Ask Claude</Button>
      <Dialog title="Ask your Claude Code" open={open} onClose={() => setOpen(false)}>
        {!computer.claude.connected ? <div className="grid justify-items-start gap-3"><p>Connect your Claude Code to OmniQA first. It takes one click.</p><ButtonLink look="primary" to="/computer">Connect Claude Code</ButtonLink></div> : (
          <form className="grid gap-4" onSubmit={(e) => { e.preventDefault(); void ask(); }}>
            <TextArea label="What should Claude do?" rows={5} required maxLength={3900} value={text} onChange={(e) => setText(e.target.value)} />
            {computer.folders.length > 0 && <SelectField label="Source code" value={folder} onChange={(e) => { setFolder(e.target.value); setSeen(false); }}><option value="">Without source code</option>{computer.folders.map((f) => <option key={f}>{f}</option>)}</SelectField>}
            {folder && <Check required checked={seen} onChange={(e) => setSeen(e.target.checked)} label="Claude may read this code" hint="What it reads goes to Anthropic under your own Claude account." />}
            <p className="text-muted">Claude Code opens in a terminal window. It works through OmniQA, and you see its tests here.</p>
            {problem && <p role="alert" className="text-bad">{problem}</p>}
            <div><Button type="submit" look="primary">Open Claude Code</Button></div>
          </form>)}
      </Dialog>
    </>
  );
}
