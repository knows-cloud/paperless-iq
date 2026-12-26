#!/usr/bin/env node
/**
 * Add a UI string to every locale file.
 *
 *   npm run i18n:add -- <key> "<English text>" [--de "…"] [--fr "…"] [--force]
 *
 * Languages without a text get the English one and are listed in
 * src/locales/i18n-todo.json. An existing text is only replaced with --force.
 */

import { existsSync, readFileSync, readdirSync, writeFileSync } from "fs";
import { join, dirname } from "path";
import { fileURLToPath } from "url";
import { parseArgs } from "util";

const LOCALES_DIR = join(dirname(fileURLToPath(import.meta.url)), "../src/locales");
const KEY_PATTERN = /^[A-Za-z][\w-]*(\.[\w-]+)+$/;

const toJson = data => JSON.stringify(data, null, 2) + "\n";

// The files are grouped by namespace, not globally sorted, so sort within the
// closest existing namespace instead of reordering the whole file.
function insert(messages, key, text) {
  const entries = Object.entries(messages);
  const parts = key.split(".");
  let siblings = [];
  for (let n = parts.length - 1; n > 0 && !siblings.length; n--) {
    const prefix = `${parts.slice(0, n).join(".")}.`;
    siblings = entries.flatMap(([k], i) => (k.startsWith(prefix) ? [i] : []));
  }
  const at = siblings.length
    ? (siblings.find(i => entries[i][0] > key) ?? siblings.at(-1) + 1)
    : entries.length;
  entries.splice(at, 0, [key, text]);
  return Object.fromEntries(entries);
}

export function run(args, localesDir = LOCALES_DIR) {
  const langs = readdirSync(localesDir, { withFileTypes: true })
    .filter(d => d.isDirectory())
    .map(d => d.name)
    .sort((a, b) => (a === "en" ? -1 : b === "en" ? 1 : a.localeCompare(b)));
  const { values, positionals } = parseArgs({
    args,
    allowPositionals: true,
    options: {
      force: { type: "boolean" },
      ...Object.fromEntries(langs.filter(l => l !== "en").map(l => [l, { type: "string" }])),
    },
  });
  const [key, english] = positionals;
  const texts = { ...values, en: english };
  if (positionals.length !== 2 || langs.some(l => texts[l] === "")) {
    throw new Error('usage: i18n:add -- <key> "<English text>" [--<lang> "<text>"] [--force]');
  }
  if (!KEY_PATTERN.test(key)) throw new Error(`invalid key "${key}" (expected e.g. "nav.settings")`);

  const files = langs.map(lang => {
    const path = join(localesDir, lang, "translation.json");
    const source = readFileSync(path, "utf8");
    return { lang, path, source, messages: JSON.parse(source) };
  });
  const todoPath = join(localesDir, "i18n-todo.json");
  const todoSource = existsSync(todoPath) ? readFileSync(todoPath, "utf8") : "";
  const todo = todoSource ? JSON.parse(todoSource) : {};

  const current = Object.fromEntries(
    files.filter(f => Object.hasOwn(f.messages, key)).map(f => [f.lang, f.messages[key]])
  );
  const conflicts = langs.filter(
    l => l in current && texts[l] !== undefined && texts[l] !== current[l]
  );
  if (conflicts.length && !values.force) {
    throw new Error(
      `"${key}" already exists with a different text in: ${conflicts.join(", ")} (use --force)`
    );
  }

  const pending = new Set(todo[key]);
  const changed = [];
  for (const { lang, path, source, messages } of files) {
    // A listed language still holding the old English text follows the new one.
    const isPlaceholder = pending.has(lang) && current[lang] === current.en;
    const text = texts[lang] ?? (lang in current && !isPlaceholder ? current[lang] : english);
    if (texts[lang] !== undefined) pending.delete(lang);
    else if (!(lang in current)) pending.add(lang);

    const next = toJson(
      lang in current ? { ...messages, [key]: text } : insert(messages, key, text)
    );
    if (next !== source) {
      writeFileSync(path, next);
      changed.push(lang);
    }
  }

  if (pending.size) todo[key] = [...pending].sort();
  else delete todo[key];
  const nextTodo = toJson(Object.fromEntries(Object.entries(todo).sort()));
  if (nextTodo !== todoSource && (todoSource || pending.size)) writeFileSync(todoPath, nextTodo);

  const report = [changed.length ? `${key}: written to ${changed.join(", ")}` : `${key}: unchanged`];
  if (pending.size) report.push(`to translate (i18n-todo.json): ${todo[key].join(", ")}`);
  const stale = changed.includes("en") && "en" in current
    ? langs.filter(l => l in current && texts[l] === undefined && !pending.has(l))
    : [];
  if (stale.length) report.push(`English changed, check the kept translations: ${stale.join(", ")}`);
  return report.join("\n");
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  try {
    console.log(run(process.argv.slice(2)));
  } catch (error) {
    console.error(error.message);
    process.exit(1);
  }
}
