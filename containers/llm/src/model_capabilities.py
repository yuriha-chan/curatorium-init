"""Provider, wire API and model-specific context capabilities."""
import json
import re
from pathlib import Path

DATABASE = Path(__file__).with_name("model_capabilities.jsonl")


def capabilities(provider, api, model):
    with DATABASE.open(encoding="utf-8") as stream:
        for line in stream:
            if not line.strip():
                continue
            row = json.loads(line)
            if row["provider"] == provider and row["api"] == api and re.fullmatch(row["model"], model):
                return {key: row[key] for key in ("reasoningValidatesPrefix", "systemRole", "systemInstructionsAfterContext")}
    return {"reasoningValidatesPrefix": None, "systemRole": "developer" if api == "responses" else "system",
            "systemInstructionsAfterContext": False}
