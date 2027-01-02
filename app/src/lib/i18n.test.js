import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { LANGUAGES, MESSAGES, normalizeLanguage, translate } from "./i18n.js";

// Shared with tests/test_language.py: this function and loci.language.normalize
// must give the same answer for every case.
const SHARED = JSON.parse(
  readFileSync(new URL("../../../tests/fixtures/language-normalize.json", import.meta.url), "utf8"),
);

test("normalizeLanguage agrees with the Python normalizer on every shared case", () => {
  for (const [raw, expected] of SHARED.cases) {
    assert.equal(normalizeLanguage(raw), expected, JSON.stringify(raw));
  }
});

test("the supported languages match the server's", () => {
  assert.deepEqual(LANGUAGES, SHARED.languages);
});

test("English is the key: it returns itself, with variables filled in", () => {
  assert.equal(translate("All loci", "en"), "All loci");
  assert.equal(translate("{n} active", "en", { n: 3 }), "3 active");
});

test("Russian returns the entry and fills variables", () => {
  assert.equal(translate("Recent", "ru-RU"), "Недавние");
  assert.equal(translate("{n} active", "ru-RU", { n: 3 }), "активных: 3");
});

test("a string with no entry falls back to English", () => {
  assert.equal(translate("not in the table", "ru-RU"), "not in the table");
  assert.equal(translate("toString", "ru-RU"), "toString");
});

test("an unknown placeholder is left as written", () => {
  assert.equal(translate("{n} active", "en", {}), "{n} active");
});

test("every Russian entry keeps the placeholders of its English key", () => {
  const names = (s) => [...s.matchAll(/\{(\w+)\}/g)].map((m) => m[1]).sort();
  for (const [en, ru] of Object.entries(MESSAGES["ru-RU"])) {
    assert.deepEqual(names(ru), names(en), en);
  }
});

test("review answer labels and kinds are translated for display only", () => {
  const labels = [
    "Yes", "Another <type>", "Remove the link", "Keep both", "Merge",
    "Yes, keep", "Edit", "Delete", "Someone else",
    "Yes, it is this type", "Change type", "Archive", "Keep",
  ];
  for (const en of labels) {
    const ru = translate(en, "ru-RU");
    assert.notEqual(ru, en, `${en} must have a Russian entry`);
  }
  for (const kind of ["relation", "duplicate", "task", "node", "archive"]) {
    assert.notEqual(translate(kind, "ru-RU"), kind, `${kind} must have a Russian entry`);
  }
  // The "<type>" placeholder survives translation so the caller can fill it.
  assert.equal(translate("Another <type>", "ru-RU").includes("<type>"), true);
});

test("review questions are translated for display only", () => {
  for (const en of [
    "What does it belong to?",
    "Do I already have it?",
    "Do you want this task or project?",
    "Do you want to keep this note?",
    "Archive this completed item?",
  ]) {
    const ru = translate(en, "ru-RU");
    assert.notEqual(ru, en, `${en} must have a Russian entry`);
  }
});

test("archive reasons are translated for display only", () => {
  for (const en of [
    "Done", "Cancelled", "Duplicate", "Completed", "Abandoned", "Finished", "Ended",
    "{label} {date} ({days} days ago)",
  ]) {
    const ru = translate(en, "ru-RU");
    assert.notEqual(ru, en, `${en} must have a Russian entry`);
  }
  assert.equal(
    translate("{label} {date} ({days} days ago)", "ru-RU", { label: "Готово", date: "2026-04-28", days: 247 }),
    "Готово 2026-04-28 (247 дн. назад)",
  );
});

test("setup and settings strings are translated for display only", () => {
  for (const en of [
    "Setup",
    "Automatic saving",
    "Ask before saving these types",
    "ask before saving",
    "save",
    "saved",
    "Vault location",
    "Old rules",
    "Agent instructions",
    "Daily summary",
    "App permission",
    "Set up",
    "Test Loci",
    "Test passed",
    "Test failed",
    "setting up…",
    "Vault path",
    "Enter a vault path.",
    "Absolute path, e.g. ~/loci/vault",
    "Changing the vault location does not move existing notes.",
    "New vault",
    "Already a vault",
    "Folder exists (not a vault)",
    "Change",
    "Remove this item",
    "Vault is set",
    "Point Loci at a vault directory with set_vault_root.",
    "Automatic saving is on",
    "Automatic saving is off",
    "The `review_before_save` setting overrides this file and asks before saving every type.",
    "No rules block automatic saving.",
    "Save the agent-instructions text in this app's memory.",
    "Allow the write_vault tool in this app's permissions.",
    "This folder already has files.",
    "Set it up as a vault anyway?",
    "Confirm",
    "No changes to save.",
    "removed type",
    "Dropped unknown ask-first type(s): {list}",
  ]) {
    const ru = translate(en, "ru-RU");
    assert.notEqual(ru, en, `${en} must have a Russian entry`);
  }
});

test("normalizeLanguage accepts the spellings people write", () => {
  assert.equal(normalizeLanguage("ru"), "ru-RU");
  assert.equal(normalizeLanguage("ru_RU"), "ru-RU");
  assert.equal(normalizeLanguage("RU-ru"), "ru-RU");
  assert.equal(normalizeLanguage("en-US"), "en");
  assert.equal(normalizeLanguage("de"), null);
  assert.equal(normalizeLanguage(undefined), null);
});
