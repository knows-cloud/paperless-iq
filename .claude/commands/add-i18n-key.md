---
description: Add a UI string to all 6 locale files
argument-hint: "[key \"English text\"]"
---

Add the translation key and text: $ARGUMENTS

1. Keys are flat dotted strings (`"nav.settings"`). Don't read or edit the
   `translation.json` files by hand.
2. Translate the text for each language; don't copy the English text.
3. In `frontend/` run (the `--` matters, npm swallows the flags without it):
   `npm run i18n:add -- <key> "English" --de "…" --fr "…" --es "…" --it "…" --ja "…"`
4. It refuses to change an existing text. Only add `--force` if replacing it is intended.
5. Placeholders use single braces (`{name}`). No ICU plural syntax.
6. Use it with `const { t } = useTranslation()` inside the component.
7. Run `npm run check:i18n` in `frontend/`.
