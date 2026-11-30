# /// script
# requires-python = ">=3.10"
# dependencies = ["torch", "transformers>=5", "datasets", "accelerate", "huggingface_hub"]
# ///
"""FFN sparsity: how much of a model's feed-forward weights does each token actually use, and can you tell
which ones far enough ahead to fetch them from disk in time?

Hooks every FFN's down_proj input (the SwiGLU activation a = silu(gate) * up). A neuron's contribution to the
output is |a_i| * ||W_down[:, i]||. Then:

  1. calibration pass (WikiText-2 train): fits linear predictors of each layer's contributions from three
     inputs with different lead time, and a static "hot set" of neurons
       ffn    the FFN's own input (no lead time: you know just before you need the rows)
       half   the layer's input (half a layer early: you can fetch while attention runs)
       ahead  the previous layer's input (a whole layer early)
  2. dense pass (WikiText-2 test): perplexity, how many neurons hold 90% / 99% of the output, how much the
     active set changes token to token, and how much of the oracle's mass each predictor's pick captures
  3. masked passes: keep only p% of neurons per token per layer (picked by each method), zero the rest,
     measure perplexity, and how many new neurons each token needs that the previous token didn't load

uv run experiments/ffn-sparsity/ffn_sparsity.py [--smoke] [--model Qwen/Qwen3.5-0.8B]
"""
import argparse, json, math, os, time
import torch
import torch.nn.functional as F

p = argparse.ArgumentParser()
p.add_argument("--model", default="Qwen/Qwen3.5-0.8B")
p.add_argument("--seq", type=int, default=512)
p.add_argument("--n-cal", type=int, default=64)
p.add_argument("--n-eval", type=int, default=64)
p.add_argument("--bs", type=int, default=4)
p.add_argument("--budgets", default="0.05,0.1,0.2,0.3,0.5")
p.add_argument("--rank", type=int, default=128)
p.add_argument("--out", default="out")
p.add_argument("--upload", default="", help="dataset_repo:path, e.g. kealjones/tp-parse-runs:ffn-sparsity")
p.add_argument("--smoke", action="store_true")
args = p.parse_args()
if args.smoke:
    args.seq, args.n_cal, args.n_eval, args.bs, args.budgets, args.rank = 64, 4, 4, 2, "0.1,0.3", 16
BUDGETS = [float(b) for b in args.budgets.split(",")]
T0 = time.time()
torch.manual_seed(0)
dev = "cuda" if torch.cuda.is_available() else "cpu"
dtype = torch.bfloat16 if dev == "cuda" else torch.float32


def log(*a):
    print(f"[{time.time() - T0:7.1f}s]", *a, flush=True)


# ---------- model ----------
from transformers import AutoTokenizer, AutoModelForCausalLM

tok = AutoTokenizer.from_pretrained(args.model)
try:
    model = AutoModelForCausalLM.from_pretrained(args.model, dtype=dtype)
except Exception as e:  # multimodal checkpoints may only load through the image-text class
    log("AutoModelForCausalLM failed, trying AutoModelForImageTextToText:", repr(e)[:200])
    from transformers import AutoModelForImageTextToText
    model = AutoModelForImageTextToText.from_pretrained(args.model, dtype=dtype)
model.to(dev).eval()
log("loaded", type(model).__name__, "on", dev, dtype)

layers = None
for name, m in model.named_modules():
    if isinstance(m, torch.nn.ModuleList) and len(m) and all(hasattr(x, "mlp") for x in m) \
            and not any(s in name for s in ("visual", "vision", "mtp")):
        layers, lname = m, name
        break
assert layers is not None, "no decoder layers found"
mlps = [l.mlp for l in layers]
assert all(hasattr(m, "down_proj") and hasattr(m, "gate_proj") for m in mlps), "expected gated (SwiGLU) MLPs"
L, I, H = len(layers), mlps[0].down_proj.in_features, mlps[0].down_proj.out_features
log(f"{lname}: {L} layers, hidden {H}, FFN width {I}")


def count(mod):
    return sum(x.numel() for x in mod.parameters())


n_ffn, n_layers, n_emb = sum(count(m) for m in mlps), sum(count(l) for l in layers), count(model.get_input_embeddings())
params = {"embedding": n_emb, "ffn": n_ffn, "attention_and_norms": n_layers - n_ffn,
          "total_text": n_emb + n_layers, "lm_head_tied": bool(getattr(model.config, "tie_word_embeddings", False))}
log("params", params)
colnorm = [m.down_proj.weight.float().norm(dim=0) for m in mlps]  # (I,)

# ---------- data ----------
from datasets import load_dataset


def chunks(split, n):
    ds = load_dataset("Salesforce/wikitext", "wikitext-2-raw-v1", split=split)
    text = "\n\n".join(t for t in ds["text"] if t.strip())
    ids = tok(text[: n * args.seq * 8], return_tensors="pt").input_ids[0]
    need = n * args.seq
    assert len(ids) >= need, f"{split}: only {len(ids)} tokens"
    return ids[:need].view(n, args.seq)


cal, ev = chunks("train", args.n_cal), chunks("test", args.n_eval)
log("data", tuple(cal.shape), tuple(ev.shape))

# ---------- hooks ----------
resid, ffn_in = [None] * L, [None] * L
S = {"mode": "off"}
KINDS = ("ffn", "half", "ahead")


def rmsn(x):
    x = x.float()
    return x * torch.rsqrt(x.pow(2).mean(-1, keepdim=True) + 1e-6)


def feats(i, kind):
    x = {"ffn": ffn_in[i], "half": resid[i], "ahead": resid[max(i - 1, 0)]}[kind]
    return F.pad(x, (0, 1), value=1.0)  # bias column


def topk_mask(s, k):
    return torch.zeros_like(s, dtype=torch.bool).scatter_(-1, s.topk(k, dim=-1).indices, True)


XtX = {k: [torch.zeros(H + 1, H + 1, device=dev) for _ in range(L)] for k in KINDS}
XtY = {k: [torch.zeros(H + 1, I, device=dev) for _ in range(L)] for k in KINDS}
share_sum = [torch.zeros(I, device=dev) for _ in range(L)]
W, static_rank = {}, None
PRED = {"pred_ffn": "ffn", "pred_half": "half", "pred_ahead": "ahead", f"pred_ahead_r{args.rank}": "ahead_r"}
METHODS = ["oracle", "random", "static", "window"] + list(PRED)


def make_mask(i, c, method, budget):
    k = max(1, round(budget * I))
    if method == "oracle":
        return topk_mask(c, k)
    if method == "random":
        return topk_mask(torch.rand_like(c), k)
    if method == "static":
        m = torch.zeros(I, dtype=torch.bool, device=c.device)
        m[static_rank[i][:k]] = True
        return m.expand_as(c)
    if method == "window":  # optimistic: previous token's true top set at this layer (first token: its own)
        m = topk_mask(c, k)
        return torch.cat([m[:, :1], m[:, :-1]], 1)
    kind = PRED[method]
    s = feats(i, "ahead" if kind == "ahead_r" else kind) @ W[kind][i]
    return topk_mask(s, k)


def zeros_l():
    return [0.0] * L


ST = {"n": zeros_l(), "k90": zeros_l(), "k99": zeros_l(), "jac20": zeros_l(), "new20": zeros_l(),
      "rec": {m: {b: zeros_l() for b in BUDGETS} for m in METHODS if m not in ("oracle", "random")},
      "hit": {m: {b: zeros_l() for b in BUDGETS} for m in METHODS if m not in ("oracle", "random")}}
NEW = {"new": zeros_l(), "kept": zeros_l(), "n": zeros_l()}


def on_down(i, a):
    c = a.float().abs() * colnorm[i]  # (B, T, I)
    mode = S["mode"]
    if mode == "cal":
        y = c.sqrt().reshape(-1, I)
        for kind in KINDS:
            X = feats(i, kind).reshape(-1, H + 1)
            XtX[kind][i] += X.T @ X
            XtY[kind][i] += X.T @ y
        share_sum[i] += (c / c.sum(-1, keepdim=True)).reshape(-1, I).sum(0)
    elif mode == "stats":
        n = c.shape[0] * c.shape[1]
        ST["n"][i] += n
        s = c.sort(-1, descending=True).values.cumsum(-1)
        frac = s / s[..., -1:]
        ST["k90"][i] += ((frac < 0.9).sum(-1) + 1).float().sum().item() / I
        ST["k99"][i] += ((frac < 0.99).sum(-1) + 1).float().sum().item() / I
        orc = {b: topk_mask(c, max(1, round(b * I))) for b in BUDGETS}
        m20 = orc.get(0.2, topk_mask(c, round(0.2 * I)))
        inter, union = (m20[:, 1:] & m20[:, :-1]).sum(-1), (m20[:, 1:] | m20[:, :-1]).sum(-1)
        ST["jac20"][i] += (inter / union).sum().item() * n / (n - c.shape[0])
        ST["new20"][i] += (m20[:, 1:] & ~m20[:, :-1]).sum(-1).float().sum().item() / I * n / (n - c.shape[0])
        for meth in ST["rec"]:
            for b in BUDGETS:
                m = make_mask(i, c, meth, b)
                best = (c * orc[b]).sum(-1)
                ST["rec"][meth][b][i] += ((c * m).sum(-1) / best).sum().item()
                ST["hit"][meth][b][i] += ((m & orc[b]).sum(-1).float() / orc[b].sum(-1)).sum().item()
    elif mode == "mask":
        keep = make_mask(i, c, S["method"], S["p"])
        n = keep.shape[0] * (keep.shape[1] - 1)
        NEW["new"][i] += (keep[:, 1:] & ~keep[:, :-1]).sum().item() / I
        NEW["kept"][i] += keep[:, 1:].sum().item() / I
        NEW["n"][i] += n
        return (a * keep.to(a.dtype),)


for i, (layer, m) in enumerate(zip(layers, mlps)):
    def lp(mod, a, kw, i=i):
        resid[i] = rmsn(a[0] if a else kw["hidden_states"])
    def mp(mod, a, i=i):
        ffn_in[i] = rmsn(a[0])
    def dp(mod, a, i=i):
        return on_down(i, a[0])
    layer.register_forward_pre_hook(lp, with_kwargs=True)
    m.register_forward_pre_hook(mp)
    m.down_proj.register_forward_pre_hook(dp)


@torch.no_grad()
def run(data, want_ppl=True):
    tot, n = 0.0, 0
    for b in range(0, len(data), args.bs):
        ids = data[b:b + args.bs].to(dev)
        logits = model(input_ids=ids, use_cache=False).logits
        if want_ppl:
            tot += F.cross_entropy(logits[:, :-1].float().reshape(-1, logits.shape[-1]), ids[:, 1:].reshape(-1),
                                   reduction="sum").item()
            n += ids[:, 1:].numel()
        del logits
    return math.exp(tot / n) if want_ppl else None


# ---------- 1. calibration ----------
S["mode"] = "cal"
run(cal, want_ppl=False)
log("calibration pass done")
W = {k: [None] * L for k in KINDS + ("ahead_r",)}
for kind in KINDS:
    for i in range(L):  # free each accumulator as soon as it's solved, so this fits in a small machine's RAM
        A = XtX[kind][i].double()
        A = A + 1e-2 * A.diagonal().mean() * torch.eye(H + 1, device=dev, dtype=A.dtype)
        Wd = torch.linalg.solve(A, XtY[kind][i].double())
        W[kind][i] = Wd.float()
        if kind == "ahead":  # reduced-rank version of the one-layer-ahead predictor: (H+1)*r + r*I weights
            V = torch.linalg.eigh(Wd.T @ XtX[kind][i].double() @ Wd).eigenvectors[:, -args.rank:]
            W["ahead_r"][i] = (Wd @ V @ V.T).float()
        XtX[kind][i] = XtY[kind][i] = None
static_rank = [share_sum[i].argsort(descending=True) for i in range(L)]
del XtX, XtY
log("predictors fitted")

# ---------- 2. dense pass ----------
S["mode"] = "stats"
dense = run(ev)
log(f"dense perplexity {dense:.3f}")
per_layer = {k: [ST[k][i] / ST["n"][i] for i in range(L)] for k in ("k90", "k99", "jac20", "new20")}
recall = {m: {str(b): [ST["rec"][m][b][i] / ST["n"][i] for i in range(L)] for b in BUDGETS} for m in ST["rec"]}
hit = {m: {str(b): [ST["hit"][m][b][i] / ST["n"][i] for i in range(L)] for b in BUDGETS} for m in ST["hit"]}
log("k90 mean", sum(per_layer["k90"]) / L, "k99 mean", sum(per_layer["k99"]) / L)

# ---------- 3. masked passes ----------
masked = {}
S["mode"] = "mask"
for meth in METHODS:
    masked[meth] = {}
    for b in BUDGETS:
        for k in NEW:
            NEW[k] = zeros_l()
        S["method"], S["p"] = meth, b
        pp = run(ev)
        new = sum(NEW["new"]) / sum(NEW["n"])
        kept = sum(NEW["kept"]) / sum(NEW["n"])
        masked[meth][str(b)] = {"ppl": pp, "new_per_token": new, "kept": kept,
                                "new_per_layer": [NEW["new"][i] / NEW["n"][i] for i in range(L)]}
        log(f"{meth:>18} keep {b:.0%}: ppl {pp:9.3f}  new neurons/token {new:.3f}")

res = {"model": args.model, "seq": args.seq, "n_cal": args.n_cal, "n_eval": args.n_eval,
       "eval_tokens": args.n_eval * (args.seq - 1), "device": dev, "dtype": str(dtype), "layers": L, "hidden": H,
       "ffn_width": I, "rank": args.rank, "params": params, "budgets": BUDGETS, "dense_ppl": dense,
       "per_layer": per_layer, "recall": recall, "hit": hit, "masked": masked,
       "predictor_weights": {"full": (H + 1) * I, f"r{args.rank}": (H + 1) * args.rank + args.rank * I,
                             "ffn_layer": 3 * H * I},
       "seconds": round(time.time() - T0, 1)}
os.makedirs(args.out, exist_ok=True)
path = os.path.join(args.out, "results.json")
with open(path, "w") as f:
    json.dump(res, f, indent=1)
log("wrote", path)
print("RESULTS_JSON " + json.dumps(res), flush=True)
if args.upload and os.environ.get("HF_TOKEN"):
    from huggingface_hub import HfApi
    repo, sub = args.upload.split(":", 1)
    for pr in (False, True):  # a token that can only contribute gets a pull request instead of a push
        try:
            info = HfApi().upload_file(path_or_fileobj=path, path_in_repo=f"{sub}/results.json", repo_id=repo,
                                       repo_type="dataset", create_pr=pr)
            log("uploaded:", getattr(info, "pr_url", None) or info)
            break
        except Exception as e:
            log("upload failed" + (" (as a PR too)" if pr else ""), repr(e)[:300])
