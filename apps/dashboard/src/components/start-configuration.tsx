import { useState } from "react";
import { ep } from "../api/endpoints";
import { useAction, useCan, useGet } from "../api/hooks";
import type { Environment, Repository, StartConfiguration } from "../api/types";
import { lines } from "../lib/format";
import { argv, keyValues, showArgv, showKeyValues } from "../lib/values";
import { Button, Confirm, Code, Facts, FormError, Load, SelectField, TextArea, TextField, Time } from "./ui";

/** How the application starts in the sandbox, so that a fix can be checked against the original failure. */
export function StartConfigurationView({ repo, envs }: { repo: Repository; envs: Environment[] }) {
  const can = useCan();
  const q = useGet<StartConfiguration | null>(ep.startConfiguration(repo.id));
  const [problem, setProblem] = useState("");
  const save = useAction({ quiet: true, done: "Saved" });
  const remove = useAction({ done: "Removed" });
  const manage = can("integrations:manage");
  return (
    <div className="grid gap-4">
      <p>With this, OmniQA can start your application in a closed sandbox and repeat the original failure, without a proposed fix and with it. There is no network and no database server there, and the project’s dependencies are installed already.</p>
      <Load q={q}>{(c) => !manage ? (c ? <Facts items={[["Start", <Code>{showArgv(c.start_command)}</Code>], ["Port", String(c.port)], ["Saved", <Time value={c.updated_at} />]]} /> : <p>Nothing is set up yet.</p>) : (
        <form key={c?.updated_at ?? "new"} className="grid gap-4" onSubmit={(e) => {
          e.preventDefault();
          const f = new FormData(e.currentTarget), text = (k: string) => String(f.get(k) ?? "");
          try {
            const body = { start_command: argv(text("start")), port: Number(text("port")), ready_path: text("ready") || "/", setup_commands: lines(text("setup")).map(argv), test_command: argv(text("test")), environment: keyValues(text("environment")), accounts_environment_id: text("accounts") || null };
            setProblem("");
            save.mutate({ method: "PUT", path: ep.startConfiguration(repo.id), body });
          } catch (x) { setProblem((x as Error).message); }
        }}>
          <TextField label="Start command" name="start" required defaultValue={c ? showArgv(c.start_command) : ""} placeholder="node server.js" hint="One program with its arguments. No shell runs it, so &&, pipes and $VARIABLES do not work." error={save.error?.fields.start_command} />
          <div className="grid gap-4 sm:grid-cols-2"><TextField label="Port" name="port" type="number" required min={1024} max={65535} defaultValue={c?.port ?? 3000} /><TextField label="Path that answers when it has started" name="ready" pattern="/[^\s\\]*" title="A path that starts with a slash" maxLength={500} defaultValue={c?.ready_path ?? "/"} /></div>
          <TextArea label="Commands before the start (optional)" name="setup" mono defaultValue={c?.setup_commands.map(showArgv).join("\n")} placeholder={"npm run build\nnpm run migrate"} hint="One per line, such as a build or a migration." />
          <TextField label="Test command (optional)" name="test" defaultValue={c ? showArgv(c.test_command) : ""} hint="Empty: OmniQA detects it." />
          <TextArea label="Environment variables (optional)" name="environment" mono defaultValue={c ? showKeyValues(c.environment) : ""} placeholder="DATABASE_URL=sqlite:///test.db" hint="One NAME=value per line. Made-up values only, never a real key or password." />
          {can("credentials:manage") ? <SelectField label="Test accounts that exist in the application’s own test data" name="accounts" defaultValue={c?.accounts_environment_id ?? ""} hint="Your application’s code in the sandbox gets to see them."><option value="">None</option>{envs.map((e) => <option key={e.id} value={e.id}>From {e.name}</option>)}</SelectField> : <input type="hidden" name="accounts" value={c?.accounts_environment_id ?? ""} />}
          {problem && <p role="alert" className="rounded-md border border-bad px-3 py-2 text-bad">{problem}</p>}
          <FormError error={save.error} />
          <div className="flex gap-2"><Button type="submit" look="primary" busy={save.isPending}>Save</Button>{c && <Confirm look="quiet" label="Remove" title="Remove this configuration?" text="Fixes are then only checked with the project’s own tests." confirm="Remove" onConfirm={() => remove.mutate({ method: "DELETE", path: ep.startConfiguration(repo.id) })} />}</div>
        </form>)}</Load>
    </div>
  );
}
