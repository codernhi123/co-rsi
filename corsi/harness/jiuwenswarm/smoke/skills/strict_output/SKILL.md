---
name: strict_output
description: Read this Skill when the task requests an exact answer format such as a bare number or JSON.
---

Follow the requested output format exactly. For a bare number, return only the
number. For JSON, return valid JSON without surrounding prose or code fences.
Preserve the value and requested decimal precision. Do not invent truncation or
rounding rules. Add greetings or explanations only when compatible with the task.
