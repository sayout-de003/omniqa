import { ep } from "../api/endpoints";
import { useAction, useCan, useGet } from "../api/hooks";
import type { Environment, Ownership } from "../api/types";
import { Button, CopyValue, FormError, Load, Note, Time } from "./ui";

/** Until a site is proven to be yours, OmniQA looks at it and changes nothing. */
export function OwnershipView({ env }: { env: Pick<Environment, "id"> }) {
  const manage = useCan()("environments:manage");
  const q = useGet<Ownership>(ep.siteOwnership(env.id));
  const start = useAction<Ownership>({ quiet: true });
  const verify = useAction<Ownership>({ quiet: true, done: "Proven. All tests are allowed now." });
  return (
    <Load q={q}>{(now) => {
      if (!now.needed) return <Note tone="good">This address needs no proof.</Note>;
      if (now.proven || verify.data?.proven) return <Note tone="good">{now.host} is proven to be yours{now.verified_at && <> since <Time value={now.verified_at} /></>}. All tests are allowed.</Note>;
      const todo = start.data;
      return (
        <div className="grid gap-4">
          <p>OmniQA does not know yet that <strong>{now.host}</strong> is yours. Until then it opens pages and follows links, but sends no forms and runs no security or load tests.</p>
          {!manage ? <p className="text-muted">Someone who may manage environments can prove it.</p> : !todo ? <div><Button look="primary" busy={start.isPending} onClick={() => start.mutate({ path: ep.siteOwnership(env.id) })}>Prove that it is yours</Button></div> : <>
            <section className="grid gap-2"><h3 className="font-medium">Either put a file on the site</h3><p className="text-muted">The file contains only the text below.</p><CopyValue label="Address of the file" value={todo.file_url} /><CopyValue label="Text" value={todo.value} /></section>
            <section className="grid gap-2 border-t border-line pt-4"><h3 className="font-medium">Or add a DNS record of type TXT</h3><p className="text-muted">This covers subdomains as well. It can take some minutes before it is visible.</p><CopyValue label="Name" value={todo.txt_name} /><CopyValue label="Value" value={todo.value} /></section>
            <div><Button look="primary" busy={verify.isPending} onClick={() => verify.mutate({ path: ep.siteOwnershipVerify(env.id) })}>Check it now</Button></div></>}
          <FormError error={start.error ?? verify.error} />
        </div>
      );
    }}</Load>
  );
}
