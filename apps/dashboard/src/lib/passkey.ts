import { ApiError } from "../api/client";

/** The browser's own WebAuthn API. The server sends and reads the JSON forms that the standard defines. */
export const passkeysWork = () => typeof window.PublicKeyCredential?.parseCreationOptionsFromJSON === "function";

const cancelled = "The passkey was not used. Try again, or choose another way.";
async function ask(get: () => Promise<Credential | null>): Promise<unknown> {
  const c = await get().catch(() => null); // the browser does not say why, on purpose
  if (!c) throw new ApiError(0, "passkey", cancelled);
  return (c as PublicKeyCredential).toJSON();
}

export const createPasskey = (options: unknown) =>
  ask(() => navigator.credentials.create({ publicKey: PublicKeyCredential.parseCreationOptionsFromJSON(options as PublicKeyCredentialCreationOptionsJSON) }));
export const readPasskey = (options: unknown) =>
  ask(() => navigator.credentials.get({ publicKey: PublicKeyCredential.parseRequestOptionsFromJSON(options as PublicKeyCredentialRequestOptionsJSON) }));
