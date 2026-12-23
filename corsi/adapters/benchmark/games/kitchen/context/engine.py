"""Independent local implementation of the documented kitchen rules.

Public layouts, constants and event fields are data, not an official engine.
Collision fallback and progress-event cadence remain local choices.
"""

import copy
import json
import math
import random
from pathlib import Path

RULES_VERSION = "local-kitchen-v2"
CRATES = dict(zip("TOMLSR", ("tomato", "onion", "mushroom", "cabbage", "shrimp", "rice"), strict=False))
BELTS = {">": (1, 0), "<": (-1, 0), "^": (0, -1), "v": (0, 1)}


def validate_action(value):
    if not isinstance(value, dict) or set(value) - {"move", "dash", "act", "target", "signal"}:
        return False

    def pair(v, low, high, integer=False):
        return (
            isinstance(v, list)
            and len(v) == 2
            and all(
                not isinstance(n, bool)
                and isinstance(n, (int,) if integer else (int, float))
                and math.isfinite(n)
                and low <= n <= high
                for n in v
            )
        )

    if "move" in value and not pair(value["move"], -1, 1):
        return False
    if "dash" in value:
        dash = value["dash"]
        if dash is not True and dash is not False:
            return False
    if "signal" in value and (type(value["signal"]) is not int or not 0 <= value["signal"] <= 15):
        return False
    if "act" in value:
        if value["act"] not in ("grab", "use", "throw") or not pair(
            value.get("target"), -2 if value["act"] == "throw" else -1, 40, value["act"] != "throw"
        ):
            return False
    elif "target" in value:
        return False
    return len(json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode()) <= 2736


class Kitchen:
    def __init__(self, seed):
        self.seed, self.tick, self.index = seed, 0, 0
        self.maps = [
            json.loads((Path(__file__).parent / "maps" / (n + ".json")).read_text(encoding="utf-8"))
            for n in ("harbor", "market", "ferry")
        ]
        self.level_scores, self.faults, self.reason = [], [None] * 4, None
        self.events = []
        self.pending_events = []
        self.advancing = False
        self.reset()

    def emit(self, kind, **fields):
        self.events.append(copy.deepcopy(dict(tick=self.tick, level=self.index, type=kind, **fields)))

    def reset(self):
        self.map = self.maps[self.index]
        self.lt, self.points, self.streak, self.tips = 0, 0, 0, 0
        self.delivered, self.expired = 0, 0
        self.items, self.fires, self.orders, self.next_item, self.next_order = {}, {}, [], 1, 0
        self.dining, self.flight_left = {}, {}
        self.signals, self.next_order_tick, self.closed = [None] * 4, 30, False
        self.rng = random.Random(f"{self.seed}:{self.index}:{self.map['map_id']}")
        self.chefs = [
            dict(seat=i, x=p[0], y=p[1], facing=0.0, held=None, dash_ticks=0, dash_cooldown=0, act=None, target=None)
            for i, p in enumerate(self.map["spawns"])
        ]
        for spec in self.map["initial_items"]:
            self.new(spec["kind"], dict(stack="rack", tile=spec["rack"]) if "rack" in spec else dict(tile=spec["at"]))
        self.emit("level_start", id=self.map["map_id"])
        self.order()

    def new(self, kind, loc, **fields):
        identity = "i" + str(self.next_item)
        self.next_item += 1
        value = dict(id=identity, kind=kind, loc=copy.deepcopy(loc), **fields)
        if kind in ("pot", "pan"):
            value.update(state="empty", contents=[], progress=0, required=0, done_age=0, warning=False)
        elif kind == "plate":
            value.update(clean=True, contents=[])
        elif kind == "ingredient":
            value.update(state="raw", chop=0)
        self.items[identity] = value
        return value

    def order(self):
        recipe = self.rng.choice(self.map["recipe_choices"])
        patience = self.map["recipes"][recipe]["patience_ticks"]
        self.orders.append(dict(id=self.next_order, recipe=recipe, remaining_ticks=patience, patience_ticks=patience))
        self.emit("order_new", order=self.next_order, recipe=recipe, patience_ticks=patience)
        self.next_order += 1

    def tile(self, x, y):
        return self.map["rows"][y][x] if 0 <= x < self.map["width"] and 0 <= y < self.map["height"] else "#"

    def solid(self, x, y):
        return self.tile(x, y) != "." and not (self.tile(x, y) == "=" and not self.closed)

    def at(self, tile):
        return next((i for i in self.items.values() if i["loc"] == dict(tile=list(tile))), None)

    def stack(self, kind, tile):
        return [i for i in self.items.values() if i["loc"] == dict(stack=kind, tile=list(tile))]

    def held(self, chef):
        return self.items.get(chef["held"])

    def take(self, chef, item, source=None, catch=False):
        if catch:
            self.emit("catch", item=item["id"], seat=chef["seat"])
        elif source is not None:
            self.emit("grab", item=item["id"], seat=chef["seat"], **{"from": source})
        self.flight_left.pop(item["id"], None)
        chef["held"], item["loc"] = item["id"], dict(chef=chef["seat"])

    def consume(self, item):
        for chef in self.chefs:
            if chef["held"] == item["id"]:
                chef["held"] = None
        self.items.pop(item["id"], None)
        self.flight_left.pop(item["id"], None)

    def push_wall(self, chef):
        for _ in range(8):
            changed = False
            for y in range(math.floor(chef["y"]) - 1, math.floor(chef["y"]) + 2):
                for x in range(math.floor(chef["x"]) - 1, math.floor(chef["x"]) + 2):
                    if not self.solid(x, y):
                        continue
                    px, py = min(max(chef["x"], x), x + 1), min(max(chef["y"], y), y + 1)
                    dx, dy = chef["x"] - px, chef["y"] - py
                    distance = math.hypot(dx, dy)
                    if distance >= 0.3 - 1e-9:
                        continue
                    if distance > 1e-9:
                        chef["x"] += dx * (0.3 - distance) / distance
                        chef["y"] += dy * (0.3 - distance) / distance
                    else:
                        _, chef["x"], chef["y"] = min(
                            (
                                (abs(chef["x"] - x), x - 0.3, chef["y"]),
                                (abs(chef["x"] - x - 1), x + 1.3, chef["y"]),
                                (abs(chef["y"] - y), chef["x"], y - 0.3),
                                (abs(chef["y"] - y - 1), chef["x"], y + 1.3),
                            )
                        )
                    changed = True
            if not changed:
                break
        # Bounded local fallback: project into the nearest legal floor center.
        if any(
            self.solid(x, y)
            and math.hypot(chef["x"] - min(max(chef["x"], x), x + 1), chef["y"] - min(max(chef["y"], y), y + 1))
            < 0.2999
            for y in range(math.floor(chef["y"]) - 1, math.floor(chef["y"]) + 2)
            for x in range(math.floor(chef["x"]) - 1, math.floor(chef["x"]) + 2)
        ):
            centers = []
            for y in range(self.map["height"]):
                for x in range(self.map["width"]):
                    if not self.solid(x, y):
                        distance = math.hypot(x + 0.5 - chef["x"], y + 0.5 - chef["y"])
                        centers.append((distance, x + 0.5, y + 0.5))
            _, chef["x"], chef["y"] = min(centers)

    def movement(self, actions):
        velocities = []
        for chef, action in zip(self.chefs, actions, strict=False):
            dx, dy = action.get("move", [0, 0])
            length = math.hypot(dx, dy)
            chef["dash_cooldown"] = max(0, chef["dash_cooldown"] - 1)
            if action.get("dash") and length > 0.1 and not chef["dash_cooldown"]:
                chef["dash_ticks"], chef["dash_cooldown"] = 3, 15
            speed = 0.36 * (2.6 if chef["dash_ticks"] else 1) / max(1, length)
            chef["dash_ticks"] = max(0, chef["dash_ticks"] - 1)
            if length:
                chef["facing"] = math.atan2(dy, dx)
            velocities.append((dx * speed / 2, dy * speed / 2))
        for _ in range(2):
            for chef, (dx, dy) in zip(self.chefs, velocities, strict=False):
                chef["x"] += dx
                chef["y"] += dy
                self.push_wall(chef)
            for _ in range(3):
                shifts = [[0.0, 0.0] for c in self.chefs]
                for a in range(4):
                    for b in range(a + 1, 4):
                        ca, cb = self.chefs[a], self.chefs[b]
                        dx, dy = cb["x"] - ca["x"], cb["y"] - ca["y"]
                        length = math.hypot(dx, dy)
                        if length >= 0.6:
                            continue
                        ux, uy = (dx / length, dy / length) if length > 1e-9 else (1, 0)
                        for seat, sign in ((a, -1), (b, 1)):
                            shifts[seat][0] += sign * ux * (0.6 - length) / 2
                            shifts[seat][1] += sign * uy * (0.6 - length) / 2
                for chef, (dx, dy) in zip(self.chefs, shifts, strict=False):
                    chef["x"] += dx
                    chef["y"] += dy
                    self.push_wall(chef)
        for chef in self.chefs:
            chef["x"], chef["y"] = round(chef["x"], 4), round(chef["y"], 4)

    @staticmethod
    def component(item):
        if item["kind"] == "ingredient":
            return (
                item["name"] + ":chopped"
                if item["state"] == "chopped" and item["name"] in ("tomato", "cabbage")
                else None
            )
        if item["kind"] not in ("pot", "pan") or item["state"] != "done":
            return None
        contents = sorted(item["contents"])
        return (
            {
                ("tomato", "tomato", "tomato"): "tomato_soup",
                ("mushroom", "onion", "onion"): "onion_mushroom_soup",
                ("rice",): "rice:cooked",
            }
            if item["kind"] == "pot"
            else {("shrimp",): "shrimp:fried"}
        ).get(tuple(contents))

    def combine(self, food, container, apply=True, seat=0):
        if container["kind"] in ("pot", "pan") and food["kind"] == "ingredient":
            name, state = food["name"], food["state"]
            valid = container["state"] != "burnt" and (
                container["kind"] == "pot"
                and len(container["contents"]) < 3
                and (
                    name in ("tomato", "onion", "mushroom") and state == "chopped" or name == "rice" and state == "raw"
                )
                or container["kind"] == "pan"
                and not container["contents"]
                and name == "shrimp"
                and state == "chopped"
            )
            if valid and apply:
                self.emit("combine", item=food["id"], into=container["id"], seat=seat)
                container["contents"].append(name)
                container["required"] += 50 if container["kind"] == "pan" else 80 if name == "rice" else 60
                container.update(state="cooking", done_age=0, warning=False)
                self.consume(food)
            return valid
        if container["kind"] == "plate" and container["clean"]:
            comp = self.component(food)
            contents = container["contents"]
            valid = bool(
                comp
                and comp not in contents
                and len(contents) < 3
                and not (contents and ("soup" in comp or any("soup" in c for c in contents)))
            )
            if valid and apply:
                if food["kind"] == "ingredient":
                    self.emit("combine", item=food["id"], into=container["id"], seat=seat)
                else:
                    self.emit("pour", component=comp, into=container["id"], seat=seat, **{"from": food["id"]})
                contents.append(comp)
                if food["kind"] == "ingredient":
                    self.consume(food)
                else:
                    food.update(state="empty", contents=[], progress=0, required=0, done_age=0, warning=False)
            return valid
        return False

    def eligible(self, chef, action):
        verb, target = action.get("act"), action.get("target")
        if not verb:
            return None
        item = self.held(chef)
        if verb == "throw":
            return ("free", chef["seat"]) if item and item["kind"] == "ingredient" else None
        x, y = target
        code, stationary = self.tile(x, y), self.at(target)
        if verb == "use" and item and item["kind"] == "extinguisher":
            return ("free", chef["seat"])
        distance = math.hypot(chef["x"] - min(max(chef["x"], x), x + 1), chef["y"] - min(max(chef["y"], y), y + 1))
        if self.solid(x, y):
            if distance > 0.65 or code == "#":
                return None
            if (x, y) in self.fires and not (
                verb == "grab" and item is None and stationary and stationary["kind"] == "extinguisher"
            ):
                return None
            if verb == "use":
                valid = not item and (
                    code == "B"
                    and stationary
                    and stationary["kind"] == "ingredient"
                    and stationary["state"] == "raw"
                    and stationary["name"] != "rice"
                    or code == "W"
                    and self.stack("sink", target)
                )
            elif not item:
                valid = (
                    code in CRATES
                    or code in "YU"
                    and self.stack("rack" if code == "Y" else "return", target)
                    or stationary
                )
            elif code == "X":
                return ("free", chef["seat"]) if item["kind"] != "extinguisher" else None
            elif code == "W":
                valid = item["kind"] == "plate" and not item["clean"] and len(self.stack("sink", target)) < 4
            elif code == "P":
                valid = item["kind"] == "plate" and item["clean"] and item["contents"]
            elif stationary:
                valid = self.combine(item, stationary, False) or self.combine(stationary, item, False)
            else:
                valid = (
                    code in "C><^v="
                    or code == "B"
                    and item["kind"] == "ingredient"
                    and item["state"] == "raw"
                    and item["name"] != "rice"
                    or code == "H"
                    and item["kind"] in ("pot", "pan")
                )
            return ("tile", x, y, verb) if valid else None
        if verb != "grab":
            return None
        if item:
            return ("floor", x, y) if math.hypot(chef["x"] - x - 0.5, chef["y"] - y - 0.5) <= 1.2 else None
        candidates = sorted(
            (math.hypot(i["loc"]["floor"][0] - chef["x"], i["loc"]["floor"][1] - chef["y"]), i["id"])
            for i in self.items.values()
            if "floor" in i["loc"] and [math.floor(v) for v in i["loc"]["floor"]] == target
        )
        return ("item", candidates[0][1]) if candidates and candidates[0][0] <= 0.8 else None

    def interact(self, chef, action, claim):
        verb, target, item = action["act"], action["target"], self.held(chef)
        x, y = target
        chef["facing"] = math.atan2(
            y + (0.5 if verb != "throw" else 0) - chef["y"], x + (0.5 if verb != "throw" else 0) - chef["x"]
        )
        if verb == "throw":
            dx, dy = x - chef["x"], y - chef["y"]
            length = math.hypot(dx, dy)
            if length:
                item["loc"] = dict(
                    flight=dict(
                        x=chef["x"], y=chef["y"], vx=dx / length * 1.2, vy=dy / length * 1.2, **{"from": chef["seat"]}
                    )
                )
                self.flight_left[item["id"]] = 5.0
                chef["held"] = None
                self.emit("throw", item=item["id"], seat=chef["seat"], target=target)
            return
        if verb == "use":
            if item:
                dx, dy = x + 0.5 - chef["x"], y + 0.5 - chef["y"]
                length = math.hypot(dx, dy)
                sprayed = []
                for tile, fire in list(self.fires.items()):
                    fx, fy = tile[0] + 0.5 - chef["x"], tile[1] + 0.5 - chef["y"]
                    fl = math.hypot(fx, fy)
                    if not fl <= 3:
                        continue
                    in_cone = fl >= 1e-9 and length and (dx * fx + dy * fy) / (fl * length) >= 0.8191520442889918
                    if fl < 1e-9 or in_cone:
                        sprayed.append(list(tile))
                        fire["hp"] -= 0.25
                        if fire["hp"] <= 0:
                            del self.fires[tile]
                            self.emit("fire_out", seat=chef["seat"], tile=list(tile))
                self.emit("spray", aim=target, seat=chef["seat"], tiles=sprayed)
                return
            stationary = self.at(target)
            if self.tile(x, y) == "B":
                stationary["chop"] += 1
                if stationary["chop"] >= 25:
                    stationary["state"] = "chopped"
                # Public rules specify periodic progress, but not its cadence.
                if stationary["chop"] % 5 == 0:
                    self.emit(
                        "chop",
                        item=stationary["id"],
                        seat=chef["seat"],
                        progress=stationary["chop"],
                        done=stationary["state"] == "chopped",
                    )
            else:
                plate = self.stack("sink", target)[0]
                plate["wash"] += 1
                if plate["wash"] % 5 == 0:
                    self.emit(
                        "wash", plate=plate["id"], seat=chef["seat"], progress=plate["wash"], done=plate["wash"] >= 25
                    )
                if plate["wash"] >= 25:
                    plate["clean"] = True
                    plate.pop("wash")
                    plate["loc"] = dict(
                        stack="rack", tile=[int(v) for v in self.map["sink_rack_pairs"][f"{x},{y}"].split(",")]
                    )
            return
        if claim[0] == "item":
            if claim[1] in self.items:
                self.take(chef, self.items[claim[1]], source="floor")
            return
        if not self.solid(x, y):
            item["loc"], chef["held"] = dict(floor=[x + 0.5, y + 0.5]), None
            self.emit("place", item=item["id"], seat=chef["seat"], to=dict(floor=[x, y]))
            return
        code, stationary = self.tile(x, y), self.at(target)
        if not item:
            if code in CRATES:
                self.take(
                    chef, self.new("ingredient", dict(chef=chef["seat"]), name=CRATES[code]), source=dict(crate=target)
                )
            elif code in "YU":
                self.take(
                    chef,
                    self.stack("rack" if code == "Y" else "return", target)[-1],
                    source={("rack" if code == "Y" else "return"): target},
                )
            elif stationary:
                self.take(chef, stationary, source=dict(tile=target))
        elif code == "X":
            waste = item["name"] if item["kind"] == "ingredient" else list(item["contents"])
            self.emit("bin", item=item["id"], seat=chef["seat"], waste=waste)
            if item["kind"] == "ingredient":
                self.consume(item)
            else:
                item["contents"] = []
                if item["kind"] in ("pot", "pan"):
                    item.update(state="empty", progress=0, required=0, done_age=0, warning=False)
        elif code == "P":
            matched = [
                order
                for order in self.orders
                if sorted(self.map["recipes"][order["recipe"]]["components"]) == sorted(item["contents"])
            ]
            if matched:
                order = min(matched, key=lambda order: (order["remaining_ticks"], order["id"]))
                self.streak += 1
                base = self.map["recipes"][order["recipe"]]["base"]
                tip = math.floor(base * 0.3 * order["remaining_ticks"] / order["patience_ticks"]) * min(4, self.streak)
                self.points += base + tip
                self.tips += tip
                self.orders.remove(order)
                self.delivered += 1
                item.update(clean=False, contents=[], loc=dict(dining=True))
                self.dining[item["id"]] = 100
                chef["held"] = None
                self.emit(
                    "serve",
                    seat=chef["seat"],
                    order=order["id"],
                    points=base + tip,
                    tip=tip,
                    plate=item["id"],
                    recipe=order["recipe"],
                    streak=self.streak,
                )
            else:
                self.emit("serve_rejected", seat=chef["seat"], plate=item["id"], contents=item["contents"])
        elif code == "W":
            item.update(loc=dict(stack="sink", tile=target), wash=0)
            chef["held"] = None
            self.emit("place", item=item["id"], seat=chef["seat"], to=dict(sink=target))
        elif stationary:
            if not self.combine(item, stationary, seat=chef["seat"]):
                self.combine(stationary, item, seat=chef["seat"])
        else:
            item["loc"], chef["held"] = dict(tile=target), None
            self.emit("place", item=item["id"], seat=chef["seat"], to=dict(tile=target))

    def ignite(self, tile):
        if tile in self.fires:
            return
        self.fires[tile] = dict(hp=1.0, age=-1)
        self.emit("fire_start", tile=list(tile))
        item = self.at(tile)
        if not item:
            return
        if item["kind"] in ("ingredient", "pot", "pan"):
            if item.get("state") != "burnt":
                self.emit("burnt", item=item["id"], tile=list(tile))
            item["state"] = "burnt"
        elif item["kind"] == "plate" and item["contents"]:
            if item["contents"] != ["burnt"]:
                self.emit("burnt", item=item["id"], tile=list(tile))
            item["contents"] = ["burnt"]

    def environment(self):
        for item in list(self.items.values()):
            if item["kind"] not in ("pot", "pan") or "tile" not in item["loc"] or "stack" in item["loc"]:
                continue
            tile = tuple(item["loc"]["tile"])
            if self.tile(*tile) != "H" or tile in self.fires:
                continue
            if item["state"] == "cooking":
                item["progress"] += 1
                if item["progress"] >= item["required"]:
                    item.update(state="done", done_age=0)
                    self.emit("cooked", item=item["id"], product=self.component(item), tile=list(tile))
            elif item["state"] == "done":
                item["done_age"] += 1
                warn, burn = (80, 120) if item["kind"] == "pan" else (100, 160)
                if item["done_age"] == warn:
                    self.emit("warning", item=item["id"], tile=list(tile))
                item["warning"] = item["done_age"] >= warn
                if item["done_age"] >= burn:
                    self.ignite(tile)
        spread = []
        for tile, fire in sorted(self.fires.items()):
            fire["age"] += 1
            if fire["age"] > 0 and fire["age"] % 40 == 0:
                for dx, dy in ((0, -1), (1, 0), (0, 1), (-1, 0)):
                    t = tile[0] + dx, tile[1] + dy
                    if self.tile(*t) in "CTOMLSRBH><^v" or self.tile(*t) == "=" and self.closed:
                        spread.append((tile, t))
        for source, tile in spread:
            if tile not in self.fires:
                self.emit("fire_spread", tile=list(tile), **{"from": list(source)})
            self.ignite(tile)
        if self.lt % 10 == 0:
            moved = set()
            while True:
                changed = False
                for x in range(self.map["width"]):
                    for y in range(self.map["height"]):
                        code, item = self.tile(x, y), self.at((x, y))
                        if code not in BELTS or not item or item["id"] in moved:
                            continue
                        dx, dy = BELTS[code]
                        dest = x + dx, y + dy
                        if self.tile(*dest) in BELTS and not self.at(dest) and dest not in self.fires:
                            self.emit("belt_move", item=item["id"], to=list(dest), **{"from": [x, y]})
                            item["loc"] = dict(tile=list(dest))
                            moved.add(item["id"])
                            changed = True
                if not changed:
                    break
        for identity in list(self.dining):
            self.dining[identity] -= 1
            if self.dining[identity] <= 0:
                self.items[identity]["loc"] = dict(stack="return", tile=self.map["return_tile"])
                self.emit("plate_return", plate=identity, tile=self.map["return_tile"])
                del self.dining[identity]
        for order in list(self.orders):
            order["remaining_ticks"] -= 1
            if order["remaining_ticks"] <= 0:
                self.orders.remove(order)
                self.expired += 1
                self.emit("order_expired", order=order["id"], recipe=order["recipe"], penalty=10)
                self.points, self.streak = max(0, self.points - 10), 0
        if self.lt >= self.next_order_tick and len(self.orders) < 5:
            self.order()
            self.next_order_tick = self.lt + self.map["order_interval_ticks"]
        if len(self.orders) < 2:
            self.next_order_tick = min(self.next_order_tick, self.lt + 30)

    def flights(self):
        for _ in range(12):
            for item in list(self.items.values()):
                if "flight" not in item["loc"]:
                    continue
                f = item["loc"]["flight"]
                nx, ny = f["x"] + f["vx"] / 12, f["y"] + f["vy"] / 12
                catches = sorted(
                    (math.hypot(c["x"] - nx, c["y"] - ny), c["x"], c["y"], c["seat"])
                    for c in self.chefs
                    if c["seat"] != f["from"] and not c["held"] and math.hypot(c["x"] - nx, c["y"] - ny) <= 0.45
                )
                if catches:
                    self.take(self.chefs[catches[0][-1]], item, catch=True)
                    continue
                tile = math.floor(nx), math.floor(ny)
                if self.solid(*tile):
                    stationary, code = self.at(tile), self.tile(*tile)
                    if tile not in self.fires and stationary and self.combine(item, stationary, seat=f["from"]):
                        continue
                    surface_open = tile not in self.fires and not stationary
                    can_land = surface_open and (
                        code in "C><^v=" or (code == "B" and item["state"] == "raw" and item["name"] != "rice")
                    )
                    if can_land:
                        item["loc"] = dict(tile=list(tile))
                    else:
                        item["loc"] = dict(floor=[f["x"], f["y"]])
                    self.flight_left.pop(item["id"], None)
                    self.emit(
                        "land",
                        item=item["id"],
                        tile=list(tile),
                        floor=item["loc"].get("floor", [tile[0] + 0.5, tile[1] + 0.5]),
                    )
                    continue
                f["x"], f["y"] = nx, ny
                self.flight_left[item["id"]] -= 0.1
                if self.flight_left[item["id"]] <= 1e-8:
                    item["loc"] = dict(floor=[nx, ny])
                    self.flight_left.pop(item["id"], None)
                    self.emit("land", item=item["id"], tile=list(tile), floor=[nx, ny])
        loose = []
        for item in self.items.values():
            if item["kind"] == "ingredient" and ("floor" in item["loc"] or "flight" in item["loc"]):
                loose.append(item)
        loose.sort(key=lambda item: ("flight" in item["loc"], int(item["id"][1:])))
        for item in loose[: max(0, len(loose) - 24)]:
            self.emit(
                "despawn", item=item["id"], waste=item["name"], where="flight" if "flight" in item["loc"] else "floor"
            )
            self.consume(item)

    def hatch(self):
        spec = self.map["hatch"]
        closed = bool(spec and self.lt % spec["period"] >= spec["open_ticks"])
        if closed == self.closed:
            return
        self.closed = closed
        self.emit("hatch", state="closed" if closed else "open")
        row = spec["row"]
        for chef in self.chefs:
            if closed and row - 0.3 < chef["y"] < row + 1.3:
                chef["y"] = row - 0.3 if chef["y"] <= row + 0.5 else row + 1.3
                self.push_wall(chef)
                self.emit("hatch_push", seat=chef["seat"], to=[chef["x"], chef["y"]])
        for item in sorted(self.items.values(), key=lambda i: int(i["id"][1:])):
            loc = item["loc"]
            if closed and "floor" in loc and math.floor(loc["floor"][1]) == row:
                x, y = loc["floor"]
                tile = [math.floor(x), row]
                item["loc"] = (
                    dict(tile=tile)
                    if not self.at(tile)
                    else dict(floor=[x, row - 0.5 if y <= row + 0.5 else row + 1.5])
                )
            elif not closed and "tile" in loc and "stack" not in loc:
                if self.tile(*loc["tile"]) == "=":
                    item["loc"] = dict(floor=[loc["tile"][0] + 0.5, row + 0.5])
        if not closed:
            self.fires = {t: f for t, f in self.fires.items() if self.tile(*t) != "="}

    def lock(self, seat, reason):
        if not self.faults[seat]:
            self.faults[seat] = reason
            event = dict(tick=self.tick, level=self.index, type="fault", seat=seat)
            (self.events if self.advancing else self.pending_events).append(event)

    def advance(self, values):
        self.events, self.pending_events = self.pending_events, []
        self.advancing = True
        actions = []
        for seat in range(4):
            action = values.get(seat, {})
            if not validate_action(action):
                self.lock(seat, "invalid_action")
            actions.append({} if self.faults[seat] else action)
        self.hatch()
        self.movement(actions)
        claims = [self.eligible(c, a) for c, a in zip(self.chefs, actions, strict=False)]
        # A legal placement can be followed by chopping in the same tick. The
        # claim is still frozen before either inventory mutation takes place.
        for seat, (chef, action) in enumerate(zip(self.chefs, actions, strict=False)):
            if claims[seat] is not None or action.get("act") != "use" or chef["held"]:
                continue
            target = action["target"]
            if self.tile(*target) != "B" or self.at(target) or tuple(target) in self.fires:
                continue
            x, y = target
            reach = math.hypot(chef["x"] - min(max(chef["x"], x), x + 1), chef["y"] - min(max(chef["y"], y), y + 1))
            if reach <= 0.65 and any(
                a.get("act") == "grab"
                and a.get("target") == target
                and claim
                and self.held(c)
                and self.held(c)["kind"] == "ingredient"
                for c, a, claim in zip(self.chefs, actions, claims, strict=False)
            ):
                claims[seat] = ("tile", x, y, "use")
        contested = set()
        for phase in (False, True):
            for chef, action, claim in zip(self.chefs, actions, claims, strict=False):
                if (action.get("act") == "use") != phase or claim is None:
                    continue
                if claim[0] != "free" and claims.count(claim) > 1:
                    if claim not in contested:
                        contested.add(claim)
                        kind = claim[0]
                        identity = claim[1] if kind == "item" else list(claim[1:3])
                        self.emit(
                            "contest",
                            seats=[s for s, c in enumerate(claims) if c == claim],
                            act=action["act"],
                            tile=action["target"],
                            resource=dict(kind=kind, id=identity),
                        )
                    continue
                if phase and self.eligible(chef, action) is None:
                    continue
                self.interact(chef, action, claim)
        self.flights()
        self.environment()
        for chef, action in zip(self.chefs, actions, strict=False):
            chef["act"], chef["target"] = action.get("act"), action.get("target")
            seat = chef["seat"]
            signal = None if self.faults[seat] else action.get("signal")
            if signal != self.signals[seat]:
                self.emit("signal", seat=seat, signal=signal)
            self.signals[seat] = signal
        self.tick += 1
        self.lt += 1
        self.audit()
        if self.lt == self.map["duration_ticks"]:
            self.emit(
                "level_end",
                id=self.map["map_id"],
                score=self.points,
                delivered=self.delivered,
                expired=self.expired,
                stars=sum(self.points >= threshold for threshold in self.map["stars"]),
            )
            self.level_scores.append(self.points)
            if self.index == 2:
                self.reason = "shift_complete"
                self.emit("end", score=sum(self.level_scores), service_ratio=sum(self.level_scores) / 2400)
            else:
                self.index += 1
                self.reset()
        self.advancing = False

    def audit(self):
        held = [c["held"] for c in self.chefs if c["held"]]
        if len(held) != len(set(held)):
            raise AssertionError("Multiple chefs hold the same item")
        for chef in self.chefs:
            if chef["held"] is not None and self.items[chef["held"]]["loc"] != dict(chef=chef["seat"]):
                raise AssertionError("Held item does not point to its chef")
        solid = [tuple(i["loc"]["tile"]) for i in self.items.values() if set(i["loc"]) == {"tile"}]
        if len(solid) != len(set(solid)):
            raise AssertionError("Multiple items occupy the same tile")
        for item in self.items.values():
            seat = item["loc"].get("chef")
            if seat is not None and self.chefs[seat]["held"] != item["id"]:
                raise AssertionError("Item points to a chef who is not holding it")

    def observation_view(self, seat):
        """Borrowed state for immediate trusted serialization, before advance."""
        spec = self.map["hatch"]
        hatch = (
            None
            if not spec
            else dict(
                state="closed" if self.closed else "open",
                next_toggle_tick=self.lt // 500 * 500 + (500 if self.closed else 300),
            )
        )
        stacks = {}
        for y, row in enumerate(self.map["rows"]):
            for x, code in enumerate(row):
                if code in "YWU":
                    kind = {"Y": "rack", "W": "sink", "U": "return"}[code]
                    values = self.stack(kind, (x, y))
                    stacks[f"{kind}@{x},{y}"] = (
                        [dict(id=i["id"], wash=i["wash"]) for i in values] if kind == "sink" else len(values)
                    )
        return dict(
            game_id="kitchen",
            rules_version=RULES_VERSION,
            tick=self.tick,
            time=self.tick / 10,
            level=dict(
                id=self.map["map_id"],
                index=self.index,
                count=3,
                tick=self.lt,
                duration_ticks=self.map["duration_ticks"],
                remaining_ticks=self.map["duration_ticks"] - self.lt,
                width=self.map["width"],
                height=self.map["height"],
                rows=self.map["rows"],
                pairs=self.map["sink_rack_pairs"],
                ret=self.map["return_tile"],
                hatch=hatch,
                recipes=self.map["recipe_choices"],
                stars=self.map["stars"],
            ),
            chefs=self.chefs,
            items=list(self.items.values()),
            fires=[[x, y, f["hp"]] for (x, y), f in sorted(self.fires.items())],
            stacks=stacks,
            orders=self.orders,
            recipes=self.map["recipes"],
            score=dict(
                level=self.points,
                total=sum(self.level_scores) + (0 if self.reason else self.points),
                streak=self.streak,
                tips=self.tips,
                levels=self.level_scores,
            ),
            signals=[dict(seat=i, signal=s) for i, s in enumerate(self.signals) if s is not None],
            events=[e for e in self.events if e["type"] != "belt_move"][-64:],
            seat=seat,
            me=self.chefs[seat],
        )

    def observation(self, seat):
        return copy.deepcopy(self.observation_view(seat))

    def begin_tick(self):
        return {seat: self.observation(seat) for seat in range(4) if not self.faults[seat]}

    def frame(self):
        frame = self.observation(0)
        frame["events"] = copy.deepcopy(self.events)
        return frame

    def standings(self):
        score = sum(self.level_scores) + (0 if self.reason else self.points)
        return [
            dict(seat=i, score=score, completion=score / 2400, faults=int(bool(f))) for i, f in enumerate(self.faults)
        ]
