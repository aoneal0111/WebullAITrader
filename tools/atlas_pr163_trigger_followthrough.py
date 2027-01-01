"""Bounded offline study of recorded, unconfirmed structural breakout references.

One earliest verifiable observation per (symbol, family, session) is frozen
without consulting subsequent prices. Observed quotes are not hypothetical
fills, a replay of adapted plan geometry, or evidence of realized returns.
"""
from collections import Counter, defaultdict
from datetime import timedelta
from decimal import Decimal as D

from tools.atlas_pr163_scalper_fill_audit import _stamp
from tools.atlas_pr163_stale_quote_lineage import StaleQuoteLineage
from tools.atlas_pr163_adapted_plan_review import AdaptedPlanReview

WINDOW = timedelta(minutes=5)
MAX_AGE = timedelta(seconds=2)
MAX_SAMPLES = 2048
POLICY = "CONTROLLED_PAPER_GEOMETRY_COMPETITION_V1"
REASON = "EXECUTABLE_TRIGGER_NOT_CONFIRMED"


def _price(value):
    if isinstance(value, bool):
        raise ValueError("invalid price")
    result = D(str(value))
    if not result.is_finite() or result <= 0:
        raise ValueError("invalid price")
    return result


class TriggerFollowthrough:
    """No order capability; operates only on supplied recorded rows."""

    def __init__(self):
        self.samples = {}
        self.exclusions = Counter()
        self.quote_timestamp_exclusions = Counter()
        self.quote_timestamp_samples = []
        self.stale_quote_lineage = StaleQuoteLineage()
        self.adapted_plan_review = AdaptedPlanReview()
        self.bounded = False
        self.by_symbol = defaultdict(list)

    def consider(self, symbol, decision, competition, proposal):
        self.adapted_plan_review.consider(symbol, decision, competition, proposal)
        if self.bounded or proposal.get("technical_signal") is not True:
            return
        reasons = proposal.get("reasons")
        if not isinstance(reasons, (list, tuple)) or REASON not in reasons:
            return
        if competition.get("policy") != POLICY or competition.get("authority") != "OBSERVATION_ONLY":
            self.exclusions["UNVERIFIED_COMPETITION_SCHEMA"] += 1
            return
        try:
            session, family = decision["session"], proposal["strategy"]
            if not all(isinstance(x, str) and 0 < len(x) <= 128 for x in (session, family, symbol)):
                raise ValueError("identity missing")
            at = _stamp(decision["evaluation_timestamp"])
            quote_at = _stamp(decision["quote_timestamp"])
            if not at-MAX_AGE <= quote_at <= at:
                self.exclusions["STALE_OR_FUTURE_DECISION_QUOTE"] += 1
                age = (at-quote_at).total_seconds()
                status = ("SOURCE_AHEAD_OF_DECISION" if age < 0 else
                          "SOURCE_AGE_2_TO_5_SECONDS" if age <= 5 else
                          "SOURCE_AGE_5_TO_30_SECONDS" if age <= 30 else
                          "SOURCE_AGE_OVER_30_SECONDS")
                self.quote_timestamp_exclusions[status] += 1
                self.stale_quote_lineage.consider(symbol, decision, competition, at, quote_at)
                if len(self.quote_timestamp_samples) < 32:
                    self.quote_timestamp_samples.append(dict(symbol=symbol, family=family,
                        cutoff=at.isoformat(), source_timestamp=quote_at.isoformat(),
                        signed_source_age_seconds=age, status=status))
                return
            bid, ask = _price(competition["bid"]), _price(competition["ask"])
            obs = decision["observation"]
            if bid > ask or bid != _price(obs["bid"]) or ask != _price(obs["ask"]):
                self.exclusions["DECISION_QUOTE_MISMATCH"] += 1
                return
            trigger, stop = _price(proposal["structural_trigger"]), _price(proposal["structural_stop"])
            if stop >= trigger:
                self.exclusions["INVALID_STRUCTURAL_GEOMETRY"] += 1
                return
            if bid >= trigger:
                self.exclusions["BID_ALREADY_AT_OR_ABOVE_STRUCTURAL_TRIGGER"] += 1
                return
            if bid <= stop:
                self.exclusions["BID_AT_OR_BELOW_STRUCTURAL_STOP"] += 1
                return
            if not all(isinstance(r, str) for r in reasons):
                raise ValueError("invalid reasons")
        except (KeyError, ValueError, TypeError, ArithmeticError, AttributeError):
            self.exclusions["MISSING_OR_INVALID_DECISION_EVIDENCE"] += 1
            return
        key = (symbol, family, session)
        reference = dict(symbol=symbol, family=family, session=session, cutoff=at.isoformat(),
                         decision_quote_timestamp=quote_at.isoformat(), decision_bid=str(bid),
                         decision_ask=str(ask), structural_trigger=str(trigger), structural_stop=str(stop),
                         recorded_reasons=sorted(set(reasons)),
                         rejection_context="TRIGGER_ONLY" if set(reasons)=={REASON} else "MULTIPLE_REASONS")
        previous = self.samples.get(key)
        if previous is None:
            if len(self.samples) >= MAX_SAMPLES:
                # Do not report a biased partial population as a completed study.
                self.samples.clear()
                self.bounded = True
                return
        elif at > _stamp(previous["reference"]["cutoff"]):
            return
        elif at == _stamp(previous["reference"]["cutoff"]):
            if previous["reference"] != reference:
                previous["ambiguous"] = True
            return
        self.samples[key] = dict(reference=reference, ambiguous=False, quote_events=0,
                                 invalid_receipt_events=0, min_bid=None, max_bid=None,
                                 first_trigger_source_timestamp=None, first_stop_source_timestamp=None)

    def prepare(self):
        self.stale_quote_lineage.prepare()
        self.adapted_plan_review.prepare()
        self.by_symbol.clear()
        for sample in self.samples.values():
            if not sample["ambiguous"]:
                at = _stamp(sample["reference"]["cutoff"])
                self.by_symbol[sample["reference"]["symbol"]].append((sample, at, at+WINDOW))

    def observes_symbol(self, symbol):
        return (symbol in self.by_symbol or symbol in self.stale_quote_lineage.by_symbol
                or symbol in self.adapted_plan_review.by_symbol)

    def observe(self, symbol, at, bid, received_timestamp, *, ask=None):
        if ask is not None:
            self.stale_quote_lineage.observe(symbol, at, bid, ask, received_timestamp)
            self.adapted_plan_review.observe(symbol, at, bid, ask, received_timestamp)
        # Caller validates bid/ask price geometry. No assumed receipt time.
        for sample, start, end in self.by_symbol.get(symbol, ()):
            if not start < at <= end:
                continue
            try:
                received = _stamp(received_timestamp)
                if not at <= received <= end or received-at > MAX_AGE:
                    raise ValueError("outside source/receipt window")
            except (ValueError, TypeError, ArithmeticError):
                sample["invalid_receipt_events"] += 1
                continue
            sample["quote_events"] += 1
            low, high = sample["min_bid"], sample["max_bid"]
            sample["min_bid"] = str(bid if low is None else min(bid, D(low)))
            sample["max_bid"] = str(bid if high is None else max(bid, D(high)))
            ref = sample["reference"]
            for hit, name in ((bid >= D(ref["structural_trigger"]), "first_trigger_source_timestamp"),
                              (bid <= D(ref["structural_stop"]), "first_stop_source_timestamp")):
                if hit and (sample[name] is None or at < _stamp(sample[name])):
                    sample[name] = at.isoformat()

    def report(self):
        counts = Counter()
        by_family = defaultdict(Counter)
        by_context = defaultdict(Counter)
        observed_order = Counter()
        samples = []
        for _, sample in sorted(self.samples.items()):
            ref = sample["reference"]
            if sample["ambiguous"]:
                status = "AMBIGUOUS_EARLIEST_CUTOFF"
            elif not sample["quote_events"]:
                status = "NO_CAUSALLY_TIMED_QUOTES"
            else:
                trigger = sample["first_trigger_source_timestamp"] is not None
                stop = sample["first_stop_source_timestamp"] is not None
                status = ("BOTH_REFERENCES_OBSERVED" if trigger and stop else
                          "TRIGGER_REFERENCE_OBSERVED" if trigger else
                          "STOP_REFERENCE_OBSERVED" if stop else "NEITHER_REFERENCE_OBSERVED")
            counts[status] += 1
            by_family[ref["family"]][status] += 1
            by_context[ref["rejection_context"]][status] += 1
            trigger_at = sample["first_trigger_source_timestamp"]
            stop_at = sample["first_stop_source_timestamp"]
            source_order = None
            if trigger_at is not None and stop_at is not None and not sample["ambiguous"]:
                trigger_time, stop_time = _stamp(trigger_at), _stamp(stop_at)
                source_order = ("TRIGGER_MARK_EARLIER" if trigger_time < stop_time else
                                "STOP_MARK_EARLIER" if stop_time < trigger_time else
                                "SAME_SOURCE_TIMESTAMP_AMBIGUOUS")
                observed_order[source_order] += 1
            samples.append(dict(sample, status=status, both_reference_source_mark_order=source_order,
                seconds_to_first_recorded_trigger_mark=None if trigger_at is None else
                    (_stamp(trigger_at)-_stamp(ref["cutoff"])).total_seconds()))
        return dict(scope="FIRST_RECORDED_UNCONFIRMED_STRUCTURAL_REFERENCE_SHADOW_ONLY",
                    status="SAMPLE_BOUND_EXCEEDED" if self.bounded else
                           "RECORDED_REFERENCE_STUDY" if samples else "NO_VERIFIED_REFERENCES",
                    window_seconds=int(WINDOW.total_seconds()), max_source_age_seconds=int(MAX_AGE.total_seconds()),
                    sample_count=len(samples), statuses=dict(counts),
                    by_family={key:dict(value) for key,value in sorted(by_family.items())},
                    by_rejection_context={key:dict(value) for key,value in sorted(by_context.items())},
                    both_reference_source_mark_order=dict(observed_order),
                    excluded_proposal_observations=dict(self.exclusions),
                    decision_quote_timestamp_exclusions=dict(self.quote_timestamp_exclusions),
                    stale_quote_lineage=self.stale_quote_lineage.report(),
                    adapted_plan_review=self.adapted_plan_review.report(),
                    decision_quote_timestamp_examples=list(self.quote_timestamp_samples),
                    samples=samples,
                    note="First verifiable observation per symbol/family/session; not independent trades. "
                         "Recorded bid marks may be sparse or conflicting; first timestamps are matching source marks, "
                         "not a proven event sequence. Both references observed does not mean either would have filled. "
                         "Structural references can differ from adapted plan prices. No execution or profitability inference.")
