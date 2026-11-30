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
GATE_WORST, GATE_POOLED = 3 / 552 + 1e-9, 0.0019630938358853552 + 1e-9   # = shipped: worst 3/552 (keyrecs), pooled 0.196%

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
    return {'F1': f1(ev), 'F6': f6_hop(ev), **probe_rules(r.get('probe', [])), 't_F1': rule_time(ev, 'F1'), 't_F6': rule_time(ev, 'F6')}
def rule_time(ev, rule, inst=5, hop=150, W=1000, near=30):
    """ms from the first event to the first mouseup that completes an F1/F6 press (None if it never fires)."""
    ev = sorted((e for e in ev if isinstance(e.get('t'), (int, float))), key=lambda e: e['t'])
    if not ev: return None
    t0 = ev[0]['t']; ms = [e for e in ev if e['k'] == 'm']; ups = [e['t'] for e in ev if e['k'] == 'u']
    import bisect
    mt = [e['t'] for e in ms]
    for e in ev:
        if e['k'] != 'd': continue
        k = bisect.bisect_left(ups, e['t'])
        if not (k < len(ups) and ups[k] - e['t'] < inst): continue
        i = bisect.bisect_right(mt, e['t'])
        if rule == 'F1':
            j = bisect.bisect_left(mt, e['t'] - W)
            ok = i - j == 1 and e['t'] - mt[i - 1] <= near
        else:
            ok = i >= 2 and math.hypot(ms[i - 1]['x'] - ms[i - 2]['x'], ms[i - 1]['y'] - ms[i - 2]['y']) >= hop
        if ok: return ups[k] - t0
    return None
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


BIG = 1e9
def ema_first(l, thr, ticks, alpha=0.35):
    s = None
    for v, t in zip(l, ticks):
        s = v if s is None else s + alpha * (v - s)
        if s >= thr: return t
    return None
def evaluate(spec, rules, label):
    """Session-level: threshold calibrated on VALIDATION humans with the rules included; humans = test users;
    agent sessions grouped by fixed batch split; out-of-harness tools separately. TTD = first live-detector tick (500 ms grid)."""
    LG = {s['id']: (logits(spec, s['X']) if spec is not None else np.zeros(0)) for s in HUM + BOT}
    def sc(s, fl): return BIG if any(fl.get(r, 0) for r in rules) else (ema_max(LG[s['id']]) if spec is not None and len(LG[s['id']]) else -BIG)
    hs = {}
    for s in HUM: hs.setdefault((s['split'], s['group']), []).append(sc(s, HFL[s['id']]))
    thr = calibrate(hs)
    test = {d: dict(fp=int((np.asarray(v) >= thr).sum()), n=len(v)) for (sp, d), v in hs.items() if sp == 'test'}
    for d, v in test.items(): v['fpr'] = v['fp'] / v['n']; v['wilson95'] = wilson(v['fp'], v['n'])
    val = {d: float((np.asarray(v) >= thr).mean()) for (sp, d), v in hs.items() if sp == 'val'}
    fp = sum(v['fp'] for v in test.values()); n = sum(v['n'] for v in test.values())
    res = dict(label=label, rules=rules, thr_logit=thr, thr_p=(1 / (1 + math.exp(-min(thr, 30))) if spec is not None else None),
               human_test=test, human_val_fpr=val, worst=max(v['fpr'] for v in test.values()), pooled=fp / n, pooled_k=f'{fp}/{n}')
    res['gate'] = 'PASS' if res['worst'] <= GATE_WORST and res['pooled'] <= GATE_POOLED else 'FAIL'
    groups = {}
    for s in BOT:
        key = f"{A.agent}:{batch_split(s['id'])}" if s['group'] == A.agent else f"ood:{s['group']}"
        groups.setdefault(key, []).append(s)
    res['agents'] = {}
    for key, ss in sorted(groups.items()):
        rows = []
        for s in ss:
            fl = BFL[s['id']]; hit = sc(s, fl) >= thr
            ts = []
            if spec is not None and len(LG[s['id']]):
                t = ema_first(LG[s['id']], thr, s['ticks'])
                if t is not None: ts.append(t)
            for r in rules:
                if fl.get(r) and fl.get(f't_{r}') is not None: ts.append(math.ceil(fl[f't_{r}'] / 500) * 500)
            rows.append(dict(sid=s['id'], task=s.get('task', '?'), hit=bool(hit), ttd=(min(ts) / 1000 if hit and ts else None), dur=s.get('dur', 0) / 1000))
        def agg(rr):
            k = sum(r['hit'] for r in rr); t = sorted(r['ttd'] for r in rr if r['ttd'] is not None)
            return dict(k=k, n=len(rr), recall=k / max(1, len(rr)), wilson95=wilson(k, len(rr)),
                        ttd_median=(float(np.median(t)) if t else None), ttd_p90=(float(np.quantile(t, 0.9)) if t else None))
        g = agg(rows); g['by_task'] = {t: agg([r for r in rows if r['task'] == t]) for t in ['form', 'nav', 'read', 'search']}
        g['missed'] = [r['sid'] for r in rows if not r['hit']]
        res['agents'][key] = g
    return res

report = {'shipped': {}}
CFG = [('a', 'shipped weights alone', []), ('b', 'shipped + F1', ['F1']), ('c', 'shipped + F1 + F6 (hop-click)', ['F1', 'F6']),
       ('c_all', 'shipped + all shipped rules (F1 F2 F3) + F6', ['F1', 'F2', 'F3', 'F6'])]
for k, lab, rules in CFG: report['shipped'][k] = evaluate(BASE, rules, lab)
CANDS = [('ft_masked_lr1e-4_e3', lambda: ft_masked(lr=1e-4, epochs=3)), ('ft_masked_lr1e-4_e8', lambda: ft_masked(lr=1e-4, epochs=8)),
         ('ft_masked_lr3e-4_e3', lambda: ft_masked(lr=3e-4, epochs=3)), ('ft_masked_lr3e-4_e8', lambda: ft_masked(lr=3e-4, epochs=8)),
         ('ft_masked_lr3e-4_e8_pw0.1', lambda: ft_masked(lr=3e-4, epochs=8, pw=0.1)), ('ft_masked_lr3e-4_e8_pw0.02', lambda: ft_masked(lr=3e-4, epochs=8, pw=0.02)),
         ('ft_masked_lr1e-3_e8_pw0.02', lambda: ft_masked(lr=1e-3, epochs=8, pw=0.02)),
         ('ft_slot_lr1e-3', ft_slot)]
def val_key(e_rules, e_model, vauc):
    """VALIDATION only (agent val batches b10-b13 + val human users, which set the threshold):
    1) val agent recall with F1+F6, 2) val agent recall of the model alone, 3) lowest worst val human FPR, 4) val window AUC."""
    vr = e_rules['agents'].get(f'{A.agent}:val'); vm = e_model['agents'].get(f'{A.agent}:val')
    return ((vr['recall'] if vr else -1), (vm['recall'] if vm else -1), -max(e_rules['human_val_fpr'].values()), vauc)
best = None; specs = {}
for name, fn in CANDS:
    P, vauc = fn()
    if P is None: report[name] = 'no dead slots'; continue
    spec = export(P, mu, sd, names, bits=8, thr=BASE.get('thr', 0.5), off=off); specs[name] = spec
    (OUT / f'{name}.json').write_text(json.dumps(spec))
    em = evaluate(spec, [], f'{name} alone'); er = evaluate(spec, ['F1', 'F6'], f'{name} + F1 + F6')
    report[name] = {'val_window_auc': vauc, 'val_key': list(val_key(er, em, vauc)), 'model_only': em, 'F1F6': er}
    if best is None or val_key(er, em, vauc) > best[0]: best = (val_key(er, em, vauc), name)
    print(name, 'val key', [round(x, 5) for x in val_key(er, em, vauc)], 'test gate (not used to pick)', er['gate'], flush=True)
report['selected_by_val'] = best[1]
report['d'] = report[best[1]]['F1F6']

# ---- leave-one-dataset-out (human generalisation) for the selected fine-tune vs the shipped weights ----
# For each human dataset D: fine-tune with D's users removed from training, calibrate (rules incl.) on val users of the
# OTHER datasets, then FPR over EVERY 10 s segment of D. Shipped weights scored the same way (they saw D in training,
# so their number is a lenient reference). Rule-only effect: F1/F6 FPR on all D segments.
sel = best[1]
def fpr_on(spec, rules, D):
    hs = {}
    for s in HUM:
        if s['group'] == D: continue
        v = BIG if any(HFL[s['id']].get(r, 0) for r in rules) else ema_max(logits(spec, s['X']))
        hs.setdefault((s['split'], s['group']), []).append(v)
    thr = calibrate(hs)
    sd_ = [s for s in HUM if s['group'] == D]
    k = sum(1 for s in sd_ if (BIG if any(HFL[s['id']].get(r, 0) for r in rules) else ema_max(logits(spec, s['X']))) >= thr)
    return dict(fp=k, n=len(sd_), fpr=k / len(sd_))
lodo = {}
global_tr = tr.copy(); global_va = va.copy()
for D in sorted({s['group'] for s in HUM}):
    dm = np.char.equal(M['dataset'].astype(str), D)
    tr[:] = global_tr & ~dm; va[:] = global_va & ~dm
    m_ = sel.split('_')
    if sel.startswith('ft_masked'):
        lr_ = float(m_[2][2:]); ep_ = int(m_[3][1:]); pw_ = float(m_[4][2:]) if len(m_) > 4 else 1.0
        P, _ = ft_masked(lr=lr_, epochs=ep_, pw=pw_)
    else:
        P, _ = ft_slot()
    spec_D = export(P, mu, sd, names, bits=8, thr=0.5, off=off)
    lodo[D] = {'shipped+F1+F6': fpr_on(BASE, ['F1', 'F6'], D), 'shipped+F1': fpr_on(BASE, ['F1'], D), 'ft(-D)+F1+F6': fpr_on(spec_D, ['F1', 'F6'], D)}
    print('LODO', D, lodo[D], flush=True)
tr[:] = global_tr; va[:] = global_va
report['lodo'] = lodo
(OUT / 'report.json').write_text(json.dumps(report, indent=1))

def pct(x): return f'{100 * x:.1f}%'
def ci(w): return f'{100 * w[0]:.1f} to {100 * w[1]:.1f}%'
L = [f'# ft_agent report ({A.tag})', '', f'Gate: worst human test-dataset session FPR <= {GATE_WORST:.4%}, pooled <= {GATE_POOLED:.4%} (both = shipped). '
     f'Threshold always calibrated on validation humans with the rules included. Selected fine-tune (validation only): **{sel}**.', '']
rows = [('a', report['shipped']['a']), ('b', report['shipped']['b']), ('c', report['shipped']['c']), ('c_all', report['shipped']['c_all']), ('d', report['d'])]
for key in [f'{A.agent}:test', f'{A.agent}:val', f'{A.agent}:train'] + sorted(k for k in report['d']['agents'] if k.startswith('ood:')):
    L += [f'## Agent sessions: {key}', '', '| config | overall (95% CI) | form | nav | read | search | TTD median / p90 (s) | missed |', '|---|---|---|---|---|---|---|---|']
    for nm, e in rows:
        g = e['agents'].get(key)
        if not g: continue
        bt = ' | '.join(f"{v['k']}/{v['n']} ({ci(v['wilson95'])})" for v in g['by_task'].values())
        L.append(f"| ({nm}) {e['label']} | {g['k']}/{g['n']} = {pct(g['recall'])} ({ci(g['wilson95'])}) | {bt} | {g['ttd_median']} / {g['ttd_p90']} | {', '.join(x.split('__')[1] + '_' + x.split('__')[2] for x in g['missed']) or '-'} |")
    L.append('')
L += ['## Human test FPR per dataset (session = 10 s segment)', '', '| config | thr p | ' + ' | '.join(sorted(report['d']['human_test'])) + ' | worst | pooled | gate |', '|---|---|' + '---|' * (len(report['d']['human_test']) + 3)]
for nm, e in rows:
    L.append(f"| ({nm}) {e['label']} | {e['thr_p']} | " + ' | '.join(f"{v['fp']}/{v['n']} = {100 * v['fpr']:.2f}%" for d, v in sorted(e['human_test'].items())) + f" | {100 * e['worst']:.3f}% | {100 * e['pooled']:.3f}% ({e['pooled_k']}) | {e['gate']} |")
L += ['', '## Leave-one-dataset-out (all segments of the held-out dataset)', '', '| dataset | shipped + F1 | shipped + F1 + F6 | fine-tune without D + F1 + F6 |', '|---|---|---|---|']
for D, v in lodo.items():
    L.append(f"| {D} | " + ' | '.join(f"{x['fp']}/{x['n']} = {100 * x['fpr']:.2f}%" for x in (v['shipped+F1'], v['shipped+F1+F6'], v['ft(-D)+F1+F6'])) + ' |')
L += ['', '## All fine-tune candidates (test numbers shown for transparency, never used to pick)', '', '| candidate | val key (rules recall, model recall, -worst val FPR, val AUC) | test worst | test pooled | gate |', '|---|---|---|---|---|']
for name, _ in CANDS:
    r = report.get(name)
    if isinstance(r, dict): L.append(f"| {name} | {[round(x, 4) for x in r['val_key']]} | {100 * r['F1F6']['worst']:.3f}% | {100 * r['F1F6']['pooled']:.3f}% | {r['F1F6']['gate']} |")
(OUT / 'REPORT.md').write_text('\n'.join(L) + '\n'); print('\n'.join(L))
