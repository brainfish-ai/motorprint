"""PLAN step 5: fine-tune the shipped motorprint model on screen-driven computer-use agent sessions (style cu-agent)
and judge it with session-level, val-calibrated numbers. Never writes src/weights.ts.

Inputs
  --features  train/featurize.ts output that includes data/sessions/bot/cu-agent-*.json (from
              motorprint-agent-kit/to-train.mjs, fixed split by batch) -> window-level training data.
  --windows   bench/featurize.ts output (humans as 10 s segments with the frozen bench/human_split.json roles, plus the
              raw agent sessions streamed like the live detector) -> session-level calibration and eval.
  --raw       raw capture dir (<raw>/<tool>/<sid>.json) to compute the provenance rules offline
              (F1 teleportClick, F6 hop-click from events; F2 pressure0, F3 keylessInsert from the probe).
Splits
  humans: frozen leave-users-out split (identical users to the shipped evaluation).
  agent ('grokbot' sessions): by batch from the sid (__bNN): b00-b09 train, b10-b13 val, b14+ test.
  out-of-harness tools (--ood, e.g. sim-xdo-*): never trained on, reported separately.
Variants
  ft_masked: Adam on every surviving weight (80% pruning mask kept -> same sparsity/size), lr 3e-4.
  ft_slot:   only 3 dead hidden slots (tune/r3/loto_ft.py recipe), lr 1e-3; everything else frozen.
Gate (all must hold, else the variant is marked FAIL): worst TEST human dataset session FPR <= 0.54% and pooled
<= 0.20% at the val-calibrated threshold (worst val dataset <= 0.5%, rules included).
Usage: python3 tune/agent/ft_agent.py --features data/features-agent.json --windows bench/data/windows-agent.json
       --raw /workspace/motorprint-agent-data/raw [--agent grokbot] [--ood sim-xdo-combined,sim-xdo-separate]
       [--tag dry] [--epochs 8]"""
import argparse, json, math, re, sys, glob
from pathlib import Path
import numpy as np
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'train')); sys.path.insert(0, str(ROOT / 'tune' / 'r3'))
from mlp import load as mload, split, frozen_humans, train, export, spec_params, auc
from common import load as wload, logits, ema_max, calibrate, shipped
from rules import f1, f6_hop, probe_rules

ap = argparse.ArgumentParser()
ap.add_argument('--features', required=True); ap.add_argument('--windows', required=True); ap.add_argument('--raw', required=True)
ap.add_argument('--agent', default='grokbot'); ap.add_argument('--ood', default='')
ap.add_argument('--tag', default='run'); ap.add_argument('--epochs', type=int, default=8)
ap.add_argument('--rules', default='F1,F2,F3,F6', help='rules OR-ed with the model (U=isTrusted is implicit in F-rules data)')
A = ap.parse_args()
OUT = Path(__file__).parent / f'out-{A.tag}'; OUT.mkdir(exist_ok=True)
RULES = [r for r in A.rules.split(',') if r]
OOD = [t for t in A.ood.split(',') if t]
GATE_WORST, GATE_POOLED = 3 / 552 + 1e-9, 0.0020   # shipped: worst 3/552 = 0.5435% (keyrecs), pooled 0.196%

def wilson(k, n, z=1.96):
    if n == 0: return [0.0, 1.0]
    p = k / n; d = 1 + z * z / n; c = p + z * z / (2 * n); h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return [(c - h) / d, (c + h) / d]
def batch_split(sid):
    m = re.search(r'__b(\d+)', sid); b = int(m.group(1)) if m else 0
    return 'train' if b < 10 else 'val' if b < 14 else 'test'

# ---------- window-level training data ----------
names, X, y, style, sid, M = mload(Path(A.features), meta=True)
tr, va, te, held = split(style, sid, group=M['user'], fixed=M['split'], frozen=frozen_humans())
cu = style == 'cu-agent'
print(f'windows: train {tr.sum()} (cu-agent {int((tr & cu).sum())}) val {va.sum()} (cu-agent {int((va & cu).sum())}) test {te.sum()}', flush=True)

BASE = shipped(); mu, sd, off = np.array(BASE['mean']), np.array(BASE['std']), BASE['off']
def Zf(Xm):
    Z = np.clip((Xm - mu) / sd, -6, 6); Z[:, off] = 0; return Z
P0 = spec_params(BASE)

def ft_masked(seed=1, lr=3e-4, epochs=None, pw=1.0):
    mask = [(W != 0).astype(float) for W, _ in P0]
    r = train(Zf(X[tr]), y[tr], Zf(X[va]), y[va], hidden=(32, 16), lr=lr, wd=0.0, epochs=epochs or A.epochs, seed=seed, P0=P0, masks=mask,
              pos_weight=pw * (y[tr] == 0).sum() / max(1, (y[tr] == 1).sum()))
    return r['best'] if r['best'] is not None else r['last'], r['best_auc']

def ft_slot(seed=1):
    dead1 = [j for j in range(P0[0][0].shape[0]) if not P0[0][0][j].any() and not P0[1][0][:, j].any()][:3]
    dead2 = [k for k in range(P0[1][0].shape[0]) if not P0[1][0][k].any() and P0[2][0][0, k] == 0][:3]
    if not dead1 or not dead2: return None, None
    m = [np.zeros_like(W) for W, _ in P0]; rng = np.random.default_rng(0); Pi = [[W.copy(), b.copy()] for W, b in P0]
    for j, k in zip(dead1, dead2):
        m[0][j, :] = 1; m[0][j, off] = 0; m[1][k, j] = 1; m[2][0, k] = 1
        Pi[0][0][j] = rng.normal(0, 0.1, Pi[0][0].shape[1]) * m[0][j]; Pi[1][0][k, j] = 0.5; Pi[2][0][0, k] = 0.5
    r = train(Zf(X[tr]), y[tr], Zf(X[va]), y[va], hidden=(32, 16), lr=1e-3, wd=0.0, epochs=A.epochs, seed=seed, P0=Pi, masks=m)
    P = r['best'] if r['best'] is not None else r['last']
    for li in range(3):
        P[li][0] = np.where(m[li] > 0, P[li][0], Pi[li][0])
        keep = np.ones_like(P[li][1], bool)
        if li == 0: keep[dead1] = False
        if li == 1: keep[dead2] = False
        P[li][1] = np.where(keep, Pi[li][1], P[li][1])
    return P, r['best_auc']

# ---------- session-level eval data ----------
S = [json.loads(l) for l in open(A.windows)]   # own loader: agent sids don't follow the bench '__<i>-' pattern
for s_ in S: s_['X'] = np.array(s_['X'], dtype=float).reshape(-1, 38)
HUM = [s for s in S if s['kind'] == 'human']
BOT = [s for s in S if s['kind'] == 'bot' and s['group'] in [A.agent] + OOD]
rawf = {Path(f).stem: f for f in glob.glob(str(Path(A.raw) / '*' / '*.json'))}
def bot_flags(s):
    f = rawf.get(s['id'])
    if not f: return {}
    r = json.load(open(f)); ev = r.get('events', [])
    return {'F1': f1(ev), 'F6': f6_hop(ev), **probe_rules(r.get('probe', []))}
BFL = {s['id']: bot_flags(s) for s in BOT}
split_doc = json.loads((ROOT / 'bench' / 'human_split.json').read_text())
seg = {}
for ds in split_doc['datasets']:
    for line in open(ROOT / 'data' / 'external' / 'sessions' / f'{ds}.jsonl'):
        if not line.strip(): continue
        o = json.loads(line); ev = sorted(o['events'], key=lambda e: e['t'])
        if not ev: continue
        t0 = ev[0]['t']; k = 0
        while t0 + k * 10000 <= ev[-1]['t']:
            sg = [e for e in ev if t0 + k * 10000 <= e['t'] < t0 + (k + 1) * 10000]
            if len(sg) >= 4: seg[f"{o['sid']}@{k}"] = sg
            k += 1
HFL = {s['id']: {'F1': f1(seg.get(s['id'], [])), 'F6': f6_hop(seg.get(s['id'], []))} for s in HUM}

def session_eval(spec, rules):
    BIG = 1e9
    def sc(s, fl): return BIG if any(fl.get(r, 0) for r in rules) else (ema_max(logits(spec, s['X'])) if spec else -BIG)
    hs = {}
    for s in HUM: hs.setdefault((s['split'], s['group']), []).append(sc(s, HFL[s['id']]))
    thr = calibrate(hs)
    test = {d: float((np.asarray(v) >= thr).mean()) for (sp, d), v in hs.items() if sp == 'test'}
    pooled = float(np.mean(np.concatenate([np.asarray(v) >= thr for (sp, d), v in hs.items() if sp == 'test'])))
    res = dict(thr_logit=thr, thr_p=1 / (1 + math.exp(-min(thr, 30))) if spec else None, human_test_fpr=test, worst=max(test.values()), pooled=pooled)
    res['gate'] = 'PASS' if res['worst'] <= GATE_WORST and pooled <= GATE_POOLED else 'FAIL'
    groups = {}
    for s in BOT:
        key = f"{A.agent}:{batch_split(s['id'])}" if s['group'] == A.agent else f"ood:{s['group']}"
        groups.setdefault(key, []).append(s)
    for key, ss in sorted(groups.items()):
        hit = [sc(s, BFL[s['id']]) >= thr for s in ss]
        mot = [(ema_max(logits(spec, s['X'])) if spec else -BIG) >= thr for s in ss]
        k = int(sum(hit)); n = len(ss)
        by_task = {}
        for s, h in zip(ss, hit): by_task.setdefault(s.get('task', '?'), []).append(h)
        res[key] = dict(n=n, detected=k, recall=k / max(1, n), wilson95=wilson(k, n), model_only=int(sum(mot)),
                        model_only_wilson95=wilson(int(sum(mot)), n), by_task={t: f'{sum(v)}/{len(v)}' for t, v in by_task.items()})
    return res

report = {}
report['shipped'] = {'model_only': session_eval(BASE, []), 'model+rules': session_eval(BASE, RULES), 'shipped_rules_F1F2F3': session_eval(BASE, ['F1', 'F2', 'F3'])}
CANDS = [('ft_masked_lr1e-4_e3', lambda: ft_masked(lr=1e-4, epochs=3)), ('ft_masked_lr1e-4_e8', lambda: ft_masked(lr=1e-4, epochs=8)),
         ('ft_masked_lr3e-4_e3', lambda: ft_masked(lr=3e-4, epochs=3)), ('ft_masked_lr3e-4_e8', lambda: ft_masked(lr=3e-4, epochs=8)),
         ('ft_masked_lr3e-4_e8_pw0.1', lambda: ft_masked(lr=3e-4, epochs=8, pw=0.1)), ('ft_masked_lr3e-4_e8_pw0.02', lambda: ft_masked(lr=3e-4, epochs=8, pw=0.02)),
         ('ft_masked_lr1e-3_e8_pw0.02', lambda: ft_masked(lr=1e-3, epochs=8, pw=0.02)),
         ('ft_slot_lr1e-3', ft_slot)]
def val_key(e, vauc):
    """Selection uses VALIDATION only: val agent session recall at the val-calibrated threshold, then val window AUC."""
    v = e.get(f'{A.agent}:val')
    return ((v['recall'] if v else -1.0), vauc)
best = None
for name, fn in CANDS:
    P, vauc = fn()
    if P is None: report[name] = 'no dead slots'; continue
    spec = export(P, mu, sd, names, bits=8, thr=BASE.get('thr', 0.5), off=off)
    (OUT / f'{name}.json').write_text(json.dumps(spec))
    report[name] = {'val_window_auc': vauc, 'model_only': session_eval(spec, []), 'model+rules': session_eval(spec, RULES)}
    k = val_key(report[name]['model+rules'], vauc)
    if best is None or k > best[0]: best = (k, name)
    print(name, 'val AUC', round(vauc, 5), 'gate', report[name]['model+rules']['gate'], flush=True)
report['selected_by_val'] = best[1] if best else None
(OUT / 'report.json').write_text(json.dumps(report, indent=1))
L = [f'# ft_agent report ({A.tag})', '', f'rules OR-ed with the model: {RULES}; gate worst test FPR <= {GATE_WORST:.2%}, pooled <= {GATE_POOLED:.2%}', '']
for mdl, r in report.items():
    if not isinstance(r, dict): continue
    for var, e in r.items():
        if not isinstance(e, dict): continue
        L.append(f"## {mdl} / {var}: thr p={e['thr_p']}, worst test FPR {e['worst']:.3%}, pooled {e['pooled']:.3%} -> {e['gate']}")
        for k, v in e.items():
            if isinstance(v, dict) and 'n' in v:
                L.append(f"- {k}: {v['detected']}/{v['n']} = {v['recall']:.1%} (95% CI {v['wilson95'][0]:.1%} to {v['wilson95'][1]:.1%}); model only {v['model_only']}/{v['n']}; by task {v['by_task']}")
        L.append('')
(OUT / 'REPORT.md').write_text('\n'.join(L)); print('\n'.join(L))
