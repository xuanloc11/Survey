"""Shared response selection and presentation for results and exports."""
from collections import Counter
from urllib.parse import urlencode

from django.db.models import Count, F, Prefetch, Window
from django.db.models.functions import RowNumber

from .forms import ResultFilterForm
from .models import ResponseAttachment


ANSWER_TYPES = ('text', 'single', 'multiple', 'upload')


def select_responses(survey, params):
    data = params.copy()
    data.setdefault('respondent', 'all')
    data.setdefault('sort', 'newest')
    form = ResultFilterForm(data)
    responses = survey.responses.all()
    if not form.is_valid():
        return form, responses.none(), ''

    filters = form.cleaned_data
    # Django converts DateTimeField to the active local timezone before taking
    # its date, including dates crossing UTC midnight or daylight saving time.
    if filters['date_from']:
        responses = responses.filter(submitted_at__date__gte=filters['date_from'])
    if filters['date_to']:
        responses = responses.filter(submitted_at__date__lte=filters['date_to'])
    if filters['respondent'] == 'authenticated':
        responses = responses.filter(respondent__isnull=False)
    elif filters['respondent'] == 'anonymous':
        responses = responses.filter(respondent__isnull=True)

    ordering = ('submitted_at', 'pk') if filters['sort'] == 'oldest' else ('-submitted_at', '-pk')
    responses = responses.order_by(*ordering)
    query = {}
    for key in ('date_from', 'date_to'):
        if filters[key]:
            query[key] = filters[key].isoformat()
    if filters['respondent'] and filters['respondent'] != 'all':
        query['respondent'] = filters['respondent']
    if filters['sort'] and filters['sort'] != 'newest':
        query['sort'] = filters['sort']
    return form, responses, urlencode(query)


def attachment_queryset(responses, questions):
    return ResponseAttachment.objects.filter(
        response_id__in=responses.order_by().values('pk'),
        question_id__in=[q.pk for q in questions if q.question_type == 'upload'],
    )


def build_statistics(questions, responses, total):
    stats = []
    counters = {}
    current_choices = {}
    for question in questions:
        stat = {'question': question, 'type': question.question_type, 'total': 0}
        if question.question_type == 'text':
            stat['answers'] = []
        elif question.question_type == 'upload':
            stat['attachments'] = []
        else:
            stat.update(total=total, total_answered=0, total_selected=0, choices=[])
            counters[question.pk] = Counter()
            options = question.options if isinstance(question.options, list) else []
            # Responses store labels, so identical labels cannot be separated.
            current_choices[question.pk] = list(dict.fromkeys(
                option for option in options if isinstance(option, str)
            ))
        stats.append(stat)

    for data in responses.order_by('-submitted_at', '-pk').values_list('response_data', flat=True).iterator(chunk_size=500):
        if not isinstance(data, dict):
            continue
        for stat in stats:
            question = stat['question']
            value = data.get(str(question.pk))
            if stat['type'] == 'text':
                if isinstance(value, str) and value.strip():
                    stat['total'] += 1
                    if len(stat['answers']) < 10:
                        stat['answers'].append(value)
            elif stat['type'] in ('single', 'multiple'):
                if stat['type'] == 'single':
                    selected = [value] if isinstance(value, str) else []
                else:
                    selected = list(dict.fromkeys(item for item in value if isinstance(item, str))) if isinstance(value, list) else []
                if selected:
                    stat['total_answered'] += 1
                    counters[question.pk].update(selected)

    uploads = attachment_queryset(responses, questions)
    upload_totals = dict(uploads.order_by().values('question_id').annotate(total=Count('pk')).values_list('question_id', 'total'))
    samples = uploads.annotate(sample_rank=Window(
        expression=RowNumber(), partition_by=[F('question_id')],
        order_by=[F('uploaded_at').desc(), F('pk').desc()],
    )).filter(sample_rank__lte=10).order_by('-uploaded_at', '-pk')
    upload_stats = {stat['question'].pk: stat for stat in stats if stat['type'] == 'upload'}
    for attachment in samples:
        upload_stats[attachment.question_id]['attachments'].append(attachment)

    for stat in stats:
        question = stat['question']
        if stat['type'] == 'upload':
            stat['total'] = upload_totals.get(question.pk, 0)
        elif stat['type'] in ('single', 'multiple'):
            counts = counters[question.pk]
            options = current_choices[question.pk]
            current_labels = set(options)
            historical = sorted(
                (option for option in counts if option not in current_labels),
                key=lambda option: (option.casefold(), option),
            )
            stat['has_historical_choices'] = bool(historical)
            stat['total_selected'] = sum(counts.values())
            denominator = stat['total_selected']
            stat['choices'] = [{
                'option': option, 'label': option or '(Lựa chọn trống)',
                'index': index, 'is_historical': option not in current_labels,
                'count': counts[option],
                'percentage': round(counts[option] / denominator * 100, 1) if denominator else 0,
            } for index, option in enumerate([*options, *historical])]
    return stats


def with_response_details(responses, questions):
    return responses.select_related('respondent').prefetch_related(Prefetch(
        'attachments', queryset=ResponseAttachment.objects.filter(
            question_id__in=[q.pk for q in questions if q.question_type == 'upload'],
        ).order_by('-uploaded_at', '-pk'),
    ))


def response_answers(response, questions, separator=', '):
    attachments = {}
    for attachment in response.attachments.all():
        attachments.setdefault(attachment.question_id, attachment)
    data = response.response_data if isinstance(response.response_data, dict) else {}
    answers = []
    for question in questions:
        value = data.get(str(question.pk))
        if isinstance(value, list):
            value = separator.join(str(item) for item in value)
        elif value is None:
            value = ''
        else:
            value = str(value)
        answers.append({'question': question, 'value': value, 'attachment': attachments.get(question.pk)})
    return answers


def build_response_rows(responses, questions):
    return [{
        'id': response.pk, 'submitted_at': response.submitted_at,
        'respondent_label': (response.respondent.get_full_name() or response.respondent.username) if response.respondent_id else 'Không gắn tài khoản',
        'is_anonymous': response.respondent_id is None,
        'answers': response_answers(response, questions),
    } for response in responses]


def export_rows(request, responses, questions, separator):
    from django.utils import timezone

    yield ['Thời gian', *(question.text for question in questions)]
    for response in with_response_details(responses, questions).iterator(chunk_size=200):
        row = [timezone.localtime(response.submitted_at).strftime('%d/%m/%Y %H:%M:%S')]
        for answer in response_answers(response, questions, separator):
            if answer['question'].question_type == 'upload':
                attachment = answer['attachment']
                row.append(request.build_absolute_uri(attachment.file.url) if attachment and attachment.file else '')
            else:
                row.append(answer['value'])
        yield row


def csv_text(value):
    text = str(value)
    if text.lstrip().startswith(('=', '+', '-', '@')) or text.startswith(('\t', '\r', '\n')):
        return "'" + text
    return text
