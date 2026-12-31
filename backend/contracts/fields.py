"""Names and option labels of the contract custom fields, exactly as in Paperless-NGX."""

from __future__ import annotations

CONTRACT_END = "Vertragsende"  # date: end of the current term
NOTICE_PERIOD = "Kündigungsfrist"  # select
RENEWAL = "Verlängerung"  # string, may become a select
CONTRACT_NUMBER = "Vertragsnummer"  # string, as printed
STATUS = "Vertragsstatus"  # select

FIELDS = (CONTRACT_END, NOTICE_PERIOD, RENEWAL, CONTRACT_NUMBER, STATUS)

NOTICE_12_MONTHS = "12 Monate"
NOTICE_6_MONTHS = "6 Monate"
NOTICE_3_MONTHS = "3 Monate"
NOTICE_1_MONTH = "1 Monat"
NOTICE_14_DAYS = "14 Tage"
NOTICE_1_DAY = "1 Tag"

RENEWAL_12_MONTHS = "12 Monate"
RENEWAL_24_MONTHS = "24 Monate"
RENEWAL_MONTHLY = "monatlich"
RENEWAL_ENDS = "endet automatisch"
RENEWAL_OPEN_ENDED = "unbefristet"

STATUS_ACTIVE = "aktiv"
STATUS_INACTIVE = "inaktiv"

# The labels of the fields that only take these.
OPTIONS = {
    NOTICE_PERIOD: (
        NOTICE_12_MONTHS,
        NOTICE_6_MONTHS,
        NOTICE_3_MONTHS,
        NOTICE_1_MONTH,
        NOTICE_14_DAYS,
        NOTICE_1_DAY,
    ),
    RENEWAL: (
        RENEWAL_12_MONTHS,
        RENEWAL_24_MONTHS,
        RENEWAL_MONTHLY,
        RENEWAL_ENDS,
        RENEWAL_OPEN_ENDED,
    ),
    STATUS: (STATUS_ACTIVE, STATUS_INACTIVE),
}

# Tag for a document with a field that is mentioned but not certain.
REVIEW_TAG = "Fristen prüfen"
