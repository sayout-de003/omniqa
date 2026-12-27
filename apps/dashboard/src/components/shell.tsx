import { useQueryClient } from "@tanstack/react-query";
import { type FormEvent, type ReactNode, useEffect, useState } from "react";
import { Link, Navigate, NavLink, Outlet, useLocation, useNavigate, useParams } from "react-router";
import { currentOrg, setCurrentOrg } from "../api/client";
import { ep } from "../api/endpoints";
import { SessionContext, useAction, useGet, useSession } from "../api/hooks";
import type { Me, Organization, Project } from "../api/types";
import { Button, control, Failed, FormError, Loading, TextField } from "./ui";

export const Mark = () => (
  <svg viewBox="0 0 32 32" className="size-6" aria-hidden="true"><rect width="32" height="32" rx="7" className="fill-accent" /><path d="M9 16.5l4.5 4.5L23 11.5" fill="none" className="stroke-on-accent" strokeWidth="3" strokeLinecap="round" strokeLinejoin="round" /></svg>
);

/** Loads the session once and picks the organization. Everything inside may call useSession(). */
export function SignedIn() {
  const q = useGet<Me>(ep.me);
  const location = useLocation();
  if (q.error?.status === 401) {
    const next = location.pathname + location.search;
    return <Navigate to={next === "/" ? "/sign-in" : `/sign-in?next=${encodeURIComponent(next)}`} replace />;
  }
  if (q.error && !q.data) return <main className="mx-auto max-w-lg pt-24"><h1 className="sr-only">OmniQA</h1><Failed error={q.error} retry={() => void q.refetch()} /></main>;
  if (!q.data) return <main className="mx-auto max-w-lg pt-24"><h1 className="sr-only">OmniQA</h1><Loading /></main>;
  const org = q.data.organizations.find((o) => o.id === currentOrg()) ?? q.data.organizations[0];
  if (!org) return <FirstOrganization />;
  if (org.id !== currentOrg()) setCurrentOrg(org.id);
  return <SessionContext value={{ me: q.data, org }}><Outlet /></SessionContext>;
}

function FirstOrganization() {
  const create = useAction<Organization>({ quiet: true, onSuccess: (o) => { setCurrentOrg(o.id); location.assign("/"); } });
  const submit = (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    create.mutate({ path: ep.organizations, body: { name: new FormData(e.currentTarget).get("name") } });
  };
  return (
    <main className="mx-auto max-w-sm p-6 pt-24">
      <h1 className="mb-1 text-xl font-semibold">Name your organization</h1>
      <p className="mb-5 text-muted">Projects, members and results belong to it. You can invite others later.</p>
      <form onSubmit={submit} className="grid gap-4">
        <TextField label="Organization name" name="name" required maxLength={120} autoFocus error={create.error?.fields.name} />
        <FormError error={create.error} />
        <Button type="submit" look="primary" busy={create.isPending}>Create organization</Button>
      </form>
    </main>
  );
}

const orgNav = [
  { to: "/", label: "Overview", end: true }, { to: "/projects", label: "Projects", end: true }, { to: "/settings", label: "Organization" },
];
const projectNav = [
  { to: "", label: "Overview", end: true }, { to: "discovery", label: "Discovery" }, { to: "graph", label: "Architecture" },
  { to: "scenarios", label: "Scenarios" }, { to: "runs", label: "Test runs" }, { to: "findings", label: "Findings" },
  { to: "repairs", label: "Repairs" }, { to: "reports", label: "Reports" }, { to: "connect", label: "Connections" }, { to: "settings", label: "Settings" },
];

function Shell({ children, nav }: { children: ReactNode; nav: ReactNode }) {
  const { me, org } = useSession();
  const [open, setOpen] = useState(false);
  const { pathname } = useLocation();
  const client = useQueryClient();
  const navigate = useNavigate();
  useEffect(() => setOpen(false), [pathname]);
  const signOut = useAction({ onSuccess: () => { client.clear(); setCurrentOrg(null); location.assign("/sign-in"); } });
  return (
    <div className="min-h-dvh md:grid md:grid-cols-[13.5rem_minmax(0,1fr)]">
      <a href="#main" className="sr-only z-50 rounded-md bg-accent px-3 py-2 text-on-accent focus:not-sr-only focus:fixed focus:top-2 focus:left-2">Skip to content</a>
      <div className="border-b border-line bg-panel md:sticky md:top-0 md:flex md:h-dvh md:flex-col md:overflow-y-auto md:border-r md:border-b-0">
        <div className="flex items-center justify-between px-4 py-3">
          <Link to="/" className="flex items-center gap-2 font-semibold no-underline"><Mark />OmniQA</Link>
          <Button className="md:hidden" aria-expanded={open} aria-controls="nav" onClick={() => setOpen(!open)}>Menu</Button>
        </div>
        <div id="nav" className={`${open ? "flex" : "hidden"} grow flex-col gap-4 px-3 pb-4 md:flex`}>
          {me.organizations.length > 1 && (
            <select aria-label="Organization" className={control} value={org.id} onChange={(e) => { setCurrentOrg(e.target.value); client.clear(); navigate("/"); location.reload(); }}>
              {me.organizations.map((o) => <option key={o.id} value={o.id}>{o.name}</option>)}
            </select>
          )}
          {nav}
          <div className="mt-auto grid gap-2 border-t border-line px-1 pt-3">
            <p className="truncate text-muted" title={me.user.email}>{me.user.name || me.user.email}</p>
            <div className="flex flex-wrap gap-1"><ThemeButton /><Button look="quiet" busy={signOut.isPending} onClick={() => signOut.mutate({ path: ep.logout })}>Sign out</Button></div>
          </div>
        </div>
      </div>
      <main id="main" tabIndex={-1} className="mx-auto w-full max-w-[90rem] min-w-0 p-4 outline-none md:p-6">{!me.user.email_verified_at && <Unverified />}{children}</main>
    </div>
  );
}

function Unverified() {
  const send = useAction({ done: "We sent a new link to your email." });
  return <div className="mb-4 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-line bg-panel px-4 py-2"><p>Confirm your email address with the link we sent you.</p><Button look="quiet" busy={send.isPending} onClick={() => send.mutate({ path: ep.resendVerification })}>Send a new link</Button></div>;
}

function ThemeButton() {
  const isDark = () => (document.documentElement.dataset.theme ?? (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light")) === "dark";
  const [dark, setDark] = useState(isDark);
  const flip = () => {
    const t = dark ? "light" : "dark";
    document.documentElement.dataset.theme = t;
    localStorage.setItem("omniqa.theme", t);
    setDark(!dark);
  };
  return <Button look="quiet" onClick={flip}>{dark ? "Light theme" : "Dark theme"}</Button>;
}

const NavList = ({ label, items }: { label: string; items: { to: string; label: string; end?: boolean }[] }) => (
  <nav aria-label={label} className="grid gap-0.5">
    {items.map((i) => <NavLink key={i.label} to={i.to} end={i.end} className={({ isActive }) => `rounded-md px-2.5 py-1.5 no-underline pointer-coarse:py-2.5 ${isActive ? "bg-tint font-medium" : "hover:bg-raised"}`}>{i.label}</NavLink>)}
  </nav>
);

export const OrgLayout = () => <Shell nav={<NavList label="Main" items={orgNav} />}><Outlet /></Shell>;

export function ProjectLayout() {
  const { projectId } = useParams();
  const q = useGet<Project>(ep.project(projectId!));
  const base = `/projects/${projectId}`;
  const nav = (
    <div className="grid gap-2">
      <Link to="/projects" className="px-2.5 text-xs text-accent underline underline-offset-2">All projects</Link>
      <p className="truncate px-2.5 font-semibold" title={q.data?.name}>{q.data?.name ?? "Project"}</p>
      <NavList label="Project" items={projectNav.map((i) => ({ ...i, to: i.to ? `${base}/${i.to}` : base }))} />
    </div>
  );
  return (
    <Shell nav={nav}>
      {q.error && !q.data ? <><h1 className="sr-only">Project</h1><Failed error={q.error} retry={() => void q.refetch()} /></> : <Outlet />}
    </Shell>
  );
}
