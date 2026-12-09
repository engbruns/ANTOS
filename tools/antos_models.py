"""Canonical role, model and effort contracts for ANTOS routes."""

ROLES = {
    'luna': 'antos_worker',
    'luna-medium': 'antos_analyst',
    'sol': 'antos_engineer',
    'sol-high': 'antos_engineer_high',
    'sol-xhigh': 'antos_engineer_xhigh',
    'astra-low': 'antos_advisor_low',
    'astra-high': 'antos_advisor',
}

MODELS = {
    'antos_worker': ('gpt-6-luna', 'low'),
    'antos_analyst': ('gpt-6-luna', 'medium'),
    'antos_engineer': ('gpt-6.2-sol', 'medium'),
    'antos_engineer_high': ('gpt-6.2-sol', 'high'),
    'antos_engineer_xhigh': ('gpt-6.2-sol', 'xhigh'),
    'antos_advisor_low': ('gpt-6.2-astra', 'low'),
    'antos_advisor': ('gpt-6.2-astra', 'high'),
}

EFFORT_COST = {'none': 0, 'minimal': .05, 'low': .1, 'medium': .2,
               'high': .35, 'xhigh': .5, 'max': .6, 'ultra': .75}


def selection(route):
    if 'model' in route:
        return route['model'], route['effort']
    return MODELS[ROLES[route['role']]]


def costly(route):
    model, effort = selection(route)
    ordinary = ('gpt-6-luna', 'gpt-6.2-sol')
    return model not in ordinary or EFFORT_COST[effort] > EFFORT_COST['medium']


def choice(task, route):
    model, effort = selection(route)
    reason = 'declared_route_ranked_within_permissions_and_budget'
    if route.get('role') in ('luna', 'luna-medium'):
        reason = 'economical_language_executor'
    elif route.get('role') == 'sol' and 'model' not in route:
        reason = 'standard_implementation_route'
    return {'selected_role': route.get('role') if 'model' not in route else 'explicit',
            'requested_model': model, 'requested_effort': effort,
            'actual_model': None, 'actual_effort': None, 'selection_inherited': False,
            'selection_reason': reason,
            'escalation_basis': {'declared': bool(task.get('escalation_reason')),
                                 'complexity': task['complexity'], 'critical': bool(task.get('critical'))}}


def rank_cost(task, route):
    model, effort = selection(route)
    family_cost = {'gpt-6-luna': 0., 'gpt-6.2-sol': .07, 'gpt-6.2-astra': .35}
    cost = family_cost.get(model, .25) + EFFORT_COST[effort]
    if model == 'gpt-6-luna' and task.get('group') in {'implementation','architecture','integration'}:
        cost += .25
    if model == 'gpt-6-luna' and effort == 'low' and task.get('complexity',1)>1:
        cost += .15
    return cost
