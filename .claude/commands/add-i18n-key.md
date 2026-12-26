---
description: Add a UI string to all 6 locale files
argument-hint: "[key \"English text\"]"
---

Add the translation key and text: $ARGUMENTS

1. Files: `frontend/src/locales/{en,de,fr,es,it,ja}/translation.json`. Keys are flat dotted
   strings (`"nav.settings"`).
2. Check that the key does not exist yet (search `en`).
3. In each of the 6 files insert the key after the last key with the same prefix. Don't
   re-sort or reformat the file, and don't read it whole: search for the prefix.
4. Translate the text for each language; don't copy the English text.
5. Placeholders use single braces (`{name}`). No ICU plural syntax.
6. Use it with `const { t } = useTranslation()` inside the component.
7. Run `npm run check:i18n` in `frontend/`.
