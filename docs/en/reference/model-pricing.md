# Model pricing specification

This reference documents the lookup precedence, YAML schema, pricing modes, and validation rules used by Co-RSI for token cost estimation. For conceptual context, see [Evaluation and comparison](../explanation/evaluation-and-comparison.md). For a starter file, see [model_prices.example.yaml](../../../corsi/substrate/model/model_prices.example.yaml).

## Lookup precedence

| Priority | Source | Behavior |
| --- | --- | --- |
| 1 | `loop.budget.price_file` or `UsageMeter(..., price_file=...)` | Missing or invalid explicit paths fail loudly with the path |
| 2 | `CORSI_PRICES_FILE` environment variable | Used when no explicit path is provided |
| 3 | `${XDG_CONFIG_HOME:-~/.config}/corsi/model_prices.yaml` | Auto-created on first read with `unit: per_million_tokens` and `providers: {}` |

## YAML schema fields

| Path | Type | Required | Constraints |
| --- | --- | --- | --- |
| `unit` | string | Yes | Fixed to `per_million_tokens` |
| `providers.<channel>.models.<model>.currency` | string | Yes | Currency code; totals aggregate per currency without FX conversion |
| `...pricing.mode` | string | Yes | `fixed` or `request_tier` |
| `...pricing.rates` | mapping | Required for `fixed` | Keys: `input`, `cache_read`, `cache_write`, `output` |
| `...pricing.tiers` | list | Required for `request_tier` | Strictly increasing `up_to_input_tokens`; final tier may be `null` (unbounded) |

All rate values are non-negative decimal strings: `"0"` means free and `null` means unknown. `input` excludes cached tokens.

## Pricing mode examples

### `fixed` mode

```yaml
unit: per_million_tokens
providers:
  openai:
    models:
      gpt-4o-mini:
        currency: USD
        pricing:
          mode: fixed
          rates:
            input: "0.15"
            cache_read: "0.075"
            cache_write: null
            output: "0.60"
```

### `request_tier` mode

```yaml
unit: per_million_tokens
providers:
  example:
    models:
      tiered-model:
        currency: USD
        pricing:
          mode: request_tier
          tiers:
            - up_to_input_tokens: 128000
              rates:
                input: "1.00"
                cache_read: "0.10"
                cache_write: "1.25"
                output: "4.00"
            - up_to_input_tokens: null
              rates:
                input: "2.00"
                cache_read: "0.20"
                cache_write: "2.50"
                output: "8.00"
```

`request_tier` selects one tier using total input tokens (including cache). All four token categories for that request are billed at the selected tier's rates without marginal slicing. Unknown input volume or volume above a finite last tier yields an unknown cost.

## Validation and persistence rules

- **Exact matching**: prices match strictly by channel and model name with no time-of-day or transport switching.
- **Unknown rates**: zero-usage categories do not require a rate; non-zero usage with an unknown rate leaves the total cost incomplete while preserving known subtotals.
- **Frozen across resume**: new runs validate and snapshot the price table at `preparation/prices.yaml`; resume reuses those exact saved bytes.
- **Rejected legacy inputs**: flat schemas and legacy tier formats are rejected, along with duplicate keys, invalid decimal strings, missing categories, and non-increasing tier bounds.
- **Scope**: only the four token categories are estimated; cache storage duration and per-call tool fees are excluded.
