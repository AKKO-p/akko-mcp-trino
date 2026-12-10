"""The SIEM examples (examples/siem) and the mapping table of the audit guide say the same thing.

The examples themselves run on lines the server wrote in the integration checks
(integration/trace/siem); here, without Vector or the Collector: the table of docs/en/audit.md
and docs/fr/audit.md names fields of the audit schema, the fields each example maps are those the
table maps, and the lines of Vector's own tests are lines of the schema.
"""

import json
import re
from pathlib import Path

import jsonschema

ROOT = Path(__file__).resolve().parent.parent
SIEM = ROOT / "examples" / "siem"
VECTOR = (SIEM / "vector.yaml").read_text()
COLLECTOR = (SIEM / "otel-collector.yaml").read_text()
SCHEMA = json.loads((ROOT / "docs" / "audit-schema-v2.json").read_text())


def _table(language: str) -> dict[str, tuple[str, str, str]]:
    """The mapping table of the audit guide: a line's field, its ECS, OCSF and OTel cells."""
    text = (ROOT / "docs" / language / "audit.md").read_text()
    start = text.index("| `ts` | `@timestamp`")
    rows = {}
    for line in text[start:].splitlines():
        if not line.startswith("| `"):
            break
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        rows[cells[0].strip("`")] = (cells[1], cells[2], cells[3])
    return rows


def _mapped(transform: str) -> set[str]:
    """The fields the remap ``transform`` of the Vector example maps, its ``mapped`` list."""
    source = VECTOR[VECTOR.index(f"  {transform}:\n    type: remap") :]
    names = source[source.index("mapped = [") : source.index("]", source.index("mapped = ["))]
    return set(re.findall(r'"([a-z_]+)"', names))


def _otel_attributes() -> dict[str, set[str]]:
    """The attributes the Collector example sets, by the line's field each one comes from."""
    found: dict[str, set[str]] = {}
    for target, field in re.findall(
        r'set\(log\.attributes\["([a-z_.]+)"\], log\.attributes\["([a-z_]+)"\]\)', COLLECTOR
    ):
        found.setdefault(field, set()).add(target)
    return found


def _names(rows: dict[str, tuple[str, str, str]]) -> dict[str, list[list[str]]]:
    return {
        field: [re.findall(r"`([^`]+)`", cell) for cell in cells] for field, cells in rows.items()
    }


def test_the_table_names_fields_of_the_schema_the_same_in_both_languages():
    rows = _table("en")
    assert set(rows) <= set(SCHEMA["properties"])
    assert _names(_table("fr")) == _names(rows)


def test_vector_maps_to_ecs_the_fields_the_table_maps_and_keeps_the_others():
    rows = _table("en")
    kept = {field for field, (ecs, _, _) in rows.items() if ecs == f"`akko_mcp_trino.{field}`"}
    assert _mapped("ecs") == set(rows) - kept
    for field in _mapped("ecs"):
        assert f"line.{field}" in VECTOR


def test_vector_maps_to_ocsf_the_fields_the_table_maps_and_keeps_the_others():
    rows = _table("en")
    kept = {field for field, (_, ocsf, _) in rows.items() if ocsf == f"`unmapped.{field}`"}
    assert _mapped("ocsf") == set(rows) - kept


def test_the_collector_sets_the_attributes_the_table_names():
    rows = _table("en")
    attributes = _otel_attributes()
    for field, targets in attributes.items():
        for target in targets:
            assert f"`{target}`" in rows[field][2], (field, target)
    for field, (_, _, otel) in rows.items():
        named = set(re.findall(r"`([a-z_.]+)`", otel)) - {field}
        assert named == attributes.get(field, set()), field


def test_the_lines_of_the_vector_tests_are_lines_of_the_schema():
    lines = [json.loads(m) for m in re.findall(r"message: '(\{.*\})'", VECTOR)]
    assert {line["event"] for line in lines} == {"tool_call", "refused", "server_start"}
    for line in lines:
        jsonschema.validate(line, SCHEMA)
