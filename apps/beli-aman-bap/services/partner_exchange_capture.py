"""Bounded body capture and JSON redaction for callback evidence."""
from __future__ import annotations

import json
import math
from decimal import Decimal


class Capture:
    def __init__(self, limit: int):
        if not isinstance(limit, int):
            raise TypeError("limit must be an integer")
        self.limit = limit
        self.data = bytearray()
        self.length = 0
        self.consumed = False
        self.complete = False

    def feed(self, data: bytes):
        self.consumed = True
        self.length += len(data)
        self.data.extend(data[:max(0, self.limit - len(self.data))])

    def parsed_json(self):
        if not self.consumed:
            return None, "not_consumed"
        if self.length > self.limit:
            return None, "truncated"
        if not self.complete:
            return None, "incomplete"
        if not self.length:
            return None, "empty"

        def invalid_constant(value):
            raise ValueError("nonfinite number")

        def finite_float(value):
            number = float(value)
            if not math.isfinite(number) or (number == 0 and Decimal(value) != 0):
                raise ValueError("unsupported number")
            return number

        def validate(value, depth=0):
            if depth > 64:
                raise ValueError("excessive depth")
            if isinstance(value, str) and ("\u0000" in value or any(0xD800 <= ord(c) <= 0xDFFF for c in value)):
                raise ValueError("unsupported unicode")
            if isinstance(value, dict):
                for key, item in value.items():
                    validate(key, depth + 1)
                    validate(item, depth + 1)
            elif isinstance(value, list):
                for item in value:
                    validate(item, depth + 1)

        def checked_object(pairs):
            for key, item in pairs:
                validate(key)
                validate(item)
            return dict(pairs)

        try:
            value = json.loads(bytes(self.data).decode("utf-8"), parse_constant=invalid_constant,
                               parse_float=finite_float, object_pairs_hook=checked_object)
            validate(value)
            json.dumps(value, allow_nan=False).encode("utf-8")
            return value, "parsed_null" if value is None else "parsed"
        except (ValueError, UnicodeError, RecursionError, ArithmeticError):
            return None, "invalid_or_unrepresentable_json"

    def snapshot(self, headers=None) -> dict:
        _, parse_status = self.parsed_json()
        return {"json_parse_status": parse_status, "headers": dict(headers or {}),
                "length": self.length if self.complete else None,
                "observed_length": self.length, "captured_length": len(self.data),
                "complete": self.complete, "not_consumed": not self.consumed,
                "truncated": self.length > self.limit, "redacted": False,
                "encoding": "raw-bytes", "omission": "not_consumed" if not self.consumed else None}


_SECRET_KEYS = frozenset({"password", "passwd", "secret", "clientsecret", "token", "accesstoken", "refreshtoken",
                          "idtoken", "apikey", "apisecret", "otp", "otpcode", "pin", "cvv", "cvc", "cvn",
                          "privatekey", "authorization", "sessiontoken", "webhooktoken", "callbacktoken"})
_ACCOUNT_KEYS = frozenset({"accountnumber", "accountno", "bankaccount", "bankaccountnumber", "bankaccountno",
                           "beneficiaryaccountno", "beneficiaryaccountnumber", "destinationaccountno",
                           "cardnumber", "pan", "nik", "ktp", "virtualaccountno", "vanumber"})
_SECRET_SUFFIXES = ("secret", "token", "password", "passwd", "apikey", "privatekey")
REDACTED = "[redacted]"


def _norm(key: str) -> str:
    return "".join(ch for ch in key.lower() if ch.isalnum())


def _is_secret(key: str) -> bool:
    return key in _SECRET_KEYS or key.endswith(_SECRET_SUFFIXES)


def _mask_tail(value) -> str:
    value = str(value)
    return "*" * max(0, len(value) - 4) + value[-4:] if len(value) > 4 else "*" * len(value)


def redact_json(value, depth: int = 0):
    """Return a redacted JSON copy and whether any targeted redaction occurred."""
    if depth > 64:
        return value, False
    if isinstance(value, dict):
        out, changed = {}, False
        for key, item in value.items():
            normalized = _norm(str(key))
            if _is_secret(normalized) and item not in (None, ""):
                out[key], changed = REDACTED, True
            elif normalized in _ACCOUNT_KEYS and isinstance(item, (str, int)) and item != "":
                out[key], changed = _mask_tail(item), True
            else:
                out[key], sub = redact_json(item, depth + 1)
                changed = changed or sub
        return out, changed
    if isinstance(value, list):
        result, changed = [], False
        for item in value:
            redacted, sub = redact_json(item, depth + 1)
            result.append(redacted)
            changed = changed or sub
        return result, changed
    return value, False
