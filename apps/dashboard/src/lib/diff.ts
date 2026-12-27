export type DiffLine = { kind: "add" | "del" | "ctx"; text: string; old: number | null; new: number | null };
export type DiffFile = { path: string; status: "added" | "deleted" | "modified"; added: number; removed: number; hunks: { header: string; lines: DiffLine[] }[] };

/** Parses a unified diff. Hunk line counts decide where a hunk ends, so content like "--- x" is safe. */
export function parseDiff(patch: string): DiffFile[] {
  const files: DiffFile[] = [];
  const rows = patch.split("\n");
  const name = (s: string) => s.replace(/\t.*$/, "").replace(/^"|"$/g, "").replace(/^[ab]\//, "");
  let i = 0;
  while (i < rows.length) {
    if (!(rows[i].startsWith("--- ") && rows[i + 1]?.startsWith("+++ "))) { i++; continue; }
    const from = rows[i].slice(4), to = rows[i + 1].slice(4);
    const file: DiffFile = {
      path: to.startsWith("/dev/null") ? name(from) : name(to),
      status: from.startsWith("/dev/null") ? "added" : to.startsWith("/dev/null") ? "deleted" : "modified",
      added: 0, removed: 0, hunks: [],
    };
    files.push(file);
    i += 2;
    let m: RegExpMatchArray | null;
    while (i < rows.length && (m = rows[i].match(/^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@/))) {
      let o = +m[1], n = +m[3], oldLeft = m[2] ? +m[2] : 1, newLeft = m[4] ? +m[4] : 1;
      const hunk = { header: rows[i], lines: [] as DiffLine[] };
      i++;
      while (i < rows.length && (oldLeft > 0 || newLeft > 0)) {
        const mark = rows[i][0], text = rows[i].slice(1);
        if (mark === "+") { hunk.lines.push({ kind: "add", text, old: null, new: n++ }); newLeft--; file.added++; }
        else if (mark === "-") { hunk.lines.push({ kind: "del", text, old: o++, new: null }); oldLeft--; file.removed++; }
        else if (mark !== "\\") { hunk.lines.push({ kind: "ctx", text, old: o++, new: n++ }); oldLeft--; newLeft--; }
        i++;
      }
      if (rows[i]?.startsWith("\\")) i++;
      file.hunks.push(hunk);
    }
  }
  return files;
}
