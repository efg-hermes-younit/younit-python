"""The guides in younit/guides/en/ only name methods and model fields that exist in the code."""

from __future__ import annotations

import inspect
import re
import typing
from pathlib import Path

import pytest

from younit.client import Client
from younit.mcp_server import server as mcp_server
from younit.models import account, funds, market_data, orders, portfolio, streaming
from younit.streaming.client import StreamingClient

GUIDES = Path(mcp_server.__file__).resolve().parents[1] / "guides" / "en"
GUIDE_PATHS = sorted(GUIDES.glob("*.md"))

# Common variable names in the guides, mapped to the model they hold.
VARIABLE_MODELS = {
    "quote": "Quote",
    "info": "Quote",
    "order": "Order",
    "fund": "Fund",
    "position": "Position",
    "holding": "Position",
    "fund_position": "FundPosition",
}


def _model_attributes() -> dict[str, set[str]]:
    """Public attributes of every model class: pydantic fields, slots and properties."""
    found: dict[str, set[str]] = {}
    for module in (account, funds, market_data, orders, portfolio, streaming):
        for name, cls in inspect.getmembers(module, inspect.isclass):
            if cls.__module__ != module.__name__:
                continue
            attrs = set(getattr(cls, "model_fields", {}))
            attrs |= {s for s in getattr(cls, "__slots__", ()) if not s.startswith("_")}
            attrs |= {
                n for n, v in inspect.getmembers(cls) if isinstance(v, property) or callable(v)
            }
            attrs |= set(getattr(cls, "__dataclass_fields__", {}))
            found[name] = {a for a in attrs if not a.startswith("_")}
    return found


MODELS = _model_attributes()
CLIENT_NAMES = {n for n in dir(Client) if not n.startswith("_")}
STREAMING_NAMES = {n for n in dir(StreamingClient) if not n.startswith("_")}


def _code(text: str) -> list[tuple[int, str]]:
    """(line number, code) for every inline code span and fenced code block line."""
    out: list[tuple[int, str]] = []
    fenced = False
    for number, line in enumerate(text.splitlines(), start=1):
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        if fenced:
            out.append((number, line))
        else:
            out.extend((number, span) for span in re.findall(r"`([^`]+)`", line))
    return out


def _problems(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8")
    problems: list[str] = []
    where = path.name
    for number, code in _code(text):
        for name in re.findall(r"\bclient\.streaming\.(\w+)\s*\(", code):
            if name not in STREAMING_NAMES:
                problems.append(f"{where}:{number}: client.streaming.{name}( does not exist")
        for name in re.findall(r"\bclient\.(?!streaming\.)(\w+)\b", code):
            if name not in CLIENT_NAMES:
                problems.append(f"{where}:{number}: client.{name} does not exist")
        for owner, attr in re.findall(r"\b([A-Za-z_]\w*)\.([a-z_]\w*)\b", code):
            model = owner if owner in MODELS else VARIABLE_MODELS.get(owner)
            if model is not None and attr not in MODELS[model]:
                problems.append(f"{where}:{number}: {owner}.{attr} is not a {model} attribute")
    # Model tables: | `Quote` | `symbol`, `last`, ... |
    for number, line in enumerate(text.splitlines(), start=1):
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 2:
            continue
        head = re.fullmatch(r"`(\w+)`", cells[0])
        if head is None or head.group(1) not in MODELS:
            continue
        model = head.group(1)
        for attr in re.findall(r"`(\w+)`", cells[1]):
            if attr not in MODELS[model]:
                problems.append(f"{where}:{number}: `{attr}` is not a {model} field")
    return problems


@pytest.mark.parametrize("path", GUIDE_PATHS, ids=lambda p: p.name)
def test_guide_names_exist_in_the_code(path: Path) -> None:
    assert _problems(path) == []


def test_the_checker_catches_wrong_names(tmp_path: Path) -> None:
    sample = tmp_path / "sample.md"
    sample.write_text(
        'Use `client.quotes("COMI")` and `client.streaming.subscribe_ticks(x)`.\n'
        "Read `quote.price` and `Order.status_label`.\n"
        "| `Fund` | `nav`, `navigation` |\n"
        "```python\norder = client.bye('COMI', 1)\n```\n",
        encoding="utf-8",
    )
    found = "\n".join(_problems(sample))
    for wrong in (
        "client.quotes",
        "client.streaming.subscribe_ticks(",
        "quote.price",
        "Order.status_label",
        "`navigation`",
        "client.bye",
    ):
        assert wrong in found


def test_every_guide_is_served_and_topics_match_the_tool() -> None:
    assert {p.name for p in GUIDE_PATHS} == set(mcp_server.GUIDE_FILES.values())
    assert set(mcp_server.GUIDE_TOPICS.values()) <= set(mcp_server.GUIDE_FILES.values())
    assert set(typing.get_args(mcp_server.GuideTopic)) == set(mcp_server.GUIDE_TOPICS)
