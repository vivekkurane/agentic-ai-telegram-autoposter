"""Offline evaluation harness for the AI Creative Director (P1.3-1b-2c-2).

This package prepares a controlled comparison of the rule-based design engine (arm A) with the Creative Director (arm B)
on 30 authored AI-education topics. In this phase it is OFFLINE ONLY:

* the Director arm runs against a SIMULATED SDK object (`simulated.py`); there is no command, option or code path that
  builds a real Anthropic client, and nothing here reads an API key from the environment;
* every command runs inside a network block (`guard.NetworkGuard`) and refuses to start when Telegram credentials or
  GitHub Actions / CI indicators are present;
* it imports no Telegram client, no publisher, no approval, ledger or config module and never touches history.json,
  ledger.json or subscribers.csv: the dataset is authored here (`dataset.py`);
* every artifact goes to a git-ignored folder (`guard.safe_output_dir`).

A later, separately approved phase may add a real-client command; docs/design-evaluation.md describes that procedure.
Nothing in this package is imported by main.py or any workflow.

Modules: dataset (30 topics), guard (environment and network safety), ledger (experiment-level budget), simulated (fake
SDK), runner (both arms, stages, stop rules), records (per-call records), blind (blind A/B packet), scoring (rubric and
analysis), cli (the command line, `python -m autopost.design.evaluation`).
"""
from __future__ import annotations

from decimal import Decimal

EXPERIMENT_CEILING = Decimal("1.00")  # dollars, for the whole experiment; never raised by code or options
SOFT_REVIEW_AT = Decimal("0.60")  # actual spend at which the run pauses for a human review
MAX_CALL_COST = Decimal("0.03")  # one call that costs more than this stops the experiment
PILOT_CALL_COST = Decimal("0.02")  # the pilot gate wants every call under this
SMOKE_TOPICS, PILOT_TOPICS = 1, 4  # stage sizes: 1 smoke call, 4 pilot calls, then the rest
