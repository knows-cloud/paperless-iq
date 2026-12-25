import { useState } from "react";
import { Stack, Group, Button, TagsInput, Text, Autocomplete, Alert } from "@mantine/core";
import { IconCheck, IconGitMerge } from "@tabler/icons-react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { api, type FireflyCounterparty } from "../../api";
import { findByName, prefixVariants, useCounterparties, usePrefixes } from "./counterpartyNames";

/** Name, exact spellings, wildcard patterns and excludes of one canonical counterparty. */
export function SpellingsEditor({ a }: { a: FireflyCounterparty }) {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const [name, setName] = useState(a.name);
  const [aliases, setAliases] = useState<string[]>(a.aliases);
  const [patterns, setPatterns] = useState<string[]>(a.patterns);
  const [excludes, setExcludes] = useState<string[]>(a.excludes);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);
  const refresh = () => {
    qc.invalidateQueries({ queryKey: ["ff-counterparties"] });
    qc.invalidateQueries({ queryKey: ["ff-duplicates"] });
  };
  const rename = useMutation({
    mutationFn: () => api.renameFireflyCounterparty(a.id, name.trim()),
    onSuccess: r => { setAliases(r.aliases); setError(null); setSaved(true); refresh(); },
    onError: (e: Error) => setError(e.message),
  });
  const save = useMutation({
    mutationFn: () => api.updateFireflySpellings(a.id, { aliases, patterns, excludes }),
    onSuccess: () => { setError(null); setSaved(true); refresh(); },
    onError: (e: Error) => setError(e.message),
  });
  const accounts = useCounterparties();
  const prefixes = usePrefixes();
  const implied = [...new Set([a.name, ...aliases].flatMap(n => prefixVariants(n, prefixes)))];
  const names = [...new Set(accounts.filter(x => x.type === a.type && x.id !== a.id).map(x => x.name))];
  const existing = findByName(accounts.filter(x => x.id !== a.id), a.type, name);
  const merge = useMutation({
    mutationFn: (target: number) => api.mergeFireflyCounterparties([[a.id, target]]),
    onSuccess: () => { setError(null); qc.invalidateQueries({ queryKey: ["ff-match"] }); setSaved(true); },
    onError: (e: Error) => setError(e.message),
  });
  const same = (x: string[], y: string[]) => x.join("\n") === y.join("\n");
  const dirty = !same(aliases, a.aliases) || !same(patterns, a.patterns) || !same(excludes, a.excludes);
  return (
    <Stack gap="xs" p="xs">
      {error && <Alert color="red" variant="light" withCloseButton onClose={() => setError(null)}>{error}</Alert>}
      <Group align="flex-end" gap="xs">
        <Autocomplete size="xs" w={320} label={t("firefly.spellings.name")} value={name} data={names} limit={10}
          onChange={v => { setName(v); setSaved(false); }} />
        {existing ? (
          <Button size="xs" variant="light" color="orange" leftSection={<IconGitMerge size={14} />} loading={merge.isPending}
            onClick={() => { if (window.confirm(t("firefly.duplicates.confirm", { n: 1, target: existing.name }))) merge.mutate(existing.id); }}>
            {t("firefly.spellings.mergeInto", { target: existing.name })}
          </Button>
        ) : (
          <Button size="xs" variant="light" disabled={!name.trim() || name.trim() === a.name}
            loading={rename.isPending} onClick={() => rename.mutate()}>
            {t("firefly.spellings.rename")}
          </Button>
        )}
      </Group>
      <Text size="xs" c="dimmed">{t(existing ? "firefly.spellings.mergeHint" : "firefly.spellings.renameHint")}</Text>
      {merge.isSuccess && <Text size="xs" c="teal">{t("firefly.spellings.mergeStarted")}</Text>}
      <TagsInput size="xs" label={t("firefly.spellings.aliases")} description={[t("firefly.spellings.aliasesHint"), !a.own && t("firefly.spellings.aliasesApplied")].filter(Boolean).join(" ")}
        value={aliases} onChange={v => { setAliases(v); setSaved(false); }} splitChars={["\n"]} clearable />
      {implied.length > 0 && (
        <Text size="xs" c="dimmed">
          {t("firefly.spellings.implied", { prefixes: prefixes.map(p => `„${p.trim()}“`).join(", ") })}{" "}
          {implied.slice(0, 6).join(" · ")}{implied.length > 6 ? ` · … (+${implied.length - 6})` : ""}
        </Text>
      )}
      {!a.own && <TagsInput size="xs" label={t("firefly.spellings.patterns")} description={t("firefly.spellings.patternsHint")}
        value={patterns} onChange={v => { setPatterns(v); setSaved(false); }} placeholder="*Deliverio*" />}
      {!a.own && (
        <TagsInput size="xs" label={t("firefly.spellings.excludes")} description={t("firefly.spellings.excludesHint")}
          value={excludes} onChange={v => { setExcludes(v); setSaved(false); }} placeholder="*Northgas Tools*" />
      )}
      <Group gap="xs">
        <Button size="xs" leftSection={<IconCheck size={14} />} disabled={!dirty} loading={save.isPending}
          onClick={() => save.mutate()}>
          {t("firefly.spellings.save")}
        </Button>
        {saved && !dirty && <Text size="xs" c="teal">{t("firefly.spellings.saved")}</Text>}
      </Group>
    </Stack>
  );
}
