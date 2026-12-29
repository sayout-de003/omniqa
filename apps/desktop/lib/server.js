// Which OmniQA server this app belongs to.
const LOOPBACK = new Set(["localhost", "127.0.0.1", "[::1]"]);

/** The origin of what a person typed. Throws an Error whose message can be shown. */
function originOf(text) {
  const typed = String(text ?? "").trim();
  let url;
  try {
    url = new URL(/^[a-z][a-z0-9+.-]*:\/\//i.test(typed) ? typed : `https://${typed}`);
  } catch {
    throw new Error("This is not a valid address.");
  }
  if (!url.hostname || url.username || url.password) throw new Error("This is not a valid address.");
  // A password must not travel over a network in the clear.
  if (url.protocol !== "https:" && !(url.protocol === "http:" && LOOPBACK.has(url.hostname)))
    throw new Error("Use an address that starts with https://.");
  return url.origin;
}

/** Asks for something that only a signed-in person may see. OmniQA answers in its own way of saying no. */
async function isOmniQA(origin, fetcher = fetch) {
  try {
    const r = await fetcher(`${origin}/api/v1/auth/me`, { signal: AbortSignal.timeout(10_000), redirect: "error" });
    const body = await r.json();
    return r.ok ? "organizations" in body : typeof body?.error?.code === "string";
  } catch {
    return false;
  }
}

module.exports = { originOf, isOmniQA };
