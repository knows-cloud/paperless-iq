import { useQuery } from "@tanstack/react-query";
import { api, type FireflyCounterparty } from "../../api";

const CARD_PREFIX = /^(visa|mastercard|maestro|girocard|sumup|zettle|izettle|sq|paypal|lastschrift|kartenzahlung|ec)\b[\s*.:/-]*/i;

/** Lower is cleaner: no card prefix, few digits, not all caps, short. */
function score(name: string): number {
  const digits = (name.match(/\d/g) ?? []).length;
  const letters = name.replace(/[^a-zA-ZäöüÄÖÜß]/g, "");
  const shouting = letters.length > 3 && letters === letters.toUpperCase() ? 1 : 0;
  return (CARD_PREFIX.test(name) ? 100 : 0) + digits * 10 + shouting * 5 + name.length / 100;
}

/** The most "canonical-looking" of several names, used as the default for a merged account. */
export function cleanestName(names: string[]): string {
  return [...names].sort((a, b) => score(a) - score(b))[0] ?? "";
}

/** All counterparties (cached list from the Counterparties tab). */
export function useCounterparties(): FireflyCounterparty[] {
  const q = useQuery({ queryKey: ["ff-counterparties"], queryFn: () => api.getFireflyCounterparties(), staleTime: 60_000 });
  return q.data?.accounts ?? [];
}

export function findByName(accounts: FireflyCounterparty[], type: string, name: string): FireflyCounterparty | undefined {
  const n = name.trim().toLocaleLowerCase();
  return n ? accounts.find(a => a.type === type && a.name.toLocaleLowerCase() === n) : undefined;
}

/** Spellings implied by card prefixes — same rule as the backend and the import tooling. */
export function prefixVariants(name: string, prefixes: string[]): string[] {
  const lower = name.toLocaleLowerCase();
  if (prefixes.some(p => lower.startsWith(p.toLocaleLowerCase()))) return [];
  const out: string[] = [];
  for (const p of prefixes) {
    const cap = p.charAt(0).toUpperCase() + p.slice(1).toLowerCase();
    for (const v of [p + name, p.toUpperCase() + name.toUpperCase(), cap + name]) if (!out.includes(v)) out.push(v);
  }
  return out;
}

/** Card prefixes from the cached counterparty list. */
export function usePrefixes(): string[] {
  const q = useQuery({ queryKey: ["ff-counterparties"], queryFn: () => api.getFireflyCounterparties(), staleTime: 60_000 });
  return q.data?.prefixes ?? [];
}
