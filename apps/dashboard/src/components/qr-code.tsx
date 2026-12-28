import { useMemo } from "react";
import { qr } from "../lib/qr";

/** Always dark on white, as scanners expect, in both themes. */
export function QrCode({ text, label }: { text: string; label: string }) {
  const rows = useMemo(() => qr(text), [text]);
  const path = rows.flatMap((row, y) => row.map((on, x) => (on ? `M${x + 4} ${y + 4}h1v1h-1z` : ""))).join("");
  const size = rows.length + 8;
  return (
    <svg viewBox={`0 0 ${size} ${size}`} role="img" aria-label={label} shapeRendering="crispEdges" className="w-52 max-w-full rounded-md">
      <rect width={size} height={size} fill="#fff" /><path d={path} fill="#000" />
    </svg>
  );
}
