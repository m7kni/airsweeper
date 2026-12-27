// Choices that belong to this browser. Tags, names and other edits live on the server.
const KEY = "airsweeper-viewer"; // early.js reads the same key

function read() {
  try {
    return JSON.parse(localStorage.getItem(KEY)) || {};
  } catch {
    return {};
  }
}

export const settings = read();

export function keep(changes) {
  Object.assign(settings, changes);
  try {
    // Another tab may have saved a different choice since this page opened.
    localStorage.setItem(KEY, JSON.stringify({ ...read(), ...changes }));
  } catch {
    // The choice lasts until the page closes.
  }
}

/** Read the current choices, even if several storage events arrived together. */
export function watchSettings(changed) {
  addEventListener("storage", ({ storageArea, key }) => {
    try {
      if ((key === KEY || key === null) && storageArea === localStorage) changed(read());
    } catch {
      // The browser refuses this page its storage, so there is no choice to take over.
    }
  });
}
