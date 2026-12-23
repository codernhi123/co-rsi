# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Turn a validated field mapping into a pinned, local benchmark."""

import csv
import hashlib
import io
import json
from pathlib import Path
from string import Template
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

_FORMATS = {".json", ".jsonl", ".ndjson", ".csv", ".tsv"}
_PUBLIC_FILE_HOSTS = {"raw.githubusercontent.com", "huggingface.co"}
_LIMIT = 20_000_000
_SCORE = {
    "exact": ("Accuracy", "文本答案完全匹配"),
    "json": ("Accuracy", "结构化 JSON 完全匹配"),
    "function_call": ("ToolCallAcc", "单函数名称和参数匹配"),
}


class _NoRedirect(HTTPRedirectHandler):
    @staticmethod
    def redirect_request(req, fp, code, msg, headers, newurl):
        return None


def _remote(url):
    value = urlsplit(url)
    return (
        value.scheme == "https"
        and value.netloc in _PUBLIC_FILE_HOSTS
        and not (value.query or value.fragment)
        and Path(value.path).suffix.lower() in _FORMATS
    )


def _supports_source(source, local):
    return local.is_file() and local.suffix.lower() in _FORMATS if local else _remote(source)


def supports(source, local):
    return _supports_source(source, local)


def read_sample(source, local):
    """Read bounded JSON, JSON lines, CSV or TSV for structured mapping.

    Accept a checked local file or a direct HTTPS file from a supported host.
    ValueError indicates unsupported or invalid input and OSError indicates a
    read failure. Either lets the caller fall back to custom adaptation.
    """
    if not _supports_source(source, local):
        raise ValueError("快速接入需要受支持的本地文件或公开原始数据链接")
    try:
        return _read(source, local)
    except csv.Error as exc:
        raise ValueError("无法解析表格数据") from exc


def _read(source, local):
    if local:
        suffix = local.suffix.lower()
        with local.open("rb") as stream:
            payload = stream.read(_LIMIT + 1)
    else:
        if not _remote(source):
            raise ValueError("快速接入需要公开的原始数据文件链接")
        suffix = Path(urlsplit(source).path).suffix.lower()
        with build_opener(_NoRedirect()).open(
            Request(source, headers={"User-Agent": "RSI-Lab"}), timeout=20
        ) as response:
            payload = response.read(_LIMIT + 1)
    if len(payload) > _LIMIT:
        raise ValueError("数据文件超过快速接入的大小限制")
    text = payload.decode("utf-8-sig")
    if suffix in (".csv", ".tsv"):
        return list(csv.DictReader(io.StringIO(text), delimiter="\t" if suffix == ".tsv" else ","))
    if suffix != ".json":
        return [json.loads(line) for line in text.splitlines() if line.strip()]
    try:
        return json.loads(text)
    except json.JSONDecodeError as error:
        if error.msg != "Extra data":
            raise
        return [json.loads(line) for line in text.splitlines() if line.strip()]


def _shape(value, depth=0):
    if depth == 7:
        return type(value).__name__
    if isinstance(value, dict):
        return {key: _shape(item, depth + 1) for key, item in list(value.items())[:24]}
    if isinstance(value, list):
        return [_shape(item, depth + 1) for item in value[:1]]
    return type(value).__name__


_MAPPING_REQUEST = Template("""把自然语言需求转成数据映射。插件将按映射生成 Harness 实验配置并校验。

## 映射要求

根据下方实际数据结构选取记录。rows 为记录数组路径，根数组用 []\
。路径中字符串取对象键，整数取数组下标，null 取恰好一个元素的数组的唯一元素，其他记录自动跳过。

公开字段和私有答案分开。prompt 是标签到路径的对象，a\
nswer 是单个路径数组。评分 exact 匹配去除首尾空白后的文本，json 匹配 JSON 结构，fun\
ction_call 匹配 {工具名:{参数名:[允许值]}} 与输出 {name,arguments}。

- expand 可并行展开一条记录，如 "expand":{"instruction":["row","instructions"],"gold":["row","an\
swers"]}。展开后可用 ["item","instruction"] 和 ["item","gold",null,"operation"]，row 仍指父记录。
- join 可按键关联同目录或子目录中的独立答案文件。例如\
 "join":{"file":"answers/source.json","rows":[],"left":\
["row","id"],"right":["id"]}。答案从 reference 取。
- 用户未要求划分大小时使用 4/4/4，种子 42。

## 交付

只写工作区根目录的 import-plan.json，写完立即结束。不要\
运行命令、读取项目代码或写适配器。需要自定义评分、状态环境或其他优化目标时写 {"custom":true}。

以下示例说明结构，字段名须使用实际数据中的键。

```json
{"train":4,"validation":4,"test":4,"seed":42,"score":"exact","rows":[],"prompt":{"任务":["row","instruction"]},"answer":["row","answer"]}
```

## 输入数据

来源：$source
数据结构（数组仅展示首个元素）：$shape
用户需求：$notes
""")


def request(job_root, notes, source, data):
    prompt = _MAPPING_REQUEST.substitute(
        source=json.dumps(source, ensure_ascii=False),
        shape=json.dumps(_shape(data), ensure_ascii=False),
        notes=json.dumps(notes, ensure_ascii=False),
    )
    (job_root / "request.txt").write_text(prompt, encoding="utf-8")


def _path(path):
    return (
        isinstance(path, list)
        and len(path) <= 12
        and all(
            part is None or isinstance(part, str) and bool(part) or type(part) is int and 0 <= part < 10000
            for part in path
        )
    )


def _select(value, path):
    for part in path:
        if part is None:
            if not isinstance(value, list) or len(value) != 1:
                raise LookupError("需要唯一的数组元素")
            value = value[0]
        elif type(part) is int and isinstance(value, list):
            value = value[part]
        elif isinstance(part, str) and isinstance(value, dict):
            value = value[part]
        else:
            raise LookupError("数据字段的类型与映射不一致")
    return value


def _overlap(left, right):
    # A compatible prefix covers the longer path and could expose a private answer.
    for a, b in zip(left, right, strict=False):
        if a != b and not (a is None and type(b) is int or b is None and type(a) is int):
            return False
    return True


def _plan(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 64_000:
        raise ValueError("Agent 没有返回有效的通用接入配置")
    plan = json.loads(path.read_text(encoding="utf-8"))
    if plan == {"custom": True}:
        return None
    required = {"train", "validation", "test", "seed", "score", "rows", "prompt", "answer"}
    invalid = "通用接入配置的评分、字段路径、划分或种子无效"
    if not isinstance(plan, dict) or set(plan) - required - {"join", "expand"} or required - set(plan):
        raise ValueError(invalid)
    for split in ("train", "validation", "test"):
        count = plan[split]
        if type(count) is not int or not 1 <= count <= 400:
            raise ValueError(invalid)
    seed, score = plan["seed"], plan["score"]
    if type(seed) is not int or not 0 <= seed <= 2**32 - 1:
        raise ValueError(invalid)
    if not isinstance(score, str) or score not in _SCORE:
        raise ValueError(invalid)
    if not _path(plan["rows"]) or not _path(plan["answer"]):
        raise ValueError(invalid)
    prompt, expand, join = plan["prompt"], plan.get("expand", {}), plan.get("join")
    if not isinstance(prompt, dict) or not prompt or not isinstance(expand, dict):
        raise ValueError("需要有效的公开字段映射")
    if not all(_path(path) and path for path in (*prompt.values(), *expand.values(), plan["answer"])):
        raise ValueError("公开字段与私有答案必须指向具体字段")
    if any(path[0] != "row" for path in expand.values()):
        raise ValueError("展开字段必须指向原始记录")
    if join is not None:
        invalid_join = "答案文件的关联映射无效"
        if not isinstance(join, dict) or set(join) != {"file", "rows", "left", "right"}:
            raise ValueError(invalid_join)
        if not all(_path(join[k]) for k in ("rows", "left", "right")):
            raise ValueError(invalid_join)

    def source_path(path):
        if path[0] == "item" and len(path) > 1:
            field = path[1]
            if isinstance(field, str) and field in expand:
                return [*expand[field], None, *path[2:]]
        if path[0] in ("row", "reference"):
            return path
        raise ValueError("映射必须从 row、reference 或展开的 item 取字段")

    answer = source_path(plan["answer"])
    for public in prompt.values():
        path = source_path(public)
        if path[0] == "reference" or _overlap(path, answer):
            raise ValueError("公开提示包含私有答案")
    return plan


def _companion(source, local, name):
    invalid = "答案文件必须是同目录或子目录下的受支持相对路径"
    if not isinstance(name, str) or not name:
        raise ValueError(invalid)
    if any(part in ("", ".", "..") for part in name.split("/")) or any(c in name for c in "\\:?#%"):
        raise ValueError(invalid)
    if Path(name).suffix.lower() not in _FORMATS:
        raise ValueError(invalid)
    if local:
        path = local.parent / name
        if not path.resolve().is_relative_to(local.parent.resolve()):
            raise ValueError("答案文件不在数据目录内")
        return _read(source, path)
    return _read(urljoin(source, name), None)


def _collection(value, path):
    rows = _select(value, path)
    if not isinstance(rows, list):
        raise ValueError("记录路径应指向数组")
    return rows


def _samples(data, source, local, plan):
    join = plan.get("join")
    references = {}
    if join:
        companion = _companion(source, local, join["file"])
        for row in _collection(companion, join["rows"]):
            key = _select(row, join["right"])
            if not isinstance(key, (str, int)) or key in references:
                raise ValueError("独立答案文件的关联键无效或重复")
            references[key] = row

    expand = plan.get("expand", {})
    missing_reference = object()
    for index, row in enumerate(_collection(data, plan["rows"])):
        entry = {"row": row}
        try:
            if join:
                reference = references.get(_select(entry, join["left"]), missing_reference)
                if reference is missing_reference:
                    continue
                entry["reference"] = reference
            series = [_collection(entry, path) for path in expand.values()]
        except LookupError:
            continue
        if not series:
            yield str(index), entry
            continue
        if len({len(items) for items in series}) != 1:
            raise ValueError("同一条记录的各展开数组长度不一致")
        for subindex, values in enumerate(zip(*series, strict=True)):
            yield f"{index}:{subindex}", {**entry, "item": dict(zip(expand, values, strict=True))}


def _render(data, source, local, plan):
    inputs, answers, seen = {}, {}, set()
    suffix = {
        "exact": "Respond with only the requested answer.",
        "json": "Respond with only valid JSON.",
        "function_call": 'Return one JSON object with the keys "name" and "arguments".',
    }[plan["score"]]
    for task, entry in _samples(data, source, local, plan):
        try:
            answer = _select(entry, plan["answer"])
            fields = {label: _select(entry, path) for label, path in plan["prompt"].items()}
        except LookupError:
            continue
        if plan["score"] == "exact":
            if not isinstance(answer, str) or not answer.strip():
                continue
            answer = answer.strip()
        elif plan["score"] == "function_call":
            if (
                not isinstance(answer, dict)
                or len(answer) != 1
                or not all(
                    isinstance(args, dict) and all(isinstance(v, list) for v in args.values())
                    for args in answer.values()
                )
            ):
                continue
        prompt = (
            "\n\n".join(
                f"{label}: "
                + (value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True))
                for label, value in fields.items()
            )
            + "\n\n"
            + suffix
        )
        if prompt not in seen:
            seen.add(prompt)
            inputs[task], answers[task] = prompt, answer
    return inputs, answers


def mapped(job_root, source, local, dataset):
    plan = _plan(job_root / "workspace" / "import-plan.json")
    if plan is None:
        return None
    inputs, answers = _render(dataset, source, local, plan)
    if sum(plan[key] for key in ("train", "validation", "test")) > len(inputs):
        raise ValueError(f"映射后可用的独立题目不足，最多可使用 {len(inputs)} 条")
    return plan, inputs, answers


def build(core, root, staged, dataset, slug, source, local, mapping):
    plan, inputs, answers = mapping
    splits = ("train", "val", "test")
    counts = dict(zip(splits, (plan["train"], plan["validation"], plan["test"]), strict=True))
    data = staged / dataset / "data"
    data.mkdir(parents=True)
    source_hashes = {}
    for name, value in (
        ("inputs", inputs),
        ("answers", answers),
        ("source", local.name if local else source),
    ):
        payload = json.dumps(value, ensure_ascii=False).encode("utf-8")
        (data / f"{name}.json").write_bytes(payload)
        source_hashes[name] = hashlib.sha256(payload).hexdigest()
    (data.parent / "mapping.yaml").write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    package = staged / "corsi" / "adapters" / "benchmark" / slug
    package.mkdir(parents=True, exist_ok=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    templates = Path(__file__).with_name("rsi_lab_dataset_templates")
    template = (templates / "structured_benchmark.py.txt").read_text(encoding="utf-8")
    label, description = _SCORE[plan["score"]]
    (package / "benchmark.py").write_text(
        template.replace("@SCORE@", repr(plan["score"]))
        .replace("@LABEL@", repr(label))
        .replace("@DESCRIPTION@", repr(description)),
        encoding="utf-8",
    )
    baseline = core.framework_json(
        root,
        _FLAT_BASELINE,
        Path(__file__).resolve().parents[1] / "config/liteagent_baseline.yaml",
        payload=dict(
            name=slug.replace("_", "-") + "-baseline",
            benchmark=dict(
                module=f"corsi.adapters.benchmark.{slug}.benchmark",
                name="StructuredCall",
                config=dict(source_dir="data", source_hashes=source_hashes, counts=counts, seed=plan["seed"]),
            ),
        ),
    )
    (staged / dataset / "baseline.yaml").write_text(
        json.dumps(baseline, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


_FLAT_BASELINE = """
import json
import sys
from pathlib import Path
from corsi.harness.registry import harness
from corsi.application.harness import resource_declaration
from corsi.application.recipe.composition import read_document, _limits

config = read_document(Path(sys.argv[1]))[1]
payload = json.load(sys.stdin)
config["name"] = payload["name"]
config["evaluation"]["benchmark"] = payload["benchmark"]
target = config["target"]
target["components"] = resource_declaration(harness(target["backend"]), profile=target["resources"])
_limits(config)
print(json.dumps(config))
"""
