# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Project pinned local osunlp/Mind2Web Train shards into a private JSONL input."""

import argparse
import hashlib
import io
import json
import os
import tempfile
from pathlib import Path

from corsi.substrate.storage._archive_storage import open_regular

# LFS object IDs from data/train at this dataset revision.
REVISION = "17ece8eb89862368edc0cc806acee6fca5163474"
# Bytes 0..7522509 end exactly after the second complete annotation of train_0.json.
PREFIX_SHA256 = "9c8477b0af342cff55998013644cd988573067ad7e12ddd7931f31449f2b151b"
SHARDS = {
    0: "c8b622901057bca813a6d171733c41e4fc266c2902a23d63b9094c0add3f8f2c",
    1: "41084922c50174ec032185707ae43bb04d3e8d725788b2e95936db629ba59100",
    2: "3e8a77b835517a3b88d59d0afb3412448b3bbf7f6791db796459268f73106bdf",
    3: "65077d1e9b89984e6fca2494c2a3137e4920a19161e5086b7aa88837b6188405",
    4: "fcb8903310ffe43e3e1e9e50f8744b7a0ca0299e9772fef3fc124355e1eeeb0b",
    5: "a6bf7490e3c8808363f829a6eb97a194578886ee7a73f3de65ec6d8c6cfca6dd",
    6: "49b2764d8ce2d902448d024de0a7e3943169c3c4209d2fc6ddedcc353c4b3296",
    7: "085e5bf60e0ba8a6bafb861bafc6a15660853f9408ca7f5817b11b6670bd9642",
    8: "0cb825512cbc19a9ee0bd41b32f7b6cd2640ae0e91f3cb4263c70356600b6acf",
    9: "07377a0c1a06c0aef22dd3c2ed400f393add51dc2cb727e859c0928acdaa5077",
    10: "182542d7947b3fa9e90fc57a3d82d4d8f2997ca5a06664217720d7a78a956e33",
}


def read_shard(path, expected):
    with open_regular(path.parent, path.name) as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
            raise ValueError(f"Wrong Train revision or corrupt shard: {path.name}")
        stream.seek(0)
        # Decode one annotation at a time. A full shard can exceed 600 MB.
        with io.TextIOWrapper(stream, encoding="utf-8") as reader:
            yield from annotations(reader)


def annotations(reader):
    decoder = json.JSONDecoder()
    buffer = ""
    delimiter = "["
    while True:
        chunk = reader.read(4 * 1024 * 1024)
        buffer = (buffer + chunk).lstrip()
        while buffer.startswith(delimiter):
            pending = buffer[1:].lstrip()
            try:
                row, offset = decoder.raw_decode(pending)
            except json.JSONDecodeError:
                if not chunk:
                    raise
                break
            yield row
            buffer = pending[offset:].lstrip()
            delimiter = ","
        if not chunk:
            if buffer != "]" or delimiter == "[":
                raise ValueError("Invalid Train array")
            return


def project(row):
    actions = []
    for action in row["actions"]:
        entry = {key: action[key] for key in ("action_uid", "cleaned_html", "operation")}
        for key in ("pos_candidates", "neg_candidates"):
            entry[key] = [{"backend_node_id": node["backend_node_id"]} for node in action[key]]
        actions.append(entry)
    return dict(row, actions=actions)


def sample_rows(directory):
    path = directory / "train_0.prefix"
    with open_regular(path.parent, path.name) as stream:
        data = stream.read(7522511)
    if len(data) != 7522510:
        raise ValueError("Expected the first two Train annotations")
    if hashlib.sha256(data).hexdigest() != PREFIX_SHA256:
        raise ValueError("Wrong Train prefix digest")
    return json.loads(data + b"]")


def write_projection(path, sources, rows):
    checksum = hashlib.sha256()
    header = dict(dataset="osunlp/Mind2Web", revision=REVISION, split="train", shards=sources, sha256="0" * 64)
    with path.open("wb") as stream:
        stream.write((json.dumps(header) + "\n").encode())
        for row in rows:
            line = (json.dumps(project(row), ensure_ascii=False, allow_nan=False) + "\n").encode()
            checksum.update(line)
            stream.write(line)
        header["sha256"] = checksum.hexdigest()
        stream.seek(0)
        stream.write((json.dumps(header) + "\n").encode())


def prepare(directory, shards, *, include_prefix=False, destination=None):
    output = (destination or directory) / "train.jsonl"
    if not shards or len(set(shards)) != len(shards) or not set(shards) <= SHARDS.keys():
        raise ValueError("Supply distinct Train shard numbers from 0 to 10")
    if include_prefix and 0 in shards:
        raise ValueError("The prefix overlaps shard 0")

    def rows():
        if include_prefix:
            yield from sample_rows(directory)
        for index in sorted(shards):
            yield from read_shard(directory / f"train_{index}.json", SHARDS.get(index))

    sources = {str(index): SHARDS.get(index) for index in sorted(shards)}
    if include_prefix:
        sources["0:first2"] = PREFIX_SHA256
    with tempfile.TemporaryDirectory(dir=output.parent) as staging:
        staged = Path(staging) / "train.jsonl"
        write_projection(staged, sources, rows())
        os.replace(staged, output)
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="Local data/train directory")
    parser.add_argument("--shards", type=int, nargs="+", default=[10])
    parser.add_argument("--include-prefix", action="store_true", help="Include the checked train_0.prefix sample")
    args = parser.parse_args()
    prepare(args.directory, args.shards, include_prefix=args.include_prefix)
