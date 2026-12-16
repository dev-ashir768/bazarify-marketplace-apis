"""Phone number normalisation shared by checkout and customer profiles."""

import re


def normalize_phone(value: str) -> str:
    """Pakistani mobile numbers to +92XXXXXXXXXX; other international numbers kept as +<digits>."""
    digits = re.sub(r"\D", "", value)
    if digits.startswith("0092"):
        digits = digits[2:]
    if digits.startswith("03") and len(digits) == 11:
        digits = "92" + digits[1:]
    if not 10 <= len(digits) <= 15:
        raise ValueError("enter a valid phone number, e.g. 03001234567")
    return "+" + digits
