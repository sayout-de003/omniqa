import { ApiError } from "../api/client";

const LOCAL = ["localhost", "127.0.0.1", "[::1]"];

/** An address outside OmniQA that the API returned, if the browser may go there: https, or http on this machine. */
export function outside(url: string | null | undefined): string | null {
  try {
    const u = new URL(url ?? "");
    return u.protocol === "https:" || (u.protocol === "http:" && LOCAL.includes(u.hostname)) ? u.href : null;
  } catch {
    return null;
  }
}

/** Sends the browser to an identity provider, a payment page or a code host. */
export function leave(url: string) {
  const to = outside(url);
  if (!to) throw new ApiError(0, "unsafe_address", "OmniQA got an address that is not safe to open.");
  location.assign(to);
}
