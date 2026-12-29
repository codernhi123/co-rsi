# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import base64
import io
import tarfile

import pytest

from corsi.substrate.sandbox.payload import (
    MAX_ARCHIVE_ENTRIES,
    MAX_INLINE_FILES,
    decode_files,
    pack_files,
    relative_path,
    unpack_files,
)


def result_archive(entries):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        for path, data in entries:
            member = tarfile.TarInfo(path)
            if data is None:
                member.type = tarfile.DIRTYPE
                archive.addfile(member)
            else:
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))
    return stream.getvalue()


@pytest.mark.parametrize(
    "name",
    ["/etc/passwd", "../escape", "a/../b", "C:/data", "a\\b", "a//b", "./file", "file\x00"],
)
def test_rejects_nonportable_and_escaping_paths(name):
    with pytest.raises(ValueError):
        relative_path(name)


def test_round_trip_regular_files_without_host_extraction():
    files = {"source/main.py": base64.b64encode(b"print(1)").decode()}
    result = unpack_files(pack_files(files), "task")
    assert decode_files(result) == {"task/source/main.py": b"print(1)"}


def test_round_trip_file_count_includes_the_full_manifest_allowance():
    files = {f"file-{i}": "" for i in range(MAX_INLINE_FILES)}
    result = unpack_files(pack_files(files), "task")
    assert result == {f"task/{path}": data for path, data in files.items()}
    with pytest.raises(ValueError, match="file manifest"):
        pack_files(dict(files, extra=""))


def test_result_tar_bounds_regular_files_and_all_entries_separately():
    entries = [("task", None)]
    files = {}
    for i in range(MAX_INLINE_FILES):
        directory = f"task/part-{i}"
        path = directory + "/value"
        entries.extend(((directory, None), (path, b"")))
        files[path] = ""
    assert len(entries) == MAX_ARCHIVE_ENTRIES
    assert unpack_files(result_archive(entries), "task") == files
    with pytest.raises(ValueError, match="Too many sandbox archive entries"):
        unpack_files(result_archive([*entries, ("task/additional-directory", None)]), "task")
    too_many_files = [(path, b"") for path in files] + [("task/additional-file", b"")]
    with pytest.raises(ValueError, match="Too many sandbox result files"):
        unpack_files(result_archive(too_many_files), "task")


def test_result_tar_accepts_a_single_regular_root():
    assert decode_files(unpack_files(result_archive([("answer.txt", b"answer")]), "answer.txt")) == {
        "answer.txt": b"answer"
    }


@pytest.mark.parametrize(
    "entries",
    [
        [("task/file", b""), ("task", b"")],
        [("task/value", b""), ("task/value-first", b""), ("task/value/child", None)],
    ],
)
def test_result_tar_rejects_descendants_of_regular_files(entries):
    with pytest.raises(ValueError, match="file path cannot contain descendants"):
        unpack_files(result_archive(entries), "task")


def test_file_manifest_and_result_tar_reject_conflicting_tree_paths():
    with pytest.raises(ValueError, match="file path cannot contain descendants"):
        pack_files({"parent": "", "parent/child": ""})
    with pytest.raises(ValueError, match="Duplicate sandbox result path"):
        unpack_files(result_archive([("task/subdir", None), ("task/subdir", b"")]), "task")


@pytest.mark.parametrize("kind", [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.CHRTYPE])
def test_rejects_result_links_and_special_files(kind):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        member = tarfile.TarInfo("task/result")
        member.type, member.linkname = kind, "/etc/passwd"
        archive.addfile(member)
    with pytest.raises(ValueError, match="regular"):
        unpack_files(stream.getvalue(), "task")


def test_rejects_foreign_archive_root():
    with pytest.raises(ValueError, match="escaped"):
        unpack_files(pack_files({"file": ""}), "other")
