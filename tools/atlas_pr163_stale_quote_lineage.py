"""Read-only comparison of stale decisions with recorded quote receipts.

A journal receipt does not prove strategy consumption or identical feed
authority. Missing journal evidence does not establish a feed outage.
"""
from bisect import bisect_right
from collections import Counter, defaultdict
from datetime import timedelta
from decimal import Decimal as D

from tools.atlas_pr163_scalper_fill_audit import _stamp

MAX_TRACE_AGE = timedelta(seconds=120)
MAX_SAMPLES = 65536
MAX_EXAMPLES_PER_STATUS = 64
FRESH_AGE = timedelta(seconds=2)


class StaleQuoteLineage:
    def __init__(self):
        self.samples = {}
        self.by_symbol = {}
        self.excluded = Counter()
        self.bounded = False

    def consider(self, symbol, decision, competition, at, source):
        if self.bounded or source >= at:
            return
        if at-source > MAX_TRACE_AGE:
            self.excluded["SOURCE_OLDER_THAN_TRACE_WINDOW"] += 1
            return
        try:
            bid, ask = D(str(competition["bid"])), D(str(competition["ask"]))
            if not bid.is_finite() or not ask.is_finite() or not 0 < bid <= ask:
                raise ValueError("invalid decision quote")
            obs = decision["observation"]
            if bid != D(str(obs["bid"])) or ask != D(str(obs["ask"])):
                raise ValueError("decision quote mismatch")
        except (ValueError, TypeError, KeyError, ArithmeticError):
            self.excluded["DECISION_QUOTE_UNVERIFIED"] += 1
            return
        key = (symbol, at, source)
        reference = (bid, ask)
        sample = self.samples.get(key)
        if sample is not None:
            sample["proposal_observations"] += 1
            if sample["reference"] != reference:
                sample["ambiguous"] = True
            return
        if len(self.samples) >= MAX_SAMPLES:
            self.samples.clear()
            self.bounded = True
            return
        self.samples[key] = dict(reference=reference, ambiguous=False, proposal_observations=1,
            observed_original=False, conflicting_original=False, latest=None, latest_conflict=False,
            late_or_invalid_receipts=0, causal_quote_observations=0)

    def prepare(self):
        groups = defaultdict(list)
        for (symbol, at, source), sample in self.samples.items():
            if not sample["ambiguous"]:
                groups[symbol].append((at, source, sample))
        self.by_symbol = {}
        for symbol, entries in groups.items():
            entries.sort(key=lambda x:x[0])
            self.by_symbol[symbol] = ([item[0] for item in entries], entries)

    def observe(self, symbol, at, bid, ask, receipt):
        if symbol not in self.by_symbol:
            return
        if not bid.is_finite() or not ask.is_finite() or not 0 < bid <= ask:
            return
        cutoffs, entries = self.by_symbol[symbol]
        left = bisect_right(cutoffs, at)
        right = bisect_right(cutoffs, at+MAX_TRACE_AGE)
        try:
            received = _stamp(receipt)
            if received < at:
                received = None
        except (ValueError, TypeError, ArithmeticError):
            received = None
        for index in range(left, right):
            cutoff, source, sample = entries[index]
            if at < source:
                continue
            if received is None or received >= cutoff:
                sample["late_or_invalid_receipts"] += 1
                continue
            sample["causal_quote_observations"] += 1
            if at == source:
                if (bid, ask) == sample["reference"]:
                    sample["observed_original"] = True
                else:
                    sample["conflicting_original"] = True
                continue
            latest = sample["latest"]
            if latest is None or at > latest[0]:
                sample["latest"] = (at, received, bid, ask)
                sample["latest_conflict"] = False
            elif at == latest[0]:
                if (bid, ask) != latest[2:]:
                    sample["latest_conflict"] = True
                elif received < latest[1]:
                    sample["latest"] = (at, received, bid, ask)

    def report(self):
        counts = Counter()
        proposals = Counter()
        by_symbol = defaultdict(Counter)
        examples = []
        example_counts = Counter()
        fresh_receipt_lags = Counter()
        original_conflicts = 0
        original_conflicts_with_newer_quote = 0
        for (symbol, cutoff, source), sample in sorted(self.samples.items()):
            latest = sample["latest"]
            if sample["ambiguous"]:
                status = "AMBIGUOUS_DECISION_EVIDENCE"
            elif sample["latest_conflict"]:
                status = "AMBIGUOUS_NEWER_SOURCE_TIMESTAMP"
            elif latest is not None:
                status = ("FRESHER_CAUSAL_JOURNAL_QUOTE" if cutoff-latest[0]<=FRESH_AGE
                          else "NEWER_BUT_STILL_STALE_JOURNAL_QUOTE")
            elif sample["observed_original"] and not sample["conflicting_original"]:
                status = "ONLY_ORIGINAL_QUOTE_OBSERVED"
            elif sample["conflicting_original"]:
                status = "ORIGINAL_SOURCE_PRICE_CONFLICT"
            else:
                status = "NO_VERIFIED_ORIGINAL_OR_NEWER_QUOTE"
            if sample["conflicting_original"]:
                original_conflicts += 1
                original_conflicts_with_newer_quote += int(latest is not None)
            if status == "FRESHER_CAUSAL_JOURNAL_QUOTE":
                lag = (cutoff-latest[1]).total_seconds()
                fresh_receipt_lags["UNDER_100_MS" if lag < .1 else
                    "100_TO_500_MS" if lag < .5 else "500_MS_OR_MORE"] += 1
            counts[status] += 1
            proposals[status] += sample["proposal_observations"]
            by_symbol[symbol][status] += 1
            if example_counts[status] >= MAX_EXAMPLES_PER_STATUS:
                continue
            example_counts[status] += 1
            examples.append(dict(symbol=symbol, cutoff=cutoff.isoformat(),
                decision_quote_source=source.isoformat(), decision_quote_age_seconds=(cutoff-source).total_seconds(),
                decision_bid=str(sample["reference"][0]),decision_ask=str(sample["reference"][1]),
                proposal_observations=sample["proposal_observations"], status=status,
                observed_original=sample["observed_original"], conflicting_original=sample["conflicting_original"],
                causal_quote_observations=sample["causal_quote_observations"],
                late_or_invalid_receipts=sample["late_or_invalid_receipts"],
                latest_newer_quote=None if latest is None else dict(
                    source_timestamp=latest[0].isoformat(), received_timestamp=latest[1].isoformat(),
                    source_age_seconds=(cutoff-latest[0]).total_seconds(),
                    receipt_age_seconds=(cutoff-latest[1]).total_seconds(),
                    source_to_receipt_seconds=(latest[1]-latest[0]).total_seconds(),
                    bid=str(latest[2]), ask=str(latest[3]))))
        return dict(scope="STALE_DECISION_VS_RECORDED_JOURNAL_ONLY",
            status="SAMPLE_BOUND_EXCEEDED" if self.bounded else "RECORDED_TRACE" if counts else "NO_VERIFIED_DECISIONS",
            distinct_decisions=len(self.samples), statuses=dict(counts),
            proposal_observations_by_status=dict(proposals),
            excluded_proposal_observations=dict(self.excluded),
            by_symbol={key:dict(value) for key,value in sorted(by_symbol.items())},
            original_source_conflicts_including_newer_quote=original_conflicts,
            original_source_conflicts_with_newer_quote=original_conflicts_with_newer_quote,
            fresher_quote_receipt_age_at_cutoff_buckets=dict(fresh_receipt_lags),
            sample_capacity=MAX_SAMPLES, sample_examples_per_status=MAX_EXAMPLES_PER_STATUS,
            omitted_examples=len(self.samples)-len(examples), samples=examples,
            note="Deduplicated by symbol/decision cutoff/source time. A fresher recorded receipt does not establish "
                 "strategy consumption or identical feed authority. Missing journal evidence does not prove a feed outage.")
