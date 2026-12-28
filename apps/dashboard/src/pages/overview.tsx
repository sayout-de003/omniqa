import { ep } from "../api/endpoints";
import { useCan, useGet, useList, useSession } from "../api/hooks";
import type { Agent, AuditEvent, Project, Subscription, Usage } from "../api/types";
import { ButtonLink, Empty, ListTable, Load, PageHeader, Panel, Status, Tag, TextLink, Time } from "../components/ui";
import { words } from "../lib/format";
import { Overdue, UsageMeters } from "./billing";

export function Overview() {
  const { org } = useSession();
  const can = useCan();
  const projects = useList<Project>(ep.projects, { limit: 20 });
  const agents = useList<Agent>(ep.agents, { limit: 20 }, { every: 30_000 });
  const usage = useGet<Usage>(can("billing:read") ? ep.usage : null);
  const sub = useGet<Subscription>(can("billing:read") ? ep.subscription : null);
  const audit = useList<AuditEvent>(can("audit:read") ? ep.audit(org.id) : null, { limit: 10 });
  return (
    <>
      <PageHeader title={org.name} actions={can("projects:write") && <ButtonLink look="primary" to="/projects?new=1">New project</ButtonLink>} />
      {sub.data && <Overdue sub={sub.data} className="mb-4" link />}
      <div className="grid gap-4 xl:grid-cols-[minmax(0,2fr)_minmax(0,1fr)]">
        <div className="grid content-start gap-4">
          <Panel title="Projects" flush actions={<TextLink to="/projects">All projects</TextLink>}>
            <ListTable q={projects} label="Projects" empty={<Empty title="No projects yet" action={can("projects:write") && <ButtonLink look="primary" to="/projects?new=1">Create a project</ButtonLink>}>A project is one product: its web address, code and test accounts.</Empty>}
              columns={[
                { head: "Project", wide: true, cell: (p) => <TextLink to={`/projects/${p.id}`}>{p.name}</TextLink> },
                { head: "State", cell: (p) => <Status value={p.state} /> },
                { head: "Open findings", cell: (p) => <TextLink to={`/projects/${p.id}/findings`}>View</TextLink> },
                { head: "Runs", cell: (p) => <TextLink to={`/projects/${p.id}/runs`}>View</TextLink> },
                { head: "Changed", cell: (p) => <Time value={p.updated_at} /> },
              ]} />
          </Panel>
          {can("audit:read") && (
            <Panel title="Recent activity" flush actions={<TextLink to="/settings/audit">Audit log</TextLink>}>
              <ListTable q={{ ...audit, hasNextPage: false }} label="Recent activity" empty={<Empty title="No activity yet" />} columns={[
                { head: "Action", wide: true, cell: (e) => words(e.action) }, { head: "By", cell: (e) => <Tag>{words(e.actor_type)}</Tag> }, { head: "When", cell: (e) => <Time value={e.created_at} /> },
              ]} />
            </Panel>
          )}
        </div>
        <div className="grid content-start gap-4">
          {can("billing:read") && <Panel title="Usage this period"><Load q={usage}>{(u) => <UsageMeters usage={u} />}</Load></Panel>}
          <Panel title="Local agents" flush actions={<TextLink to="/settings/integrations">Manage</TextLink>}>
            <ListTable q={agents} label="Local agents" empty={<Empty title="No local agents">Add one to test localhost or a private network.</Empty>} columns={[
              { head: "Name", cell: (a) => a.name }, { head: "Last seen", cell: (a) => (a.revoked_at ? "Revoked" : a.online ? <Status value="ready" label="Online" /> : <Time value={a.last_seen_at} />) },
            ]} />
          </Panel>
        </div>
      </div>
    </>
  );
}
