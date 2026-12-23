"""Render public metric declarations from committed benchmark records."""

from decimal import ROUND_HALF_UP, Decimal


def declaration(conditions):
    conditions = conditions or {}
    return {key: conditions[key] for key in ("primary_metric", "metrics", "grading_metering") if key in conditions}


def format_value(value, definition, *, delta=False):
    if value is None:
        return "—"
    number = Decimal(str(value))
    style = definition.get("format", "number")
    if style == "percent":
        rendered = (number * 100).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
        if delta:
            return f"{rendered:+.2f} 个百分点"
        return f"{rendered:.2f}%"
    if style == "integer":
        number = number.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    if number == 0:
        number = abs(number)
    rendered = format(number.normalize(), "+f" if delta else "f")
    unit = definition.get("unit")
    return f"{rendered} {unit}" if unit else rendered


def formatted_scores(evaluation, *, details=False):
    if not evaluation:
        return {}
    conditions = evaluation.get("conditions") or {}
    primary = conditions.get("primary_metric")
    definitions = conditions.get("metrics", {})
    scores = evaluation.get("metrics") or {}
    ordered = sorted(definitions, key=lambda key: (key != primary, key))
    return {
        key: dict(label=definitions[key]["label"], value=format_value(scores.get(key), definitions[key]))
        for key in ordered
        if (details or key == primary or definitions[key].get("visibility", "summary") == "summary")
    }
