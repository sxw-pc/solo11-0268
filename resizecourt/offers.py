"""Price and buy synthetic CPU-time offers independently from resize admission."""
import json

from .rates import calculate
from .store import one

SCHEMA = '''
CREATE TABLE IF NOT EXISTS offer_budgets (
    purchaser TEXT PRIMARY KEY, balance INTEGER
);
CREATE TABLE IF NOT EXISTS cpu_offers (
    id TEXT PRIMARY KEY, purchaser TEXT, starts INTEGER, ends INTEGER,
    cpu INTEGER, price INTEGER, lines TEXT, status TEXT
);
'''


def set_budget(db, event):
    purchaser, balance = event['purchaser'], event['balance']
    if not isinstance(purchaser, str) or not purchaser or type(balance) is not int or balance < 0:
        return {'decision': 'offer_budget_invalid'}
    if one(db, 'SELECT 1 FROM offer_budgets WHERE purchaser=?', (purchaser,)):
        return {'decision': 'offer_budget_exists'}
    db.execute('INSERT INTO offer_budgets VALUES (?,?)', (purchaser, balance))
    return {'decision': 'offer_budget_open', 'balance': balance}


def price(db, event):
    start, end, cpu = (event[key] for key in ('starts', 'ends', 'cpu'))
    purchaser = event['purchaser']
    if (not isinstance(purchaser, str) or not purchaser or
            any(type(v) is not int for v in (start, end, cpu)) or start < 0 or end <= start or cpu <= 0):
        return {'decision': 'offer_invalid'}
    if one(db, 'SELECT 1 FROM cpu_offers WHERE id=?', (event['id'],)):
        return {'decision': 'offer_exists'}
    lines = calculate(db, purchaser, start, end, cpu)
    if lines is None:
        return {'decision': 'offer_tariff_gap'}
    amount = sum(line['amount'] for line in lines)
    db.execute('INSERT INTO cpu_offers VALUES (?,?,?,?,?,?,?,?)',
               (event['id'], purchaser, start, end, cpu, amount, json.dumps(lines), 'quoted'))
    return {'decision': 'offer_priced', 'amount': amount, 'lines': lines}


def buy(db, event):
    offer = one(db, 'SELECT * FROM cpu_offers WHERE id=? AND purchaser=?', (event['offer'], event['purchaser']))
    if not offer or offer['status'] != 'quoted':
        return {'decision': 'offer_purchase_denied'}
    budget = one(db, 'SELECT balance FROM offer_budgets WHERE purchaser=?', (offer['purchaser'],))
    if not budget or budget['balance'] < offer['price']:
        return {'decision': 'offer_insufficient_balance'}
    balance = budget['balance'] - offer['price']
    db.execute('UPDATE offer_budgets SET balance=? WHERE purchaser=?', (balance, offer['purchaser']))
    db.execute("UPDATE cpu_offers SET status='bought' WHERE id=?", (offer['id'],))
    return {'decision': 'offer_bought', 'spent': offer['price'], 'balance': balance}


def handle(db, event):
    actions = {'budget-open': set_budget, 'offer-price': price, 'offer-buy': buy}
    action = actions.get(event['op'])
    return action(db, event) if action else {'decision': 'unknown_operation'}
