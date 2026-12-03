"""Validation for the survey builder's JSON mutation endpoints."""
import json
from uuid import UUID

from .models import Question


MAX_QUESTION_ORDER = 2147483647


class BuilderValidationError(Exception):
    def __init__(self, errors):
        self.errors = errors
        super().__init__(next(iter(errors.values()))[0])


def invalid(field, message):
    raise BuilderValidationError({field: [message]})


def parse_json_object(body):
    def reject_constant(value):
        raise ValueError(value)

    try:
        data = json.loads(body, parse_constant=reject_constant)
    except (ValueError, UnicodeDecodeError):
        invalid('__all__', 'Dữ liệu JSON không hợp lệ. Vui lòng tải lại và thử lại.')
    if not isinstance(data, dict):
        invalid('__all__', 'Dữ liệu phải là một đối tượng JSON.')
    return data


def validate_order(value, field='order'):
    if type(value) is not int or not 0 <= value <= MAX_QUESTION_ORDER:
        invalid(field, 'Thứ tự phải là số nguyên từ 0 đến 2147483647.')
    return value


def validate_boolean(value, field):
    if type(value) is not bool:
        invalid(field, 'Giá trị phải là true hoặc false.')
    return value


def validate_request_id(data):
    if 'request_id' not in data:
        return None
    value = data['request_id']
    if not isinstance(value, str):
        invalid('request_id', 'Mã thao tác phải là UUID hợp lệ.')
    try:
        request_id = UUID(value)
    except ValueError:
        invalid('request_id', 'Mã thao tác phải là UUID hợp lệ.')
    if str(request_id) != value.lower():
        invalid('request_id', 'Mã thao tác phải là UUID hợp lệ.')
    return request_id


def validate_choice_text(value, field='text'):
    if not isinstance(value, str) or not value.strip():
        invalid(field, 'Vui lòng nhập nội dung lựa chọn không để trống.')
    return value.strip()


def validate_question_fields(data, *, creating=False):
    """Return only editable model fields, after validating the entire payload."""
    cleaned = {}
    if creating or 'text' in data:
        value = data.get('text')
        if not isinstance(value, str) or not value.strip():
            invalid('text', 'Vui lòng nhập nội dung hoặc tiêu đề không để trống.')
        cleaned['text'] = value.strip()

    if creating or 'question_type' in data:
        kind = data.get('question_type', 'single')
        if not isinstance(kind, str) or kind not in dict(Question.QUESTION_TYPES):
            invalid('question_type', 'Loại câu hỏi không hợp lệ.')
        cleaned['question_type'] = kind

    if 'order' in data:
        cleaned['order'] = validate_order(data['order'])
    if creating or 'is_required' in data:
        cleaned['is_required'] = validate_boolean(data.get('is_required', True), 'is_required')

    for field in ('subtitle', 'media_url'):
        if creating or field in data:
            value = data.get(field, '')
            if not isinstance(value, str):
                invalid(field, 'Nội dung phải là chuỗi văn bản.')
            cleaned[field] = value

    if 'choices' in data and 'options' in data:
        invalid('choices', 'Chỉ gửi một trong hai trường choices hoặc options.')
    options_field = 'choices' if 'choices' in data else 'options'
    if creating or options_field in data:
        options = data.get(options_field, [])
        if not isinstance(options, list):
            invalid(options_field, 'Danh sách lựa chọn phải là một mảng văn bản.')
        cleaned['options'] = [validate_choice_text(option, options_field) for option in options]
    return cleaned


def validate_reorder(data, questions):
    orders = data.get('orders')
    if not isinstance(orders, list):
        invalid('orders', 'Vui lòng gửi danh sách thứ tự đầy đủ của các câu hỏi.')

    existing_ids = {question.pk for question in questions}
    submitted = {}
    for item in orders:
        if not isinstance(item, dict):
            invalid('orders', 'Mỗi thứ tự câu hỏi phải là một đối tượng JSON.')
        question_id = item.get('id')
        if type(question_id) is not int or question_id < 1:
            invalid('orders', 'Mã câu hỏi phải là số nguyên dương.')
        if question_id in submitted:
            invalid('orders', 'Danh sách không được lặp mã câu hỏi.')
        submitted[question_id] = validate_order(item.get('order'), 'orders')

    if set(submitted) != existing_ids:
        invalid('orders', 'Danh sách câu hỏi đã thay đổi. Vui lòng tải lại trước khi sắp xếp.')
    if sorted(submitted.values()) != list(range(1, len(questions) + 1)):
        invalid('orders', 'Thứ tự phải liên tiếp từ 1 đến tổng số câu hỏi, không trùng lặp.')
    return submitted


def validate_choice_question(question):
    if question.question_type not in ('single', 'multiple'):
        invalid('question_type', 'Chỉ câu hỏi chọn một hoặc nhiều đáp án mới có lựa chọn.')
    if question.options is not None and not isinstance(question.options, list):
        invalid('choices', 'Danh sách lựa chọn hiện tại không hợp lệ. Vui lòng cập nhật lại câu hỏi.')


def validate_choice_index(data, options):
    index = data.get('index')
    if type(index) is not int or not 0 <= index < len(options):
        invalid('index', 'Vị trí lựa chọn phải là số nguyên hợp lệ, bắt đầu từ 0.')
    return index
