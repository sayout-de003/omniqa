import { useEffect, useRef, useState } from "react";
import { useLocation } from "react-router";
import { type ApiError, request, setGuard } from "../api/client";
import { ep } from "../api/endpoints";
import { useAction, useGet, useTask } from "../api/hooks";
import type { Mfa, OrgAccess } from "../api/types";
import { leave } from "../lib/leave";
import { passkeysWork, readPasskey } from "../lib/passkey";
import { Button, Dialog, FormError, Load, TextField } from "./ui";

/** A second factor: a code, or a passkey where the browser has them. */
export function SecondFactor({ code, passkey, submit, busy, error, onCode, onPasskey }: {
  code: boolean; passkey: boolean; submit: string; busy: boolean; error: ApiError | null; onCode: (code: string) => void; onPasskey: () => void;
}) {
  const usable = passkey && passkeysWork();
  return (
    <div className="grid gap-4">
      <FormError error={error} />
      {usable && <Button look={code ? "plain" : "primary"} busy={busy} onClick={onPasskey}>Use a passkey</Button>}
      {passkey && !usable && <p className="text-muted">This browser cannot use passkeys with OmniQA.{code ? " Enter a code instead." : " Use a newer browser."}</p>}
      {code && <form className="grid gap-4" onSubmit={(e) => { e.preventDefault(); onCode(String(new FormData(e.currentTarget).get("code"))); }}>
        <TextField label="Code" name="code" required minLength={6} maxLength={40} autoComplete="one-time-code" autoCapitalize="none" spellCheck={false} autoFocus hint="From your authenticator app, or one of your recovery codes." />
        <Button type="submit" look="primary" busy={busy}>{submit}</Button>
      </form>}
    </div>
  );
}

/** Confirms who is there. With a second factor a password is not enough, so it is not offered then. */
export function Prove({ done }: { done: () => void }) {
  const mfa = useGet<Mfa>(ep.mfa);
  const send = useAction({ quiet: true, onSuccess: done });
  const passkey = useTask(async () => request("POST", ep.stepUp, { passkey: await readPasskey(await request("POST", ep.stepUpPasskeyOptions)) }), { quiet: true, onSuccess: done });
  return (
    <Load q={mfa} rows={2}>{(m) => m.enabled
      ? <SecondFactor submit="Confirm" code={m.totp || m.recovery_codes_left > 0} passkey={m.passkeys.length > 0} busy={send.isPending || passkey.isPending} error={send.error ?? passkey.error}
          onCode={(code) => { passkey.reset(); send.mutate({ path: ep.stepUp, body: { code } }); }} onPasskey={() => { send.reset(); passkey.mutate(undefined); }} />
      : <form className="grid gap-4" onSubmit={(e) => { e.preventDefault(); send.mutate({ path: ep.stepUp, body: { password: new FormData(e.currentTarget).get("password") } }); }}>
          <FormError error={send.error} />
          <TextField label="Your password" name="password" type="password" autoComplete="current-password" required autoFocus />
          <Button type="submit" look="primary" busy={send.isPending}>Confirm</Button>
        </form>}</Load>
  );
}

/** Signs in through the organization's identity provider and comes back to this page. */
export function CompanySignIn({ org, again, label }: { org: OrgAccess; again?: boolean; label: string }) {
  const at = useLocation();
  const start = useAction<{ redirect_url: string }>({ quiet: true, onSuccess: (r) => leave(r.redirect_url) });
  return (
    <div className="grid justify-items-start gap-3">
      <FormError error={start.error} />
      <Button look="primary" busy={start.isPending} onClick={() => start.mutate({ path: ep.ssoStart, body: { organization: org.slug, redirect_to: at.pathname + at.search, reauthenticate: !!again } })}>{label}</Button>
    </div>
  );
}

/** Answers every call that needs a fresh proof of identity: asks once, then the call is sent again (api/client.ts). */
export function ConfirmIdentity({ org, method, onRefused }: { org: OrgAccess | undefined; method: "password" | "sso"; onRefused: (e: ApiError) => void }) {
  const [open, setOpen] = useState(false);
  const answer = useRef<((ok: boolean) => void) | null>(null);
  const refused = useRef(onRefused);
  useEffect(() => { refused.current = onRefused; });
  const finish = (ok: boolean) => { answer.current?.(ok); answer.current = null; setOpen(false); };
  useEffect(() => {
    setGuard({
      confirm: () => new Promise((resolve) => { answer.current = resolve; setOpen(true); }),
      refused: (e) => refused.current(e),
    });
    return () => { setGuard(null); answer.current?.(false); answer.current = null; };
  }, []);
  return (
    <Dialog title="Confirm that it is you" open={open} onClose={() => finish(false)}>
      {method === "sso" && org ? <div className="grid gap-4">
        <p>This change needs a fresh sign-in. Your organization’s sign-in page opens, and then you come back here. Make the change again afterwards: it has not been saved.</p>
        <CompanySignIn org={org} again label="Sign in again" />
      </div> : <div className="grid gap-4"><p>This action needs a fresh check. It continues right after.</p><Prove done={() => finish(true)} /></div>}
    </Dialog>
  );
}
