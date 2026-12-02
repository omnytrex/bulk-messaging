from decimal import Decimal
import re
from typing import Any


def normalize_phone_number(value: Any) -> str:
    phone = str(value).strip()
    if not phone:
        return ""

    if re.fullmatch(r"[+]?(?:\d+(?:\.\d*)?|\.\d+)[eE][+-]?\d+", phone):
        phone = format(Decimal(phone), "f").split(".", 1)[0].lstrip("+")

    phone = re.sub(r"[\s().-]", "", phone)
    if phone.startswith("00"):
        return "+" + phone[2:].replace("-", "")
    if phone.startswith("+"):
        return "+" + re.sub(r"\D", "", phone)
    digits = re.sub(r"\D", "", phone)
    return f"+{digits}" if digits else ""
