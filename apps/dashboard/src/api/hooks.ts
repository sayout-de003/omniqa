import { type QueryClient, useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { createContext, useContext, useEffect, useState } from "react";
import { useToast } from "../components/toast";
import { ApiError, currentOrg, type Params, request, send } from "./client";
import { ep } from "./endpoints";
import type { Me, OrgAccess, Page } from "./types";

// The organization is part of every key: switching must never show another tenant's cached data.
const key = (path: string, params?: Params) => [currentOrg(), path, params ?? {}] as const;

export function useGet<T>(path: string | null, params?: Params, opts: { every?: number | false } = {}) {
  return useQuery<T, ApiError>({
    queryKey: key(path ?? "", params),
    queryFn: ({ signal }) => send(path!, { signal }, params).then((r) => r.json()),
    enabled: path !== null,
    refetchInterval: opts.every ?? false,
  });
}

export function useList<T>(path: string | null, params?: Params, opts: { every?: number | false } = {}) {
  const q = useInfiniteQuery<Page<T>, ApiError, { pages: Page<T>[] }, readonly unknown[], string | null>({
    queryKey: [...key(path ?? "", params), "list"],
    queryFn: ({ pageParam, signal }) => send(path!, { signal }, { ...params, cursor: pageParam }).then((r) => r.json()),
    initialPageParam: null,
    getNextPageParam: (last) => last.next_cursor,
    enabled: path !== null,
    refetchInterval: opts.every ?? false,
  });
  return { ...q, items: q.data?.pages.flatMap((p) => p.items) ?? [] };
}

/** Refetches what is on screen, except evidence files: they never change. */
export const refresh = (client: QueryClient) => client.invalidateQueries({ predicate: (q) => q.queryKey.at(-1) !== "blob" });

/** Lets a plain-array endpoint fill a ListTable. */
export const asList = <T,>(q: { data: T[] | undefined; error: ApiError | null; isPending: boolean; refetch: () => unknown }) => ({
  items: q.data ?? [], error: q.error, isPending: q.isPending, refetch: q.refetch, hasNextPage: false, isFetchingNextPage: false, fetchNextPage: () => undefined,
});

type Call = { method?: "POST" | "PATCH" | "PUT" | "DELETE"; path: string; body?: unknown; headers?: Record<string, string> };

type Outcome<T> = { done?: string; quiet?: boolean; onSuccess?: (v: T) => void };

/** Something a person starts. Refreshes everything on screen afterwards, and reports failure in a toast unless `quiet`. */
export function useTask<V, T>(run: (v: V) => Promise<T>, opts: Outcome<T> = {}) {
  const client = useQueryClient();
  const toast = useToast();
  return useMutation<T, ApiError, V>({
    mutationFn: run,
    gcTime: 0, // passwords go in and one-time secrets come out: neither stays in the cache
    onSuccess: (v) => {
      void refresh(client);
      if (opts.done) toast(opts.done);
      opts.onSuccess?.(v);
    },
    onError: (e) => { if (!opts.quiet) toast(e.message, "bad"); },
  });
}
/** One write to the API. */
export const useAction = <T = unknown,>(opts: Outcome<T> = {}) =>
  useTask<Call, T>((c) => request<T>(c.method ?? "POST", c.path, c.body, undefined, c.headers), opts);

export const SessionContext = createContext<{ me: Me; org: OrgAccess } | null>(null);
export function useSession() {
  const s = useContext(SessionContext);
  if (!s) throw new Error("useSession outside a signed-in page");
  return s;
}
/** Hides what the server would refuse. The server still decides. */
export function useCan() {
  const { org } = useSession();
  return (permission: string) => org.permissions.includes(permission);
}

/** For what only someone with every permission may do, such as deciding how people sign in. */
export function useCanEverything() {
  const can = useCan();
  const all = useGet<Record<string, string>>(ep.permissions);
  return all.data && Object.keys(all.data).every(can); // undefined until it is known
}

/** Loads bytes with the organization header, which <img src> cannot send. */
export function useBlob(path: string | null) {
  const q = useQuery<Blob, ApiError>({
    queryKey: [...key(path ?? ""), "blob"],
    queryFn: ({ signal }) => send(path!, { signal }).then((r) => r.blob()),
    enabled: path !== null,
    staleTime: Infinity, // evidence is immutable
  });
  const [src, setSrc] = useState<string | null>(null);
  useEffect(() => {
    if (!q.data) return setSrc(null);
    const u = URL.createObjectURL(q.data);
    setSrc(u);
    return () => URL.revokeObjectURL(u);
  }, [q.data]);
  return { ...q, src };
}

export async function download(path: string, filename: string, params?: Params) {
  const blob = await send(path, {}, params).then((r) => r.blob());
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = filename;
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
}
