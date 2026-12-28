from datetime import UTC, datetime, timedelta
import json
import sqlite3

import pytest

from tools.atlas_pr163_scalper_fill_audit import audit


def fixture(tmp_path):
    root=tmp_path/'atlas-pr163-controlled-paper-fixture';root.mkdir()
    (root/'db').mkdir()
    receipt={'scope':'FRESH_LOCAL_SIMULATOR_ONLY','state':'CLOSED','broker_order_mutations_authorized':False}
    summary={'scope':'CONTROLLED_LOCAL_PAPER_END_EVIDENCE_V1','process_close':'CLEAN',
             'broker_order_mutations_authorized':False}
    (root/'test-session.json').write_text(json.dumps(receipt))
    (root/'controlled-session-summary.json').write_text(json.dumps(summary))
    path=root/'db'/'paper-execution.sqlite3'
    at=datetime(2026,12,28,14,30,tzinfo=UTC)
    def order(identity,side,delta,reason):
        timestamp=at+timedelta(milliseconds=delta)
        return dict(order_id=identity,status='FILLED',created_at=at.isoformat(),updated_at=timestamp.isoformat(),
            filled_quantity='10',average_fill_price='10',request=dict(symbol='TEST',side=side,quantity='10',
             strategy_lifecycle_id='QUICK_SCALPER|TEST|x',execution_reason=reason,metadata={'strategy_owner':'QUICK_SCALPER'}),
            fills=[dict(quantity='10',price='10',timestamp=timestamp.isoformat())])
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE metadata(key TEXT,value TEXT)')
        db.execute("INSERT INTO metadata VALUES ('environment','PAPER')")
        db.execute('CREATE TABLE orders(order_id TEXT,payload TEXT)')
        for order in (order('b','BUY',10,'ENTRY'),order('s','SELL',150,'STOP')):
            db.execute('INSERT INTO orders VALUES (?,?)',(order['order_id'],json.dumps(order)))
    return root,path,receipt


def test_audit_uses_recorded_fill_times_not_same_display_second(tmp_path):
    root,path,_=fixture(tmp_path)
    original=path.read_bytes()
    result=audit(root)
    cycle=result['timelines'][0]
    assert cycle['first_buy_to_first_sell_ms']==140
    assert cycle['chronology']=='DISTINCT_LEDGER_TIMES'
    assert cycle['strategy']=='QUICK_SCALPER'
    assert next(o for o in cycle['orders'] if o['side']=='SELL')['reason']=='STOP'
    assert result['broker_order_mutations_authorized'] is False
    assert path.read_bytes()==original


def test_audit_refuses_nonclosed_or_nonpaper_ledger(tmp_path):
    root,path,receipt=fixture(tmp_path)
    receipt['state']='ACTIVE'
    (root/'test-session.json').write_text(json.dumps(receipt))
    with pytest.raises(ValueError,match='CLEAN_CONTROLLED'):
        audit(root)
    receipt['state']='CLOSED'
    (root/'test-session.json').write_text(json.dumps(receipt))
    with sqlite3.connect(path) as db:db.execute("UPDATE metadata SET value='LIVE'")
    with pytest.raises(ValueError,match='PAPER_LEDGER'):
        audit(root)
