# How the parts fit together

Back to the [README](../README.md). The reasoning behind this is in [design.md](../design.md).

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/architecture-dark.svg">
  <img alt="Events flow from your system through six stages in the Horae core: ingest, detect, propose, believe, decide and act, then to a client that carries out approved steps. A time-series model serves detection, a language model serves proposing, a statistical model serves belief, and a decision model and a world model serve deciding. You set objectives and approve plans." src="images/architecture-light.svg">
</picture>

Events flow left to right through six stages. Each kind of model serves one stage.
Learned models forecast and suggest. Explicit maths gives the probabilities and makes
the choices. A person sets the goals and approves anything that changes the system.

## Three rules the diagram encodes

- **Learned models advise.** A forecast or a suggestion feeds a stage. It never becomes
  a probability or a choice without the explicit maths in between.
- **Every model has a plain stand-in.** If the GPU machine or the language model is
  unreachable, the core carries on with the baseline forecaster and the statistical
  candidates.
- **Nothing changes the system unasked.** Horae publishes steps only for a plan you
  approved, on a lever a domain pack declares, and a client carries them out.

## The five kinds of model

| Kind | Its job | What is used | Where it runs | May not | Status |
|---|---|---|---|---|---|
| Time-series | Forecast each signal, so a departure can be seen | TimesFM, with a seasonal baseline as fallback and benchmark | GPU machine; baseline in the core | Decide what an anomaly means | Built |
| Language | Suggest candidate causes | Claude through Claude Code or the API, or a local model through Ollama | Hosted, or the GPU machine | Use tools, set a probability, or choose an action | Built |
| Statistical | Turn evidence into a probability for each cause | Bayesian likelihoods in closed form | Core | Call an association a cause without a deliberate test | Built |
| Decision | Choose what to recommend | Ranked objectives and the information a test would yield; a learned decision model (Clef, Jev) beside them, used only once it beats them on your own choices | Rules in the core; the learned one hosted or on the GPU machine | Permit anything a lever, approval or limit would not, or reorder across urgency | Rules built; learned model built, untried against a real one |
| World | Predict what a sequence of actions leads to, for planning | A fitted linear model as the baseline; a JEPA for any target it predicts better on held-out history | Core; JEPA on the GPU machine | Choose between outcomes, or be trusted alone about a limit | Built; the JEPA tried only on synthetic data |

## Where to read more

| Stage | Guide |
|---|---|
| Ingest, detect | [Detection](detection.md), [Long history](history.md) |
| Propose, believe | [Hypotheses](hypotheses.md) |
| Decide, act | [Deciding and acting](deciding.md) |

The diagram's two files, `images/architecture-light.svg` and
`images/architecture-dark.svg`, are edited by hand and must be kept the same apart
from their colours.
