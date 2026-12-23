# coding: utf-8
"""准备 CO-RSI 问答数据集的不可变清单（manifest）。

用法：
    python scripts/prepare_qa_dataset.py --benchmark searchqa
    python scripts/prepare_qa_dataset.py --benchmark hotpotqa --splits train=train.jsonl,val=val.jsonl,test=test.jsonl

搜索类数据集（searchqa）从 CO-RSI 固定的上游快照下载；其余 QA 数据集使用本地
JSONL。下载与清单校验都复用 CO-RSI 的数据模块，因此生成结果与 Experiment 流程一致。
"""

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_CORSI_HOME = Path(__file__).resolve().parents[3]
SPLIT_ORDER = ("train", "val", "test")
BENCHMARK_MODULES = {
    "searchqa": "corsi.adapters.benchmark.searchqa.data",
    "hotpotqa": "corsi.adapters.benchmark.hotpotqa.data",
    "musique": "corsi.adapters.benchmark.musique.data",
    "nq": "corsi.adapters.benchmark.nq.data",
    "triviaqa": "corsi.adapters.benchmark.triviaqa.data",
}
MAX_SOURCE_BYTES = 16 * 1024 * 1024


def parse_counts(value):
    parts = [int(item) for item in value.split(",")]
    if len(parts) != 3 or any(item < 1 for item in parts):
        raise SystemExit("--counts 需要三个正整数，例如 12,6,8")
    return dict(zip(SPLIT_ORDER, parts))


def parse_splits(value):
    splits = {}
    for item in value.split(","):
        name, _, path = item.partition("=")
        name, path = name.strip(), path.strip()
        if name not in SPLIT_ORDER or not path:
            raise SystemExit("--splits 形如 train=a.jsonl,val=b.jsonl,test=c.jsonl")
        splits[name] = str(Path(path).resolve())
    if "test" not in splits:
        raise SystemExit("--splits 至少需要 test 划分")
    return splits


def load_module(benchmark, corsi_home):
    for path in (corsi_home / "src", corsi_home):
        if str(path) not in sys.path:
            sys.path.insert(0, str(path))
    module_name = BENCHMARK_MODULES[benchmark]
    module = __import__(module_name, fromlist=["data"])
    return module, module_name


def download(url, endpoint, destination):
    source = url
    if endpoint and url.startswith("https://huggingface.co"):
        source = endpoint.rstrip("/") + url[len("https://huggingface.co"):]
    last_error = None
    for attempt in range(1, 6):
        request = urllib.request.Request(source, headers={"User-Agent": "Mozilla/5.0"})
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                data = bytearray()
                while True:
                    chunk = response.read(65536)
                    if not chunk:
                        break
                    data.extend(chunk)
                    if len(data) > MAX_SOURCE_BYTES:
                        raise SystemExit(f"数据文件超过 16MB 上限：{source}")
            break
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code not in (429, 500, 502, 503, 504):
                raise SystemExit(f"下载失败 HTTP {exc.code}：{source}") from exc
            time.sleep(5 * attempt)
        except (urllib.error.URLError, TimeoutError) as exc:
            last_error = exc
            time.sleep(5 * attempt)
    else:
        raise SystemExit(f"下载失败（重试 5 次）：{source}: {last_error}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as stream:
        staged = Path(stream.name)
        stream.write(data)
    os.replace(staged, destination)
    return bytes(data)


def ensure_sources(data, cache, endpoint):
    definition = data.definition()
    root = Path(cache).resolve() / definition["cache_key"]
    root.mkdir(parents=True, exist_ok=True)
    for name, entry in definition["files"].items():
        path = root / name
        if path.is_file():
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if digest == entry["sha256"]:
                continue
            path.unlink()
        payload = download(entry["url"], endpoint, path)
        if hashlib.sha256(payload).hexdigest() != entry["sha256"]:
            path.unlink(missing_ok=True)
            raise SystemExit(f"下载校验失败：{name}")
        print(f"[download] {name} {len(payload)} bytes")
    return root


def main():
    parser = argparse.ArgumentParser(description="生成 CO-RSI 问答数据集清单")
    parser.add_argument("--benchmark", default="searchqa", choices=sorted(BENCHMARK_MODULES))
    parser.add_argument("--destination", default=None, help="输出目录，默认 corsi/datasets/<benchmark>")
    parser.add_argument("--cache", default=None, help="上游文件缓存，默认 corsi/.cache/datasets")
    parser.add_argument(
        "--corsi-home", default=os.environ.get("CORSI_HOME") or str(DEFAULT_CORSI_HOME)
    )
    parser.add_argument("--counts", default="12,6,8", help="train,val,test 抽样数量")
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument(
        "--endpoint",
        default=os.environ.get("CORSI_DATASET_MIRROR", "https://hf-mirror.com"),
        help="上游地址前缀；直连 HuggingFace 用 https://huggingface.co",
    )
    parser.add_argument("--splits", default=None, help="本地 JSONL 划分，仅用于 local 数据集")
    parser.add_argument("--force", action="store_true", help="覆盖已存在的数据集目录")
    args = parser.parse_args()

    example = Path(__file__).resolve().parent.parent
    corsi_home = Path(args.corsi_home).resolve()
    if not corsi_home.is_dir():
        raise SystemExit(
            f"CO-RSI 目录不存在：{corsi_home}；请通过 --corsi-home 或 CORSI_HOME 指定仓库根目录"
        )
    data, module_name = load_module(args.benchmark, corsi_home)
    destination = Path(args.destination).resolve() if args.destination else example / "corsi" / "datasets" / args.benchmark
    cache = Path(args.cache).resolve() if args.cache else example / "corsi" / ".cache" / "datasets"

    if destination.exists():
        if not args.force:
            raise SystemExit(f"{destination} 已存在；需要重建请加 --force")
        shutil.rmtree(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)

    if args.splits:
        splits = parse_splits(args.splits)
        scoring = getattr(data, "SCORING", "skillopt_hard_f1")
        manifest, payloads = data.build_local(splits, scoring, cancelled=lambda: False)
        written = data.write_local_dataset(destination, manifest, payloads)
    else:
        if getattr(data, "DATASET", None) is not None and data.DATASET.source != "skillopt2000":
            raise SystemExit(f"{args.benchmark} 没有固定上游数据，请用 --splits 提供本地 JSONL")
        scoring = "skillopt_hard_f1"
        raw = ensure_sources(data, cache, args.endpoint)
        written = data.write_dataset(
            destination, raw, counts=parse_counts(args.counts), seed=args.seed, scoring=scoring
        )

    print(
        json.dumps(
            dict(
                benchmark=args.benchmark,
                module=module_name,
                destination=str(destination),
                counts=written["counts"],
                seed=written.get("seed"),
                scoring=written.get("scoring"),
                members={split: len(ids) for split, ids in written["members"].items()},
            ),
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
