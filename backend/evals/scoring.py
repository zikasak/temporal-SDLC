"""What the stages' scorers share: telling a run that could not take place from a stage
that failed at its task, and summaries over repeated runs of the same cases."""
import re
from collections import defaultdict
from collections.abc import Callable, Iterable
from typing import Any

from langfuse import Evaluation
from temporalio.exceptions import ApplicationError

from app.docker_agents import AgentCredentialsError

# The output key that says a case did not run: its item is no evidence about the model.
NOT_RUN = 'not_run'
# An agent's container failed for what the agent did, not for its provider or Docker: it
# used up its turns, or its output did not pass its own completion check.
_AGENT_EXIT = re.compile(r'^\S+ agent exited with code')
_AGENT_FAULT = re.compile(r'exceeded the tool-turn limit|validate_completion|final_validation')


def not_run(exc: BaseException) -> bool:
    """Whether a stage failed for a reason that says nothing of the model: the fixture,
    Docker, credentials, the database or the provider. A stage whose host checks refused
    what the agent wrote, or whose agent did not finish its task, did run."""
    cause: BaseException | None = exc
    while cause is not None:
        if isinstance(cause, AgentCredentialsError):
            return True
        cause = cause.__cause__
    if type(exc) is not RuntimeError and not isinstance(exc, ApplicationError):
        return True
    text = str(exc)
    if _AGENT_EXIT.match(text):
        return not _AGENT_FAULT.search(text)
    return text.startswith('Docker ')


def skipped(output: Any) -> list[Evaluation] | None:
    """The only score of an item that did not run, or None for one that did."""
    if isinstance(output, dict) and not output.get(NOT_RUN):
        return None
    reason = output.get('error') if isinstance(output, dict) else output
    return [Evaluation(name='completed', value=0.0, comment=str(reason)[:500])]


def attribute(item: Any, name: str) -> Any:
    """An attribute of a Langfuse dataset item, or of a local one, which is a mapping."""
    return item.get(name) if isinstance(item, dict) else getattr(item, name, None)


def values(result: Any) -> dict[str, float]:
    return {score.name: score.value for score in result.evaluations}


def rate(name: str, results: Iterable[Any], score: str,
         select: Callable[[Any], bool] = lambda _: True) -> list[Evaluation]:
    """The mean of an item score over the selected items that have it, if any has."""
    found = [scored[score] for result in results if select(result)
             and score in (scored := values(result))]
    return ([Evaluation(name=name, value=sum(found) / len(found), comment=f'{len(found)} items')]
            if found else [])


def by_case(results: Iterable[Any]) -> dict[str, list[float]]:
    """Whether each run of each case passed; a run that did not take place is left out."""
    passes: dict[str, list[float]] = defaultdict(list)
    for result in results:
        runs = passes[attribute(result.item, 'input')['case']]
        if 'passed' in (scored := values(result)):
            runs.append(scored['passed'])
    return dict(passes)


def summarize(results: list[Any]) -> list[Evaluation]:
    """What every stage's summary starts with. `pass_rate`: the share of runs right in
    every respect, then by the pattern of their case, so that easy cases cannot hide a
    kind the stage always gets wrong. `unstable`: the share of cases, of those run more
    than once, that passed in some runs and failed in others. `completed`: the share of
    the runs that took place, the only ones the others count."""
    patterns = sorted({attribute(result.item, 'metadata')['pattern'] for result in results})
    ran = [result for result in results if 'passed' in values(result)]
    scores = rate('pass_rate', ran, 'passed')
    for pattern in patterns:
        scores += rate(f'pass_rate_{pattern}', ran, 'passed',
                       lambda result, pattern=pattern: attribute(
                           result.item, 'metadata')['pattern'] == pattern)
    repeated = {case: runs for case, runs in by_case(ran).items() if len(runs) > 1}
    if repeated:
        mixed = sorted(case for case, runs in repeated.items() if 0 < sum(runs) < len(runs))
        scores.append(Evaluation(name='unstable', value=len(mixed) / len(repeated),
                                 comment=', '.join(mixed) or 'none'))
    if results:
        scores.append(Evaluation(name='completed', value=len(ran) / len(results),
                                 comment=f'{len(ran)} of {len(results)} runs'))
    return scores
