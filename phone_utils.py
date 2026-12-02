import re
from typing import Any

import phonenumbers


def normalize_phone_number(value: Any, *, region: str | None = None) -> str:
    phone = str(value).strip()
    if not phone:
        return ""

    if re.fullmatch(r"[+]?(?:\d+(?:\.\d*)?|\.\d+)[eE][+-]?\d+", phone):
        return phone

    if region:
        try:
            parsed = phonenumbers.parse(phone, region.upper())
        except phonenumbers.NumberParseException:
            return phone
        if phonenumbers.is_valid_number(parsed):
            return phonenumbers.format_number(
                parsed,
                phonenumbers.PhoneNumberFormat.E164,
            )
        return phone

    phone = re.sub(r"[\s().-]", "", phone)
    if phone.startswith("00"):
        return "+" + phone[2:].replace("-", "")
    if phone.startswith("+"):
        return "+" + re.sub(r"\D", "", phone)
    digits = re.sub(r"\D", "", phone)
    return f"+{digits}" if digits else ""
