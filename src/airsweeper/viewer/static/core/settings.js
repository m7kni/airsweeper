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
    localStorage.setItem(KEY, JSON.stringify(settings));
  } catch {
    // The choice lasts until the page closes.
  }
}
