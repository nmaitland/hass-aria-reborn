"""Decide whose weigh-in a measurement is.

The scale credits a weigh-in to anyone within its weight window, which is wide
enough for a visitor of similar weight to be recorded as a regular user. This
module checks weight *and* impedance against each person's recent weigh-ins.

It has no Home Assistant imports so it can be unit tested on its own.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from statistics import median

# Within this of the recent median, the weight fits the person.
NEAR_WEIGHT_G = 2000
# Beyond this it doesn't, unless they haven't weighed in for a while.
FAR_WEIGHT_G = 4000
ABSENCE_WEIGHT_G = 8000
ABSENCE_DAYS = 14
# Day-to-day impedance varies with hydration; more than this is suspicious.
IMPEDANCE_RATIO = 0.15
MIN_IMPEDANCES = 3
HISTORY_LENGTH = 7


class Status(StrEnum):
    """What happened to a measurement."""

    ACCEPTED = "accepted"
    PENDING = "pending"
    GUEST = "guest"
    DISMISSED = "dismissed"


class Fit(StrEnum):
    """How well a measurement fits one person."""

    YES = "yes"
    UNSURE = "unsure"
    NO = "no"


@dataclass(frozen=True, slots=True)
class History:
    """A person's recent accepted weigh-ins."""

    weights_g: Sequence[int]
    impedances: Sequence[int] = ()
    days_since_last: float = 0


@dataclass(frozen=True, slots=True)
class Decision:
    """The outcome for one measurement."""

    status: Status
    user_id: int | None = None
    candidates: tuple[int, ...] = ()


def fit(weight_g: int, impedance: int, history: History) -> Fit:
    """Compare a measurement with one person's recent weigh-ins."""
    difference = abs(weight_g - median(history.weights_g))
    impedance_off = False
    # Impedance is 0 when it couldn't be measured, such as with socks on.
    if impedance > 0 and len(history.impedances) >= MIN_IMPEDANCES:
        usual = median(history.impedances)
        impedance_off = abs(impedance - usual) > usual * IMPEDANCE_RATIO

    if difference <= NEAR_WEIGHT_G:
        return Fit.UNSURE if impedance_off else Fit.YES
    if impedance_off:
        return Fit.NO
    if difference <= FAR_WEIGHT_G:
        return Fit.UNSURE
    if history.days_since_last > ABSENCE_DAYS and difference <= ABSENCE_WEIGHT_G:
        return Fit.UNSURE
    return Fit.NO


def decide(
    weight_g: int, impedance: int, histories: Mapping[int, History], scale_user: int | None
) -> Decision:
    """Accept a measurement for one person, ask about it, or call it a guest.

    A weigh-in the scale credited to someone is never dropped silently.
    """
    fits = {uid: fit(weight_g, impedance, history) for uid, history in histories.items()}
    if scale_user not in fits:
        scale_user = None
    sure = [uid for uid, result in fits.items() if result is Fit.YES]

    if scale_user in sure or (len(sure) == 1 and scale_user is None):
        user_id = scale_user if scale_user is not None else sure[0]
        return Decision(Status.ACCEPTED, user_id)

    candidates = sure or [uid for uid, result in fits.items() if result is Fit.UNSURE]
    if scale_user is not None and scale_user not in candidates:
        candidates = [*candidates, scale_user]
    if candidates:
        return Decision(Status.PENDING, candidates=tuple(candidates))
    return Decision(Status.GUEST)
