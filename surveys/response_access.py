"""Browser-session proof for anonymous response reviews."""

ANONYMOUS_RECEIPTS_KEY = 'survey_response_receipts'
MAX_ANONYMOUS_RECEIPTS = 50


def valid_response_id(value):
    return type(value) is int and 0 < value <= 9223372036854775807


def _receipt_ids(request):
    values = request.session.get(ANONYMOUS_RECEIPTS_KEY, [])
    if not isinstance(values, list):
        return []
    # Read without changing the session. Preserve the most recent duplicate.
    recent = []
    for value in reversed(values[-MAX_ANONYMOUS_RECEIPTS:]):
        if valid_response_id(value) and value not in recent:
            recent.append(value)
    return list(reversed(recent))


def remember_anonymous_response(request, response):
    if response.respondent_id is not None or not valid_response_id(response.pk):
        return
    values = [value for value in _receipt_ids(request) if value != response.pk]
    request.session[ANONYMOUS_RECEIPTS_KEY] = (values + [response.pk])[-MAX_ANONYMOUS_RECEIPTS:]


def has_anonymous_response_receipt(request, response):
    if response.respondent_id is not None or not valid_response_id(response.pk):
        return False
    if response.pk in _receipt_ids(request):
        return True
    # Keep the latest response accessible for sessions created before receipts.
    latest = request.session.get(f'survey_response_{response.survey_id}')
    return (
        request.session.get(f'survey_done_{response.survey_id}') is True
        and valid_response_id(latest)
        and latest == response.pk
    )
