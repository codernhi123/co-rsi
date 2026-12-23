"""Independent implementation of the public AGX tank rules (local-tank-v1).

No AGX engine code or artwork is included. Random maps and runtime accounting
have a local identity; see RULES.md for the compatibility boundary.
"""

import random
from collections import defaultdict, deque
from copy import deepcopy
from dataclasses import dataclass, field

RULES_VERSION = "local-tank-v1"
HULL = ((0, -1), (1, 0), (0, 1), (-1, 0))
TURRET = ((0, -1), (1, -1), (1, 0), (1, 1), (0, 1), (-1, 1), (-1, 0), (-1, -1))
SKILLS = {"shield": (120, 30), "boost": (100, 40), "cloak": (140, 40), "repair": (150, 0), "pierce": (110, 60)}


def parse_packet(packet, first):
    """Validate a whole packet before admitting any queue, speech or loadout."""
    if not isinstance(packet, dict) or set(packet) - {"commands", "speech", "loadout"}:
        raise ValueError("Invalid packet")
    if "loadout" in packet:
        if not first or (packet["loadout"] is not None and not isinstance(packet["loadout"], str)):
            raise ValueError("Invalid loadout")
    commands, speech = packet.get("commands", []), packet.get("speech", [])
    if not isinstance(commands, list) or len(commands) > 16:
        raise ValueError("Invalid commands")
    if not isinstance(speech, list) or len(speech) > 1 or any(not isinstance(s, str) for s in speech):
        raise ValueError("Invalid speech")
    for cmd in commands:
        if not isinstance(cmd, dict):
            raise ValueError("Invalid command")
        kind = cmd.get("type")
        if kind in ("go", "wait", "fire", "skill", "bomb") and set(cmd) == {"type"}:
            continue
        if kind == "turn" and set(cmd) == {"type", "side"} and cmd["side"] in ("left", "right"):
            continue
        if kind == "aim" and set(cmd) == {"type", "dir"}:
            if type(cmd["dir"]) is int and 0 <= cmd["dir"] < 8:
                continue
        raise ValueError("Invalid " + str(kind))
    loadout = (packet.get("loadout") or "shield")[:16]
    return (
        deepcopy(commands),
        [s.strip()[:40] for s in speech],
        loadout if loadout in SKILLS else "shield",
    )


@dataclass
class Tank:
    seat: int
    spawn: tuple
    hull: int
    turret: int
    cell: tuple
    lives: int = 3
    hp: int = 3
    ammo: int = 4
    reload: int = 0
    fire_cd: int = 0
    skill_cd: int = 0
    bomb_cd: int = 0
    skill: str | None = None
    effects: dict = field(default_factory=dict)
    shield_hp: int = 0
    pierce: bool = False
    queue: list = field(default_factory=list)
    movement: dict | None = None
    last_call: int = -2
    map_seen: int = -1
    calls: int = 0
    faults: int = 0
    fault: str | None = None
    respawn: int = 0
    eliminated: int | None = None
    kills: int = 0
    deaths: int = 0
    stars: int = 0
    damage: int = 0
    reveal_until: int = -1
    inbox: list = field(default_factory=list)
    speeches: int = 0

    @property
    def alive(self):
        return self.hp > 0 and self.lives > 0 and self.fault is None

    @property
    def score(self):
        return 3 * self.kills + 2 * self.stars + 2 * self.lives

    @property
    def position(self):
        if not self.movement:
            return self.cell[0] + 0.5, self.cell[1] + 0.5
        m = self.movement
        ratio = m["progress"] / m["total"]
        return tuple(m["start"][i] + 0.5 + (m["target"][i] - m["start"][i]) * ratio for i in (0, 1))

    @property
    def near_cell(self):
        if self.movement and 2 * self.movement["progress"] >= self.movement["total"]:
            return self.movement["target"]
        return self.cell


class Arena:
    """Deterministic four-seat world; callers freeze decisions with begin_tick()."""

    def __init__(self, seed=17, *, map_size=21, max_ticks=1200, lives=3, map_rows=None):
        if type(seed) is not int or type(map_size) is not int or map_size not in range(17, 26, 2):
            raise ValueError("Invalid seed or map_size")
        valid_ticks = type(max_ticks) is int and 300 <= max_ticks <= 1200
        if not valid_ticks or type(lives) is not int or not 1 <= lives <= 5:
            raise ValueError("Invalid max_ticks or lives")
        self.seed, self.size, self.max_ticks = seed, map_size, max_ticks
        self.tick, self.map_version, self.phase = 0, 0, "ready"
        self.rng = random.Random(f"tank-v3:{seed}")
        self.spawns = [(2, 2)]
        for _ in range(3):
            x, y = self.spawns[-1]
            self.spawns.append((map_size - 1 - y, x))
        self.grid = self._generate_map() if map_rows is None else [list(row) for row in map_rows]
        if len(self.grid) != map_size or any(len(row) != map_size or set(row) - set(".sbmgw") for row in self.grid):
            raise ValueError("Invalid map")
        edges = (0, map_size - 1)
        for y, row in enumerate(self.grid):
            for x, tile in enumerate(row):
                if (x in edges or y in edges) and tile != "s":
                    raise ValueError("Map boundary must be steel")
        if any(not self.passable(*cell) for cell in self.spawns):
            raise ValueError("Blocked spawn")
        self.initial_map = self.map_rows()
        self.bricks = {}
        for y, row in enumerate(self.grid):
            for x, tile in enumerate(row):
                if tile == "b":
                    self.bricks[x, y] = 2
        self.tanks = []
        for seat in range(4):
            index = (seat + seed % 4) % 4
            self.tanks.append(
                Tank(seat, self.spawns[index], (1 + index) % 4, (3 + 2 * index) % 8, self.spawns[index], lives=lives)
            )
        self.shells, self.bombs, self.pickups, self.events = [], [], [], []
        self.serial, self.pending = 0, {}
        self.reason = None

    def map_rows(self):
        return ["".join(row) for row in self.grid]

    def tile(self, x, y):
        return self.grid[y][x] if 0 <= x < self.size and 0 <= y < self.size else "s"

    def passable(self, x, y):
        return self.tile(x, y) in ".g"

    def _generate_map(self):
        n, rng = self.size, random.Random(f"tank-v3-map:{self.seed}:{self.size}")
        c = n // 2
        clear = set()
        for x, y in [*self.spawns, (c, c)]:
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    clear.add((x + dx, y + dy))
        goals = self.spawns + [(c, c), (c - 3, c), (c + 3, c), (c, c - 3), (c, c + 3)]
        clear.update(goals)
        terrain_limits = ((0.06, "s"), (0.21, "b"), (0.28, "m"), (0.41, "g"), (0.45, "w"), (1, "."))
        for _ in range(64):
            grid = [["s"] * n for _ in range(n)]
            seen = set()
            for y in range(1, n - 1):
                for x in range(1, n - 1):
                    if (x, y) in seen:
                        continue
                    orbit, p = [], (x, y)
                    for _ in range(4):
                        orbit.append(p)
                        p = (n - 1 - p[1], p[0])
                    value = rng.random()
                    tile = next(code for limit, code in terrain_limits if value < limit)
                    for ox, oy in orbit:
                        grid[oy][ox] = tile
                        seen.add((ox, oy))
            for x, y in clear:
                grid[y][x] = "."
            reached, todo = {goals[0]}, deque([goals[0]])
            while todo:
                x, y = todo.popleft()
                for dx, dy in HULL:
                    p = (x + dx, y + dy)
                    if p not in reached and grid[p[1]][p[0]] in ".g":
                        reached.add(p)
                        todo.append(p)
            if all(p in reached for p in goals):
                return grid
        raise ValueError("Map generation failed after 64 attempts")

    def _event(self, event_type, seats=(), **data):
        self.events.append(dict(tick=self.tick, type=event_type, **data))
        for seat, message in seats:
            inbox = self.tanks[seat].inbox
            inbox.append(message)
            del inbox[:-12]

    def visible(self, origin, target):
        """Supercover line: either opaque side at an exact corner blocks sight."""
        x, y = origin
        tx, ty = target
        dx, dy = tx - x, ty - y
        if dx * dx + dy * dy > 64:
            return False
        nx, ny = abs(dx), abs(dy)
        sx, sy = (1 if dx > 0 else -1), (1 if dy > 0 else -1)
        ix = iy = 0
        while ix < nx or iy < ny:
            a, b = (1 + 2 * ix) * ny, (1 + 2 * iy) * nx
            if a == b:
                if self.tile(x + sx, y) in "sbm" or self.tile(x, y + sy) in "sbm":
                    return False
                x, y, ix, iy = x + sx, y + sy, ix + 1, iy + 1
            elif a < b:
                x, ix = x + sx, ix + 1
            else:
                y, iy = y + sy, iy + 1
            if self.tile(x, y) in "sbm":
                return False
        return True

    def _state(self, tank, own=False):
        x, y = tank.position
        value = dict(
            seat=tank.seat,
            x=round(x, 4),
            y=round(y, 4),
            cell=list(tank.movement["target"] if own and tank.movement else tank.near_cell),
            moving=tank.movement is not None,
            hull=tank.hull,
            turret=tank.turret,
            hp=tank.hp,
            effects={k: v for k, v in tank.effects.items() if own or k in ("shield", "boost", "spawn_guard")},
        )
        if own:
            value.update(
                ammo=tank.ammo,
                reload=tank.reload,
                fireCd=tank.fire_cd,
                skillCd=tank.skill_cd,
                bombCd=tank.bomb_cd,
                skill=tank.skill,
                shieldHp=tank.shield_hp,
                pierce=tank.pierce,
                bombActive=any(b["owner"] == tank.seat for b in self.bombs),
                lives=tank.lives,
                score=tank.score,
                kills=tank.kills,
                deaths=tank.deaths,
                stars=tank.stars,
            )
        return value

    def observe(self, seat):
        tank = self.tanks[seat]
        origin, rivals = tank.near_cell, []
        for rival in self.tanks:
            if rival.seat == seat or not rival.alive or not self.visible(origin, rival.near_cell):
                continue
            adjacent = max(abs(origin[i] - rival.near_cell[i]) for i in (0, 1)) <= 1
            if not adjacent:
                if "cloak" in rival.effects or (self.tile(*rival.near_cell) == "g" and self.tick > rival.reveal_until):
                    continue
            rivals.append(self._state(rival))
        x, y = tank.position
        shells = sorted(
            (s for s in self.shells if s["owner"] == seat or self.visible(origin, (s["hx"] // 2, s["hy"] // 2))),
            key=lambda s: ((s["hx"] / 2 - x) ** 2 + (s["hy"] / 2 - y) ** 2, s["id"]),
        )[:12]
        bombs = []
        for bomb in self.bombs:
            cell = (bomb["x"], bomb["y"])
            if bomb["owner"] == seat or (self.tile(*cell) != "g" and self.visible(origin, cell)):
                bombs.append([cell[0] + 0.5, cell[1] + 0.5, bomb["fuse"], bomb["owner"]])
        observation = dict(
            tick=self.tick,
            first=tank.calls == 0,
            size=self.size,
            center=[self.size / 2, self.size / 2],
            me=self._state(tank, True),
            rivals=rivals,
            board=[[t.seat, t.score, t.lives, int(t.alive)] for t in self.tanks],
            shells=[[s["hx"] / 2, s["hy"] / 2, s["dir"], s["owner"]] for s in shells],
            pickups=[[p["kind"], p["x"] + 0.5, p["y"] + 0.5] for p in self.pickups],
            bombs=bombs,
            events=deepcopy(tank.inbox),
        )
        if tank.map_seen != self.map_version:
            observation["map"] = self.map_rows()
        return observation

    def begin_tick(self):
        if self.phase != "ready" or self.reason:
            raise RuntimeError("World is not ready for a tick")
        self.tick += 1
        self.phase = "decisions"
        # Freeze all observations before admitting even the first seat's action.
        self.pending = {
            t.seat: self.observe(t.seat) for t in self.tanks if t.alive and not t.queue and self.tick - t.last_call >= 2
        }
        return deepcopy(self.pending)

    def lock(self, seat, reason):
        tank = self.tanks[seat]
        tank.fault, tank.hp, tank.lives, tank.queue, tank.movement = reason, 0, 0, [], None
        tank.faults += 1
        tank.eliminated = self.tick
        self._event("policy_fault", seat=seat, reason=reason)

    def advance(self, actions):
        if self.phase != "decisions" or set(actions) != set(self.pending):
            raise ValueError("Actions must match the frozen decision seats")
        for seat, observation in self.pending.items():
            tank = self.tanks[seat]
            first = observation["first"]
            tank.calls += 1
            tank.last_call, tank.map_seen = self.tick, self.map_version
            if tank.fault:
                continue
            try:
                tank.queue, speech, loadout = parse_packet(actions[seat], first)
            except ValueError as exc:
                tank.queue, speech, loadout = [], [], "shield"
                tank.faults += 1
                self._event("packet_fault", seat=seat, reason=str(exc))
            if first:
                tank.skill = loadout
                self._event("loadout", seat=seat, skill=loadout)
            for line in speech:
                if tank.speeches < 32:
                    self._event("speech", seat=seat, text=line)
                    tank.speeches += 1
        self._commands()
        for tank in self.tanks:
            if tank.movement:
                tank.movement["progress"] += 1
                if tank.movement["progress"] >= tank.movement["total"]:
                    tank.cell, tank.movement = tank.movement["target"], None
        hits, terrain = defaultdict(list), defaultdict(int)
        for _ in range(2):
            self._shell_half(hits, terrain)
            self._damage_terrain(terrain)
            terrain.clear()
        self._explode(hits, terrain)
        self._damage_terrain(terrain)
        self._damage(hits)
        self._collect()
        self._respawns()
        self._supplies()
        for tank in self.tanks:
            for key in ("fire_cd", "skill_cd", "bomb_cd"):
                setattr(tank, key, max(0, getattr(tank, key) - 1))
            tank.effects = {k: v - 1 for k, v in tank.effects.items() if v > 1}
            if "shield" not in tank.effects:
                tank.shield_hp = 0
            if "pierce" not in tank.effects:
                tank.pierce = False
            if tank.alive and tank.ammo < 4:
                tank.reload = tank.reload - 1 if tank.reload else 11
                if tank.reload == 0:
                    tank.ammo += 1
                    if tank.ammo < 4:
                        tank.reload = 12
        if sum(t.lives > 0 and t.fault is None for t in self.tanks) <= 1:
            self.reason = "last_standing"
        elif self.tick >= self.max_ticks:
            self.reason = "time_limit"
        self.pending, self.phase = {}, "ready"

    def _reject(self, tank, kind, reason):
        self._event(
            "rejected",
            [(tank.seat, ["rejected", kind, reason])],
            seat=tank.seat,
            command=kind,
            reason=reason,
        )

    def _commands(self):
        admitted = []
        for tank in self.tanks:
            if not tank.alive:
                continue
            body = gun = boosted_turn = False
            while tank.queue:
                cmd = tank.queue[0]
                kind = cmd["type"]
                is_gun = kind in ("aim", "fire", "bomb", "skill")
                free_turn = kind == "turn" and "boost" in tank.effects and not boosted_turn
                blocked = gun if is_gun else tank.movement or (body and not free_turn)
                if blocked:
                    break
                tank.queue.pop(0)
                if is_gun:
                    gun = True
                elif free_turn:
                    boosted_turn = True
                else:
                    body = True
                admitted.append((tank, cmd))
        # Skills precede guns, then turns, then a tick-rotated movement priority.
        for tank, cmd in admitted:
            if cmd["type"] == "skill":
                if tank.skill_cd:
                    self._reject(tank, "skill", "skill_cooldown")
                    continue
                cooldown, duration = SKILLS[tank.skill or "shield"]
                tank.skill_cd = cooldown
                if duration:
                    tank.effects[tank.skill or "shield"] = duration
                if tank.skill in (None, "shield"):
                    tank.shield_hp = 2
                elif tank.skill == "repair":
                    tank.hp = min(3, tank.hp + 1)
                elif tank.skill == "pierce":
                    tank.pierce = True
        for tank, cmd in admitted:
            kind = cmd["type"]
            if kind == "aim":
                tank.turret = cmd["dir"]
            elif kind == "fire":
                if tank.fire_cd or not tank.ammo:
                    self._reject(tank, kind, "fire_cooldown" if tank.fire_cd else "no_ammo")
                    continue
                tank.ammo -= 1
                tank.fire_cd = 5
                if not tank.reload:
                    tank.reload = 12
                self.serial += 1
                x, y = tank.near_cell
                self.shells.append(
                    dict(
                        id=self.serial,
                        hx=2 * x + 1,
                        hy=2 * y + 1,
                        dir=tank.turret,
                        owner=tank.seat,
                        damage=2 if tank.pierce else 1,
                        pierce=tank.pierce,
                        bounces=0,
                    )
                )
                tank.pierce = False
                tank.effects.pop("pierce", None)
                tank.effects.pop("cloak", None)
                tank.reveal_until = self.tick + 5
                self._event("fire", seat=tank.seat)
            elif kind == "bomb":
                active = any(b["owner"] == tank.seat for b in self.bombs)
                if active or tank.bomb_cd:
                    self._reject(tank, kind, "bomb_active" if active else "bomb_cooldown")
                else:
                    self.bombs.append(dict(x=tank.cell[0], y=tank.cell[1], owner=tank.seat, fuse=20))
            elif kind == "turn":
                tank.hull = (tank.hull + (1 if cmd["side"] == "right" else -1)) % 4
        moves = sorted((t for t, c in admitted if c["type"] == "go"), key=lambda t: (t.seat - self.tick) % 4)
        for tank in moves:
            dx, dy = HULL[tank.hull]
            target = (tank.cell[0] + dx, tank.cell[1] + dy)
            occupied = set()
            for other in self.tanks:
                if other is not tank and other.alive:
                    occupied.add(other.cell)
                    if other.movement:
                        occupied.add(other.movement["target"])
            if not 0 <= target[0] < self.size or not 0 <= target[1] < self.size:
                self._reject(tank, "go", "out_of_bounds")
            elif not self.passable(*target):
                self._reject(tank, "go", "blocked_terrain")
            elif target in occupied:
                self._reject(tank, "go", "blocked_tank")
            else:
                tank.movement = dict(
                    start=tank.cell, target=target, progress=0, total=2 if "boost" in tank.effects else 3
                )

    def _shell_half(self, hits, terrain):
        previous = {s["id"]: (s["hx"], s["hy"]) for s in self.shells}
        for shell in self.shells:
            dx, dy = TURRET[shell["dir"]]
            shell["hx"] += dx
            shell["hy"] += dy
        dead = set()
        # Collect simultaneous tank contacts before removing shells or applying HP.
        for shell in self.shells:
            for tank in self.tanks:
                if not tank.alive or tank.seat == shell["owner"] and not shell["bounces"]:
                    continue
                x, y = tank.position
                if abs(x - shell["hx"] / 2) < 0.45 and abs(y - shell["hy"] / 2) < 0.45:
                    hits[tank.seat].append((shell["owner"], shell["damage"]))
                    dead.add(shell["id"])
        active = [s for s in self.shells if s["id"] not in dead]
        for index, a in enumerate(active):
            for b in active[index + 1:]:
                if a["owner"] == b["owner"]:
                    continue
                a_cell, b_cell = (a["hx"], a["hy"]), (b["hx"], b["hy"])
                if a_cell == b_cell or (a_cell == previous.get(b["id"]) and b_cell == previous.get(a["id"])):
                    dead.update((a["id"], b["id"]))
        for shell in active:
            if shell["id"] in dead:
                continue
            dx, dy = TURRET[shell["dir"]]
            hx, hy = shell["hx"], shell["hy"]
            front = ((2 * hx + dx) // 4, (2 * hy + dy) // 4)
            back = ((2 * hx - dx) // 4, (2 * hy - dy) // 4)
            side_x, side_y = (front[0], back[1]), (back[0], front[1])
            blocked_x, blocked_y = self.tile(*side_x) in "sbm", self.tile(*side_y) in "sbm"
            contacts = (
                [front]
                if self.tile(*front) in "sbm"
                else ([side_x, side_y] if dx and dy and blocked_x and blocked_y else [])
            )
            if not contacts:
                continue
            steel = any(self.tile(*p) == "s" for p in contacts)
            for p in set(contacts):
                if self.tile(*p) in "bm":
                    terrain[p] += 99 if shell["pierce"] else 1
            diagonal = dx and dy
            if steel and diagonal and shell["bounces"] < 2:
                ndx, ndy = (-dx if blocked_x else dx), (-dy if blocked_y else dy)
                if blocked_x == blocked_y:
                    ndx, ndy = -dx, -dy
                shell["dir"] = TURRET.index((ndx, ndy))
                shell["bounces"] += 1
                shell["hx"], shell["hy"] = previous.get(shell["id"], (shell["hx"], shell["hy"]))
            elif not steel and shell["pierce"]:
                shell["pierce"] = False
            else:
                dead.add(shell["id"])
        self.shells = [s for s in self.shells if s["id"] not in dead]

    def _damage_terrain(self, damage):
        for (x, y), amount in damage.items():
            tile = self.tile(x, y)
            if tile not in "bm":
                continue
            hp = self.bricks.get((x, y), 1) - amount
            if hp <= 0:
                self.grid[y][x] = "."
                self.bricks.pop((x, y), None)
                self.map_version += 1
                self._event("terrain", x=x, y=y)
            elif tile == "b":
                self.bricks[(x, y)] = hp

    def _explode(self, hits, terrain):
        remaining = []
        for bomb in self.bombs:
            bomb["fuse"] -= 1
            if bomb["fuse"]:
                remaining.append(bomb)
                continue
            cells = {(bomb["x"], bomb["y"])}
            for dx, dy in HULL:
                for distance in (1, 2):
                    p = (bomb["x"] + dx * distance, bomb["y"] + dy * distance)
                    tile = self.tile(*p)
                    if tile == "s":
                        break
                    cells.add(p)
                    if tile in "bm":
                        terrain[p] += 1
                        break
            for tank in self.tanks:
                if not tank.alive:
                    continue
                if tank.cell in cells or (tank.movement and tank.movement["target"] in cells):
                    hits[tank.seat].append((bomb["owner"], 2))
            self.tanks[bomb["owner"]].bomb_cd = 40
            self._event("explosion", x=bomb["x"], y=bomb["y"], cells=sorted(cells))
        self.bombs = remaining

    def _damage(self, hits):
        for seat, entries in hits.items():
            tank = self.tanks[seat]
            if not tank.alive:
                continue
            attackers = defaultdict(int)
            for owner, amount in entries:
                if owner != seat:
                    attackers[owner] += amount
                    self.tanks[owner].damage += amount
                self._event(
                    "hit",
                    [(owner, ["hit_dealt", seat, amount]), (seat, ["hit_taken", owner, amount])],
                    seat=seat,
                    owner=owner,
                    damage=amount,
                )
            amount = sum(d for _, d in entries)
            if "spawn_guard" in tank.effects:
                continue
            absorbed = min(tank.shield_hp, amount)
            tank.shield_hp -= absorbed
            tank.hp = max(0, tank.hp - amount + absorbed)
            if tank.hp:
                continue
            killer = (
                min(attackers, key=lambda s, _attackers=attackers: (-_attackers.get(s, 0), s))
                if attackers
                else -1
            )
            for owner in attackers:
                self.tanks[owner].kills += 1
                self.tanks[owner].inbox.append(["kill", seat])
                self.tanks[owner].inbox = self.tanks[owner].inbox[-12:]
            tank.lives -= 1
            tank.deaths += 1
            tank.queue, tank.effects, tank.movement = [], {}, None
            tank.shield_hp, tank.pierce = 0, False
            tank.respawn = 31 if tank.lives else 0
            if not tank.lives:
                tank.eliminated = self.tick
            self._event("died", [(seat, ["died", killer])], seat=seat, killer=killer)

    def _collect(self):
        for tank in self.tanks:
            if not tank.alive or tank.movement:
                continue
            for pickup in self.pickups[:]:
                if (pickup["x"], pickup["y"]) != tank.cell:
                    continue
                if pickup["kind"] == "star":
                    tank.stars += 1
                elif pickup["kind"] == "ammo":
                    tank.ammo, tank.reload = 4, 0
                else:
                    tank.hp = min(3, tank.hp + 1)
                self.pickups.remove(pickup)
                self._event(
                    "pickup",
                    [(tank.seat, ["pickup", pickup["kind"]])],
                    seat=tank.seat,
                    kind=pickup["kind"],
                )

    def _occupied(self):
        cells = {(p["x"], p["y"]) for p in self.pickups + self.bombs}
        cells.update(t.cell for t in self.tanks if t.alive)
        cells.update(t.movement["target"] for t in self.tanks if t.alive and t.movement)
        return cells

    def _respawns(self):
        for tank in self.tanks:
            if tank.alive or not tank.lives or tank.fault:
                continue
            tank.respawn = max(0, tank.respawn - 1)
            if tank.respawn:
                continue
            reached, frontier, occupied = set(), [tank.spawn], self._occupied()
            found = None
            while frontier and found is None:
                frontier = sorted(set(frontier) - reached)
                if not frontier:
                    break
                reached.update(frontier)
                found = next((p for p in frontier if self.passable(*p) and p not in occupied), None)
                neighbors = []
                for x, y in frontier:
                    for dx, dy in HULL:
                        cell = (x + dx, y + dy)
                        if self.tile(*cell) != "s":
                            neighbors.append(cell)
                frontier = neighbors
            if found is not None:
                tank.cell, tank.hp, tank.ammo, tank.reload, tank.fire_cd = found, 3, 4, 0, 0
                index = self.spawns.index(tank.spawn)
                tank.hull, tank.turret = (1 + index) % 4, (3 + 2 * index) % 8
                tank.effects = {"spawn_guard": 20}
                self._event(
                    "respawn",
                    [(tank.seat, ["respawn", *found])],
                    seat=tank.seat,
                    x=found[0],
                    y=found[1],
                )

    def _supplies(self):
        c, occupied = self.size // 2, self._occupied()
        if self.tick % 50 == 0 and not any(p["kind"] == "star" for p in self.pickups):
            candidates = [(c, c), (c - 3, c), (c + 3, c), (c, c - 3), (c, c + 3)]
            candidates = [p for p in candidates if p not in occupied and self.passable(*p)]
            if candidates:
                x, y = self.rng.choice(candidates)
                self.pickups.append(dict(kind="star", x=x, y=y))
                occupied.add((x, y))
        if self.tick % 150 == 75 and sum(p["kind"] != "star" for p in self.pickups) <= 4:
            candidates = []
            for y in range(1, self.size - 1):
                for x in range(1, self.size - 1):
                    orbit, p = [], (x, y)
                    for _ in range(4):
                        orbit.append(p)
                        p = (self.size - 1 - p[1], p[0])
                    if (
                        len(set(orbit)) == 4
                        and (x, y) == min(orbit)
                        and all(self.tile(*p) == "." and p not in occupied and p not in self.spawns for p in orbit)
                    ):
                        candidates.append(orbit)
            if candidates:
                kind = "ammo" if (self.tick // 150) % 2 == 0 else "repair"
                self.pickups.extend(dict(kind=kind, x=x, y=y) for x, y in self.rng.choice(candidates))

    def standings(self):
        keys = {
            t.seat: (
                int(t.fault is None),
                t.score,
                t.lives,
                t.hp if t.alive else 0,
                t.damage,
                t.eliminated if t.eliminated is not None else self.tick + 1,
            )
            for t in self.tanks
        }
        return [
            dict(
                seat=t.seat,
                rank=1 + sum(k > keys.get(t.seat) for k in keys.values()),
                score=t.score,
                kills=t.kills,
                deaths=t.deaths,
                stars=t.stars,
                damage=t.damage,
                lives=t.lives,
                faults=t.faults,
                fault=t.fault,
            )
            for t in self.tanks
        ]

    def frame(self):
        return dict(
            tick=self.tick,
            map=self.map_rows(),
            tanks=[dict(self._state(t, True), alive=t.alive, fault=t.fault) for t in self.tanks],
            shells=deepcopy(self.shells),
            bombs=deepcopy(self.bombs),
            pickups=deepcopy(self.pickups),
        )
