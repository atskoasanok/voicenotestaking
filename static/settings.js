import { deletePairs, namesText, pairs, parseNames, saveNamesText } from "./store.js";

const $ = (id) => document.getElementById(id);
const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

function showPairs() {
  const n = pairs().length;
  $("pairs-count").textContent = n ? `${plural(n, "note")} saved in this browser.` : "No notes saved yet.";
  $("download").disabled = $("delete").disabled = !n;
}

$("names").value = namesText();
$("names").addEventListener("input", () => { $("names-status").textContent = ""; });
$("save-names").addEventListener("click", () => {
  const { names, limited } = parseNames($("names").value);
  if (names.length > 300 || names.flat().some((n) => n.length > 80)) {
    $("names-status").textContent = "Not saved. Use up to 300 names of up to 80 characters each.";
    return;
  }
  try {
    saveNamesText($("names").value);
  } catch {
    $("names-status").textContent = "Not saved. This browser is blocking storage.";
    return;
  }
  $("names-status").textContent = `Saved ${plural(names.length, "name")}.` +
    (limited ? ` ${plural(limited, "row")} marked “Only in” will be skipped.` : "");
});

$("download").addEventListener("click", () => {
  const lines = pairs().map((p) => JSON.stringify(p)).join("\n") + "\n";
  const link = document.createElement("a");
  link.href = URL.createObjectURL(new Blob([lines], { type: "application/jsonl" }));
  link.download = "voice-notes.jsonl";
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
});

// Two clicks instead of a pop-up: the first one asks.
$("delete").addEventListener("click", () => {
  if ($("delete").dataset.sure) {
    deletePairs();
    showPairs();
    delete $("delete").dataset.sure;
    $("delete").textContent = "Delete all";
  } else {
    $("delete").dataset.sure = "1";
    $("delete").textContent = `Delete ${plural(pairs().length, "note")} for good?`;
  }
});

showPairs();
