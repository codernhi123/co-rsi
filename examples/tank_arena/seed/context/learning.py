"""Optional CPU training scaffold. Algorithms remain the optimizing agent's choice."""

import argparse
import hashlib
import json
import os
import secrets
import subprocess
import time
from pathlib import Path

from engine import RULES_VERSION
from match import run_match

ROLES = ("hunter", "collector", "guardian", "tactician")
# This exact extractor is used for both dataset preparation and exported inference.
FEATURES = """
function features(o){
 const m=o.me,n=o.size,dx=(x)=>x/n;
 const x=[m.hp/3,m.ammo/4,m.lives/3,m.fireCd/5,m.skillCd/150,m.bombCd/60,
 m.reload/12,m.hull/3,m.turret/7,Number(m.moving),dx(m.x),dx(m.y),o.tick/1200,
 Number(m.pierce),m.shieldHp/2,Number(m.bombActive)];
 for(let y=-2;y<=2;y++)for(let z=-2;z<=2;z++){
  const t=o.map?.[m.cell[1]+y]?.[m.cell[0]+z]||'s';
  for(const c of '.gsbmw')x.push(Number(t===c));
 }
 const rivals=o.rivals.slice().sort((a,b)=>Math.hypot(a.x-m.x,a.y-m.y)-Math.hypot(b.x-m.x,b.y-m.y));
 for(let i=0;i<3;i++){
  const r=rivals[i];
  x.push(...(r?[1,dx(r.x-m.x),dx(r.y-m.y),r.hp/3,r.turret/7]:[0,0,0,0,0]));}
 for(const kind of ['star','repair','ammo']){
  const p=o.pickups.filter(p=>p[0]===kind)
   .sort((a,b)=>Math.hypot(a[1]-m.x,a[2]-m.y)-Math.hypot(b[1]-m.x,b[2]-m.y))[0];
  x.push(...(p?[1,dx(p[1]-m.x),dx(p[2]-m.y)]:[0,0,0]));
 }
 for(let i=0;i<4;i++){
  const s=o.shells[i];
  x.push(...(s?[1,dx(s[0]-m.x),dx(s[1]-m.y),s[2]/7,Number(s[3]===m.seat)]
   :[0,0,0,0,0]));}
 return x;
}
"""


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=True, allow_nan=False), encoding="utf-8")
    temporary.replace(path)


def feature_rows(observations):
    script = (
        FEATURES
        + "\nlet s='';process.stdin.on('data',c=>s+=c);"
        "process.stdin.on('end',()=>console.log(JSON.stringify(JSON.parse(s).map(features))));"
    )
    result = subprocess.run(["node", "-e", script], input=json.dumps(observations),
                            text=True, capture_output=True, timeout=60, check=True)
    return json.loads(result.stdout)


def policy(weights, actions, loadout):
    return (FEATURES + "\nconst W=" + json.dumps(weights, allow_nan=False)
            + ";const ACTIONS=" + json.dumps(actions) + ";let terrain=null;\n"
            + """function act(o){
 if(o.map)terrain=o.map;
 const x=features({...o,map:terrain});
 const h=W.w1.map((r,i)=>Math.tanh(r.reduce((v,w,j)=>v+w*x[j],W.b1[i])));
 const scores=W.w2.map((r,i)=>r.reduce((v,w,j)=>v+w*h[j],W.b2[i]));
 const best=scores.indexOf(Math.max(...scores));
 const result={commands:JSON.parse(JSON.stringify(ACTIONS[best]))};
""" + "if(o.first)result.loadout=" + json.dumps(loadout) + ";return {action:result};\n}\n")


def collect(args):
    if "CORSI_TANK_PROBE_MAILBOX" in os.environ:
        return private_collect(args)
    root = Path(__file__).resolve().parents[1]
    args.output.mkdir(parents=True, exist_ok=False)
    sources = {
        role: (root / f"agents/{role}/policy.js").read_text(encoding="utf-8") for role in ROLES
    }
    sources[args.role] = args.policy.read_text(encoding="utf-8")
    seed = args.seed if args.seed is not None else secrets.randbelow(1_000_000_000) + 1_000_000
    rows, episodes = [], []
    for episode in range(args.episodes):
        # Seat rotation changes placement, never the selected teacher's identity.
        order = list(ROLES[episode % 4:] + ROLES[:episode % 4])
        seat = order.index(args.role)
        directory = args.output / f"episode-{episode:03d}"
        result = run_match(
            dict(
                seed=seed + episode,
                rules=dict(max_ticks=args.max_ticks),
                output=str(directory),
                roster=[dict(id=r, source=sources[r]) for r in order],
            )
        )
        terrain, complete, outcome = None, False, None
        for line in (directory / "training.jsonl").read_text(encoding="utf-8").splitlines():
            event = json.loads(line)
            if event["type"] == "decision" and event["seat"] == seat:
                if event["fault"]:
                    raise ValueError("Teacher failed; do not train on a faulted decision")
                observation = event["observation"]
                terrain = observation.get("map", terrain)
                rows.append(dict(observation=dict(observation, map=terrain),
                                 commands=event["action"].get("commands", [])))
            if event["type"] == "outcome":
                outcome = event
            if event["type"] == "export_complete":
                complete = True
        if not complete or not outcome or result["standings"][args.role]["faults"]:
            raise ValueError("Incomplete or faulted training episode")
        episodes.append(dict(seed=seed + episode, seat=seat, result=result,
                             trace_sha256=digest(directory / "training.jsonl")))
    write(args.output / "dataset.json", dict(schema_version=1, rules_version=RULES_VERSION,
          complete=True, role=args.role, teacher_sha256=digest(args.policy),
          sources_sha256={r: hashlib.sha256(s.encode()).hexdigest() for r, s in sources.items()},
          episodes=episodes, rows=rows))
    print(args.output / "dataset.json", flush=True)


def private_collect(args):
    from corsi.adapters.target.games.client import practice
    args.output.mkdir(parents=True, exist_ok=False)
    source = args.policy.read_text(encoding="utf-8")
    seed = args.seed if args.seed is not None else secrets.randbelow(1_000_000_000) + 1_000_000
    rows, episodes = [], []
    for episode in range(args.episodes):
        value = practice(source, seed + episode, episode % 4, args.max_ticks, timeout=120)
        if value["role"] != args.role or value["standing"]["faults"]:
            raise ValueError("Wrong role or faulted teacher in private practice")
        rows.extend(dict(observation=d["observation"], commands=d["action"].get("commands", []))
                    for d in value["decisions"] if not d["fault"])
        path = args.output / f"episode-{episode:03d}.json"
        write(path, value)
        episodes.append(dict(seed=value["seed"], seat=value["seat"], standing=value["standing"],
                             trace_sha256=digest(path)))
    write(
        args.output / "dataset.json",
        dict(
            schema_version=1,
            rules_version=RULES_VERSION,
            complete=True,
            role=args.role,
            teacher_sha256=digest(args.policy),
            episodes=episodes,
            rows=rows,
        ),
    )
    print(args.output / "dataset.json", flush=True)


def fit(args):
    import torch
    started = time.monotonic()
    torch.set_num_threads(args.threads)
    torch.manual_seed(args.seed)
    data = json.loads(args.data.read_text(encoding="utf-8"))
    if (
        not data.get("complete")
        or data.get("rules_version") != RULES_VERSION
        or not data.get("rows")
    ):
        raise ValueError("Need a complete compatible dataset")
    args.output.mkdir(parents=True, exist_ok=False)
    rows = data["rows"]
    actions = list(dict.fromkeys(json.dumps(r["commands"], sort_keys=True) for r in rows))
    labels = {key: i for i, key in enumerate(actions)}
    action_values = [json.loads(a) for a in actions]
    x = torch.tensor(feature_rows([r["observation"] for r in rows]), dtype=torch.float32)
    y = torch.tensor([labels[json.dumps(r["commands"], sort_keys=True)] for r in rows])
    network = torch.nn.Sequential(torch.nn.Linear(x.shape[1], args.hidden), torch.nn.Tanh(),
                                  torch.nn.Linear(args.hidden, len(actions)))
    if args.checkpoint:
        saved = json.loads(args.checkpoint.read_text(encoding="utf-8"))
        if saved["features"] != FEATURES or saved["actions"] != action_values:
            raise ValueError("Checkpoint feature or action vocabulary mismatch")
        with torch.no_grad():
            for parameter, key in zip(network.parameters(), ("w1", "b1", "w2", "b2"), strict=True):
                parameter.copy_(torch.tensor(saved["weights"][key]))
    before = [p.detach().clone() for p in network.parameters()]
    optimizer = torch.optim.Adam(network.parameters(), lr=args.lr)
    initial = float(torch.nn.functional.cross_entropy(network(x), y).detach())
    losses = []
    for _ in range(args.epochs):
        for batch in torch.randperm(len(rows)).split(args.batch_size):
            optimizer.zero_grad()
            loss = torch.nn.functional.cross_entropy(network(x[batch]), y[batch])
            loss.backward()
            optimizer.step()
        losses.append(float(torch.nn.functional.cross_entropy(network(x), y).detach()))
    weights = {
        k: p.detach().tolist()
        for k, p in zip(("w1", "b1", "w2", "b2"), network.parameters(), strict=True)
    }
    export = args.output / "policy.js"
    export.write_text(policy(weights, action_values, args.loadout), encoding="utf-8")
    write(
        args.output / "weights.json",
        dict(features=FEATURES, actions=action_values, weights=weights),
    )
    delta = sum(
        float((p.detach() - b).abs().sum())
        for p, b in zip(network.parameters(), before, strict=True)
    )
    write(
        args.output / "report.json",
        dict(
            complete=True,
            mode="behavior-cloning-example",
            torch_version=torch.__version__,
            dataset_sha256=digest(args.data),
            teacher_sha256=data["teacher_sha256"],
            checkpoint_sha256=digest(args.checkpoint) if args.checkpoint else None,
            examples=len(rows),
            classes=len(actions),
            features=x.shape[1],
            hidden=args.hidden,
            epochs=args.epochs,
            seed=args.seed,
            initial_loss=initial,
            losses=losses,
            parameter_l1_change=delta,
            policy_sha256=digest(export),
            weights_sha256=digest(args.output / "weights.json"),
            elapsed_seconds=time.monotonic() - started,
        ),
    )
    print(args.output / "report.json", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    c = modes.add_parser("collect", help="Collect legal player observations and teacher actions")
    c.add_argument("--policy", type=Path, required=True)
    c.add_argument("--role", choices=ROLES, default="collector")
    c.add_argument("--episodes", type=int, default=2)
    c.add_argument("--max-ticks", type=int, default=300)
    c.add_argument("--seed", type=int)
    f = modes.add_parser("fit", help="Optional supervised MLP example; custom training is allowed")
    f.add_argument("--data", type=Path, required=True)
    f.add_argument("--checkpoint", type=Path, help="Warm start weights; optimizer restarts")
    f.add_argument("--epochs", type=int, default=30)
    f.add_argument("--hidden", type=int, default=32)
    f.add_argument("--threads", type=int, default=1)
    f.add_argument("--batch-size", type=int, default=64)
    f.add_argument("--lr", type=float, default=.003)
    f.add_argument("--seed", type=int, default=1)
    f.add_argument(
        "--loadout", choices=("shield", "boost", "repair", "cloak", "pierce"), default="boost"
    )
    for p in (c, f):
        p.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.mode == "collect":
        if not 1 <= args.episodes <= 32 or not 300 <= args.max_ticks <= 1200:
            parser.error("episodes must be 1..32 and max-ticks 300..1200")
        collect(args)
    else:
        if not (1 <= args.epochs <= 500 and 1 <= args.hidden <= 256 and 1 <= args.threads <= 4
                and 1 <= args.batch_size <= 4096 and 0 < args.lr <= 1):
            parser.error("Training parameters exceed supported bounds")
        fit(args)


if __name__ == "__main__":
    main()
