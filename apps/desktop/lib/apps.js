// Apps that a person drops into the window or picks: what they are, and whether they can be tested here.
const fs = require("node:fs");
const path = require("node:path");

/** {path, name, kind: "desktop"}. Throws an Error whose message can be shown. */
function describe(file, platform = process.platform) {
  const stat = fs.statSync(file, { throwIfNoEntry: false });
  if (!stat) throw new Error("This file does not exist any more.");
  const at = fs.realpathSync(file).replace(/[\\/]+$/, "");
  const wanted = platform === "darwin" ? ".app" : ".exe";
  if (path.extname(at).toLowerCase() !== wanted || stat.isDirectory() !== (platform === "darwin"))
    throw new Error(platform === "darwin"
      ? "Drop an app that ends in .app. If you have a .dmg, open it first and copy the app to Applications."
      : "Drop the program itself, a file that ends in .exe. If it is an installer, install the program first.");
  if (at.length > 300) throw new Error("The folder of this app has too long a name.");
  return { path: at, name: path.basename(at, path.extname(at)), kind: "desktop" };
}

/** The Android SDK in its usual places. Without it there is no `adb`, and no Android test. */
function androidHome(platform = process.platform, env = process.env, exists = fs.existsSync) {
  const home = env.HOME ?? env.USERPROFILE ?? "";
  const adb = platform === "win32" ? "adb.exe" : "adb";
  return [env.ANDROID_HOME, env.ANDROID_SDK_ROOT, path.join(home, "Library", "Android", "sdk"), path.join(env.LOCALAPPDATA ?? home, "Android", "Sdk")]
    .filter(Boolean).find((d) => exists(path.join(d, "platform-tools", adb))) ?? null;
}

/** iPhone simulators come with Xcode, on a Mac only. */
const simulators = (platform = process.platform, exists = fs.existsSync) =>
  platform === "darwin" && exists("/Applications/Xcode.app/Contents/Developer/usr/bin/simctl");

module.exports = { describe, androidHome, simulators };
