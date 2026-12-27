import { useEffect, useState } from "react";
import { ep } from "../api/endpoints";
import { download, useBlob, useGet } from "../api/hooks";
import type { Evidence, EvidenceRef } from "../api/types";
import { bytes, words } from "../lib/format";
import { Button, Code, Dialog, Failed, Load, Loading, Pre, Tag, Time } from "./ui";
import { useToast } from "./toast";

const IMAGES = ["image/png", "image/jpeg", "image/webp"];
const TEXT = ["application/json", "text/plain"];
const TEXT_LIMIT = 200_000;

/** Captured pages are hostile content. Raster images, video and plain text are shown; everything else,
 *  HTML and SVG included, can only be downloaded. */
export function EvidenceBody({ item }: { item: Evidence }) {
  const kind = IMAGES.includes(item.mime_type) ? "image" : item.mime_type === "video/webm" ? "video" : TEXT.includes(item.mime_type) ? "text" : "other";
  const q = useBlob(kind === "other" ? null : ep.evidenceContent(item.id));
  const name = item.label || words(item.type);
  if (kind === "other") return <p className="text-muted">This file type is not shown here, because it may hold active content from the tested site. You can download it.</p>;
  if (q.error) return <Failed error={q.error} retry={() => void q.refetch()} />;
  if (!q.data || !q.src) return <Loading rows={3} />;
  if (kind === "image") return <a href={q.src} target="_blank" rel="noreferrer" aria-label={`Open full size: ${name}`}><img src={q.src} alt={name} className="max-h-[70dvh] max-w-full border border-line" /></a>;
  if (kind === "video") return <video src={q.src} controls className="max-h-[70dvh] max-w-full" aria-label={name} />;
  return <TextBody blob={q.data} json={item.mime_type === "application/json"} label={name} />;
}
function TextBody({ blob, json, label }: { blob: Blob; json: boolean; label: string }) {
  const [text, setText] = useState<string | null>(null);
  useEffect(() => {
    let live = true;
    void blob.slice(0, TEXT_LIMIT).text().then((t) => {
      if (json && blob.size <= TEXT_LIMIT) try { t = JSON.stringify(JSON.parse(t), null, 2); } catch { /* show as stored */ }
      if (live) setText(t);
    });
    return () => { live = false; };
  }, [blob, json]);
  return <><Pre label={label}>{text}</Pre>{blob.size > TEXT_LIMIT && <p className="mt-1 text-muted">Only the start is shown. Download it for the rest.</p>}</>;
}

export function EvidenceView({ id }: { id: string }) {
  const q = useGet<Evidence>(ep.evidence(id));
  return <Load q={q}>{(e) => <EvidenceCard item={e} />}</Load>;
}
function EvidenceCard({ item }: { item: Evidence }) {
  const toast = useToast();
  return (
    <div className="grid gap-3">
      <EvidenceBody item={item} />
      <p className="flex flex-wrap items-center gap-x-3 gap-y-1 text-muted">{bytes(item.size)}<span>Captured <Time value={item.created_at} /></span>{item.redaction_status === "redacted" && <Tag>Redacted copy</Tag>}<span title={item.sha256}>SHA-256 <Code>{item.sha256.slice(0, 12)}…</Code></span></p>
      <div><Button onClick={() => void download(ep.evidenceContent(item.id), `${item.type}-${item.id}`).catch((e: Error) => toast(e.message, "bad"))}>Download</Button></div>
    </div>
  );
}
export function EvidenceList({ items }: { items: (Evidence | EvidenceRef)[] }) {
  const [open, setOpen] = useState<EvidenceRef | null>(null);
  return (
    <>
      <ul className="divide-y divide-line">{items.map((e) => (
        <li key={e.id} className="flex flex-wrap items-center justify-between gap-x-4 gap-y-1 px-4 py-2">
          <button className="min-w-0 text-left text-accent underline underline-offset-2 wrap-anywhere" onClick={() => setOpen(e)}>{e.label || words(e.type)}</button>
          <span className="flex gap-3 text-muted"><span>{words(e.type)}</span>{"size" in e && <span>{bytes(e.size)}</span>}</span>
        </li>))}</ul>
      <Dialog title={open?.label || words(open?.type)} open={open !== null} onClose={() => setOpen(null)}>{open && <EvidenceView id={open.id} />}</Dialog>
    </>
  );
}
