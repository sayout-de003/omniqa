const { Driver } = require("./lib/driver");
const { serve } = require("./lib/server");

const files = { darwin: "./lib/mac", linux: "./lib/linux", win32: "./lib/windows" };
if (!files[process.platform]) {
  console.error("Desktop testing is not available on " + process.platform);
  process.exit(1);
}
let driver;
try {
  driver = new Driver({ backend: require(files[process.platform]).create() });
} catch (error) {
  console.error(error.code === "MODULE_NOT_FOUND" ? "Run npm install in workers/desktop first." : error.message);
  process.exit(1);
}
for (const signal of ["SIGINT", "SIGTERM"]) process.on(signal, () => driver.quit().finally(() => process.exit(1)));
serve(driver, process.stdin, process.stdout, () => process.exit(0));
