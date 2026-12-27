import { useMemo } from "react";
import { type DiffFile, parseDiff } from "../lib/diff";
import { num, plural } from "../lib/format";
import { Code, Tag } from "./ui";

export function DiffView({ patch }: { patch: string }) {
  const files = useMemo(() => parseDiff(patch), [patch]);
  if (!files.length) return <p className="p-4 text-muted">This proposal has no code changes yet.</p>;
  return (
    <div className="grid gap-4 p-4">
      <p>{plural(files.length, "file")} changed, {num(files.reduce((n, f) => n + f.added, 0))} added and {num(files.reduce((n, f) => n + f.removed, 0))} removed lines</p>
      {files.map((f) => <File key={f.path} file={f} />)}
    </div>
  );
}
function File({ file }: { file: DiffFile }) {
  return (
    <details open className="min-w-0 rounded-md border border-line">
      <summary className="cursor-pointer bg-raised px-3 py-2"><Code>{file.path}</Code> {file.status !== "modified" && <Tag>{file.status === "added" ? "New file" : "Deleted"}</Tag>} <span className="text-good">+{file.added}</span> <span className="text-bad">−{file.removed}</span></summary>
      <div className="overflow-x-auto" tabIndex={0} role="region" aria-label={`Changes in ${file.path}`}>
        <table className="w-full border-collapse font-mono text-xs">
          <thead className="sr-only"><tr><th>Old line</th><th>New line</th><th>Change</th><th>Code</th></tr></thead>
          {file.hunks.map((h, i) => (
            <tbody key={i}>
              <tr><td colSpan={4} className="bg-raised px-3 py-1 text-muted">{h.header}</td></tr>
              {h.lines.map((l, j) => (
                <tr key={j} className={l.kind === "add" ? "bg-(--add)" : l.kind === "del" ? "bg-(--del)" : ""}>
                  <td className="w-10 px-2 text-right text-muted select-none">{l.old}</td><td className="w-10 px-2 text-right text-muted select-none">{l.new}</td>
                  <td className="w-4 text-center select-none"><span aria-hidden="true">{l.kind === "add" ? "+" : l.kind === "del" ? "−" : ""}</span><span className="sr-only">{l.kind === "add" ? "added" : l.kind === "del" ? "removed" : ""}</span></td>
                  <td className="pr-3 whitespace-pre">{l.text}</td>
                </tr>))}
            </tbody>))}
        </table>
      </div>
    </details>
  );
}
