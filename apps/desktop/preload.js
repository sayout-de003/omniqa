// The only door between the page and this app. main.js decides again who may use it.
const { contextBridge, ipcRenderer, webUtils } = require("electron");

// Electron puts its own words around an error's message.
const ask = (name) => async (...given) => {
  try {
    return await ipcRenderer.invoke(`omniqa:${name}`, ...given);
  } catch (e) {
    throw new Error(String(e.message).replace(/^Error invoking remote method '[^']*': (Error: )?/, ""));
  }
};

contextBridge.exposeInMainWorld("omniqaDesktop", {
  state: ask("state"),
  onChange: (hear) => {
    const listener = (_event, state) => hear(state);
    ipcRenderer.on("omniqa:changed", listener);
    return () => ipcRenderer.removeListener("omniqa:changed", listener);
  },
  pair: ask("pair"),
  unpair: ask("unpair"),
  retry: ask("retry"),
  log: ask("log"),
  chooseFolder: ask("choose-folder"),
  removeFolder: ask("remove-folder"),
  chooseApp: ask("choose-app"),
  // The page never learns or names a path itself: only a file that a person really dropped has one.
  droppedApp: (file) => ask("dropped-app")(webUtils.getPathForFile(file)),
  allow: ask("allow"),
  findClaude: ask("find-claude"),
  connectClaude: ask("connect-claude"),
  disconnectClaude: ask("disconnect-claude"),
  askClaude: ask("ask-claude"),
  setServer: ask("set-server"),
});
