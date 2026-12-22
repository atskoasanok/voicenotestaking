// Everything here lives in this browser's localStorage; nothing is sent anywhere by this file.
const read = (key, fallback) => {
  try { return JSON.parse(localStorage.getItem(key)) ?? fallback; } catch { return fallback; }
};
const write = (key, value) => localStorage.setItem(key, JSON.stringify(value));

export const namesText = () => read("names", "");
export const saveNamesText = (text) => write("names", text);
export const savingOn = () => read("saving", true);
export const setSaving = (on) => write("saving", on);
export const pairs = () => read("pairs", []);
export const deletePairs = () => localStorage.removeItem("pairs");

// One entry per recording: copying again after another edit updates it.
export function savePair(pair) {
  write("pairs", [...pairs().filter((p) => p.id !== pair.id), pair]);
}

// "heard = correct" lines, single names, or rows of a names.md table -> [[heard, correct], ...]
export function parseNames(text) {
  const names = [];
  let limited = 0, onlyIn = 3;
  for (const raw of text.split("\n")) {
    const line = raw.trim();
    if (!line || line.startsWith("#")) continue;
    let cells;
    if (line.startsWith("|")) {
      cells = line.replace(/^\||\|$/g, "").split("|").map((c) => c.trim());
      if (cells[0].toLowerCase() === "heard") {
        onlyIn = cells.findIndex((c) => c.toLowerCase() === "only in");
        continue;
      }
      if (/^[-: ]*$/.test(cells[0])) continue;
      // Such a row is right for one memo only, so it would do harm here.
      if (onlyIn >= 0 && cells[onlyIn]) { limited++; continue; }
    } else {
      cells = line.split(/=|→|->|\t/).map((c) => c.trim());
    }
    const heard = cells[0], correct = cells[1] || cells[0];
    if (heard) names.push([heard, correct]);
  }
  return { names, limited };
}
