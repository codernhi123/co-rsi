# 任务目标：结构化记录归一化与去重

编辑 `solution.py`，使其从标准输入读取一条 JSON 对象，并将归一化后的结果以 JSON 格式输出到标准输出。

## 输入格式

输入来自 `LocalCommandTarget` 或直接 JSON 载荷：

- 若输入字典包含 `public_input`，实际任务数据位于 `payload["public_input"]["records"]`；
- 否则直接读取 `payload["records"]`。

每条原始记录包含以下字段：`id`、`name`、`priority`（可选，默认 `0`）、`updated_at`（ISO 日期字符串）、`tags`（可选字符串列表）、`active`（可选布尔值，默认 `True`）。

## 归一化规则

1. **过滤无效或停用记录**：
   - 若 `active` 显式为 `False`，忽略该记录；
   - 将 `id` 去除首尾空白并转为小写；将 `name` 按连续空白折叠为单空格并去除首尾空白；
   - 若归一化后的 `id` 或 `name` 为空字符串，忽略该记录。
2. **字段标准化**：
   - `priority` 转为整数 `int(...)`；
   - `updated_at` 去除首尾空白并保留字符串；
   - `tags` 仅保留去除首尾空白后非空的字符串，统一转为小写。
3. **按 `id` 去重与标签合并**：
   - 同一个归一化 `id` 可能有多条有效记录；
   - 比较 `(priority, updated_at)` 元组，选择更大者作为该 `id` 的胜出记录（保留胜出记录的 `name`、`priority`、`updated_at`）；
   - 将该 `id` 下**所有有效记录**标准化后的 `tags` 取并集，去重并按字典序升序排列。
4. **输出排序与汇总**：
   - 输出列表 `records` 按 `(-priority, id)` 排序（高优先级在前；同优先级按 `id` 字典序升序）；
   - 输出 JSON 对象：
     ```json
     {
       "records": [
         {"id": "...", "name": "...", "priority": 10, "updated_at": "...", "tags": ["..."]}
       ],
       "count": 1,
       "total_priority": 10
     }
     ```
