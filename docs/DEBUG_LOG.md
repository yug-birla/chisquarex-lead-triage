# Debug log

Real failures found during implementation, recorded as they happen. `DECISIONS.md` picks its "real bug" from this log only, so every entry must describe something that actually happened.

Format: `## YYYY-MM-DD HH:MM IST — title`, followed by **Symptom**, **Root cause**, **Fix** and **Evidence** (the test or commit).

---

## 2026-12-02 14:45 IST — Invalid extracted email crashed the domain guard

- **Symptom:** `test_invalid_email_syntax_is_nulled` raised `IndexError: list index out of range` in `normalize_extraction` when the model returned `email: "rohan at acmelogistics"`.
- **Root cause:** After email syntax validation failed, the code recorded an `EMAIL_INVALID_SYNTAX` normalization but did not reset the local `email` variable. The company-domain guard then ran `email.rsplit("@", 1)[1]` on the invalid string, which contains no `@`. In production, malformed model output for the email field would have crashed the pipeline instead of degrading to `email = null`.
- **Fix:** Set `email = None` in the invalid-syntax branch, so the recorded normalization and the value that is actually used always agree.
- **Evidence:** `backend/tests/unit/test_extraction.py::test_invalid_email_syntax_is_nulled` (fails before the fix, passes after it).
