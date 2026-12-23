"""Bundle trusted game viewers as independently loaded, interactive HTML components."""

import re
from pathlib import Path


def build():
    plugin = Path(__file__).resolve().parent
    root = plugin.parents[1]
    templates = {
        "werewolf": root / "corsi/adapters/benchmark/games/werewolf/context/viewer.html",
        "tank": root / "corsi/adapters/benchmark/games/tank/context/viewer.html",
        "kitchen": root / "corsi/adapters/benchmark/games/kitchen/context/viewer.html",
        "tetris": root / "corsi/adapters/target/games/viewer.html",
    }
    output = root / "corsi/lab/static/games"
    output.mkdir(parents=True, exist_ok=True)
    for game, path in templates.items():
        html = path.read_text(encoding="utf-8")
        styles = re.findall(r"<style>(.*?)</style>", html, re.S)
        scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
        if len(styles) != 1 or len(scripts) != 1 or "__REPLAY_DATA__" not in html:
            raise ValueError(f"Unexpected viewer layout: {path}")
        (output / f"{game}.css").write_text(styles[0], encoding="utf-8")
        (output / f"{game}.js").write_text(scripts[0], encoding="utf-8")
        html = html.replace('<html lang="zh-CN">', f'<html lang="zh-CN" data-game="{game}">')
        stylesheets = f'<link rel="stylesheet" href="{game}.css"><link rel="stylesheet" href="component.css">'
        html = re.sub(r"<style>.*?</style>", stylesheets, html, flags=re.S)
        html = re.sub(r"<script>.*?</script>", '<script src="player.js" defer></script>', html, flags=re.S)
        html = html.replace("__REPLAY_DATA__", "{}")
        (output / f"{game}.html").write_text(html, encoding="utf-8")


if __name__ == "__main__":
    build()
