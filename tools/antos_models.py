"""Canonical roles, model-family resolution and bounded execution guidance."""
import re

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


MODEL_ID = re.compile(r'gpt-(6)(?:\.(\d+))?-(luna|sol|astra)\Z')


def family(model):
    match = MODEL_ID.fullmatch(model)
    return match.group(3) if match else None


def version_order(model):
    match = MODEL_ID.fullmatch(model)
    return (int(match.group(1)), int(match.group(2) or 0), model) if match else (999, 999, model)


def selection(route):
    if 'model' in route:
        return route['model'], route['effort']
    if '_resolved_model' in route:
        return route['_resolved_model'], route['_resolved_effort']
    return MODELS[ROLES[route['role']]]


def variant_key(route, model=None, effort=None):
    """Separate evidence for concrete versions, retaining logical role for retries."""
    if model is None:
        model, effort = selection(route)
    return 'codex:version:' + route.get('role', 'explicit') + ':' + model + ':' + effort


def resolve_route(route, available, score=None):
    """Resolve a role to an advertised same-family GPT-6 ID and exact effort.

    No newest-model preference, implicit effort upgrade, cross-family substitution,
    or assumption that an older model is cheaper. Unknown evidence uses a stable
    oldest-compatible prior. A measured poor prior can be replaced; successful
    verified routes are preferred only when their evidence is sufficiently strong.
    """
    if 'model' in route:
        model, effort = selection(route)
        if effort not in available.get(model, ()):
            raise ValueError('model_unavailable')
        return dict(route)
    default_model, effort = MODELS[ROLES[route['role']]]
    candidates = sorted((model for model, efforts in available.items()
                         if family(model) == family(default_model) and effort in efforts),
                        key=version_order)
    if not candidates:
        raise ValueError('model_family_unavailable')
    chosen, basis = candidates[0], 'oldest_compatible_prior_not_measured_cost'
    evidence = {model: score(model, effort) if score else None for model in candidates}
    measured = [model for model in candidates if evidence[model] is not None]
    if measured:
        best = max(measured, key=lambda model: evidence[model])
        prior = evidence[chosen]
        if evidence[best] >= .65 and (prior is None or evidence[best] > prior + .05):
            chosen, basis = best, 'verified_version_reward'
        elif prior is not None and prior < .45:
            alternatives = [model for model in candidates if model != chosen and evidence[model] is None]
            if alternatives:
                chosen, basis = alternatives[0], 'avoid_low_verified_reward'
            elif evidence[best] > prior + .05:
                chosen, basis = best, 'better_observed_alternative'
    return dict(route, _resolved_model=chosen, _resolved_effort=effort, _resolution_basis=basis)


def guidance_level(route):
    if route['provider'] != 'codex':
        return 'structured' if route['provider'] in {'managed-local','ollama','lmstudio','local-openai'} else 'none'
    model, effort = selection(route)
    kind = family(model)
    if kind == 'luna':
        return 'structured'
    if kind == 'sol' and EFFORT_COST[effort] <= EFFORT_COST['medium']:
        return 'balanced'
    return 'minimal'


def guidance(route):
    """Optional scaffold only. Never removes user goals, skills, checks or safety."""
    level = guidance_level(route)
    if level == 'structured':
        return ('Use the assigned scope and relevant evidence. Check inputs, perform the task, '
                'verify the result against the stated criterion, and return the requested format. '
                'Report uncertainty rather than guessing.')
    if level == 'balanced':
        return 'Choose an efficient approach, verify the result, and preserve the requested output format.'
    return ''


def costly(route):
    model, effort = selection(route)
    return family(model) not in ('luna', 'sol') or EFFORT_COST[effort] > EFFORT_COST['medium']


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
            'selection_reason': route.get('_resolution_basis', reason),
            'model_family': family(model),
            'guidance_level': guidance_level(route),
            'escalation_basis': {'declared': bool(task.get('escalation_reason')),
                                 'complexity': task['complexity'], 'critical': bool(task.get('critical'))}}


def rank_cost(task, route):
    model, effort = selection(route)
    kind = family(model)
    family_cost = {'luna': 0., 'sol': .07, 'astra': .35}
    cost = family_cost.get(kind, .25) + EFFORT_COST[effort]
    if kind == 'luna' and task.get('group') in {'implementation','architecture','integration'}:
        cost += .25
    if kind == 'luna' and effort == 'low' and task.get('complexity',1)>1:
        cost += .15
    return cost
