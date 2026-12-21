# <模块或主题名称，例如：沙箱与准入控制 SPI>

<一句话客观说明本参考页覆盖的公开 API 范围与事实来源；注明不收录内部辅助函数。>

## `<源码路径，例如 src/corsi/substrate/sandbox/control/admission.py（成稿时改为真实相对链接）>`

### `<PublicSymbolName>`

<一句职责描述。>

```python
class PublicSymbolName:
    def method_name(self, param: str, *, timeout: float = 10.0) -> dict: ...
```

| 名称 | 类型 | 默认 / 必填 | 说明 |
| --- | --- | --- | --- |
| `param` | `str` | 必填 | <含义与取值约束> |
| `timeout` | `float` | `10.0` | <超时秒数及超时行为> |

返回：<返回值类型与结构语义>

异常：<可能抛出的公开异常及触发条件>

最小示例：

```python
# 面向主入口 SPI / 函数的最小可运行示例
```
