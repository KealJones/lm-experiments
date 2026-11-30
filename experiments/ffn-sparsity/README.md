# FFN sparsity: only load the neurons that fire

The idea: keep the weights on disk and only load the ones a token is actually going to use. "if you dont see the vectors heading toward certain weights we just dont include them." Apple's "LLM in a flash" and PowerInfer do this for feed-forward (FFN) layers: for each token most FFN neurons barely fire, so you fetch only the rows for the ones that will. The catch is that you only know which neurons fire after computing the layer before, so in practice you have to *predict* them, ideally early enough to fetch them in time.

**Question:** in a modern small model (Qwen3.5 0.8B, SwiGLU FFNs), how few FFN neurons can a token get away with, and can you tell which ones a layer ahead?

## Setup

`ffn_sparsity.py` hooks every FFN's `down_proj` input, the SwiGLU activation `a = silu(gate) * up`. Neuron *i*'s contribution to the output is `|a_i| * ||W_down[:, i]||`.

- **Calibration** (WikiText-2 train, 128 × 512 tokens): fits a linear predictor per layer from three inputs with different lead time, plus a static "hot set" of the neurons that matter most on average.
  - `ffn`: the FFN's own input. No lead time: you only know right before you need the rows.
  - `half`: the layer's input. Half a layer early: fetch while attention runs.
  - `ahead`: the previous layer's input. A whole layer early.
  - `ahead r128`: the `ahead` predictor squeezed to rank 128 (0.59M weights per layer, 5% of an FFN layer; the full one is 3.7M, a third of an FFN layer, which is too big to be practical).
- **Eval** (WikiText-2 test, 64 × 512 tokens): keep only p% of each layer's FFN neurons per token, zero the rest, measure perplexity. Pickers: the **oracle** (the true top p%, the best possible), the predictors, **window** (whatever the previous token used at this layer, an optimistic stand-in for caching), **static** (the same hot set for every token) and **random**.

Run: `uv run experiments/ffn-sparsity/ffn_sparsity.py` (GPU; `--smoke` for a tiny CPU check). Results: `results/qwen3.5-0.8b.json`.

## Results (HF Jobs, A10G, 4 min, under $0.20 including a failed run): a token needs about half the FFN, and predicting which half loses a lot

Perplexity on WikiText-2 test with every neuron: **22.8**. Lower is better.

| how neurons are picked | keep 10% | keep 20% | keep 30% | keep 50% |
|---|---|---|---|---|
| oracle (true top neurons) | 48.6 | 30.4 | 25.7 | **23.3** |
| predictor, no lead time | 89.7 | 55.6 | 43.3 | 32.8 |
| predictor, one layer ahead | 96.9 | 56.4 | 43.2 | 32.4 |
| predictor, one layer ahead, rank 128 | 106.1 | 63.8 | 48.4 | 35.0 |
| static hot set | 340.6 | 170.9 | 106.9 | 58.1 |
| window (previous token's neurons) | 434.1 | 206.5 | 124.9 | 63.1 |
| random | 211,264 | 19,845 | 3,667 | 368 |

- **SwiGLU is mush.** 90% of a layer's output takes 56% of its neurons on average (52–59% by layer); 99% takes 84%. There's no small set of neurons doing the work. Even the oracle needs about half the FFN to stay within 2% of full perplexity, and at 20% it's already 33% worse.
- **Prediction costs more than timing does.** The one-layer-ahead predictor does as well as the no-lead one (32.4 vs 32.8 at 50%), and the half-layer one lands in the same place (32.4). So the previous layer tells you just as much about the next layer's neurons as the layer's own input does, and fetching early is free. The trouble is that a linear predictor only picks about 55–70% of the right neurons, and that alone turns the oracle's 2% hit into 42%.
- **Neighbouring tokens don't share neurons.** At a 20% budget, consecutive tokens' top sets overlap by only 24% (Jaccard; 14% in the first layers, up to 35% in the last). Reusing the previous token's neurons is worse than a fixed hot set, so keeping the last token's rows in RAM saves little.
- **Random is a disaster** (368 at 50%), so the picking really matters.

What it would cost on disk, per token, with bf16 weights (the whole FFN is 528 MB):

| picker | keep | perplexity | new FFN rows to read per token, if the previous token's rows are cached |
|---|---|---|---|
| oracle | 50% | 23.3 | 108 MB |
| predictor, one layer ahead | 50% | 32.4 | 86 MB |
| predictor, one layer ahead | 20% | 56.4 | 55 MB |
| read everything | 100% | 22.8 | 528 MB |

At a phone's 1–2 GB/s, the 50% predictor's 86 MB is still about 45–85 ms per token for the FFNs alone, for a model that's 42% worse on perplexity.

One more thing the parameter count shows: the embedding is 34% of the text model (254M of 752M, almost the same as the FFNs' 264M) and it's already a pure table lookup, one row per token. Normally that would make it free to leave on disk, but Qwen3.5 ties it to the output layer, which needs the whole table every token to score the 248k-word vocabulary. A model with an untied input embedding could leave a third of itself on disk for nearly nothing.

## What this says

On Qwen3.5 0.8B as it is, "only load the neurons that fire" doesn't have legs. The timing part of the idea works: a layer ahead predicts as well as no lead time at all. What breaks it is the activation: SwiGLU spreads the work over about half the neurons, and the predictor can't pick that half well enough. The papers that make this work use models with ReLU in the FFN (or retrain to it), where most neurons are exactly zero.

Caveats: linear predictors only (Deja Vu and PowerInfer use small MLP predictors, which should do better); one model; WikiText only (about 33k eval tokens); bf16; the window picker uses the previous token's true set, so it's optimistic.

Next: the same test on a matched ReLU/SiLU pair, like the Sparsing Law 0.8B models (same data, only the activation differs), to see whether ReLU really makes the picking easy. Those need their own model code (MiniCPM plus FastMoE), so it's a bigger setup.
