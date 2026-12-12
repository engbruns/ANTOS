"""Read model dispatch metadata from the private ANTOS job ledger."""

import json


def report(db, *, job=None, session=None, since=None, until=None):
    if db is None:
        return {'routes': [], 'total_attempts': 0}
    records = db.execute('''SELECT id,job,task,route,status,started,seconds,metrics,fault
        FROM attempts WHERE (? IS NULL OR job=?) AND (? IS NULL OR started>=?)
        AND (? IS NULL OR started<?) AND route NOT LIKE 'tool:%' ORDER BY started,id''',
                         (job, job, since, since, until, until))
    aggregates = {}
    fields = ('selected_role','requested_model','requested_effort','configured_model','configured_effort','actual_model',
              'actual_effort','selection_inherited','selection_reason','model_family','guidance_level','escalation_basis','rerouted',
              'result_verified','thread_id','turn_id','usage','estimate_pp','estimate_week_pp','observed_cost_usd')
    attempts = []
    for row in records:
        metadata = json.loads(row['metrics'] or '{}')
        if session is not None and metadata.get('thread_id') != session:
            continue
        attempt = {key:row[key] for key in ('id','job','task','route','status','started','seconds','fault')}
        attempt.update({key:metadata[key] for key in fields if key in metadata})
        attempts.append(attempt)
        key = (attempt.get('requested_model'), attempt.get('requested_effort'), attempt['route'])
        entry = aggregates.setdefault(key, {'model':key[0], 'effort':key[1], 'route':key[2],
                                            'attempts':0, 'verified':0, 'reroutes':0, 'usage':{}})
        entry['attempts'] += 1
        entry['verified'] += attempt.get('result_verified') is True
        entry['reroutes'] += attempt.get('rerouted') is True
        for field,value in (attempt.get('usage') or {}).items():
            if field in ('input_tokens','output_tokens','cached_input_tokens','reasoning_tokens') and type(value) is int:
                entry['usage'][field] = entry['usage'].get(field,0) + value
    return {'routes':list(aggregates.values()), 'total_attempts':len(attempts), 'attempts':attempts}
