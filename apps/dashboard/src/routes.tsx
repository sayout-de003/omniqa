import { isRouteErrorResponse, type RouteObject, useRouteError } from "react-router";
import { OrgLayout, ProjectLayout, SignedIn } from "./components/shell";
import { ButtonLink } from "./components/ui";
import { AcceptInvitation, ForgotPassword, Register, ResetPassword, SignIn, VerifyEmail } from "./pages/auth";
import { Checks } from "./pages/checks";
import { Computer } from "./pages/computer";
import { Connect } from "./pages/connect";
import { Discovery } from "./pages/discovery";
import { FindingDetail, Findings } from "./pages/findings";
import { GraphPage } from "./pages/graph";
import { Knowledge } from "./pages/knowledge";
import { Maintenance } from "./pages/maintenance";
import { Overview } from "./pages/overview";
import { ProjectOverview, ProjectSettings, Projects } from "./pages/project";
import { RepairDetail, Repairs } from "./pages/repairs";
import { PeriodReport, Quality } from "./pages/period-report";
import { ReportDetail, Reports } from "./pages/reports";
import { RunDetail, Runs } from "./pages/runs";
import { ScenarioDetail, ScenarioNew, Scenarios } from "./pages/scenarios";
import { settingsRoutes } from "./pages/settings";
import { TestApp } from "./pages/test-app";
import { DatasetPage, TestData } from "./pages/test-data";
import { VisualBaselines } from "./pages/visual";

function Problem({ title, text }: { title: string; text: string }) {
  return (
    <main className="mx-auto grid max-w-lg justify-items-start gap-3 p-6 pt-24">
      <h1 className="text-xl font-semibold">{title}</h1>
      <p>{text}</p>
      <ButtonLink to="/" reloadDocument>Go to the overview</ButtonLink>
    </main>
  );
}
const NotFound = () => <Problem title="Page not found" text="The address may be wrong, or the page may have moved." />;
function Crash() {
  const e = useRouteError();
  if (isRouteErrorResponse(e) && e.status === 404) return <NotFound />;
  return <Problem title="This page stopped working" text="The dashboard hit an unexpected error. Your runs are not affected." />;
}

export const routes: RouteObject[] = [{
  errorElement: <Crash />,
  children: [
    { path: "/sign-in", element: <SignIn /> },
    { path: "/login", element: <SignIn /> },
    { path: "/register", element: <Register /> },
    { path: "/forgot-password", element: <ForgotPassword /> },
    { path: "/reset-password", element: <ResetPassword /> },
    { path: "/verify-email", element: <VerifyEmail /> },
    { path: "/accept-invitation", element: <AcceptInvitation /> },
    {
      element: <SignedIn />,
      children: [
        {
          element: <OrgLayout />,
          children: [
            { index: true, element: <Overview /> },
            { path: "projects", element: <Projects /> },
            { path: "quality", element: <Quality /> },
            { path: "test", element: <TestApp /> },
            { path: "computer", element: <Computer /> },
            settingsRoutes,
          ],
        },
        {
          path: "projects/:projectId",
          element: <ProjectLayout />,
          children: [
            { index: true, element: <ProjectOverview /> },
            { path: "connect", element: <Connect /> },
            { path: "discovery", element: <Discovery /> },
            { path: "checks", element: <Checks /> },
            { path: "visual", element: <VisualBaselines /> },
            { path: "test-data", element: <TestData /> },
            { path: "test-data/:datasetId", element: <DatasetPage /> },
            { path: "maintenance", element: <Maintenance /> },
            { path: "knowledge", element: <Knowledge /> },
            { path: "graph", element: <GraphPage /> },
            { path: "scenarios", element: <Scenarios /> },
            { path: "scenarios/new", element: <ScenarioNew /> },
            { path: "scenarios/:scenarioId", element: <ScenarioDetail /> },
            { path: "runs", element: <Runs /> },
            { path: "runs/:runId", element: <RunDetail /> },
            { path: "findings", element: <Findings /> },
            { path: "findings/:findingId", element: <FindingDetail /> },
            { path: "repairs", element: <Repairs /> },
            { path: "repairs/:repairId", element: <RepairDetail /> },
            { path: "reports", element: <Reports /> },
            { path: "reports/period", element: <PeriodReport /> },
            { path: "reports/:runId", element: <ReportDetail /> },
            { path: "settings", element: <ProjectSettings /> },
          ],
        },
      ],
    },
    { path: "*", element: <NotFound /> },
  ],
}];
