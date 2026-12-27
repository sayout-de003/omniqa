// Run by CI on each system: loads the real backend and reads from it. Sends no input.
const backend = require({ darwin: "../lib/mac", linux: "../lib/linux", win32: "../lib/windows" }[process.platform]).create();
const sample = { darwin: "com.apple.TextEdit", win32: "notepad", linux: "xdotool" }[process.platform];

(async () => {
  await backend.check().catch((error) => {
    if (error.code !== "permission" || process.platform !== "darwin") throw error;
    console.log("no Accessibility permission here, as expected on a CI machine");
  });
  const at = await backend.pointer();
  if (![at.x, at.y].every(Number.isFinite)) throw Error("no pointer position");
  const pids = await backend.tree([process.pid]);
  if (!pids.includes(process.pid)) throw Error("own process is missing");
  if (!(await backend.resolve(sample))) throw Error(sample + " was not found");
  if (await backend.resolve("no-such-app-here")) throw Error("found an app that does not exist");
  console.log({ at, front: await backend.front(), owner: await backend.ownerAt(at) });
  backend.close();
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
