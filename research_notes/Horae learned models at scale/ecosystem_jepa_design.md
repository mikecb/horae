# An ecosystem-scale JEPA for Horae: design choices, evidence, and a fair test

Research notes, written 1 January 2027. They build on the single-site review in
`research_notes/Horae modeling literature review/jepa_world_models.md` and do not repeat it:
where a point rests on that review it is tagged [secondary] and says so.

**Scope.** What a joint-embedding predictive architecture (JEPA) over a whole operational
ecosystem (thousands of numeric series plus events on a typed topology graph) would have to
be to work as well as it can, and how it compares with masked reconstruction, autoregressive
and generative models, contrastive learning and graph-structured models.

**Tags.** Every finding carries exactly one tag.
[read] = I read the cited sections, tables or limitations at the primary page.
[excerpt] = I saw only a search extract or the abstract page of the primary source.
[secondary] = taken from another document (here, the earlier Horae review) and not re-read.
[unverified] = I could not open the primary page.

**How sources were read.** Full text through `arxiv.org/html/<id>` where it exists. About 40
fetches. Every 2026 arXiv identifier below was opened at arxiv.org (full text or abstract
page) and exists, except where the tag says otherwise. Sources older than 2024 are marked
"older".

**One-paragraph answer.** As of January 2027 nobody has published a JEPA over mixed events
and series for an operational ecosystem, nor a JEPA at thousands of channels, nor a
comparison of JEPA latents with a linear factor model on the jobs Horae's dependence model
has (grouping, counting factors, regime, projection). The owner's expectation that a JEPA
will shine at scale is therefore untested rather than supported or refuted. What the
controlled comparisons of 2026 do show is narrower: latent prediction gives better frozen
features than reconstruction for state, regime and fault-type read-outs under noise, it does
not help forecasting and often hurts it, it loses to masked modelling on sparse event
sequences, its benefit depends on the backbone, and on telemetry it needs an anchor
(reconstruction, a codebook or an observation head) to avoid collapsing to a few dimensions.
The design those results support is an anchored, hierarchical, mostly channel-independent
latent-predictive state model small enough for one RTX 4090. Its strongest rival is not
another deep objective but a pretrained forecaster per series followed by a lagged,
regime-switching linear factor model on the residuals. The last section says how to test one
against the other.

---

## 1. Is latent prediction a better pretraining objective than the alternatives for multivariate telemetry?

### Takeaway

It depends on the job, and the split is consistent across the controlled studies of 2026.
For frozen-feature classification and state read-outs, latent prediction is the best or
joint-best objective and beats a reconstruction twin of the same architecture by roughly 4
to 7 accuracy points. For forecasting it gives nothing: the pretrained encoder loses to a
randomly initialised frozen one and to training from scratch. For anomaly detection no
objective wins consistently. For sparse event sequences the one direct comparison has JEPA
losing to masked modelling. The benefit also depends on the backbone: the architectures that
mix everything with dense global attention gain least.

### Cited Findings

- [read] The one broad controlled benchmark (seven objectives on one shared 8-layer
  Transformer, 5 seeds, against a frozen random encoder and supervised training from scratch)
  concludes "No single SSL method consistently outperforms the others." Win rates of
  self-supervised pretraining over its control: forecasting 18% (linear probe), 31% (MLP
  probe), 9% (fine-tune; from scratch wins in over 90% of cases); classification 46%, 40%,
  67%; anomaly detection 54% to 97% depending on metric and head.
  [Major, Razmadze, Shavit, arXiv 2605.19462](https://arxiv.org/abs/2605.19462)
- [read] In the same benchmark LeJEPA is the best linear-probe classifier on 5 of 9 sets
  (2 of 9 after fine-tuning) and leads one anomaly set (MSL), but "never beats a frozen
  random encoder" on forecasting (up to 101% worse). On SWaT every self-supervised method is
  worse than random features on two of the three F1 variants.
  [arXiv 2605.19462](https://arxiv.org/abs/2605.19462)
- [read] Same architecture, objective swapped (CHARM, a channel-aware sensor encoder):
  JEPA against reconstruction-only gives 66.7% against 62.3% classification accuracy (+4.4
  points, "largest single-factor effect" in the ablation), and no difference in forecasting
  (ETTh1 MSE 0.432 against 0.432; ETTh2 0.392 against 0.398).
  [CHARM, arXiv 2605.31580](https://arxiv.org/abs/2605.31580)
- [read] Same architecture, objective swapped (Laya, EEG, frozen linear probe, trained on a
  10% subset of a 29,109-hour corpus): latent prediction 0.603 mean clinical accuracy,
  predicting the pre-encoder token sequence 0.567, raw-signal reconstruction 0.529 (7.4
  points behind). On the motor-imagery tasks the three are level (0.395, 0.389, 0.390).
  Under injected noise at 10 dB the latent model keeps 91% of clean accuracy; a published
  reconstruction-pretrained model (LaBraM, a different architecture) keeps 78%. The authors'
  reading is that reconstruction "biases representations toward high-variance artifacts".
  [Laya, arXiv 2603.16281](https://arxiv.org/abs/2603.16281)
- [read] LeJEPA pretraining in front of nine forecasting backbones on eleven sets, compared
  with the same backbone trained from scratch: spread of more than 25 points. Crossformer
  and FEDformer improve everywhere (up to +6.4% MAE); STGCN improves on 5 of 6 traffic sets
  (up to +8.3%); iTransformer gets worse on 4 of 5; Autoformer loses 15.5% MAE on Weather;
  ASTGCN loses 10.4% on PEMS08. The authors observe, without claiming a cause, that backbones
  with dense global self-attention benefit least and those with structurally constrained
  mixing (graph convolution, segment attention, frequency decomposition) benefit. No linear
  forecaster is in the comparison.
  [Feng, Liao, Ng, Liang, arXiv 2609.31680](https://arxiv.org/abs/2609.31680)
- [read] A latent next-embedding foundation model trained on 170 billion points (EIDOS)
  reaches mid-table on GIFT-Eval (MASE 0.757, CRPS 0.547) and does not catch Chronos-2. Its
  ablation: adding the latent loss alone moves overall MASE from 0.7678 to 0.7678; the gain
  (1.4% MASE, 2.3% CRPS; 2.5% and 4.7% at long horizon) comes only with an
  observation-grounding term, and without it the latent loss trajectory "is indicative of
  representation collapse". Robustness to added Gaussian noise is better than the baselines.
  [EIDOS, arXiv 2602.14024](https://arxiv.org/abs/2602.14024)
- [read] On EEG with a state-space backbone (LuMamba, 4.6M parameters), a LeJEPA-style
  objective alone "produces diffuse embeddings", reconstruction alone gives more clustered
  latents and is 1 to 4 points better in distribution, and the mixed objective generalises
  best to electrode layouts unseen in pretraining (3 of 5 tasks; AUPR up by over 20% on the
  16-channel set). Note the variant: this is view alignment plus SIGReg, not masked latent
  prediction. [LuMamba, arXiv 2603.19100](https://arxiv.org/abs/2603.19100)
- [excerpt] On longitudinal health-record event sequences (MIMIC-IV), three JEPA
  formulations "train stably without representational collapse" yet "consistently
  underperform standard MLM"; shrinking the target does not recover performance. The authors
  conclude that "stable latent prediction alone is insufficient" and that defining meaningful
  latent targets is the open problem. Abstract only; workshop oral.
  [Gupta, Delaney, Russo, NeurIPS 2026 workshop](https://neurips.cc/virtual/2026/175485)
- [excerpt] On a toy linear dynamical system with known latent state, JEPA at first looks
  markedly more robust to noise than an autoencoder, but the autoencoder's failures trace to
  "asymmetries in objectives and … bottleneck/component-selection effects (confirmed by PCA
  baselines)"; a gated predictive autoencoder "matches or outperforms JEPA". Abstract only
  (no HTML version). [Potapov et al., arXiv 2603.14131](https://arxiv.org/abs/2603.14131)
- [read] A next-latent-prediction model without a teacher (LeNEPA) found that a JEPA recipe
  tuned on ECG was weaker when reused unchanged on another dataset; single seed, univariate,
  best-layer values. [LeNEPA, arXiv 2607.00958](https://arxiv.org/abs/2607.00958)
- [excerpt] A mask-free forward-prediction JEPA (CF-JEPA) reports the best average accuracy
  among self-supervised baselines on UCR and UEA classification and second place on
  univariate forecasting, and notes that the online encoder and its EMA copy differ: the
  online one is higher-rank and better for classification, the EMA one smoother and better
  for forecasting (27% lower multivariate MSE by switching). Abstract only.
  [CF-JEPA, arXiv 2606.07031](https://arxiv.org/abs/2606.07031)
- [secondary] TS-JEPA's positive results and the 2026 audits of LeJEPA-family world models
  are covered in the earlier review and not repeated here.
  [earlier review, via TS-JEPA arXiv 2509.25449](https://arxiv.org/abs/2509.25449)

### Inferences

- Latent prediction buys invariance to unpredictable, high-variance detail. That is an
  advantage when the job is to read a slow state through noise (fault type, regime, clinical
  state) and a cost when the job is to reproduce values (forecasting). Horae's dependence
  model has jobs of the first kind (grouping, regime, how many factors) and one of the second
  (projection). A single JEPA is unlikely to be the best model for both.
- Observability data are described by their own benchmark authors as "zero-inflated, highly
  stochastic, and exhibit minimal temporal structure" (section 3). That is the condition
  under which the Laya authors argue reconstruction wastes capacity on noise. It is the best
  argument in the literature for the owner's expectation. It is an argument by analogy from
  EEG: nobody has run the matched comparison on telemetry.
- The backbone result matters for design. If the benefit of JEPA pretraining is smallest
  where mixing is dense and unconstrained, an ecosystem model that attends across everything
  is the configuration least likely to profit from the objective.
- The toy-system result and the health-record result are warnings that an apparent JEPA
  advantage can be a bottleneck or feature-selection effect that a linear method shares, and
  that stable training is not the same as useful targets.

### Gaps

- No controlled comparison of these objectives on operational telemetry at the scale of a
  site (hundreds to thousands of heterogeneous series with events). Every study above uses
  ETT-style forecasting sets, UEA classification, EEG, or the five familiar anomaly sets.
- No comparison includes a linear forecaster or a linear factor model as the reference, with
  the single exception noted in section 5 (CHARM against PCA on SKAB).
- Diffusion and flow objectives appear only inside the benchmark of 2605.19462 (TimeDART);
  I found no study of them as representation learners for telemetry jobs.
- Incident retrieval as a downstream job is not in any of the controlled comparisons.

---

## 2. What architecture handles thousands of heterogeneous channels?

### Takeaway

What has scaled is not full attention over channels and time. It is (a) treating each series
independently in time and mixing across series rarely, (b) pooling channels into a small set
of learned queries, in a hierarchy when there are thousands, or (c) sparse top-k attention.
Channel-dependent models have no consistent advantage over channel-independent ones on
existing wide benchmarks; they gain where cross-dependence truly exists, and the gain grows
with width. All of this evidence is for supervised forecasters. No JEPA has been shown
beyond tens of channels.

### Cited Findings

- [read] Time-HD (16 datasets with 1,000 to 20,000 channels): among existing baselines
  "CD methods do not show a consistent or significant performance advantage over CI methods".
  A model with hierarchical latent queries and a full-rank covariance regulariser (U-Cast) is
  first on 12 of 16 and about 15% better than iTransformer. In its synthetic vector-
  autoregression study channel-independent models win when channels are independent,
  channel-dependent ones win when they are not, and the gap grows with channel count (100,
  250, 2,000). Ablation differences are small (MSE 1.243 against 1.260 to 1.269).
  [U-Cast / Time-HD, arXiv 2507.15119](https://arxiv.org/abs/2507.15119)
- [read] Dense attention over 3,850 channels and 7 patches is 26,950 tokens and about 726
  million scores per head per layer. A sparse three-path attention (own history, a compressed
  cross-section state, top-k selected peers) is linear in channel count, 6.4 times faster at
  2,048 channels where dense attention runs out of memory on an H100, and close in accuracy
  (ECL 0.163 against 0.156; Traffic 0.386 against 0.380). The authors note that
  "channel-independent models remain competitive with elaborate multivariate architectures".
  Supervised forecasting, fixed variable sets.
  [NSTA, arXiv 2612.13030](https://arxiv.org/abs/2612.13030)
- [read] Toto, the observability forecaster (151M parameters, about 2.36 trillion training
  points, 43% from a monitoring platform), factorises attention and sets the ratio by
  hyperparameter search to 11 time-wise blocks for every 1 variate-wise block, "drawing from
  our experience that time relationships are often more important than cross-variate
  relationships". Its benchmark has a median of 60 variates per series. The variate-wise
  block is bidirectional and permutation-invariant across the variates of one multivariate
  series (a block mask only keeps separate series in a batch apart); it uses no grouping or
  topology among them. [Toto / BOOM, arXiv 2505.14766](https://arxiv.org/abs/2505.14766)
  (2025)
- [read] CHARM attends over all channels and all time steps (quadratic in both) and lists as
  limitations that this is "prohibitively large, especially for datasets with a large number
  of unrelated channels" and that it needs a text description per sensor, whose manual
  curation is "not scalable". Pretraining its 7.1M-parameter encoder took about 18 hours on
  8 A100 GPUs. [CHARM, arXiv 2605.31580](https://arxiv.org/abs/2605.31580)
- [read] In CHARM the text descriptions work as addressing, not knowledge: shuffling them
  costs 2.6 points, random embeddings 0.7 points, and descriptions from the wrong domain
  change 8 of 2,002 predictions. "Text thus functions less as a source of domain knowledge
  than as a channel-addressing mechanism." Context is perturbed by segment masking in time
  and by dropping whole channels. [arXiv 2605.31580](https://arxiv.org/abs/2605.31580)
- [read] Variable channel sets in JEPA practice: Laya and LuMamba embed each channel
  independently, add an encoding of the electrode's coordinates, and let a few learned
  queries cross-attend over channels at each time step to produce one mixed state sequence;
  the JEPA then predicts masked blocks of time in that pooled space. Laya trains across 17
  channel layouts. The Laya authors conclude that "objective and architecture must be
  designed jointly" and that structured channel mixing is what lets the JEPA objective train
  stably. [Laya, arXiv 2603.16281](https://arxiv.org/abs/2603.16281);
  [LuMamba, arXiv 2603.19100](https://arxiv.org/abs/2603.19100)
- [read] Fusing channels into one token costs localisation. HEPA's authors list as "honest
  losses" that channel-fusion tokenisation dilutes events confined to one sensor (BATADAL,
  MBA). [HEPA, arXiv 2605.11130](https://arxiv.org/abs/2605.11130)
- [read] Scale information should survive tokenisation. On a 5G observability dataset most
  time-series models do poorly; the exception embeds each patch's mean and standard
  deviation, and restoring absolute scale improves nearly every model (up to 30 to 41 points
  for one that normalises it away).
  [TelecomTS, arXiv 2510.06063](https://arxiv.org/abs/2510.06063)
- [read] Depth is not the lever at these data sizes: 2 layers beat 8 in 14 of 21 forecasting
  comparisons and 24 beat 8 in 3 of 21 (single seed); doubling epochs gave nothing.
  [arXiv 2605.19462](https://arxiv.org/abs/2605.19462)

### Inferences

- The architecture the evidence supports is hierarchical and mostly independent in time:
  per-series causal patch tokens that keep scale; a small amount of cross-series mixing;
  pooling by learned queries up the containment structure Horae already has (series to
  entity, entity to group, group to site); latent prediction at the pooled levels, not at
  every series. This keeps cost near linear in the number of series.
- Horae has something the EEG models use coordinates for and CHARM uses text for: every
  series already has a role, a unit and a place in the topology. Those are the natural
  channel address. CHARM's ablation suggests the address needs to be consistent, not rich.
- Pooling and localisation pull against each other. Anything that must name the series
  (grouping anomalies, placing) needs per-series tokens kept alongside the pooled state.

### Gaps

- No published JEPA, and no self-supervised encoder of any kind, evaluated at 1,000 or more
  heterogeneous channels. The wide-channel results are supervised forecasters.
- No ablation of masking across signals (dropping whole entities or subgraphs) for
  telemetry. CHARM drops channels but does not report the effect separately.
- Whether hierarchical pooling preserves the number of independent factors is untested.

---

## 3. Events and text together with series

### Takeaway

The working practice in observability research is to turn logs into per-template count
series and traces into per-minute statistics, and then to treat everything as one
multivariate series. That is not elegant but it is what the best-performing multimodal
incident models do. JEPAs exist for event sequences alone, with mixed results, and count-
based baselines remain hard to beat on sparse event streams. I found no JEPA, and no other
latent-predictive model, over mixed events and numeric series for operations.

### Cited Findings

- [read] ARMOR (self-supervised, microservice incidents): "logs are parsed into event
  frequency series, and traces are aggregated into minute-level statistics", concatenated
  with metrics at one-minute resolution; separate encoders for dense metrics and sparse
  events; a gated fusion that tolerates a whole missing modality; a graph attention network
  over the service topology; trained by next-step prediction in observation space with whole
  modalities randomly dropped. Trained on a single RTX 4090. Evaluated on a 46-node and an
  18-instance system (210 and 133 failures). Best on every metric against nine learned
  baselines; no simple statistical baseline is reported. Losing the metrics hurts far more
  than losing logs or traces.
  [ARMOR, arXiv 2603.25538](https://arxiv.org/abs/2603.25538)
- [read] DES-JEPA learns a shared discrete codebook over event types with a JEPA and then
  predicts the next event in context. Events only, no numeric series, one step ahead.
  Zero-shot top-1 accuracy is 0.200 on HDFS logs and 0.136 on BGL logs (120 types);
  fully trained specialists beat it on the four low-cardinality sets; no most-frequent or
  Markov baseline is reported. The codebook collapses without a perplexity regulariser and
  code restarts. Pretrained on one RTX 2080 Ti in about a day.
  [DES-JEPA, arXiv 2610.38445](https://arxiv.org/abs/2610.38445)
- [excerpt] On health-record event sequences JEPA underperforms masked modelling
  (section 1). [NeurIPS 2026 workshop](https://neurips.cc/virtual/2026/175485)
- [read] Clin-JEPA takes the other route to mixed data: an LLM reads each hour of the record
  as text and a 92M-parameter predictor rolls the latent state forward. Co-training is
  unstable ("the untrained predictor drags the encoder toward collapse") and needs a
  five-phase curriculum; removing a phase degrades 48-hour rollout by 6.3 to 66 times.
  One frozen embedding serves 34 tasks at mean AUROC 0.845, 0.838, 0.884 on three benchmarks
  against 0.811, 0.817, 0.879 for the best per-task tuned baseline (ridge, LightGBM, LSTM,
  TCN) and separates deteriorating from stable patients at Cohen's d = 1.59 against 0.50 or
  less for two-stage encoders. Cost: 8 H200 GPUs for about 54 hours.
  [Clin-JEPA, arXiv 2605.10840](https://arxiv.org/abs/2605.10840)
- [read] On structured event records, simple count features with gradient boosting "remain
  a strong baseline", finishing slightly ahead overall and "consistently outperforming" the
  pretrained sequence transformer (CLMBR) on the EHRSHOT tasks tested.
  [Gao et al., arXiv 2511.00782](https://arxiv.org/abs/2511.00782) (2025, workshop)
- [excerpt] The original EHRSHOT paper reported the opposite in the few-shot regime: the
  pretrained model ahead of count-based boosting at small label counts. Older (2023).
  [EHRSHOT, arXiv 2307.02028](https://arxiv.org/abs/2307.02028)
- [read] TelecomTS pairs 5G observability series with language tasks; language, reasoning
  and multimodal foundation models "struggle with the abrupt, noisy, and high-variance
  dynamics", with elevated false-positive rates in anomaly detection and misidentified root
  causes. [TelecomTS, arXiv 2510.06063](https://arxiv.org/abs/2510.06063)
- [unverified] NetFlow-JEPA, a temporal-graph JEPA for network intrusion detection evaluated
  by frozen probes, appeared in NeurIPS 2026 search listings; the listing page returned 404
  when tried and no preprint was found.
  [listing](https://neurips.cc/virtual/2026/159046)

### Inferences

- For Horae the defensible first treatment of events is the ARMOR one: each log template,
  state and alert becomes a rate or indicator channel attached to its entity, with its own
  light encoder because sparse channels want shallower processing than dense ones (ARMOR's
  sensitivity study found depth 1 best for the sparse side). This needs no new machinery and
  lets one objective cover both kinds of signal.
- Predicting sparse event channels in latent space is where I would expect a JEPA to be
  weakest. A rare event has little variance, so a latent objective with a variance-seeking
  regulariser has no reason to represent it, and the health-record result is consistent with
  that. A count-based or masked head on the event channels is the safer anchor.
- The LLM-reads-the-record route produced the strongest JEPA result I found on mixed data,
  and it is out of reach for a stateless single 4090 worker and sits badly with Horae's rule
  that the LLM proposes and never computes.

### Gaps

- No latent-predictive model over mixed events and series in operations. This is a real
  hole in the literature, not a search failure as far as I can tell.
- No temporal-point-process representation learner evaluated on incident jobs against a
  counting baseline.
- ARMOR and its peers report no non-learned baseline, so the size of their advantage over
  simple scorers is unknown (the sibling note on root-cause analysis found simple scorers
  competitive).

---

## 4. Does giving the model the known structure help?

### Takeaway

A supplied graph helps localisation and helps when data are scarce or coverage is sparse;
it does not reliably help forecasting when data are plentiful, and a model that learns
cross-series dependence from enough data can beat graph models. There is no graph-
conditioned JEPA for signals on a topology. The nearest JEPA evidence is indirect: graph-
convolutional backbones were among those that profited from JEPA pretraining.

### Cited Findings

- [read] In ARMOR, removing the topology-aware graph network barely moves anomaly detection
  on one system (F1 0.961 to 0.960) and lowers it on the other (0.997 to 0.973); it lowers
  root-cause localisation on both (Avg@5 0.910 to 0.857 and 0.893 to 0.867) and failure-type
  F1 on both (0.938 to 0.895 and 0.869 to 0.831). Swapping graph attention for GCN costs
  more localisation than removing the graph on the first system (0.829), so the operator
  matters as much as the graph. No seeds or intervals are reported for the ablation.
  [ARMOR, arXiv 2603.25538](https://arxiv.org/abs/2603.25538)
- [read] In a small real sensor network (25 towers, 9 days) graph networks are the better
  choice "when sensor deployments are sparse", they are best at 20 to 60% graph connectivity
  and degrade when the graph is emptier or fuller, and the multivariate foundation model
  Moirai "outperforms all models by natively learning cross-sensor dependencies".
  [arXiv 2511.05179](https://arxiv.org/abs/2511.05179) (2025)
- [read] JEPA pretraining improved STGCN (fixed graph convolution) on 5 of 6 traffic sets
  and hurt the attention-based spatio-temporal models on most.
  [arXiv 2609.31680](https://arxiv.org/abs/2609.31680)
- [read] Graph-JEPA is a graph-level method for small molecule and social graphs, not a
  model of signals on a graph. Its own ablation found random subgraph partitions about as
  good as structure-aware ones (MUTAG 91.25 against 91.58), and the authors note high
  variance and susceptibility to collapse.
  [Graph-JEPA, arXiv 2309.16014](https://arxiv.org/abs/2309.16014) (2023, revised 2025)
- [read] Older, abstract page only: graph-free spatial modules reach accuracy comparable to
  graph networks on five traffic benchmarks at up to 39 times the throughput.
  [SimST, arXiv 2301.12603](https://arxiv.org/abs/2301.12603) (2023, older)
- [secondary] The earlier Horae review (its notes on root-cause analysis and dependence)
  found that a supplied graph helps when data are scarce and that learned graphs add nothing
  over it. [earlier review](../Horae%20modeling%20literature%20review/causal_rca_and_dependence.md)

### Inferences

- Horae's topology is best used as a mask and a pooling plan, not as a message-passing
  network: restrict the rare cross-series attention to a series' entity and graph
  neighbours, and pool along containment. That gives the cost saving of sparse attention and
  the localisation benefit ARMOR measured, without committing to one GNN operator.
- The topology Horae holds cannot be assumed complete (3,085 relations for 637 series in
  the first deployment). A model confined to the known graph
  cannot discover the dependence the dependence model exists to find. The compressed
  cross-section path of NSTA, or a few global queries, is the cheap way to leave a door open.
- The value of the graph should fall as history grows. The test in the last section varies
  both so that the crossover can be seen.

### Gaps

- No experiment anywhere compares a JEPA with and without a supplied dependency graph.
- No study varies how wrong or incomplete the supplied graph is. For Horae that is the
  realistic case.
- Traffic-forecasting ablations on predefined against adaptive graphs turned up in search
  with mixed conclusions; I did not read them and rely on none of them.

---

## 5. Do self-supervised latents improve the jobs Horae has, against linear baselines?

### Takeaway

Early warning and anomaly prediction: learned latents give small, real gains over other
neural baselines on hard benchmarks where every method is close to chance; only one study I
read compares with PCA, and there the gain is about 0.10 F1. Similar-incident retrieval: a
large gain over raw distance, but against a weak baseline and with contrastive learning, not
a JEPA. Grouping anomalies and counting independent factors: no evidence at all. The
strongest evidence that a learned latent can recover planted dynamical structure is for
contrastive learning with an explicit dynamics model, and for identifiable sparse VAEs, not
for JEPAs.

### Cited Findings

- [read] The one direct comparison with a linear multivariate baseline: on SKAB (industrial
  testbed) CHARM's frozen features reach F1 0.86 with false-alarm rate 19.4% and missed-
  alarm rate 12.7%; PCA with T² and Q statistics reaches F1 0.76 with 26.6% and 24.9%; a
  masked-reconstruction foundation model 0.82; a contrastive encoder 0.79; isolation forest
  0.29. One dataset. [CHARM, arXiv 2605.31580](https://arxiv.org/abs/2605.31580)
- [read] Early warning (HEPA, horizon-conditioned JEPA, 2.16M parameters, 14 benchmarks,
  metric AUROC over horizons): best on 10 of 14 at full labels and 6 of 14 at 10% labels,
  but the margins are small and the absolute values show how hard the job is: C-MAPSS-2 0.57
  against 0.56, PSM 0.57 against 0.56, VIX 0.57 against 0.57, SMAP 0.59 against 0.64 for
  the masked autoencoder, BATADAL 0.57 against 0.66 for PatchTST. On C-MAPSS-1 its RMSE is
  28.5 against a domain state of the art of 12.2. No non-neural baseline on most sets.
  The encoder's first principal component holds 61% of variance on C-MAPSS-1 and tracks
  time to failure (median Spearman 0.97), and the model keeps 92% of its score with labels
  from 2 of 85 engines. The masked autoencoder is better for gradual drift.
  [HEPA, arXiv 2605.11130](https://arxiv.org/abs/2605.11130)
- [read] Anomaly prediction (SC-JEPA; does the next 100 steps contain an anomaly): F1 and AUC
  of 33.6 and 66.1 on MSL against 27.0 and 60.4 for PatchTST; 72.9 and 85.0 on SWaT against
  70.6 and 81.9; 61.6 and 77.9 on PSM against 58.2 and 75.8. Baselines include K-means and
  DeepSVDD; I saw no PCA or regression baseline. Cross-domain pretraining loses (PSM AUC
  77.9 to 66.8). [SC-JEPA, arXiv 2602.04643](https://arxiv.org/abs/2602.04643)
- [read] Retrieval of similar network situations from real access-point telemetry with a
  contrastive encoder: mean average precision 0.908 against 0.533 for raw L2 distance,
  precision at 1 of 1.0 against 0.525. The baseline is raw distance only; augmentations help
  some classes and hurt others.
  [Dötterl, arXiv 2509.24446](https://arxiv.org/abs/2509.24446) (2025)
- [read] A small sepsis study (7 biomarkers, 618 validation patients, CPU): JEPA latents
  with XGBoost reach AUPRC 0.636 at onset against 0.165 for raw features, but with a linear
  classifier the JEPA latents reach only 0.171, and the JEPA's score falls 65% from onset to
  ten hours ahead against 17% for a fine-tuned VICReg encoder and 48% for a supervised TCN.
  Weak evidence (one small dataset, validation split).
  [arXiv 2607.16681](https://arxiv.org/abs/2607.16681)
- [read] Recovering planted state from learned features is hard in general: on a generator
  with exact labels, 37 pretrained models with linear probes reach at best 0.689 mean R² on
  dense state against 0.999 for an oracle, and windowed statistics alone reach 0.27 to
  0.53. Single channel; the authors warn against using it to rank architectures.
  [Aionoscope, arXiv 2607.00956](https://arxiv.org/abs/2607.00956)
- [read] Contrastive learning with an explicit latent dynamics model recovers planted
  dynamics under a non-linear observation map, with theory: linear dynamics R² 99.0%
  (oracle 99.5%); switching linear dynamics 99.5% latent and 99.9% dynamics R² against 76.8%
  and 85.5% for plain contrastive learning; non-linear dynamics 94.1% against 41.0%, and a
  single linear dynamics model reaches only 81.2%. Synthetic, low-dimensional.
  [Dynamics contrastive learning, arXiv 2410.14673](https://arxiv.org/abs/2410.14673)
  (ICLR 2025)
- [excerpt] MOSAIC, a sparse temporal VAE, identifies latents "via regime-conditioned
  temporal variation" and recovers for each latent a sparse set of observed variables, with
  finite-sample recovery guarantees for a group-lasso estimator; it reports domain-consistent
  variable groups on the Tennessee Eastman process among others. Abstract only.
  [MOSAIC, arXiv 2605.05524](https://arxiv.org/abs/2605.05524) (NeurIPS 2026)
- [excerpt] Predictive self-supervised objectives, including stop-gradient ones, can be cast
  as latent distribution matching, and predictive matching "yields identifiable latent
  representations under mild assumptions, even with nonlinear predictors". Abstract only.
  [Mikulasch, Zenke, arXiv 2605.03517](https://arxiv.org/abs/2605.03517) (ICML 2026)
- [secondary] Koopman-style regime clustering (65.5% against 38.8% purity on synthetic data)
  and the PCA baselines of "Quo Vadis" are in the earlier review.
  [earlier review, via arXiv 2511.09783](https://arxiv.org/abs/2511.09783)

### Inferences

- "Which signals move together" is a support-recovery problem. The method with a recovery
  guarantee for exactly that (a sparse map from each latent to a named set of observed
  variables, identified through regime changes) is MOSAIC's sparse VAE, a reconstruction
  model. A JEPA has no decoder and so no direct statement about which series a latent
  governs; it would need a probe or an attribution step, each of which needs its own
  false-positive measurement. This is a structural disadvantage of the JEPA for the grouping
  job, independent of scale.
- For "how many independent factors", an isotropy regulariser works against the measurement:
  it pushes the embedding to fill its dimensions whatever the data's rank (section 6). A
  factor count read from a SIGReg-trained latent would need calibration on planted data
  before it meant anything.
- Early warning is where the JEPA papers have their clearest wins, and the wins are a few
  hundredths of AUROC over neural baselines. Without a linear or survival-model baseline on
  the same split there is no effect size against the thing Horae would otherwise use.

### Gaps

- No study compares self-supervised latents with a linear factor model for grouping
  co-moving signals or for estimating the number of factors. Nothing, in either direction.
- No incident-retrieval study with a JEPA, and none with a PCA or DTW baseline.
- No early-warning study on operational telemetry with a matched false-alarm rate against a
  non-neural baseline. HEPA and SC-JEPA both lack one.
- MOSAIC and the latent-distribution-matching paper were read at abstract level only.

---

## 6. Training stability and collapse on high-dimensional, low-rank telemetry

### Takeaway

On telemetry, a continuous JEPA collapses to a handful of dimensions unless something anchors
it, and every telemetry JEPA that works adds an anchor: reconstruction, a codebook, an
observation-grounding loss, or all three. SIGReg removes the teacher network and most
schedule tuning but has four documented weaknesses: its gradient vanishes as collapse sets
in, it confounds scale with shape, it can miss rank collapse at small batch, and it cannot
prevent a model from encoding only what is constant within an episode. The last is the one
that matters most for a multi-site model.

### Cited Findings

- [read] On server and spacecraft telemetry, without its codebook a continuous EMA JEPA puts
  100% (PSM), 90.9% (MSL) and 92.7% (SWaT) of embedding variance in the top five principal
  components and "performance collapses to near-random"; with the codebook the shares are
  43.5%, 51.9% and 31.9%. Removing the reconstruction anchor "triggers model collapse".
  [SC-JEPA, arXiv 2602.04643](https://arxiv.org/abs/2602.04643)
- [read] Other anchored designs: EIDOS's latent loss needs observational grounding or it
  shows a collapse signature; Var-JEPA: "Removing reconstruction terms … causes
  representational collapse"; LuMamba's best model mixes LeJEPA with reconstruction.
  [EIDOS, arXiv 2602.14024](https://arxiv.org/abs/2602.14024);
  [Var-JEPA, arXiv 2603.20111](https://arxiv.org/abs/2603.20111);
  [LuMamba, arXiv 2603.19100](https://arxiv.org/abs/2603.19100)
- [read] SIGReg needs enough weight and the threshold moves with the setup. Laya collapses
  to a constant below λ = 0.02 and had to lower λ from 0.05 to 0.02 to stay stable over a
  longer run; the controlled benchmark is stable from λ = 0.002 (effective rank 108 to 115
  of 128) and collapses at 0 (rank 20.5, accuracy 31% against 54% for a random encoder).
  Removing stop-gradient costs Laya 0.4 points at 10,000 steps and 13.1 clinical points at
  20,000. [Laya, arXiv 2603.16281](https://arxiv.org/abs/2603.16281);
  [arXiv 2605.19462](https://arxiv.org/abs/2605.19462)
- [read] In the same sweep, every SIGReg weight that avoids collapse gives forecasting error
  worse than a random encoder on all five sets (ETTh1 0.616 to 0.665 against 0.414). The
  authors note that high effective rank goes with negative forecasting transfer and "do not
  establish isotropy as the cause". [arXiv 2605.19462](https://arxiv.org/abs/2605.19462)
- [read] Two limitations of SIGReg identified by authors close to it: "its gradient
  diminishes as the embedding collapses … vanishing precisely when correction is needed
  most", and "it does not decouple scale from shape". On a low-rank image task all the
  regularisers tried are within a point of each other (80.5 to 80.8; VICReg 79.9).
  Images only. [VISReg, arXiv 2606.02572](https://arxiv.org/abs/2606.02572)
- [excerpt] As a label-free score for choosing among frozen representations, SIGReg can
  prefer a chance-level representation to a perfect one (selection regret 0.892 ± 0.012),
  loses discrimination as dimension grows, and moves 162 times under rescaling of unchanged
  features. The authors state that this does not evaluate LeJEPA's combined training loss.
  Abstract only.
  [Pandya, NeurIPS 2026 affinity event](https://neurips.cc/virtual/2026/162774)
- [secondary] The isotropy audit in the earlier review: SIGReg misses rank collapse at batch
  sizes of 256 or less. [earlier review, via arXiv 2611.31216](https://arxiv.org/abs/2611.31216)
- [read] SIGReg against an EMA teacher in the same small model (HEPA): SIGReg wins on 6 of
  12 sets and loses on 4. Neither dominates.
  [HEPA, arXiv 2605.11130](https://arxiv.org/abs/2605.11130)
- [read] Slow-feature collapse. The hierarchical JEPA paper from the LeJEPA group proves
  that for any regulariser that looks only at the marginal distribution of embeddings
  ("Variance–covariance regularization, whitening, entropy penalties and SIGReg … all look
  only at the marginal law, so none can exclude the collapse"), an encoder that reads only
  what is constant within an episode (scene, camera) attains zero prediction loss and zero
  penalty. "A barrier has to act on the joint law of z across time." In their diverse-scene
  runs training does select that collapse, and they prevent it with an inverse-dynamics loss
  on actions. [H-JEPA, arXiv 2610.06805](https://arxiv.org/abs/2610.06805), Appendix L
- [read] Co-training an encoder and a rollout predictor has two failure modes, collapse and
  a moving target space that makes rollouts diverge; Clin-JEPA needs five phases to avoid
  both. [Clin-JEPA, arXiv 2605.10840](https://arxiv.org/abs/2605.10840)
- [read] A linearised stability theory gives three practical controls of collapse: predictor
  scale (margin inversely proportional), masking ratio (view correlation) and EMA rate as a
  timescale. On tabular JEPAs raising predictor scale drops normalised accuracy from 0.872
  to 0.586. Linear theory; its extension beyond that is empirical.
  [Drive vs. Decay, arXiv 2610.02344](https://arxiv.org/abs/2610.02344)
- [excerpt] Isotropy is not free for downstream use: replacing the isotropic target with a
  learnable diagonal covariance improves planning over LeWorldModel in four of four
  environments. Abstract only. [AnisoWM, arXiv 2609.37441](https://arxiv.org/abs/2609.37441)
- [read] Recipes do not transfer unchanged: LeNEPA's authors say SIGReg "still introduces
  scale and placement hyperparameters" and that an ECG-tuned recipe weakened on another
  dataset. CHARM ran no hyperparameter sweep for reasons of compute.
  [LeNEPA, arXiv 2607.00958](https://arxiv.org/abs/2607.00958)

### Inferences

- Telemetry is low-rank by nature (that is what a factor model exploits). An isotropic
  target asks the encoder to spread variance evenly across latent dimensions. Either the
  latent is narrow enough that isotropy is harmless, or the regulariser manufactures
  dimensions. For Horae this argues for a narrow latent, a variance floor or soft codebook
  in place of full isotropy, and always reporting effective rank and top-five variance share
  next to any result.
- Slow-feature collapse maps directly onto Horae. The "background that is constant within an
  episode" is the identity of the site, the device and the season. In a corpus pooled over
  sites, "which site is this" is perfectly predictable and satisfies any marginal
  regulariser. Horae has no actions to build an inverse-dynamics barrier from. The available
  barriers are the ones that act across time: a reconstruction or forecasting anchor on
  de-seasonalised, per-series-standardised residuals; predicting changes and not levels; and
  measuring the within-series share of latent variance as a collapse diagnostic.
- No recipe can be said to "reproduce" on telemetry. The closest is SIGReg plus stop-gradient
  plus an anchor, with λ found by a small sweep per corpus.

### Gaps

- No audit of SIGReg or VICReg on data with the rank profile of telemetry (a few strong
  factors, thousands of near-duplicate channels).
- No stability study at thousands of channels or over multi-year histories.
- The "Limits of SIGReg" paper and AnisoWM were read at abstract level only.

---

## 7. Uncertainty and multi-modal futures in latent space

### Takeaway

Nobody has shown calibrated predictive statements from a JEPA's latent space on time series.
The stochastic and variational JEPAs of 2026 are for images and tables; their raw
uncertainties are underdispersed and need recalibration, and they rank errors only weakly.
Every system that makes a probabilistic statement about telemetry does so with a head in
observation space (quantiles, a Student-t mixture, a survival curve) trained on observed
values or labels.

### Cited Findings

- [read] A conditional-VAE JEPA for images: predicted uncertainty correlates with error at
  Spearman 0.327 pooled and 0.161 within an image; raw predictions are underdispersed
  (regression calibration error 0.180 against 0.237 for deterministic I-JEPA); a single
  temperature fitted afterwards brings it to 0.068; the authors call it "not a reliable
  localiser of error within an image".
  [Giakoumoglou et al., arXiv 2611.09302](https://arxiv.org/abs/2611.09302)
- [read] Var-JEPA puts the whole model under one ELBO with decoders, needs KL annealing, is
  shown on tabular data only, and uses latent uncertainty for selective prediction;
  competitive with raw-feature XGBoost, not clearly ahead.
  [Var-JEPA, arXiv 2603.20111](https://arxiv.org/abs/2603.20111)
- [read] Probabilistic output in practice: EIDOS adds a quantile forecasting loss in
  observation space; HEPA freezes the encoder and fine-tunes a 198K-parameter predictor to a
  survival CDF on labels (pretrained predictor initialisation adds at most 0.003 AUROC);
  Toto uses a Student-t mixture head, whose replacement by a single Student-t raises NLL by
  27.2%. [EIDOS, arXiv 2602.14024](https://arxiv.org/abs/2602.14024);
  [HEPA, arXiv 2605.11130](https://arxiv.org/abs/2605.11130);
  [Toto, arXiv 2505.14766](https://arxiv.org/abs/2505.14766)
- [read] Rollout quality is measurable without labels: Clin-JEPA reports predictor skill
  relative to copy-forward at each horizon (degradation factor 1.06 at 48 hours for the
  co-trained model) and the effective rank of predicted against true embeddings.
  [Clin-JEPA, arXiv 2605.10840](https://arxiv.org/abs/2605.10840)
- [secondary] VJEPA and the intervention-gap and one-step-fidelity audits are in the earlier
  review. [earlier review, via arXiv 2608.29998](https://arxiv.org/abs/2608.29998)

### Inferences

- For Horae, which must say "this limit will be crossed within N days with probability p",
  the predictive statement should come from an observation-space head with conformal or
  held-out calibration, as the frozen JEPA already does with its per-horizon held-out RMSE
  band. A latent-space distribution is not yet a thing one can calibrate against anything a
  person can check.
- Multi-modal futures (the pump either recovers or trips) are exactly what a deterministic
  latent predictor averages away. A discrete regime code (SC-JEPA's soft codebook) with a
  transition model is a cheaper route to multi-modality than a variational latent, and it
  can be tested against a hidden Markov baseline.

### Gaps

- No variational or energy-based JEPA evaluated for calibration on time series.
- No study of whether latent rollout error predicts observation-space forecast error on
  telemetry.

---

## 8. Compute: what trains on one RTX 4090

### Takeaway

Compute is not the binding constraint for the models the evidence supports. Telemetry JEPAs
of 2 to 25 million parameters train in minutes to a day on one consumer or workstation GPU.
What does not fit is full attention over channels and time, an LLM encoder, or pretraining a
general foundation model from scratch. Larger models and more pretraining data did not
reliably help in the studies that tried.

### Cited Findings

- [read] Single RTX 4090: SC-JEPA trains on one; ARMOR trains and runs on one.
  [SC-JEPA, arXiv 2602.04643](https://arxiv.org/abs/2602.04643);
  [ARMOR, arXiv 2603.25538](https://arxiv.org/abs/2603.25538)
- [read] Smaller still: DES-JEPA pretrains on one RTX 2080 Ti in about a day; HEPA (2.16M
  parameters) pretrains per dataset "under one minute … on a single A10G GPU".
  [DES-JEPA, arXiv 2610.38445](https://arxiv.org/abs/2610.38445);
  [HEPA, arXiv 2605.11130](https://arxiv.org/abs/2605.11130)
- [read] The seven-objective benchmark: an 8-layer, width-128 Transformer on about 680,000
  windows takes 4 to 5 hours (2 to 4 layers, 2 to 3 hours; 24 layers, about 10) at 8 to 32 GB
  peak memory on one 96 GB card. Part of that range exceeds a 4090's 24 GB and would need a
  smaller batch. [arXiv 2605.19462](https://arxiv.org/abs/2605.19462)
- [read] A 23M-parameter forecasting foundation model trained mostly on synthetic data on a
  single A100 in under a week.
  [Tiny-TSM, arXiv 2511.19272](https://arxiv.org/abs/2511.19272) (2025)
- [read] Out of reach or close to it: CHARM's 7.1M-parameter encoder needed 8 A100s for 18
  hours because of full channel-by-time attention; Clin-JEPA 8 H200s for 54 hours; Toto
  151M parameters and 2.36 trillion points. Laya used two L40S GPUs at batch 512 for 10,000
  to 20,000 steps, which is larger than a 4090 but not by an order of magnitude.
  [CHARM](https://arxiv.org/abs/2605.31580); [Clin-JEPA](https://arxiv.org/abs/2605.10840);
  [Toto](https://arxiv.org/abs/2505.14766); [Laya](https://arxiv.org/abs/2603.16281)
- [read] Bigger was not better: EIDOS at 12.7M, 23.3M and 91.7M parameters shows no
  monotonic gain (the smallest has the best CRPS); Laya trained on ten times the data and
  twice the steps "did not consistently outperform" the small run; doubling synthetic
  pretraining data did not help in the benchmark; in-domain pretraining beat a general corpus
  for forecasting (34 wins, 11 losses, 4 ties under linear probing).
  [EIDOS](https://arxiv.org/abs/2602.14024); [Laya](https://arxiv.org/abs/2603.16281);
  [arXiv 2605.19462](https://arxiv.org/abs/2605.19462)

### Inferences

- A site of 5,000 series at hourly resolution for three years is about 130 million points.
  With channel-independent patching that is a few hundred thousand to a few million
  windows depending on stride, the order of the benchmark's corpus. A 2 to 4 layer model
  of that kind should train on it in hours on a 4090 (my estimate from the benchmark's
  timings, not a published figure). Per-site
  training, with weights kept in the site's store and sent with each call as now, is feasible
  at the target scale.
- The evidence gives no compute-based reason to pool sites. It gives a weak statistical
  reason not to expect much from pooling (in-domain beats general; cross-domain pretraining
  lost in SC-JEPA) and one risk from it (slow-feature collapse, section 6).

### Gaps

- No published training-time figure for a telemetry JEPA at thousands of channels.
- No published example of hierarchical pooling (U-Cast style) trained on a consumer GPU.

---

## 9. How to evaluate: probes, frozen-encoder protocols and planted structure

### Takeaway

The protocols that separate real learning from artefact in 2026 have five parts: a frozen
random encoder of the same architecture as a control; the same architecture trained with a
different objective; supervised training from scratch; several seeds; and calibration
baselines between a floor and an oracle on a generator with exact labels. Linear-probe
ranking does not predict fine-tuned ranking, point-adjusted F1 inflates, and the training
loss or the regulariser value is not a safe model-selection score.

### Cited Findings

- [read] Controls that changed conclusions: against a random frozen encoder, pretraining
  wins forecasting in only 18% of linear-probe comparisons; a diffusion objective that loses
  to random features under a linear head is best on about 90% of sets under an MLP head, so
  "linear probing does not predict fine-tuning ranks".
  [arXiv 2605.19462](https://arxiv.org/abs/2605.19462)
- [read] A planted-structure generator separates the latent process (components, regimes,
  events, frequency, amplitude, phase, timing) from the view of it, emits seeded streams
  with exact labels, and reports every model between calibration baselines: metric floor,
  raw waveform, random projection, FFT power, windowed statistics and oracles. Its authors'
  cautions: single channel, "probe failure" does not mean the information is absent, and
  "Do not use this first snapshot for architecture rankings".
  [Aionoscope, arXiv 2607.00956](https://arxiv.org/abs/2607.00956)
- [read] Identifiability-style metrics for planted dynamics: R² between recovered and true
  latents up to an affine map, R² of recovered dynamics, and accuracy of recovered regime
  labels after Hungarian matching; baselines are the same encoder without a dynamics model
  and a model given the true dynamics.
  [Dynamics contrastive learning, arXiv 2410.14673](https://arxiv.org/abs/2410.14673)
- [read] Width as an experimental axis with planted dependence: a vector autoregression with
  and without cross-channel terms at 100, 250 and 2,000 channels shows when channel-dependent
  modelling pays. [U-Cast, arXiv 2507.15119](https://arxiv.org/abs/2507.15119)
- [read] Point-adjusted F1 inflates anomaly scores; HEPA reports horizon AUROC and the
  benchmark reports event-wise and affiliation F1 beside it, on which the win rates differ
  widely (54% against 94%). [HEPA](https://arxiv.org/abs/2605.11130);
  [arXiv 2605.19462](https://arxiv.org/abs/2605.19462)
- [excerpt] PCA baselines explained an apparent JEPA advantage on a toy system (section 1),
  and SIGReg alone is not a safe label-free selection score (section 6).
  [Potapov et al.](https://arxiv.org/abs/2603.14131);
  [Pandya](https://neurips.cc/virtual/2026/162774)
- [read] Evaluating on sets whose training split was in the pretraining corpus muddies a
  result: CHARM's forecasting probes are on ETT sets whose train splits it pretrained on.
  [CHARM, arXiv 2605.31580](https://arxiv.org/abs/2605.31580)

### Inferences

- A test of the JEPA for Horae has to be a test of three separate claims, each with its own
  control: that a learned model beats the linear baseline; that the latent-prediction
  objective, and not just the architecture, is responsible (the reconstruction twin); and
  that training did anything (the random frozen encoder). The protocol in the last section is
  built on that.
- Horae's own rule (a known answer recovered from synthetic data, with a measured
  false-positive rate) is stricter than any protocol above in one respect: none of them
  measures a false-positive rate in a world with no planted structure. That null world is
  the most important addition.

### Gaps

- No multichannel planted-structure benchmark with topology, lags and regimes exists;
  Aionoscope is single-channel and the dynamics-contrastive tests are low-dimensional.
- No published protocol evaluates grouping or factor counting by a learned encoder.

---

## Implications for Horae

### What the evidence says (each point rests on findings read above)

1. **The expectation that a JEPA will shine at ecosystem scale is untested.** There is no
   published JEPA over mixed events and series for operations (section 3), none at a thousand
   or more channels (section 2), none conditioned on a signal topology (section 4), and no
   comparison of any self-supervised latent with a linear factor model on grouping or factor
   counting (section 5). The literature neither supports nor refutes the owner's expectation.
2. **Where latent prediction has a measured advantage, it is on the right kind of job.**
   Against a reconstruction twin it gives +4.4 points (CHARM) and +3.6 to +7.4 points (Laya)
   on frozen state classification, it is more robust to noise, and it is label-efficient for
   early warning (HEPA). State, regime and precursor read-outs are what the dependence model
   is for.
3. **It has a measured disadvantage on projection.** JEPA pretraining does not beat a random
   frozen encoder on forecasting (2605.19462), adds nothing without observation grounding
   (EIDOS), and in one small study its features degraded fastest with horizon (sepsis).
   "Long horizons" in the sense of forecasting values far ahead is the place the evidence is
   least favourable.
4. **It loses to masked modelling on sparse event sequences** in the one direct comparison
   (NeurIPS 2026 workshop, abstract), and count-based baselines remain strong there.
5. **On telemetry it needs an anchor.** Unanchored, it collapses to about five dimensions
   (SC-JEPA). Every working telemetry or biosignal JEPA adds reconstruction, a codebook or
   grounding.
6. **Scale helps channel-dependent models when dependence exists** (U-Cast's planted study)
   and is computable with hierarchical pooling or sparse attention (U-Cast, NSTA). This is
   evidence for a learned cross-series model at scale. It is not evidence for the JEPA
   objective in particular.
7. **The JEPA objective profits least from dense global attention** (2609.31680) and most
   from structurally constrained mixing.
8. **One 4090 is enough** for models of 2 to 25 million parameters on a site's history
   (section 8). Bigger models and bigger corpora did not reliably help.
9. **A pooled, multi-site corpus invites slow-feature collapse**: no marginal regulariser,
   SIGReg included, can stop an encoder from representing only what is constant within an
   episode (H-JEPA, Appendix L).

### What I infer (my reasoning, not established by any source)

- The owner is right that the small first deployment undersells a learned model: at 637
  series and two weeks of history nothing but a linear model has enough data, and the
  planted-dependence result says the case for cross-series learning strengthens with width.
  The earlier review's verdict was correct for that size and should not be read as a verdict
  on scale.
- I disagree with one part of the expectation as stated. The evidence points to the JEPA's
  strength being **state at the present moment and shortly ahead, read through noise**, not
  long-horizon projection. Long horizons in the hierarchical-JEPA work (18% to 73% success
  on a maze with three levels) come from planning with actions in simulated control, and
  even there "a second level helps only when the data is temporally structured". Horae has
  no actions and does not plan with this model. If long-horizon projection of values is the
  goal, a forecaster is the better-supported tool and the JEPA is the weaker one.
- The JEPA has a structural handicap for the grouping job: it has no decoder, so it cannot
  say which series a latent governs without a further attribution step that needs its own
  false-positive measurement. A sparse-decoder model states this directly.
- Widening the scope beyond one site is not what the evidence says would make the JEPA work
  best. In-domain pretraining beat general corpora, cross-domain pretraining lost, more data
  did not help, per-site training is cheap, and pooling adds the slow-feature risk. It also
  conflicts with a standing project rule ("Never add a path by which one site's data, or
  anything learned from it, reaches another"), which only the owner can change. The route to
  a warm start that needs no rule change is pretraining on synthetic ecosystems and public
  telemetry, then training per site. Tiny-TSM and the benchmark's synthetic-corpus result
  (a tie with real data) make that plausible, not proven.
- The existing frozen JEPA (a 16-step MLP encoder, latent 32, one-step predictor with a
  supervised read-out) is not the design the 2026 evidence supports. A fair test needs a new
  research harness outside the frozen module; unfreezing is the owner's decision.

### The best-supported design

An **anchored, hierarchical latent-predictive state model**, per site, 2 to 10 million
parameters. Each choice is traced to the section that supports it.

| Choice | Design | Basis |
|---|---|---|
| Tokens | Causal patches per series, channel-independent in time, with each patch's mean and scale kept as features; events and states as rate or indicator channels with a shallower encoder | Sections 2, 3 (TelecomTS, ARMOR, Toto) |
| Channel address | Embedding of the series' role, unit and entity type from placing; no free text | Section 2 (CHARM: addressing, not knowledge) |
| Cross-series mixing | Rare (about one block in ten), masked to the entity and its graph neighbours, plus a few global queries so that unlisted dependence can be found | Sections 2, 4 (Toto, NSTA, ARMOR) |
| Hierarchy | Learned-query pooling along containment: series to entity, entity to group, group to site; per-series tokens kept for localisation | Section 2 (U-Cast, Laya, HEPA's losses) |
| Objective | Forward, horizon-conditioned latent prediction of the pooled states at several horizons; no augmentations | Sections 1, 5 (HEPA, CF-JEPA, LeNEPA) |
| Anchor | A reconstruction or quantile head on standardised, de-seasonalised residuals, and a masked-count head on event channels | Sections 1, 3, 6 (EIDOS, SC-JEPA, LuMamba, health-record result) |
| Anti-collapse | Shared encoder with stop-gradient; a variance floor or soft codebook in a narrow latent in preference to full isotropy; λ swept per corpus; batch above 256 | Section 6 |
| Regimes | Soft codebook over the site-level state with a transition model | Sections 6, 7 (SC-JEPA) |
| Predictive statements | Observation-space quantile head, calibrated on held-out history; nothing read from latent variance | Section 7 |
| Size and depth | 2 to 4 layers, width 128 to 256 | Sections 2, 8 |
| Diagnostics always reported | Effective rank, top-five variance share, within-series share of latent variance, rollout skill against copy-forward | Sections 6, 7 |

It predicts and never decides, keeps no state on the worker, and is admitted per job only
where it beats the baseline, as the project rules require.

### Its strongest rival

**A pretrained forecaster per series, then a lagged, regime-switching linear factor model on
the residuals, with the topology used for grouping.** Concretely: a zero-shot time-series
foundation model removes what each series predicts about itself; lag-augmented PCA or a
dynamic factor model over the residuals gives co-movement, loadings (which name the series
involved) and a factor count by a standard criterion; a hidden Markov or per-regime fit
handles regime dependence; projection comes from the forecaster's own quantiles. It is the
rival because it is strong exactly where the JEPA is weak (projection, naming the series,
counting factors, sparse events by counting), it has known false-positive behaviour, it needs
no training run, and the sibling notes found each piece competitive on its own. Its weakness
is the owner's point: its cost and its misspecification both grow with width when dependence
is non-linear and changes with regime.

The second rival is a control and must be in every experiment: **the same architecture
trained by masked reconstruction or next-patch prediction**. If it matches the JEPA, a
learned model has earned its place and the JEPA objective has not.

### A fair test of the owner's expectation

**Synthetic ecosystem generator** (exact labels, seeded, in the spirit of Aionoscope and the
U-Cast and dynamics-contrastive studies, extended to many channels):

- A typed topology (site, groups, entities, series) with K latent factors whose loadings
  follow the graph for a chosen fraction of series and ignore it for the rest, so that a
  supplied graph is partly right, as Horae's is.
- Planted dependence of three kinds, each with a strength dial: lagged propagation along
  edges (lags of 1 to 48 steps); non-linear coupling (saturation, thresholds, products of
  factors); and regime dependence (a hidden Markov regime that changes loadings and lags).
- Events: template counts driven by factor thresholds, and events that cause level shifts.
- Nuisance: per-series seasonality, heavy-tailed noise, zero inflation, missing stretches,
  slow drift, and a constant offset per entity (the slow feature).
- Planted incidents: a precursor in a few series, a lagged spread, then a limit crossing.
- **A null world** with the same marginals and no cross-series dependence.
- Axes: width 64, 256, 1,024, 4,096 series; history of 2 weeks, 2 months, 1 year, 3 years
  at hourly resolution; each dependence dial from zero upward. At least 5 seeds per cell.

**Jobs and measures**, each at a false-positive rate fixed on the null world:

| Job | Measure |
|---|---|
| Grouping | Pairwise precision and recall of co-moving series against the planted groups; groups reported in the null world |
| Factor count | Error in the estimated K, by a rule fixed in advance for each method |
| Regime | Adjusted Rand index against the planted regime |
| Early warning | Horizon AUROC and lead time at a matched false-alarm rate; event-wise, never point-adjusted |
| Projection | Pinball loss and coverage of held-out quantiles at 1 hour to 7 days |
| Retrieval | Precision at k for incidents of the same planted kind |

**Contenders.** Floor: seasonal naive per series. B1: the linear factor model Horae names
as its baseline. B2: lag-augmented PCA or a dynamic factor model, and a graph-restricted
sparse VAR. B3: B2 with regime switching. B4: the forecaster-plus-factor rival above.
C1: the design's architecture, frozen at random initialisation. C2: the same architecture
trained by masked reconstruction and by next-patch prediction. C3: the same architecture
trained with supervision where labels exist (an upper reference). J1: the design with an EMA
teacher and variance-covariance terms. J2: with SIGReg. J3: the anchored design. J4: J3
without the topology mask. J5: J3 without the anchor.

**What would show the JEPA earning its place.** All four, on the same cells:

1. J3 beats B1 to B4 on grouping, regime or early warning at the matched false-positive
   rate, with a margin larger than the spread across seeds.
2. The margin grows with width and with the non-linear and regime dials, and is near zero
   when those dials are at zero. In the purely linear, single-regime world the factor model
   is optimal; a JEPA "win" there means a leak.
3. J3 beats C2. Otherwise the credit belongs to the architecture.
4. The crossover happens at a width and history a real site will have. A win that needs
   three years of history at 4,096 series is a result about the future, and should be
   reported as that.

**What would count against it.** Any of: no margin over B2 to B4 at any width a 4090 can
train; a margin that disappears against C2; more groups reported in the null world than the
baseline reports; a margin within seed spread; J5 collapsing and J3's advantage traceable
entirely to its anchor head (then the latent objective is a passenger); projection no better
than B4 (expected, and it would mean the JEPA is not the projection model); success only
under probes trained on labels a site would not have.

**Real-data experiments**, after the synthetic one, because only the synthetic one has a
known answer:

- Semi-synthetic on Horae's own history: inject planted lagged and non-linear bursts into
  the first deployment's recorded series and score recovery against the current grouping
  (which measured 196 of 200 planted bursts and no groups in 560 quiet days). This tests the
  challenger against the incumbent on the incumbent's own terms.
- Width: the Time-HD sets (1,000 to 20,000 channels) for whether hierarchical pooling holds
  up, with U-Cast and a channel-independent model as references.
- Observability: BOOM (median 60 variates) for projection against Toto's published numbers;
  TelecomTS for anomaly and root-cause tasks with scale kept.
- Mixed modalities with a known topology: the two microservice incident sets ARMOR uses
  (46 nodes; 18 instances; metrics, logs and traces), adding the non-learned baselines ARMOR
  omits.
- Early warning with a linear reference: SKAB and the Tennessee Eastman process against PCA
  with T² and Q, at a matched false-alarm rate.

None of this needs a change to the frozen modules; it is an offline harness. Building the
design into Horae, and any move to share learning across sites, would each need the owner's
decision.

---

## Sources not read, and what was not verified

- "Limits of SIGReg for Label-Free Model Selection": abstract page only (no paper text).
- "Are Joint-Embedding Predictive Objectives Effective for Longitudinal EHRs?": abstract
  page only. It carries the only direct JEPA-against-masked-modelling result on event
  sequences, so that conclusion rests on an abstract.
- Potapov et al. (2603.14131), CF-JEPA (2606.07031), AnisoWM (2609.37441), MOSAIC
  (2605.05524), latent distribution matching (2605.03517): abstract pages only.
- NetFlow-JEPA: listing page returned 404; no preprint found; unverified.
- UR-JEPA (2606.01443), hierarchical world-model planning (2604.03208), TopoST (2611.15440),
  AlertBERT (2602.06534), an Amazon workshop paper on a learned low-rank prior for
  cross-variable attention, and several traffic-forecasting graph ablations appeared in
  search only. None is relied on.
- Venues: HEPA, CHARM, NSTA and SC-JEPA venue claims came from search extracts and are not
  stated above as fact.
- The PNNL building benchmark left unread by the earlier review is still unread.
