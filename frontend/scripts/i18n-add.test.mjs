import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "fs";
import { tmpdir } from "os";
import { join } from "path";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { run } from "./i18n-add.mjs";

let dir;

const path = lang => join(dir, lang, "translation.json");
const read = lang => JSON.parse(readFileSync(path(lang), "utf8"));
const todo = () => JSON.parse(readFileSync(join(dir, "i18n-todo.json"), "utf8"));
const snapshot = () => ["en", "de", "fr"].map(l => readFileSync(path(l), "utf8"));

beforeEach(() => {
  dir = mkdtempSync(join(tmpdir(), "i18n-add-"));
  for (const lang of ["en", "de", "fr"]) {
    mkdirSync(join(dir, lang));
    writeFileSync(path(lang), JSON.stringify({ "b.a": "1", "b.c": "3", "a.z": "9" }));
  }
});

afterEach(() => rmSync(dir, { recursive: true, force: true }));

describe("i18n-add", () => {
  it("sorts within the namespace and lists missing languages", () => {
    run(["b.b", "Two", "--de", "Zwei"], dir);
    expect(Object.keys(read("en"))).toEqual(["b.a", "b.b", "b.c", "a.z"]);
    expect(read("de")["b.b"]).toBe("Zwei");
    expect(read("fr")["b.b"]).toBe("Two");
    expect(todo()).toEqual({ "b.b": ["fr"] });
  });

  it("appends after the namespace, or at the end for a new one", () => {
    run(["b.sub.x", "X"], dir);
    run(["c.a", "C"], dir);
    expect(Object.keys(read("en"))).toEqual(["b.a", "b.c", "b.sub.x", "a.z", "c.a"]);
  });

  it("is idempotent", () => {
    run(["b.b", "Two"], dir);
    const before = snapshot();
    expect(run(["b.b", "Two"], dir)).toContain("unchanged");
    expect(snapshot()).toEqual(before);
  });

  it("refuses to overwrite without --force and writes nothing", () => {
    run(["b.b", "Two"], dir);
    const before = snapshot();
    expect(() => run(["b.b", "Two", "--fr", "Deux"], dir)).toThrow("--force");
    expect(() => run(["b.a", "Other"], dir)).toThrow("--force");
    expect(snapshot()).toEqual(before);
  });

  it("with --force updates placeholders but keeps real translations", () => {
    run(["b.b", "Two", "--de", "Zwei"], dir);
    const report = run(["b.b", "Second", "--force"], dir);
    expect([read("en")["b.b"], read("de")["b.b"], read("fr")["b.b"]]).toEqual([
      "Second",
      "Zwei",
      "Second",
    ]);
    expect(report).toContain("check the kept translations: de");
    run(["b.b", "Second", "--fr", "Deux", "--force"], dir);
    expect(todo()).toEqual({});
  });

  it("rejects bad input", () => {
    expect(() => run(["__proto__", "x"], dir)).toThrow("invalid key");
    expect(() => run(["b.b"], dir)).toThrow("usage");
    expect(() => run(["b.b", "x", "--xx", "y"], dir)).toThrow();
    expect(existsSync(join(dir, "i18n-todo.json"))).toBe(false);
  });
});
