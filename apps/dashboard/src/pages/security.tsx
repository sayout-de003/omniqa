import { createContext, type ReactNode, useContext, useState } from "react";
import { request } from "../api/client";
import { ep } from "../api/endpoints";
import { useAction, useGet, useList, useTask } from "../api/hooks";
import type { Me, Mfa, Passkey, SignedInDevice } from "../api/types";
import { QrCode } from "../components/qr-code";
import { Button, Code, Confirm, Dialog, Empty, FormError, ListTable, Load, Panel, SecretOnce, Status, Table, Tag, TextField, Time } from "../components/ui";
import { createPasskey, passkeysWork } from "../lib/passkey";
import { dateTime, plural, words } from "../lib/format";

type Codes = { recovery_codes: string[] | null };

/** New recovery codes stay on screen until they are closed, even when the page behind them changes. */
const ShowCodes = createContext<(codes: string[] | null) => void>(() => {});
export function RecoveryCodes({ children }: { children: ReactNode }) {
  const [codes, setCodes] = useState<string[] | null>(null);
  return (
    <ShowCodes value={setCodes}>
      {children}
      <Dialog title="Save your recovery codes" open={codes !== null} onClose={() => setCodes(null)}>
        {codes && <SecretOnce value={codes.join("\n")} note="Each code works once, if you lose your phone or passkey. Keep them somewhere safe. They are shown only now." />}
      </Dialog>
    </ShowCodes>
  );
}

/** Works without an organization, because an organization can ask for a second factor before it lets anyone in. */
export function SecondFactors() {
  const q = useGet<Mfa>(ep.mfa);
  const show = useContext(ShowCodes);
  const [adding, setAdding] = useState<"app" | "passkey" | null>(null);
  const act = useAction();
  const renew = useAction<Codes>({ onSuccess: (r) => show(r.recovery_codes) });
  const added = (r: Codes) => { setAdding(null); show(r.recovery_codes); };
  const lastOne = (m: Mfa) => (m.totp ? 1 : 0) + m.passkeys.length === 1 ? " It is your only second factor, so your recovery codes stop working too." : "";
  return (
    <>
      <Panel title="Two-step sign-in"><Load q={q}>{(m) => (
        <div className="grid gap-5">
          <p><Status value={m.enabled ? "active" : "off"} label={m.enabled ? "On: your password alone does not open your account." : "Off: only your password protects your account."} /></p>
          <section className="grid gap-2"><h3 className="font-medium">Authenticator app</h3>
            <div className="flex flex-wrap items-center gap-3"><span>{m.totp ? "Set up" : "Not set up"}</span>
              {m.totp ? <Confirm look="quiet" label="Remove" title="Remove the authenticator app?" text={`Codes from it stop working.${lastOne(m)}`} confirm="Remove app" busy={act.isPending} onConfirm={() => act.mutate({ method: "DELETE", path: ep.mfaTotp })} />
                : <Button onClick={() => setAdding("app")}>Set up an app</Button>}</div></section>
          <section className="grid gap-2"><h3 className="font-medium">Passkeys</h3>
            {m.passkeys.length > 0 && <div className="-mx-4"><Table<Passkey> label="Passkeys" rows={m.passkeys} columns={[
              { head: "Name", wide: true, cell: (p) => p.name || "Passkey" }, { head: "Added", cell: (p) => <Time value={p.created_at} /> }, { head: "Last used", cell: (p) => <Time value={p.last_used_at} /> },
              { head: "Actions", cell: (p) => <Confirm look="quiet" label="Remove" title={`Remove ${p.name || "this passkey"}?`} text={`You can no longer sign in with it.${lastOne(m)}`} confirm="Remove passkey" onConfirm={() => act.mutate({ method: "DELETE", path: ep.mfaPasskey(p.id) })} /> },
            ]} /></div>}
            {!m.passkeys_available ? <p className="text-muted">Passkeys need OmniQA on an https:// address with a host name.</p>
              : !passkeysWork() ? <p className="text-muted">This browser cannot add passkeys to OmniQA.</p>
              : <div><Button onClick={() => setAdding("passkey")}>Add a passkey</Button></div>}</section>
          {m.enabled && <section className="grid gap-2"><h3 className="font-medium">Recovery codes</h3>
            <div className="flex flex-wrap items-center gap-3"><span>{plural(m.recovery_codes_left, "code")} left</span>
              <Confirm look="quiet" label="Make new codes" title="Make new recovery codes?" text="Your old codes stop working right away." confirm="Make new codes" busy={renew.isPending} onConfirm={() => renew.mutate({ path: ep.mfaRecoveryCodes })} /></div></section>}
        </div>)}</Load></Panel>
      <Dialog title="Set up an authenticator app" open={adding === "app"} onClose={() => setAdding(null)}><AddApp done={added} /></Dialog>
      <Dialog title="Add a passkey" open={adding === "passkey"} onClose={() => setAdding(null)}><AddPasskey done={added} /></Dialog>
    </>
  );
}

function AddApp({ done }: { done: (r: Codes) => void }) {
  const start = useAction<{ secret: string; otpauth_uri: string }>({ quiet: true });
  const confirm = useAction<Codes>({ quiet: true, done: "Authenticator app set up. Your other devices are signed out.", onSuccess: done });
  if (!start.data) return (
    <div className="grid gap-4">
      <p>You need an app that makes sign-in codes, such as a password manager or an authenticator app on your phone.</p>
      <FormError error={start.error} /><div><Button look="primary" busy={start.isPending} onClick={() => start.mutate({ path: ep.mfaTotp })}>Continue</Button></div>
    </div>
  );
  return (
    <form className="grid gap-4" onSubmit={(e) => { e.preventDefault(); confirm.mutate({ path: ep.mfaTotpConfirm, body: { code: new FormData(e.currentTarget).get("code") } }); }}>
      <p>Scan this with the app.</p>
      <QrCode text={start.data.otpauth_uri} label="QR code for your authenticator app. You can also type in the key below." />
      <p>Or type in this key: <Code>{start.data.secret.replace(/(.{4})(?=.)/g, "$1 ")}</Code></p>
      <TextField label="Code from the app" name="code" required minLength={6} maxLength={10} inputMode="numeric" autoComplete="one-time-code" autoFocus />
      <FormError error={confirm.error} /><Button type="submit" look="primary" busy={confirm.isPending}>Turn on</Button>
    </form>
  );
}

function AddPasskey({ done }: { done: (r: Codes) => void }) {
  const add = useTask(async (name: string) => request<Codes>("POST", ep.mfaPasskeys, { name, credential: await createPasskey(await request("POST", ep.mfaPasskeyOptions)) }), { quiet: true, done: "Passkey added. Your other devices are signed out.", onSuccess: done });
  return (
    <form className="grid gap-4" onSubmit={(e) => { e.preventDefault(); add.mutate(String(new FormData(e.currentTarget).get("name"))); }}>
      <p>A passkey is stored on this device, in your password manager or on a security key. You use it after your password.</p>
      <TextField label="Name" name="name" maxLength={80} placeholder="Work laptop" hint="To recognize it later." />
      <FormError error={add.error} /><Button type="submit" look="primary" busy={add.isPending}>Add passkey</Button>
    </form>
  );
}

export function Devices() {
  const q = useList<SignedInDevice>(ep.sessions);
  const end = useAction({ done: "Signed out there" });
  return (
    <Panel title="Where you are signed in" flush><ListTable q={q} label="Where you are signed in" empty={<Empty title="No sessions" />} columns={[
      { head: "Browser", wide: true, cell: (s) => <>{s.user_agent || "Unknown"} {s.current && <Tag>This one</Tag>}</> }, { head: "Address", cell: (s) => s.ip || "–" }, { head: "Signed in with", cell: (s) => (s.method === "sso" ? "Company sign-in" : words(s.method)) },
      { head: "Since", cell: (s) => <Time value={s.created_at} /> }, { head: "Ends", cell: (s) => dateTime(s.expires_at) },
      { head: "Actions", cell: (s) => !s.current && <Confirm look="quiet" label="Sign out" title="Sign out there?" text="That browser has to sign in again." confirm="Sign out" onConfirm={() => end.mutate({ method: "DELETE", path: ep.session(s.id) })} /> },
    ]} /></Panel>
  );
}

/** An organization's sign-in proves who someone is inside that organization only. The account itself needs the password. */
export const ownsAccount = (me: Me) => !me.session.limited_to_organization_id;
