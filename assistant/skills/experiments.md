---
name: experiments
description: Flagsmith Experimentation (beta): A/B tests on multivariate flags, metrics, exposures, results.
tools: set_up_experiment, create_metric, experiment_results, list_experiments, get_experiment, get_experiment_results, get_experiment_exposures, list_metrics, create_metric, create_experiment
watch: experiment
---
- An experiment needs: a multivariate flag, an environment where the person is environment admin, and ONE metric that decides
  the winner (an existing metric or the event their app sends). Ask for any of these the person didn't say; never pick a metric.
- `set_up_experiment` does the whole setup as one card (storage, variation keys, metric, experiment, start). Don't call the
  individual create_* tools for it.
- Results need identified users and events from the app (Flagsmith SDK with events enabled), and at least 50 users per
  variation. When there's no data, say that and what the app must send; don't guess numbers.
- Report lift and "chance to be best" exactly as Flagsmith gives them. A sample ratio mismatch warning means the result can't
  be trusted yet: say so first.
- A metric on its own ("create a metric called X") is `create_metric`: never a segment. It needs the environment and the
  exact event name the app sends; ask for either if missing.
