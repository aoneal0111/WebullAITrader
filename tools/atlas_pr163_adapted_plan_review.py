"""Offline forward reference study of already captured adapted PAPER plans.

No execution replay, simulated returns, policy selection or training.
"""
from collections import Counter, defaultdict
from datetime import timedelta
from decimal import Decimal as D
from tools.atlas_pr163_scalper_fill_audit import _stamp

WINDOW = timedelta(minutes=5)
MAX_AGE = timedelta(seconds=2)
MAX_SAMPLES = 8192


def _price(x):
    if isinstance(x, bool):
        raise ValueError("boolean price")
    p = D(str(x))
    if not p.is_finite() or p <= 0:
        raise ValueError("invalid price")
    return p


class AdaptedPlanReview:
    def __init__(self):
        self.samples = {}
        self.excluded = Counter()
        self.by_symbol = defaultdict(list)
        self.bounded = False

    def consider(self, symbol, decision, competition, proposal):
        if self.bounded or proposal.get("technical_signal") is not True:
            return
        if (competition.get("policy") != "CONTROLLED_PAPER_GEOMETRY_COMPETITION_V1"
                or competition.get("authority") != "OBSERVATION_ONLY"):
            self.excluded["UNVERIFIED_COMPETITION"] += 1
            return
        try:
            family, session = proposal["strategy"], decision["session"]
            if not all(isinstance(x,str) and 0 < len(x) <= 128 for x in (symbol,family,session)):
                raise ValueError("invalid identity")
            at, quote_at = (_stamp(decision[k]) for k in ("evaluation_timestamp","quote_timestamp"))
            if not at-MAX_AGE <= quote_at <= at:
                self.excluded["STALE_OR_FUTURE_DECISION_QUOTE"] += 1
                return
            plan = proposal["adapted_plan"]
            if (plan["schema"] != "ADAPTED_ENTRY_PLAN_OBSERVATION_V1"
                    or plan["authority"] != "OBSERVATION_ONLY"):
                raise ValueError("unverified plan")
            signal_at = _stamp(plan["signal_timestamp"])
            bid, ask = (_price(competition[k]) for k in ("bid","ask"))
            if (bid > ask or bid != _price(decision["observation"]["bid"])
                    or ask != _price(decision["observation"]["ask"]) or signal_at > at):
                raise ValueError("mismatched quote or future signal")
            trigger, stop, comparison, risk = (_price(plan[k]) for k in
                ("entry_trigger","adapted_stop","comparison_trigger","risk_per_share"))
            targets = plan["targets"]
            if not isinstance(targets,(list,tuple)) or not 0 < len(targets) <= 16:
                raise ValueError("invalid targets")
            targets = tuple(_price(x) for x in targets)
            if (not stop < trigger < targets[0] or any(a>=b for a,b in zip(targets,targets[1:]))
                    or bid <= stop):
                self.excluded["INVALID_OR_ALREADY_INVALIDATED_GEOMETRY"] += 1
                return
            reasons = proposal.get("reasons")
            if not isinstance(reasons,(list,tuple)) or not all(isinstance(x,str) for x in reasons):
                raise ValueError("unverified reasons")
        except (KeyError,ValueError,TypeError,ArithmeticError,AttributeError):
            self.excluded["PLAN_EVIDENCE_UNVERIFIED"] += 1
            return
        cohort = ("STRICT_READY" if proposal.get("strict_ready") is True and not reasons
                  else "OTHER_TECHNICAL")
        key = (symbol,family,session,cohort)
        ref = dict(symbol=symbol, family=family, session=session, cohort=cohort,
            cutoff=at.isoformat(), source_timestamp=quote_at.isoformat(), signal_timestamp=signal_at.isoformat(),
            entry_trigger=str(trigger), comparison_trigger=str(comparison), adapted_stop=str(stop),
            targets=[str(x) for x in targets], risk_per_share=str(risk), bid=str(bid), ask=str(ask),
            initial_bid_at_or_above_entry_trigger=bid>=trigger,
            reasons=sorted(set(reasons)), selected=proposal.get("selected") is True)
        prev = self.samples.get(key)
        if prev is not None:
            before = _stamp(prev["reference"]["cutoff"])
            if at > before:
                return
            if at == before:
                if ref != prev["reference"]:
                    prev["conflict"] = True
                return
        elif len(self.samples) >= MAX_SAMPLES:
            self.samples.clear()
            self.bounded = True
            return
        self.samples[key] = dict(reference=ref, conflict=False, valid_quotes=0, marks={})

    def prepare(self):
        self.by_symbol.clear()
        for sample in self.samples.values():
            if not sample["conflict"]:
                at = _stamp(sample["reference"]["cutoff"])
                self.by_symbol[sample["reference"]["symbol"]].append((at,at+WINDOW,sample))

    def observe(self, symbol, at, bid, ask, receipt):
        if symbol not in self.by_symbol:
            return
        try:
            received = _stamp(receipt)
            if not at <= received or received-at > MAX_AGE or not 0 < bid <= ask:
                return
        except (ValueError,TypeError,ArithmeticError):
            return
        for start,end,sample in self.by_symbol[symbol]:
            if not start < at <= received <= end:
                continue
            sample["valid_quotes"] += 1
            ref=sample["reference"]
            marks=sample["marks"]
            for level,hit in (("ENTRY_TRIGGER",bid>=D(ref["entry_trigger"])),
                             ("ADAPTED_STOP",bid<=D(ref["adapted_stop"])),
                             ("FIRST_TARGET",bid>=D(ref["targets"][0]))):
                # Earliest observed crossing by receipt, not assumed order execution.
                candidate=dict(source_timestamp=at.isoformat(),received_timestamp=received.isoformat(),
                               bid=str(bid),ask=str(ask))
                old=marks.get(level)
                if hit and (old is None or received<_stamp(old["received_timestamp"])):
                    marks[level]=candidate
                elif old is not None and received==_stamp(old["received_timestamp"]) and old!=candidate:
                    sample["conflict"]=True

    @staticmethod
    def _cutoff_outcome(sample):
        """Separate already-triggered observations from later trigger cohorts.

        No entry/fill is assumed. A target already reached at cutoff is not
        future success; a target/stop receipt and source ordering must agree.
        """
        ref, marks = sample["reference"], sample["marks"]
        if sample["conflict"]:
            return "AMBIGUOUS_REFERENCE_OR_RECEIPT"
        if D(ref["bid"]) >= D(ref["targets"][0]):
            return "TARGET_REFERENCE_ALREADY_REACHED_AT_CUTOFF"
        if not sample["valid_quotes"]:
            return "NO_VALID_SUBSEQUENT_QUOTES"
        target, stop = marks.get("FIRST_TARGET"), marks.get("ADAPTED_STOP")
        if target is None and stop is None:
            return "NEITHER_REFERENCE_OBSERVED"
        if target is None:
            return "STOP_MARK_ONLY"
        if stop is None:
            return "TARGET_MARK_ONLY"
        t, s = (_stamp(x["received_timestamp"]) for x in (target, stop))
        ts, ss = (_stamp(x["source_timestamp"]) for x in (target, stop))
        if t < s and ts < ss:
            return "TARGET_MARK_BEFORE_STOP"
        if s < t and ss < ts:
            return "STOP_MARK_BEFORE_TARGET"
        return "SOURCE_RECEIPT_ORDER_UNVERIFIED"

    def report(self):
        counts=Counter()
        by_family=defaultdict(Counter)
        samples=[]
        cutoff_counts=Counter()
        cutoff_by_cohort=defaultdict(Counter)
        cutoff_by_family=defaultdict(Counter)
        for _,s in sorted(self.samples.items()):
            m=s["marks"]
            if s["conflict"]:
                status="AMBIGUOUS_REFERENCE_OR_RECEIPT"
            elif s["reference"]["initial_bid_at_or_above_entry_trigger"]:
                status="ENTRY_REFERENCE_ALREADY_REACHED_AT_CUTOFF"
            elif not s["valid_quotes"]:
                status="NO_VALID_SUBSEQUENT_QUOTES"
            elif "ENTRY_TRIGGER" not in m:
                status="NO_ENTRY_TRIGGER_MARK"
            else:
                entry=_stamp(m["ENTRY_TRIGGER"]["received_timestamp"])
                stop=_stamp(m["ADAPTED_STOP"]["received_timestamp"]) if "ADAPTED_STOP" in m else None
                target=_stamp(m["FIRST_TARGET"]["received_timestamp"]) if "FIRST_TARGET" in m else None
                # Require strict ordering in BOTH source-time and receipt-time.
                status="ENTRY_TRIGGER_MARK_ONLY_OR_OUTCOME_UNKNOWN"
                if stop is not None and stop<=entry:
                    status="STOP_MARK_BEFORE_OR_AT_ENTRY_MARK"
                elif target is not None and target==entry:
                    status="TARGET_AND_ENTRY_SAME_RECEIPT"
                elif target is not None and target>entry and (stop is None or target<stop):
                    if (_stamp(m["FIRST_TARGET"]["source_timestamp"])>_stamp(m["ENTRY_TRIGGER"]["source_timestamp"])
                            and (stop is None or _stamp(m["FIRST_TARGET"]["source_timestamp"])<_stamp(m["ADAPTED_STOP"]["source_timestamp"]))):
                        status="TARGET_MARK_AFTER_ENTRY_BEFORE_STOP"
                    else:
                        status="SOURCE_RECEIPT_ORDER_UNVERIFIED"
                elif stop is not None and stop>entry and (target is None or stop<target):
                    if (_stamp(m["ADAPTED_STOP"]["source_timestamp"])>_stamp(m["ENTRY_TRIGGER"]["source_timestamp"])
                            and (target is None or _stamp(m["ADAPTED_STOP"]["source_timestamp"])<_stamp(m["FIRST_TARGET"]["source_timestamp"]))):
                        status="STOP_MARK_AFTER_ENTRY_BEFORE_TARGET"
                    else:
                        status="SOURCE_RECEIPT_ORDER_UNVERIFIED"
                elif target is not None and target==stop:
                    status="SAME_RECEIPT_OUTCOME_AMBIGUOUS"
            counts[status]+=1
            by_family[s["reference"]["family"]][s["reference"]["cohort"]+":"+status]+=1
            outcome = None
            if s["reference"]["initial_bid_at_or_above_entry_trigger"]:
                outcome = self._cutoff_outcome(s)
                cutoff_counts[outcome] += 1
                cutoff_by_cohort[s["reference"]["cohort"]][outcome] += 1
                cutoff_by_family[s["reference"]["family"]][s["reference"]["cohort"]+":"+outcome] += 1
            samples.append(dict(s,status=status,already_triggered_cutoff_outcome=outcome))
        return dict(scope="FIRST_CAPTURED_ADAPTED_PLAN_PRICE_MARKS_V1", status=
            "SAMPLE_BOUND_EXCEEDED" if self.bounded else "RECORDED_REFERENCE_STUDY" if samples else "NO_VERIFIED_PLANS",
            sample_count=len(samples), statuses=dict(counts), by_family={k:dict(v) for k,v in sorted(by_family.items())},
            excluded_proposal_observations=dict(self.excluded), samples=samples,
            already_triggered_cutoff_review=dict(
                scope="DECISION_CUTOFF_FORWARD_BID_MARKS_NOT_ENTRY_EXECUTION",
                sample_count=sum(cutoff_counts.values()), statuses=dict(cutoff_counts),
                by_cohort={k:dict(v) for k,v in sorted(cutoff_by_cohort.items())},
                by_family={k:dict(v) for k,v in sorted(cutoff_by_family.items())},
                note="Separate cohort: no assumed entry or fill. Target already reached at cutoff is not a subsequent target mark. Marks are not independent trades."),
            execution_authorized=False, policy_changes_applied=False,
            note="First per symbol/family/session/readiness cohort. Bid reference marks only; "
                 "not simulated fills, alternative strategy P/L, or independent trades. "
                 "No ranking or policy promotion.")
