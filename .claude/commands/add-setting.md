---
description: Checklist for adding a setting (model, service, docs, locales, UI)
argument-hint: "[setting_name and purpose]"
---

Add the setting "$ARGUMENTS". Go through every point; say which ones don't apply and why.
Read `docs/DECISIONS.md` D-13, D-27, D-28 and D-35 first.

1. **Model:** field with type and default in `PaperlessIQConfig` (`backend/models.py`), and
   nowhere else (D-35). Validate user input there. Code reads it as `config.x`.
2. **Migration:** none for a setting. All settings are one JSON blob
   (`SettingsORM.config_json`); the default covers existing rows. Only schema changes need
   Alembic (D-21).
3. **Service** (`backend/settings_service.py`):
   - Optional env seed: `_ENV_MAP`, plus the `PIQ_*` table in `README.md`.
   - Secret: `CREDENTIAL_FIELDS`, `_BYTES_CREDENTIAL_FIELDS` (if `EncryptedBlob`),
     `_ENV_MAP` and the `*_stored` flag in `get_masked` (D-27). The UI sends
     `__REDACTED__` for an untouched field. A secret that belongs to a URL is bound to that
     URL (D-28).
4. **UI:** control with `name="<key>"` in the matching
   `frontend/src/pages/settings/*Tab.tsx`, tooltip via `components/InfoLabel.tsx`. Check
   `handleSubmit` in `SettingsPage.tsx` (D-13): numbers need `Number(…)`; an unchecked
   switch is missing from `FormData`, so set it explicitly or the old `true` survives.
5. **Locales:** every new UI string in all 6 files (`/add-i18n-key`).
6. **Docs:** a row in `docs/SETTINGS.md` (key, default, caveats; say if a change needs a
   re-index).
7. **Tests:** default, validation, and save/load for a secret. Then `/check`.
