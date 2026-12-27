import { createContext, type ReactNode, useCallback, useContext, useState } from "react";

type Tone = "good" | "bad";
const Context = createContext<(text: string, tone?: Tone) => void>(() => {});
export const useToast = () => useContext(Context);

export function ToastProvider({ children }: { children: ReactNode }) {
  const [items, setItems] = useState<{ id: number; text: string; tone: Tone }[]>([]);
  const close = (id: number) => setItems((l) => l.filter((x) => x.id !== id));
  const show = useCallback((text: string, tone: Tone = "good") => {
    const id = Date.now() + Math.random();
    setItems((l) => [...l.slice(-2), { id, text, tone }]);
    // Errors stay until dismissed.
    if (tone === "good") setTimeout(() => close(id), 5000);
  }, []);
  return (
    <Context value={show}>
      {children}
      <div aria-live="polite" className="fixed inset-x-4 bottom-4 z-50 flex flex-col items-end gap-2 pointer-events-none">
        {items.map((t) => (
          <div key={t.id} className="pointer-events-auto flex max-w-md items-start gap-3 rounded-md border border-control bg-panel px-3 py-2 shadow-lg">
            <span className={t.tone === "bad" ? "text-bad" : "text-good"} aria-hidden="true">{t.tone === "bad" ? "✕" : "✓"}</span>
            <p className="min-w-0 wrap-anywhere">{t.text}</p>
            <button onClick={() => close(t.id)} className="text-muted underline underline-offset-2">Dismiss</button>
          </div>
        ))}
      </div>
    </Context>
  );
}
