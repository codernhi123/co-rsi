"""Configuration and identity for local Tank matches."""

from corsi.substrate.configuration import fields, integer

from .context.engine import RULES_VERSION as VERSION

ROLES = ("hunter", "collector", "guardian", "tactician")


def configuration(config):
    value = fields(config, dict(map_size=21, max_ticks=1200, lives=3))
    integer(value["map_size"], "map_size", 17)
    integer(value["max_ticks"], "max_ticks", 300)
    integer(value["lives"], "lives", 1)
    if value["map_size"] not in range(17, 26, 2) or value["max_ticks"] > 1200 or value["lives"] > 5:
        raise ValueError("Invalid tank rules")
    return value


__all__ = ["VERSION", "ROLES", "configuration"]
