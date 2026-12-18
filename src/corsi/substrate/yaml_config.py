# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Strict YAML mappings with local alias and merge support."""

from importlib.resources import files
from pathlib import Path

import yaml


class ConfigurationLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        # Check the author's keys before flattening merges. Keys inherited
        # through << may be overridden explicitly, as in standard YAML.
        keys = set()
        for key_node, _ in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                key = "<<"
            else:
                key = self.construct_object(key_node, deep=False)
            if not isinstance(key, str) or key in keys:
                raise yaml.constructor.ConstructorError(
                    None, None, "YAML mapping keys must be unique strings", key_node.start_mark
                )
            keys.add(key)
        # PyYAML flattens source nodes in place. Validate those source
        # mappings first, including aliases used only inside a merge.
        for key_node, value_node in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                self.construct_object(value_node, deep=True)
        return super().construct_mapping(node, deep=deep)


def load_configuration(content):
    """Read one YAML document using the strict safe configuration loader."""
    loader = ConfigurationLoader(content)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


def load_builtin_defaults(name):
    """Read a checked-in default from the checkout or the installed package."""
    package = Path(__file__).resolve().parents[1]
    root = package.parents[1] if package.parent.name == "src" else files("corsi")
    return load_configuration(root.joinpath("config", "defaults", f"{name}.yaml").read_bytes())
