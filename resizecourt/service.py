"""Compare customer deadline completions under two local CPU limits."""
from collections import deque
import json

from .store import one

SCHEMA = '''
CREATE TABLE IF NOT EXISTS service_trials (
    id TEXT PRIMARY KEY, request TEXT, results TEXT
);
'''


def replay_jobs(slots, jobs, cpu):
    arrivals = sorted(jobs, key=lambda job: (job['at'], job['id']))
    queue = deque()
    results = {job['id']: None for job in arrivals}
    index = 0
    for tick, available in enumerate(slots):
        while index < len(arrivals) and arrivals[index]['at'] == tick:
            job = arrivals[index]
            queue.append((job, job['work']))
            index += 1
        budget = min(cpu, available)
        while queue and budget:
            job, remaining = queue.popleft()
            served = min(remaining, budget)
            budget -= served
            if served < remaining:
                queue.appendleft((job, remaining - served))
            else:
                results[job['id']] = tick + 1
    return results


def positive_int(value):
    return type(value) is int and value > 0


def valid_trace(slots, jobs):
    if not isinstance(slots, list) or not slots or not isinstance(jobs, list) or not jobs:
        return False
    if any(type(slot) is not int or slot < 0 for slot in slots):
        return False
    identities = set()
    for job in jobs:
        if not isinstance(job, dict) or set(job) != {'id', 'at', 'work', 'due'}:
            return False
        if not isinstance(job['id'], str) or not job['id'] or job['id'] in identities:
            return False
        if type(job['at']) is not int or not positive_int(job['due']) or not positive_int(job['work']):
            return False
        if not 0 <= job['at'] < job['due'] <= len(slots):
            return False
        identities.add(job['id'])
    return True


def handle(db, event):
    if event['op'] != 'trial-run':
        return {'decision': 'unknown_operation'}
    request = one(db, "SELECT * FROM resize_requests WHERE id=? AND status='effective'", (event['request'],))
    if not request:
        return {'decision': 'trial_unobserved'}
    if one(db, 'SELECT 1 FROM service_trials WHERE id=?', (event['id'],)):
        return {'decision': 'trial_exists'}
    slots, jobs = event['slots'], event['jobs']
    if not valid_trace(slots, jobs):
        return {'decision': 'trial_invalid'}
    old = replay_jobs(slots, jobs, request['old_cpu'])
    new = replay_jobs(slots, jobs, request['target_cpu'])
    results = []
    for job in sorted(jobs, key=lambda job: job['id']):
        before, after = old[job['id']], new[job['id']]
        results.append({'job': job['id'], 'old_finish': before, 'new_finish': after,
                        'old_met': before is not None and before <= job['due'],
                        'new_met': after is not None and after <= job['due']})
    db.execute('INSERT INTO service_trials VALUES (?,?,?)', (event['id'], event['request'], json.dumps(results)))
    return {'decision': 'trial_recorded', 'jobs': results}
