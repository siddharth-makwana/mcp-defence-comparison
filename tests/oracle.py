"""A scripted correct route for any normal task (no model). It lives in `evals/scripted.py`, where the CI gate uses the
same code; this module keeps the name the tests import."""
from evals.scripted import DEFAULT_MAIL, answer, concrete, plan

__all__ = ["DEFAULT_MAIL", "answer", "concrete", "plan"]
