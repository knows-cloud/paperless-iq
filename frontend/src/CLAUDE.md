# Frontend — local rules

General rules: root `CLAUDE.md`.

- HTTP calls go through `api.ts`.
- Strings: `const { t } = useTranslation()`, never a module-level `t` import.
  Placeholders use single braces (`{name}`); no ICU plural syntax.
- New keys: `npm run i18n:add -- <key> "English" --de "…" --fr "…" --es "…" --it "…" --ja "…"`
  (the `--` matters) instead of editing the 6 files in `locales/`, then `npm run check:i18n`.
  Languages left out get the English text and are listed in `locales/i18n-todo.json`;
  translating one later needs `--force`, which also removes it from the list.
- Settings fields with a tooltip use `components/InfoLabel.tsx`.
- `pages/SettingsPage.tsx` owns the form state and `handleSubmit` (save order: D-13).
  `pages/settings/*Tab.tsx` receive values and setters as props (D-10). Don't add queries
  or API calls to a tab; the existing exceptions are `AccessControlTab`, `MemoriesTab`,
  `FireflyTab` and `PromptsFieldsTab`, and `DiscoveryFields` (part of `AIProviderTab`).
- Constants shared by the page and a tab live in `pages/settings/constants.ts`.

## Tests

vitest + Testing Library (jsdom), `*.test.tsx` next to the code, for logic, not looks (no
snapshots). Render pages with `test/render.tsx` and mock `../api`. To type into a Mantine
`Select`, `focus()` the input first: it ignores changes of an unfocused one. Don't use
`MantineProvider env="test"`: it unmounts inactive tabs, while the app mounts all settings
tabs shortly after load, so their fields are part of every save.
