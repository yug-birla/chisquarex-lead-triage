"""Free / personal email provider domains (PS §2.3 examples: gmail.com, yahoo.com, outlook.com).

Exact-match list on purpose: a domain is only "free" if listed here. Unknown domains are treated
as business domains and must still pass live DNS/MX verification before counting as verified.
"""

from __future__ import annotations

FREE_EMAIL_DOMAINS: frozenset[str] = frozenset(
    {
        # Google
        "gmail.com", "googlemail.com",
        # Yahoo
        "yahoo.com", "yahoo.co.in", "yahoo.in", "yahoo.co.uk", "yahoo.ca", "yahoo.com.au",
        "yahoo.de", "yahoo.fr", "yahoo.es", "yahoo.it", "yahoo.co.jp", "ymail.com",
        "rocketmail.com",
        # Microsoft
        "outlook.com", "outlook.in", "hotmail.com", "hotmail.co.uk", "hotmail.fr", "hotmail.de",
        "hotmail.it", "live.com", "live.in", "live.co.uk", "msn.com", "passport.com",
        # Apple
        "icloud.com", "me.com", "mac.com",
        # Others
        "aol.com", "aim.com", "proton.me", "protonmail.com", "pm.me", "gmx.com", "gmx.net",
        "gmx.de", "mail.com", "email.com", "yandex.com", "yandex.ru", "zohomail.com",
        "zohomail.in", "rediffmail.com", "tutanota.com", "tuta.io", "fastmail.com",
        "hushmail.com", "mail.ru", "inbox.com", "qq.com", "163.com", "126.com",
        "web.de", "libero.it", "orange.fr", "btinternet.com", "comcast.net", "att.net",
        "verizon.net", "sbcglobal.net",
    }
)  # fmt: skip


def is_free_email_domain(domain: str) -> bool:
    return domain.strip().lower().rstrip(".") in FREE_EMAIL_DOMAINS
