// Puts the staged parts into the app. electron-builder's own rules for extra files leave node_modules out.
const { execFileSync } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");

module.exports = async ({ appOutDir, electronPlatformName, packager }) => {
  const mac = electronPlatformName === "darwin";
  const bundle = path.join(appOutDir, `${packager.appInfo.productFilename}.app`);
  const resources = mac ? path.join(bundle, "Contents/Resources") : path.join(appOutDir, "resources");
  const stage = path.join(__dirname, "../stage");
  for (const part of ["agent", "driver", "mobile"]) fs.cpSync(path.join(stage, part), path.join(resources, part), { recursive: true, verbatimSymlinks: true });
  // Without any signature a Mac with an Apple chip calls the app damaged. This one names nobody, so macOS still warns.
  if (mac) {
    execFileSync("/usr/bin/codesign", ["--force", "--deep", "--sign", "-", bundle], { stdio: "inherit" });
    execFileSync("/usr/bin/codesign", ["--verify", "--deep", "--strict", bundle], { stdio: "inherit" });
  }
};
