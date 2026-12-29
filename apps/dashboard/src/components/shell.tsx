import { useQueryClient } from "@tanstack/react-query";
import { type FormEvent, type ReactNode, useEffect, useState } from "react";
import { Link, Navigate, NavLink, Outlet, useLocation, useNavigate, useParams } from "react-router";
import { type ApiError, currentOrg, setCurrentOrg } from "../api/client";
import { ep } from "../api/endpoints";
import { SessionContext, useAction, useGet, useSession } from "../api/hooks";
import type { Me, Mfa, OrgAccess, Organization, Project } from "../api/types";
import { ownsAccount, RecoveryCodes, SecondFactors } from "../pages/security";
import { CompanySignIn, ConfirmIdentity, Prove } from "./prove";
import { Button, control, Failed, FormError, Load, Loading, TextField } from "./ui";

export const Mark = () => (
  <svg viewBox="0 0 32 32" className="size-6" aria-hidden="true"><rect width="32" height="32" rx="7" className="fill-accent" /><path d="M9 16.5l4.5 4.5L23 11.5" fill="none" className="stroke-on-accent" strokeWidth="3" strokeLinecap="round" strokeLinejoin="round" /></svg>
);

/** Loads the session once and picks the organization. Everything inside may call useSession(). */
export function SignedIn() {
  const q = useGet<Me>(ep.me);
  const location = useLocation();
  const [refused, setRefused] = useState<ApiError | null>(null);
  const org = q.data && (q.data.organizations.find((o) => o.id === currentOrg()) ?? q.data.organizations[0]);
  if (q.error?.status === 401 || refused?.code === "session_expired") {
    const next = location.pathname + location.search;
    return <Navigate to={next === "/" ? "/sign-in" : `/sign-in?next=${encodeURIComponent(next)}`} replace />;
  }
  if (q.error && !q.data) return <main className="mx-auto max-w-lg pt-24"><h1 className="sr-only">OmniQA</h1><Failed error={q.error} retry={() => void q.refetch()} /></main>;
  if (!q.data) return <main className="mx-auto max-w-lg pt-24"><h1 className="sr-only">OmniQA</h1><Loading /></main>;
  if (org && org.id !== currentOrg()) setCurrentOrg(org.id);
  // The session itself says what it lacks. Only the network and an ended session are news from the call.
  const onRefused = (e: ApiError) => { if (e.code === "ip_not_allowed" || e.code === "session_expired") setRefused(e); else void q.refetch(); };
  const problem = org && (refused ? refused.code : org.access);
  return (
    <RecoveryCodes>
      {!org ? <FirstOrganization /> : problem !== "ok" ? <NoEntry me={q.data} org={org} problem={problem!} retry={() => { setRefused(null); void q.refetch(); }} />
        : <SessionContext value={{ me: q.data, org }}><Outlet /></SessionContext>}
      <ConfirmIdentity org={org} method={q.data.session.method} onRefused={onRefused} />
    </RecoveryCodes>
  );
}

function useSignOut() {
  const client = useQueryClient();
  return useAction({ onSuccess: () => { client.clear(); setCurrentOrg(null); location.assign("/sign-in"); } });
}
function OrganizationPicker({ me, org }: { me: Me; org: OrgAccess }) {
  const client = useQueryClient();
  const navigate = useNavigate();
  if (me.organizations.length < 2) return null;
  return (
    <select aria-label="Organization" className={control} value={org.id} onChange={(e) => { setCurrentOrg(e.target.value); client.clear(); navigate("/"); location.reload(); }}>
      {me.organizations.map((o) => <option key={o.id} value={o.id}>{o.name}</option>)}
    </select>
  );
}

const titles: Record<string, string> = { mfa_required: "Set up two-step sign-in", sso_required: "Use your company sign-in", ip_not_allowed: "This network is not allowed" };
/** The person is signed in, but the organization's own rules keep this session out. */
function NoEntry({ me, org, problem, retry }: { me: Me; org: OrgAccess; problem: string; retry: () => void }) {
  const signOut = useSignOut();
  const ownerWithPassword = problem === "sso_required" && org.role === "owner";
  const title = titles[problem] ?? "You cannot open this organization";
  useEffect(() => { document.title = `${title} · OmniQA`; }, [title]);
  return (
    <main className="mx-auto grid max-w-lg gap-5 p-6 pt-[10vh]">
      <p className="flex items-center gap-2 font-semibold"><Mark />OmniQA</p>
      <h1 className="text-xl font-semibold">{title}</h1>
      {problem === "mfa_required" && <><p>{org.name} asks everyone for a second step after the password.</p><SecondStep retry={retry} /></>}
      {problem === "sso_required" && <><p>{org.name} lets members in through its own sign-in page only.</p><CompanySignIn org={org} label="Continue to company sign-in" /></>}
      {ownerWithPassword && <section className="grid gap-3 border-t border-line pt-4"><h2 className="font-semibold">You are an owner</h2><p>If the company sign-in does not work, you can use your password and a second step.</p><SecondStep retry={retry} /></section>}
      {problem === "ip_not_allowed" && <><p>{org.name} only allows some networks, and this one is not among them. Connect to your company’s network or VPN, or ask the people who manage {org.name} in OmniQA.</p><div><Button look="primary" onClick={retry}>Try again</Button></div></>}
      <div className="flex flex-wrap items-center gap-3 border-t border-line pt-4"><div className="max-w-56"><OrganizationPicker me={me} org={org} /></div><p className="text-muted">Signed in as {me.user.email}</p><Button look="quiet" busy={signOut.isPending} onClick={() => signOut.mutate({ path: ep.logout })}>Sign out</Button></div>
    </main>
  );
}
/** Someone who already has a second factor only has to use it. */
function SecondStep({ retry }: { retry: () => void }) {
  const q = useGet<Mfa>(ep.mfa);
  return <Load q={q}>{(m) => (m.enabled ? <Prove done={retry} /> : <SecondFactors />)}</Load>;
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
  { to: "/", label: "Overview", end: true }, { to: "/test", label: "Test an app" }, { to: "/projects", label: "Projects", end: true }, { to: "/quality", label: "Quality" }, { to: "/computer", label: "This computer" }, { to: "/settings", label: "Organization" },
];
const projectNav = [
  { to: "", label: "Overview", end: true }, { to: "discovery", label: "Discovery" }, { to: "graph", label: "Architecture" }, { to: "knowledge", label: "Rules and questions" },
  { to: "scenarios", label: "Scenarios" }, { to: "test-data", label: "Test data" }, { to: "runs", label: "Test runs" }, { to: "checks", label: "Checks" }, { to: "findings", label: "Findings" },
  { to: "repairs", label: "Repairs" }, { to: "reports", label: "Reports" }, { to: "connect", label: "Connections" }, { to: "settings", label: "Settings" },
];

function Shell({ children, nav }: { children: ReactNode; nav: ReactNode }) {
  const { me, org } = useSession();
  const [open, setOpen] = useState(false);
  const { pathname } = useLocation();
  useEffect(() => setOpen(false), [pathname]);
  const signOut = useSignOut();
  return (
    <div className="min-h-dvh md:grid md:grid-cols-[13.5rem_minmax(0,1fr)]">
      <a href="#main" className="sr-only z-50 rounded-md bg-accent px-3 py-2 text-on-accent focus:not-sr-only focus:fixed focus:top-2 focus:left-2">Skip to content</a>
      <div className="border-b border-line bg-panel md:sticky md:top-0 md:flex md:h-dvh md:flex-col md:overflow-y-auto md:border-r md:border-b-0">
        <div className="flex items-center justify-between px-4 py-3">
          <Link to="/" className="flex items-center gap-2 font-semibold no-underline"><Mark />OmniQA</Link>
          <Button className="md:hidden" aria-expanded={open} aria-controls="nav" onClick={() => setOpen(!open)}>Menu</Button>
        </div>
        <div id="nav" className={`${open ? "flex" : "hidden"} grow flex-col gap-4 px-3 pb-4 md:flex`}>
          <OrganizationPicker me={me} org={org} />
          {nav}
          <div className="mt-auto grid gap-2 border-t border-line px-1 pt-3">
            <p className="truncate text-muted" title={me.user.email}>{me.user.name || me.user.email}</p>
            <div className="flex flex-wrap gap-1"><ThemeButton /><Button look="quiet" busy={signOut.isPending} onClick={() => signOut.mutate({ path: ep.logout })}>Sign out</Button></div>
          </div>
        </div>
      </div>
      <main id="main" tabIndex={-1} className="mx-auto w-full max-w-[90rem] min-w-0 p-4 outline-none md:p-6">{!me.user.email_verified_at && ownsAccount(me) && <Unverified />}{children}</main>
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
