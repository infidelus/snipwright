"""Decimals for the interface, written the way the reader expects.

A German reader expects "1,4 s" and "2,35 GB"; an English one "1.4 s"
(his request, 2026-12-13).  Qt's default locale follows the language
chosen in Settings (ui/i18n.install_language sets it), so this asks Qt.
Group separators are left out - "1234,5 MB", never "1.234,5 MB", which
reads as a different number in each language.

Only for what is SHOWN.  The log is read from problem reports and must
read the same whoever sent it, so anything logged keeps plain "%.1f".
"""


def decimal_point():
    """"," or "." for the interface language in use."""
    try:
        from PySide6.QtCore import QLocale
        return QLocale().decimalPoint() or "."
    except Exception:
        return "."


def decimal(value, places):
    """`value` to `places` decimal places, with the interface's decimal
    point."""
    text = "%.*f" % (places, value)
    point = decimal_point()
    return text.replace(".", point) if point != "." else text
