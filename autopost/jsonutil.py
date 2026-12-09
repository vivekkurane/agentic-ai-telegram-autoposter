from __future__ import annotations

import json
import re


def extract_json(raw: str) -> dict:
    """Parse the JSON object in a model reply, tolerating code fences and chatter around it.

    Raises ValueError (json.JSONDecodeError is one) when there is no usable object.
    """
    text = raw.strip()
    text = re.sub(r"^```[a-zA-Z]*\s*\n", "", text)
    text = re.sub(r"\n```\s*$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("no JSON object found")
    data = json.loads(text[start : end + 1])
    if not isinstance(data, dict):
        raise ValueError("the JSON reply must be an object")
    return data
