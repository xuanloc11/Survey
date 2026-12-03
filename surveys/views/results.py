import csv

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.http import Http404, HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, render
from django.utils import timezone

from ..models import Survey
from ..permissions import get_survey_access
from ..response_results import (
    ANSWER_TYPES, build_response_rows, build_statistics, csv_text,
    export_rows, select_responses, with_response_details,
)


def _result_selection(request, pk):
    survey = get_object_or_404(Survey, pk=pk, is_deleted=False)
    if not get_survey_access(request.user, survey).can_view_results:
        raise Http404
    form, responses, query = select_responses(survey, request.GET)
    questions = list(survey.questions.filter(question_type__in=ANSWER_TYPES).order_by('order', 'pk'))
    return survey, form, responses, query, questions


@login_required
def survey_results(request, pk):
    survey, form, responses, query, questions = _result_selection(request, pk)
    paginator = Paginator(with_response_details(responses, questions), 12)
    total = paginator.count
    page = paginator.get_page(request.GET.get('page'))
    context = {
        'survey': survey,
        'filter_form': form,
        'filters_valid': form.is_valid(),
        'has_filters': bool(query) or not form.is_valid(),
        'filter_query': query,
        'pagination_query': query,
        'total_responses': total,
        'survey_total_responses': survey.responses.count(),
        'question_count': len(questions),
        'stats': build_statistics(questions, responses, total),
        'page_obj': page,
        'paginator': paginator,
        'is_paginated': page.has_other_pages(),
        'responses': page.object_list,
        'response_rows': build_response_rows(page.object_list, questions),
        'results_timezone': timezone.get_current_timezone_name(),
    }
    return render(
        request, 'surveys/survey_management/survey_results.html', context,
        status=200 if form.is_valid() else 400,
    )


def _invalid_export():
    return HttpResponseBadRequest(
        'Bộ lọc không hợp lệ. Vui lòng kiểm tra ngày, nhóm người trả lời và thứ tự sắp xếp.',
        content_type='text/plain; charset=utf-8',
    )


@login_required
def survey_export_csv(request, pk):
    survey, form, responses, _, questions = _result_selection(request, pk)
    if not form.is_valid():
        return _invalid_export()
    # Add one explicit BOM; utf-8-sig would add another on every writerow().
    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = f'attachment; filename="khao_sat_{survey.pk}_ket_qua.csv"'
    response.write('\ufeff')
    writer = csv.writer(response)
    for row in export_rows(request, responses, questions, ' | '):
        writer.writerow([csv_text(value) for value in row])
    return response


@login_required
def survey_export_excel(request, pk):
    survey, form, responses, _, questions = _result_selection(request, pk)
    if not form.is_valid():
        return _invalid_export()

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = f'Khảo sát {survey.pk}'
    header_fill = PatternFill(start_color='0023FF', end_color='0023FF', fill_type='solid')
    header_font = Font(bold=True, color='FFFFFF', size=12)
    alternate_fill = PatternFill(start_color='F2F2F2', end_color='F2F2F2', fill_type='solid')
    border = Border(**{edge: Side(style='thin', color='000000') for edge in ('left', 'right', 'top', 'bottom')})
    widths = [15] * (len(questions) + 1)
    for row_number, values in enumerate(export_rows(request, responses, questions, ', '), 1):
        for column, value in enumerate(values, 1):
            # User answers and question titles are always literal spreadsheet text.
            value = ILLEGAL_CHARACTERS_RE.sub('', str(value))
            cell = sheet.cell(row=row_number, column=column, value=value)
            cell.data_type = 's'
            cell.border = border
            cell.alignment = Alignment(
                horizontal='center' if row_number == 1 else 'left',
                vertical='center' if row_number == 1 else 'top', wrap_text=True,
            )
            if row_number == 1:
                cell.fill, cell.font = header_fill, header_font
            elif row_number % 2 == 0:
                cell.fill = alternate_fill
            widths[column - 1] = min(max(widths[column - 1], len(value) + 2), 50)
    for column, width in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(column)].width = width
    sheet.freeze_panes = 'A2'
    sheet.auto_filter.ref = sheet.dimensions

    response = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = f'attachment; filename="khao_sat_{survey.pk}_ket_qua.xlsx"'
    workbook.save(response)
    return response
