// Settings of this app, in one file that only this person can read. Secrets are encrypted with the system's key store.
const fs = require("node:fs");
const path = require("node:path");

const EMPTY = { server: "", agent: null, folders: [], desktop: false, mobile: false, claude: null, browserFor: "", asked: false };

class Store {
  constructor(dir, safe) {
    this.dir = dir;
    this.file = path.join(dir, "settings.json");
    this.safe = safe;
    fs.mkdirSync(dir, { recursive: true });
    try {
      this.data = { ...EMPTY, ...JSON.parse(fs.readFileSync(this.file, "utf8")) };
    } catch {
      this.data = { ...EMPTY };
    }
  }

  get(name) {
    return this.data[name];
  }

  set(values) {
    Object.assign(this.data, values);
    this.write(this.file, JSON.stringify(this.data, null, 1));
  }

  /** Written beside the old file and then moved, so that a crash leaves one of them whole. */
  write(file, text) {
    const next = `${file}.new`;
    fs.writeFileSync(next, text, { mode: 0o600 });
    fs.renameSync(next, file);
  }

  seal(text) {
    if (!this.safe.isEncryptionAvailable()) throw new Error("This computer's key store is not available.");
    return this.safe.encryptString(text).toString("base64");
  }

  open(sealed) {
    try {
      return this.safe.decryptString(Buffer.from(sealed, "base64"));
    } catch {
      return null; // copied from another computer, or the key store was reset
    }
  }

  /** Another server knows nothing of what was connected here. */
  forget(server) {
    this.set({ ...EMPTY, server, browserFor: this.data.browserFor });
  }
}

module.exports = { Store, EMPTY };
