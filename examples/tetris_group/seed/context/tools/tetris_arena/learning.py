# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Local CPU policy training and arena probes, with replay and model exports."""

import argparse
import json
import os
import secrets
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from match_files import digest, publish, write
from match_rules import RULES, standings

FEATURES = """
function features(s,a){
 const b=s.board.slice(),w=s.cols,h=s.rows;
 for(const [x,y] of a.cells)b[y*w+x]=1;
 let lines=0,rows=[];
 for(let y=0;y<h;y++){const r=b.slice(y*w,(y+1)*w);
 if(r.every(Boolean)&&!r.includes(9))lines++;else rows.push(r);}
 while(rows.length<h)rows.unshift(Array(w).fill(0));
 let holes=0,sum=0,max=0,bump=0,last=0;
 for(let x=0;x<w;x++){let top=h,floor=h;
 for(let y=0;y<h;y++)if(rows[y][x]===9){floor=y;break;}
 for(let y=0;y<floor;y++)if(rows[y][x]){top=y;break;}
 const height=Math.max(0,floor-top);
 for(let y=top+1;y<floor;y++)if(!rows[y][x])holes++;
 sum+=height;max=Math.max(max,height);if(x)bump+=Math.abs(height-last);last=height;}
 return [lines/4,holes/40,sum/(w*h),max/h,bump/(w*h),(s.pendingGarbage||0)/h,1];
}
"""


def policy(weights, sample=False, seed=1):
    return (
        FEATURES
        + "\nlet rng="
        + str(seed & 0xFFFFFFFF or 1)
        + ";\nconst W="
        + json.dumps(weights)
        + ";const sample="
        + str(sample).lower()
        + """;
export function decide(s,actions){
 const scores=actions.map(a=>{const x=features(s,a);
 const z=W.hidden_weight.map((r,i)=>Math.tanh(r.reduce((v,w,j)=>v+w*x[j],W.hidden_bias[i])));
 return x.reduce((v,t,i)=>v+t*W.skip[i],0)+z.reduce((v,t,i)=>v+t*W.head[i],0);});
 if(!scores.length)return 0;
 if(!sample)return scores.indexOf(Math.max(...scores));
 const m=Math.max(...scores),p=scores.map(v=>Math.exp(v-m));
 rng^=rng<<13;rng^=rng>>>17;rng^=rng<<5;
 let r=(rng>>>0)/4294967296*p.reduce((a,b)=>a+b,0);
 for(let i=0;i<p.length;i++){r-=p[i];if(r<=0)return i;}return p.length-1;
}
export function act(observation, actionSpace) {
 return {action:{index:decide(observation, actionSpace.actions)}};
}
"""
    )


def match(runtime, sources, seed, seat=0):
    if os.environ.get('CORSI_GAME_PROBE_MAILBOX'):
        from corsi.adapters.target.games.client import practice
        own = practice(sources[seat], seed, seat, RULES['maxTicks'])
        return dict(private=own, decisions=[dict(d, player=f'p{seat}') for d in own['decisions']],
            invalid={}, record=dict(durationTicks=own['duration_ticks']))
    payload = dict(
        seed=seed,
        roster=[dict(id=f"p{i}", source=s) for i, s in enumerate(sources)],
        training=True,
        **RULES,
    )
    r = subprocess.run(
        ["node", str(runtime / "arena.mjs")],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        timeout=180,
        check=True,
    )
    return json.loads(r.stdout)


def feature_rows(decisions):
    script = (
        FEATURES
        + """
let text='';for await(const c of process.stdin)text+=c;
console.log(JSON.stringify(JSON.parse(text).map(d=>d.actions.map(a=>features(d.snapshot,a)))));
"""
    )
    r = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        input=json.dumps(decisions),
        text=True,
        capture_output=True,
        check=True,
        timeout=60,
    )
    return json.loads(r.stdout)


def execute(args):
    started = time.monotonic()
    import torch

    torch.set_num_threads(args.threads)
    torch.manual_seed(args.seed)
    args.output.mkdir(parents=True, exist_ok=False)
    parent = args.policy.read_text(encoding="utf8")
    opponents = [p.read_text(encoding="utf8") for p in args.opponents] or [parent]
    weights = {
        "skip": torch.nn.Parameter(torch.tensor([6.0, -10.0, -0.85, -0.55, -0.45, -0.5, 0.0])),
        "hidden_weight": torch.nn.Parameter(torch.randn(16, 7) * 0.1),
        "hidden_bias": torch.nn.Parameter(torch.zeros(16)),
        "head": torch.nn.Parameter(torch.zeros(16)),
    }

    def export():
        return {k: v.detach().tolist() for k, v in weights.items()}

    def score(x):
        return (
            x @ weights["skip"]
            + torch.tanh(x @ weights["hidden_weight"].T + weights["hidden_bias"]) @ weights["head"]
        )

    if args.checkpoint:
        saved = torch.load(args.checkpoint, map_location="cpu", weights_only=True)
        if saved["features"] != FEATURES or set(saved["weights"]) != set(weights):
            raise ValueError("Incompatible checkpoint")
        with torch.no_grad():
            for k, v in weights.items():
                v.copy_(saved["weights"][k])
    optimizer = torch.optim.Adam(weights.values(), lr=0.03)
    if args.checkpoint and saved.get("optimizer"):
        optimizer.load_state_dict(saved["optimizer"])
    losses = []
    episodes = []
    examples = []
    initial_opponents = [digest(s.encode()) for s in opponents]
    teacher = args.teacher.read_text(encoding="utf8") if args.teacher else None

    def checkpoint(complete=False):
        if args.mode != "probe":
            publish(args.output / "policy.mjs", policy(export()).encode())
            temporary = args.output / "model.pt.tmp"
            torch.save(
                dict(
                    weights={k: v.detach() for k, v in weights.items()},
                    features=FEATURES,
                    optimizer=optimizer.state_dict(),
                ),
                temporary,
            )
            temporary.replace(args.output / "model.pt")
        write(
            args.output / "report.json",
            dict(
                mode=args.mode,
                complete=complete,
                losses=losses,
                episodes=episodes,
                elapsed_seconds=time.monotonic() - started,
                policy_sha256=digest(parent.encode()),
                teacher_sha256=digest(teacher.encode()) if teacher else None,
                opponent_sha256=initial_opponents,
                examples=len(examples),
                export="policy.mjs" if args.mode != "probe" else None,
            ),
        )

    checkpoint()
    with tempfile.TemporaryDirectory(prefix="arena-learning-") as temp:
        runtime = Path(temp)
        here = Path(__file__).resolve().parent
        for name, source in {
            "arena.mjs": here / "arena.mjs",
            "engine.mjs": args.engine,
            "policy-host.mjs": here.parent / "tetris_battle/policy-host.mjs",
        }.items():
            shutil.copyfile(source, runtime / name)
        for episode in range(args.episodes):
            seat = episode % 6
            sources = [opponents[i % len(opponents)] for i in range(6)]
            sources[seat] = (
                teacher
                if args.mode == "distill"
                else (
                    policy(export(), True, args.seed + episode)
                    if args.mode == "self-play"
                    else parent
                )
            )
            game = match(runtime, sources, args.seed + episode, seat)
            write(args.output / f"replay-{episode + 1:03d}.json", game)
            if game["invalid"]:
                raise ValueError(f"Invalid match: {game['invalid']}")
            player = f"p{seat}"
            decisions = [
                d
                for d in game["decisions"]
                if d["player"] == player and type(d.get("index")) is int and not d.get("error")
            ]
            end = game["record"]["durationTicks"]
            if 'private' in game:
                survived = game['private']['standing']['survival_ticks']
                rank = game['private']['standing']['rank']
            else:
                eliminated = game['eliminations']
                survived = eliminated[player] if eliminated[player] is not None else end
                rank = standings(end, eliminated, game["record"]["result"]["winnerId"])[player][
                    "rank"
                ]
            episodes.append(
                dict(
                    seed=args.seed + episode,
                    seat=seat,
                    rank=rank,
                    survival_ticks=survived,
                    timeouts=sum(
                        d.get("error") == "policy_timeout" and d["player"] == player
                        for d in game["decisions"]
                    ),
                )
            )
            checkpoint()
            if args.mode == "probe":
                continue
            rows = feature_rows(decisions)
            if not rows:
                raise ValueError("No valid action examples")
            if args.mode == "distill":
                examples.extend(
                    dict(features=x, index=d["index"]) for x, d in zip(rows, decisions, strict=True)
                )
            else:
                optimizer.zero_grad()
                reward = (3.5 - rank) / 2.5 + 0.1 * survived / RULES["maxTicks"]
                loss = (
                    -reward
                    * torch.stack(
                        [
                            torch.log_softmax(score(torch.tensor(x)), 0)[d["index"]]
                            for x, d in zip(rows, decisions, strict=True)
                        ]
                    ).mean()
                )
                loss.backward()
                optimizer.step()
                losses.append(float(loss.detach()))
                checkpoint()
                opponents = [policy(export())] + opponents[:4]
        if args.mode == "distill":
            write(
                args.output / "dataset.json",
                dict(teacher_sha256=digest(args.teacher.read_bytes()), examples=examples),
            )
            for _ in range(args.epochs):
                optimizer.zero_grad()
                loss = torch.stack(
                    [
                        torch.nn.functional.cross_entropy(
                            score(torch.tensor(x["features"])).unsqueeze(0),
                            torch.tensor([x["index"]]),
                        )
                        for x in examples
                    ]
                ).mean()
                loss.backward()
                optimizer.step()
                losses.append(float(loss.detach()))
                checkpoint()
    checkpoint(complete=True)
    print(args.output / "report.json", flush=True)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("mode", choices=("probe", "distill", "self-play"))
    for name in ("policy", "output", "engine"):
        p.add_argument("--" + name, type=Path, required=True)
    p.add_argument("--teacher", type=Path)
    p.add_argument("--checkpoint", type=Path)
    p.add_argument("--opponents", type=Path, nargs="*", default=[])
    p.add_argument("--seed", type=int)
    p.add_argument("--episodes", type=int, default=2)
    p.add_argument("--epochs", type=int, default=10)
    p.add_argument("--threads", type=int, default=1)
    a = p.parse_args()
    if a.seed is None:
        a.seed = secrets.randbelow(0xFFFFFFFF - 32) + 1
    if not 1 <= a.seed <= 0xFFFFFFFF - 32:
        p.error("seed outside supported range")
    if a.mode == "distill" and a.teacher is None:
        p.error("distill requires --teacher")
    if not 1 <= a.episodes <= 32 or not 1 <= a.epochs <= 200 or not 1 <= a.threads <= 4:
        p.error("bounded job sizes required")
    execute(a)


if __name__ == "__main__":
    main()
