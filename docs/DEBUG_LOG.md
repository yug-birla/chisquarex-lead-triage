# Debug log

Real failures found during implementation, recorded as they happen. `DECISIONS.md` picks its "real bug" from this log only, so every entry must describe something that actually happened.

Format: `## YYYY-MM-DD HH:MM IST — title`, followed by **Symptom**, **Root cause**, **Fix** and **Evidence** (the test or commit).

---

## 2026-12-02 14:45 IST — Invalid extracted email crashed the domain guard

- **Symptom:** `test_invalid_email_syntax_is_nulled` raised `IndexError: list index out of range` in `normalize_extraction` when the model returned `email: "rohan at acmelogistics"`.
- **Root cause:** After email syntax validation failed, the code recorded an `EMAIL_INVALID_SYNTAX` normalization but did not reset the local `email` variable. The company-domain guard then ran `email.rsplit("@", 1)[1]` on the invalid string, which contains no `@`. In production, malformed model output for the email field would have crashed the pipeline instead of degrading to `email = null`.
- **Fix:** Set `email = None` in the invalid-syntax branch, so the recorded normalization and the value that is actually used always agree.
- **Evidence:** `backend/tests/unit/test_extraction.py::test_invalid_email_syntax_is_nulled` (fails before the fix, passes after it).

## 2026-12-02 14:58 IST — Invalid production config would have printed the operator secret

- **Symptom:** `test_secrets_never_appear_in_repr_or_errors` failed: with a too-short `OPERATOR_SECRET`, the `ValidationError` text contained the secret's raw value.
- **Root cause:** Pydantic includes `input_value` (the whole raw settings input, before `SecretStr` wrapping) in validation error messages for model-level validators. On a misconfigured deploy, the startup traceback in the Render or GitHub Actions logs would have exposed `OPERATOR_SECRET`, the database URL password or LLM keys.
- **Fix:** Set `hide_input_in_errors=True` on the `Settings` model config. Error messages still name the failing setting but no longer echo any input.
- **Evidence:** `backend/tests/unit/test_config.py::test_secrets_never_appear_in_repr_or_errors` (fails before the fix, passes after it).

## 2026-12-02 15:14 IST — Config test passed locally but failed in GitHub Actions CI

- **Symptom:** The first GitHub Actions run (`f67e53f`) failed at `pytest`. Reproduced under `python:3.12-slim` with CI's environment: `test_dev_defaults_need_no_secrets` asserted `app_env == "dev"` but got `"test"`.
- **Root cause:** `Settings` reads the process environment. The CI workflow sets `APP_ENV=test` for the integration database, so the "defaults" test was really testing the runner's environment. Locally the variable was unset, which hid the problem.
- **Fix:** An autouse fixture in `tests/unit/test_config.py` removes every `Settings` field's environment variable, so config tests are hermetic.
- **Evidence:** Same suite under Python 3.12 with `APP_ENV=test`: 193 passed.
