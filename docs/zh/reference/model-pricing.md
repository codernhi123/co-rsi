# 模型报价规范

本页说明 Co-RSI 模型成本估算使用的报价文件查找顺序、YAML 结构、档位计价规则与校验约束。概念背景见[评估、版本比较与结果解释](../explanation/evaluation-and-comparison.md)；完整示例见 [model_prices.example.yaml](../../../corsi/substrate/model/model_prices.example.yaml)。

## 报价文件查找顺序

| 优先级 | 来源 | 行为说明 |
| --- | --- | --- |
| 1 | `loop.budget.price_file` 或 `UsageMeter(..., price_file=...)` | 显式路径缺失或无效时直接报错并指出路径 |
| 2 | 环境变量 `CORSI_PRICES_FILE` | 未显式指定时读取该路径 |
| 3 | `${XDG_CONFIG_HOME:-~/.config}/corsi/model_prices.yaml` | 首次读取时自动创建含 `unit: per_million_tokens` 与 `providers: {}` 的空表 |

## YAML Schema 字段

| 路径 | 类型 | 必填 | 约束说明 |
| --- | --- | --- | --- |
| `unit` | string | 是 | 固定为 `per_million_tokens` |
| `providers.<channel>.models.<model>.currency` | string | 是 | 币种标识；汇总按所选币种进行，不自动换汇 |
| `...pricing.mode` | string | 是 | `fixed`（固定单价）或 `request_tier`（按输入总量分档） |
| `...pricing.rates` | mapping | `mode: fixed` 时必填 | 含 `input`、`cache_read`、`cache_write`、`output` 四类单价 |
| `...pricing.tiers` | list | `mode: request_tier` 时必填 | 按 `up_to_input_tokens` 严格递增排列，末档可为 `null` 表示无上限 |

四类单价均使用非负十进制字符串：`"0"` 表示免费，`null` 表示未知。`input` 表示不含缓存的普通输入量。

## 计价模式示例

### `fixed` 模式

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

### `request_tier` 模式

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

`request_tier` 使用包含缓存的完整输入量选择档位，整次请求的四类 Token 均按该档单价计算，不做分段累进。输入量未知或超过有限末档时，费用记为未知。

## 校验与持久化约束

- **严格匹配**：价格严格按渠道与模型名匹配，不根据时段或请求方式自动切换。
- **未知单价处理**：某分类用量为零时不需要该分类单价；否则未知单价会导致总费用不完整，同时保留已知小计。
- **冻结与恢复**：新运行在首次加载报价时完成校验并保存为 `preparation/prices.yaml`；中断恢复沿用已保存的字节。
- **拒绝旧格式与非法配置**：旧的平铺结构和旧版档位格式已不再接受；重复键、非法单价、缺失类别或非递增区间会直接报错。
- **计费范围**：当前仅估算四类 Token 费用，不含缓存存储时长费或工具按次收费。
