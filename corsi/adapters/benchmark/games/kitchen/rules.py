ROLES = ("player_1", "player_2", "player_3", "player_4")
VERSION = "local-kitchen-v2"


def configuration(config):
    if config:
        raise ValueError("Formal kitchen shift has fixed empty configuration")
    return {}


ENTRYPOINT = "act(observation, actionSpace)"
SHIFT_TICKS = 6300
