import { type FormEvent, type ReactNode, useEffect, useState } from "react";
import { useSearchParams } from "react-router";
import { type ApiError, request, setCurrentOrg } from "../api/client";
import { ep } from "../api/endpoints";
import { useAction, useTask } from "../api/hooks";
import type { Me, MfaChallenge } from "../api/types";
import { SecondFactor } from "../components/prove";
import { Mark } from "../components/shell";
import { Button, ButtonLink, FormError, Loading, TextField, TextLink } from "../components/ui";
import { words } from "../lib/format";
import { leave } from "../lib/leave";
import { readPasskey } from "../lib/passkey";

type User = Me["user"];

function Frame({ title, intro, children, foot }: { title: string; intro?: string; children: ReactNode; foot?: ReactNode }) {
  useEffect(() => { document.title = `${title} · OmniQA`; }, [title]);
  return (
    <main className="mx-auto max-w-sm p-6 pt-[12vh]">
      <p className="mb-8 flex items-center gap-2 font-semibold"><Mark />OmniQA</p>
      <h1 className="text-xl font-semibold">{title}</h1>
      {intro && <p className="mt-1 text-muted">{intro}</p>}
      <div className="mt-5">{children}</div>
      {foot && <div className="mt-6 text-muted">{foot}</div>}
    </main>
  );
}
function Form({ onSubmit, error, busy, submit, children }: { onSubmit: (v: Record<string, string>) => void; error: ApiError | null; busy: boolean; submit: string; children: ReactNode }) {
  const go = (e: FormEvent<HTMLFormElement>) => { e.preventDefault(); onSubmit(Object.fromEntries(new FormData(e.currentTarget)) as Record<string, string>); };
  return <form onSubmit={go} className="grid gap-4"><FormError error={error} />{children}<Button type="submit" look="primary" busy={busy}>{submit}</Button></form>;
}
/** Only paths on this site. "//host" and "/\host" would leave it. */
export const safeNext = (v: string | null) => (v && /^\/(?![/\\])/.test(v) ? v : "/");
const Email = ({ value, error }: { value?: string; error?: string }) => <TextField label="Email" name="email" type="email" autoComplete="email" required defaultValue={value} error={error} />;
const NewPassword = ({ error }: { error?: string }) => <TextField label="New password" name="password" type="password" autoComplete="new-password" required minLength={12} hint="At least 12 characters." error={error} />;

const ssoErrors: Record<string, string> = {
  expired: "The sign-in took too long or was already used. Start again.",
  wrong_browser: "The sign-in started in another browser. Start again in this one.",
  provider_refused: "Your company’s sign-in page did not let you in.",
  provider_unreachable: "Your company’s sign-in page cannot be reached right now.",
  provider_error: "Your company’s sign-in page gave an answer that OmniQA cannot use.",
  invalid_response: "The answer from your company’s sign-in page could not be trusted.",
  not_fresh: "Your company’s sign-in page did not ask you to sign in again, so OmniQA could not confirm that it is you.",
  no_email: "Your company’s sign-in page did not send an email address.",
  email_not_verified: "Your company’s sign-in page does not confirm your email address.",
  domain_not_verified: "Your email domain is not confirmed for this organization.",
  disabled: "This company sign-in was turned off.",
  removed: "You were removed from this organization.",
  not_a_member: "You are not a member of this organization yet. Ask for an invitation.",
  identity_conflict: "Your company account does not match the one OmniQA knows for this email address.",
  plan_limit: "The organization has no free seats left.",
  refused: "The organization did not let you in.",
};
export const ssoProblem = (code: string) => `${ssoErrors[code] ?? "The company sign-in did not work."} If it happens again, tell the people who manage OmniQA at your company. They can see the reason.`;

/** Also at /login, where the company sign-in sends people when something went wrong. */
export function SignIn() {
  const [params] = useSearchParams();
  const next = safeNext(params.get("next"));
  const failed = params.get("sso_error");
  const [company, setCompany] = useState(false);
  const [challenge, setChallenge] = useState<MfaChallenge | null>(null);
  // Status 202: the password was right, and a second step is needed before there is a session.
  const a = useAction<MfaChallenge | User>({ quiet: true, onSuccess: (r) => { if ("challenge" in r) setChallenge(r); else location.assign(next); } });
  if (challenge) return <SecondStep challenge={challenge} next={next} restart={() => { a.reset(); setChallenge(null); }} />;
  const problem = failed && !a.error && <p role="alert" className="mb-4 rounded-md border border-bad px-3 py-2 text-bad">{ssoProblem(failed)}</p>;
  if (company) return <CompanySignIn next={next} back={() => setCompany(false)} problem={problem} />;
  return (
    <Frame title="Sign in" foot={<p>New here? <TextLink to={`/register?next=${encodeURIComponent(next)}`}>Create an account</TextLink></p>}>
      {problem}
      <Form submit="Sign in" busy={a.isPending} error={a.error} onSubmit={(body) => a.mutate({ path: ep.login, body })}>
        <Email />
        <TextField label="Password" name="password" type="password" autoComplete="current-password" required />
        <TextLink to="/forgot-password">Forgot your password?</TextLink>
      </Form>
      <div className="mt-4 grid border-t border-line pt-4"><Button onClick={() => setCompany(true)}>Use your company sign-in</Button></div>
    </Frame>
  );
}
function SecondStep({ challenge: c, next, restart }: { challenge: MfaChallenge; next: string; restart: () => void }) {
  const go = () => location.assign(next);
  const code = useAction({ quiet: true, onSuccess: go });
  const passkey = useTask(async () => request("POST", ep.mfaVerify, { challenge: c.challenge, passkey: await readPasskey(await request("POST", ep.mfaVerifyPasskeyOptions, { challenge: c.challenge })) }), { quiet: true, onSuccess: go });
  const error = code.error ?? passkey.error;
  return (
    <Frame title="One more step" intro="Your password is right. Now show that it is you." foot={<Button look="quiet" onClick={restart}>Start again</Button>}>
      {error?.code === "invalid_token" ? <div className="grid gap-4"><FormError error={error} /><Button look="primary" onClick={restart}>Back to sign in</Button></div>
        : <SecondFactor submit="Sign in" code={c.methods.some((m) => m !== "passkey")} passkey={c.methods.includes("passkey")} busy={code.isPending || passkey.isPending} error={error}
            onCode={(v) => { passkey.reset(); code.mutate({ path: ep.mfaVerify, body: { challenge: c.challenge, code: v } }); }} onPasskey={() => { code.reset(); passkey.mutate(undefined); }} />}
    </Frame>
  );
}
function CompanySignIn({ next, back, problem }: { next: string; back: () => void; problem: ReactNode }) {
  const a = useAction<{ redirect_url: string }>({ quiet: true, onSuccess: (r) => leave(r.redirect_url) });
  return (
    <Frame title="Company sign-in" intro="Your organization’s own sign-in page opens next." foot={<Button look="quiet" onClick={back}>Use a password instead</Button>}>
      {!a.error && problem}
      <Form submit="Continue" busy={a.isPending} error={a.error} onSubmit={({ email }) => a.mutate({ path: ep.ssoStart, body: { email, redirect_to: next } })}>
        <TextField label="Work email" name="email" type="email" autoComplete="email" required error={a.error?.fields.email} />
      </Form>
    </Frame>
  );
}
export function Register() {
  const next = safeNext(useSearchParams()[0].get("next"));
  const a = useAction({ quiet: true, onSuccess: () => location.assign(next) });
  return (
    <Frame title="Create an account" foot={<p>Already have an account? <TextLink to={`/sign-in?next=${encodeURIComponent(next)}`}>Sign in</TextLink></p>}>
      <Form submit="Create account" busy={a.isPending} error={a.error} onSubmit={(body) => a.mutate({ path: ep.register, body })}>
        <TextField label="Name" name="name" autoComplete="name" required maxLength={120} error={a.error?.fields.name} />
        <Email error={a.error?.fields.email} />
        <NewPassword error={a.error?.fields.password} />
      </Form>
    </Frame>
  );
}
export function ForgotPassword() {
  const a = useAction({ quiet: true });
  if (a.isSuccess) return <Frame title="Check your email" intro="If an account uses that address, we sent a link to set a new password."><TextLink to="/sign-in">Back to sign in</TextLink></Frame>;
  return (
    <Frame title="Reset your password" intro="We’ll email you a link to set a new one." foot={<TextLink to="/sign-in">Back to sign in</TextLink>}>
      <Form submit="Send link" busy={a.isPending} error={a.error} onSubmit={(body) => a.mutate({ path: ep.resetRequest, body })}><Email /></Form>
    </Frame>
  );
}
/** Reads the one-time token, then drops it from the address bar and history. */
function useToken() {
  const [params] = useSearchParams();
  const [token] = useState(() => params.get("token"));
  useEffect(() => { if (token) history.replaceState(history.state, "", location.pathname); }, [token]);
  return token;
}
const BadLink = ({ children }: { children: ReactNode }) => <Frame title="This link is incomplete" intro="Open the full link from your email.">{children}</Frame>;

export function ResetPassword() {
  const token = useToken();
  const a = useAction({ quiet: true });
  if (!token) return <BadLink><ButtonLink to="/forgot-password">Send a new link</ButtonLink></BadLink>;
  if (a.isSuccess) return <Frame title="Password changed" intro="Use your new password to sign in."><ButtonLink look="primary" to="/sign-in">Sign in</ButtonLink></Frame>;
  return (
    <Frame title="Set a new password">
      <Form submit="Change password" busy={a.isPending} error={a.error} onSubmit={(v) => a.mutate({ path: ep.resetConfirm, body: { token, ...v } })}><NewPassword error={a.error?.fields.password} /></Form>
    </Frame>
  );
}
type Preview = { organization_name: string; email: string; role: string; expires_at: string };
export function AcceptInvitation() {
  const token = useToken();
  const preview = useAction<Preview>({ quiet: true });
  const a = useAction<{ organization_id: string }>({ quiet: true, onSuccess: (r) => { setCurrentOrg(r.organization_id); location.assign("/"); } });
  const look = preview.mutate;
  useEffect(() => { if (token) look({ path: ep.previewInvitation, body: { token } }); }, [token, look]);
  if (!token) return <BadLink><TextLink to="/sign-in">Go to sign in</TextLink></BadLink>;
  if (preview.error) return <Frame title="This invitation does not work" intro={preview.error.message}><TextLink to="/sign-in">Go to sign in</TextLink></Frame>;
  if (!preview.data) return <Frame title="Invitation"><Loading rows={2} /></Frame>;
  const p = preview.data;
  const back = encodeURIComponent(`/accept-invitation?token=${encodeURIComponent(token)}`);
  if (a.error?.status === 401)
    return (
      <Frame title="Sign in to accept" intro={`Use the address the invitation was sent to: ${p.email}.`}>
        <div className="flex flex-wrap gap-2"><ButtonLink look="primary" to={`/sign-in?next=${back}`}>Sign in</ButtonLink><ButtonLink to={`/register?next=${back}`}>Create an account</ButtonLink></div>
      </Frame>
    );
  return (
    <Frame title={`Join ${p.organization_name}`} intro={`You were invited as ${words(p.role).toLowerCase()}, at ${p.email}.`}>
      <div className="grid gap-4"><FormError error={a.error} /><Button look="primary" busy={a.isPending} onClick={() => a.mutate({ path: ep.acceptInvitation, body: { token } })}>Accept invitation</Button></div>
    </Frame>
  );
}

export function VerifyEmail() {
  const token = useToken();
  const a = useAction({ quiet: true });
  if (!token) return <BadLink><TextLink to="/">Go to OmniQA</TextLink></BadLink>;
  if (a.isSuccess) return <Frame title="Email confirmed"><ButtonLink look="primary" to="/">Continue</ButtonLink></Frame>;
  // A button, because mail scanners open links and would use up the token.
  return <Frame title="Confirm your email"><div className="grid gap-4"><FormError error={a.error} /><Button look="primary" busy={a.isPending} onClick={() => a.mutate({ path: ep.verifyEmail, body: { token } })}>Confirm email</Button></div></Frame>;
}
