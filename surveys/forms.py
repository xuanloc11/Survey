from django import forms
from django.utils import timezone
from django.contrib.auth.forms import UserCreationForm
from django.contrib.auth.models import User
from django.core.validators import MinValueValidator, ProhibitNullCharactersValidator
from .models import Survey, Question, Response, UserProfile
from .builder_validation import BuilderValidationError, validate_choice_text


class SurveyHeaderImageInput(forms.ClearableFileInput):
    template_name = 'surveys/widgets/header_image.html'
    clear_checkbox_label = 'Gỡ ảnh hiện tại'


class SurveyForm(forms.ModelForm):
    remove_password = forms.BooleanField(
        required=False,
        label='Gỡ mật khẩu hiện tại',
        help_text='Người tham gia sẽ không cần nhập mật khẩu. Các điều kiện truy cập khác vẫn được áp dụng.',
        widget=forms.CheckboxInput(attrs={
            'class': 'form-check-input',
            'aria-describedby': 'id_remove_password_help',
        }),
    )

    class Meta:
        model = Survey
        # Quiz mode is disabled in this project (feature turned off)
        fields = ['title', 'description', 'header_image', 'is_active', 'starts_at', 'expires_at', 'max_responses', 'password', 'whitelist_emails', 'allow_review_response', 'send_confirmation_email', 'one_response_only']
        widgets = {
            'title': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Nhập tiêu đề khảo sát'}),
            'description': forms.Textarea(attrs={'class': 'form-control', 'rows': 4, 'placeholder': 'Nhập mô tả khảo sát'}),
            'header_image': SurveyHeaderImageInput(attrs={
                'class': 'form-control', 'accept': 'image/*',
            }),
            'is_active': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
            'starts_at': forms.DateTimeInput(format='%Y-%m-%dT%H:%M', attrs={'class': 'form-control', 'type': 'datetime-local'}),
            'expires_at': forms.DateTimeInput(format='%Y-%m-%dT%H:%M', attrs={'class': 'form-control', 'type': 'datetime-local'}),
            'max_responses': forms.NumberInput(attrs={'class': 'form-control', 'min': 1, 'placeholder': 'Ví dụ: 100'}),
            'password': forms.PasswordInput(attrs={'class': 'form-control', 'placeholder': 'Nhập mật khẩu khảo sát (tùy chọn)'}, render_value=False),
            'whitelist_emails': forms.Textarea(attrs={
                'class': 'form-control', 'rows': 4,
                'placeholder': 'user1@example.com\nuser2@example.com',
                'aria-describedby': 'id_whitelist_emails_help',
            }),
            'allow_review_response': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
            'send_confirmation_email': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
            'one_response_only': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
        }
        labels = {
            'title': 'Tiêu đề',
            'description': 'Mô tả',
            'header_image': 'Ảnh tiêu đề (tùy chọn)',
            'is_active': 'Đang hoạt động',
            'starts_at': 'Bắt đầu khảo sát',
            'expires_at': 'Hết hạn vào',
            'max_responses': 'Giới hạn số phản hồi',
            'password': 'Mật khẩu khảo sát',
            'whitelist_emails': 'Whitelist email (mỗi dòng 1 email)',
            'allow_review_response': 'Cho phép xem lại câu trả lời',
            'send_confirmation_email': 'Gửi email xác nhận',
            'one_response_only': 'Chỉ cho phép trả lời 1 lần',
        }
        help_texts = {
            'header_image': 'Chọn một tệp ảnh để làm ảnh tiêu đề (tùy chọn).',
            'max_responses': 'Để trống để không giới hạn. Nếu đặt giới hạn, nhập số nguyên từ 1 trở lên. Khảo sát tạm dừng nhận phản hồi khi đạt giới hạn.',
            'password': 'Khi tạo, để trống nếu không yêu cầu mật khẩu. Khi sửa, để trống để giữ nguyên hoặc nhập mật khẩu mới để thay đổi.',
            'whitelist_emails': 'Mỗi dòng một địa chỉ email. Chỉ các email trong danh sách được tham gia; để trống để không giới hạn email. Danh sách này không cấp quyền xem hoặc xuất kết quả.',
            'allow_review_response': 'Cho phép người trả lời xem lại câu trả lời của mình sau khi gửi.',
            'send_confirmation_email': 'Gửi email cảm ơn đến người trả lời (chỉ hoạt động khi TẮT tính năng xem lại câu trả lời).',
            'one_response_only': 'Mỗi tài khoản chỉ được trả lời 1 lần; người chưa đăng nhập được giới hạn theo phiên trình duyệt. TẮT để cho phép trả lời nhiều lần.',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        response_limit = self.fields['max_responses']
        # The model retains zero for legacy rows; new settings require a positive limit.
        response_limit.min_value = 1
        response_limit.validators = [
            validator for validator in response_limit.validators
            if not isinstance(validator, MinValueValidator)
        ] + [MinValueValidator(1)]
        if (
            not self.instance._state.adding
            and self.instance.max_responses == 0
            and self.initial.get('max_responses') == 0
        ):
            self.initial['max_responses'] = None
        response_limit.widget.attrs.update({
            'min': 1,
            'aria-describedby': f'{self["max_responses"].auto_id}_help',
        })
        if self.instance.header_image:
            self.fields['header_image'].help_text = (
                'Để trống để giữ nguyên ảnh. Chọn ảnh mới để thay hoặc chọn '
                '“Gỡ ảnh hiện tại” để gỡ khỏi khảo sát.'
            )
        self.fields['header_image'].widget.attrs['aria-describedby'] = f'{self["header_image"].auto_id}_help'
        self.fields['password'].initial = ''
        # Keep leading blank lines so validation can report the entered line numbers.
        self.fields['whitelist_emails'].strip = False
        # The per-address EmailField below rejects nulls with line diagnostics.
        self.fields['whitelist_emails'].validators = [
            validator for validator in self.fields['whitelist_emails'].validators
            if not isinstance(validator, ProhibitNullCharactersValidator)
        ]
        self._original_whitelist = (
            self.instance.whitelist_emails if not self.instance._state.adding else None
        )
        if self.instance._state.adding or not self.instance.password:
            self.fields.pop('remove_password')
        self._original_schedule = {
            name: getattr(self.instance, name) if not self.instance._state.adding else None
            for name in ('starts_at', 'expires_at')
        }
        min_dt = timezone.localtime(timezone.now()).strftime('%Y-%m-%dT%H:%M')
        for name, original in self._original_schedule.items():
            original_value = timezone.localtime(original).strftime('%Y-%m-%dT%H:%M') if original else min_dt
            self.fields[name].widget.attrs['min'] = min(min_dt, original_value)

    def clean_whitelist_emails(self):
        raw = self.cleaned_data.get('whitelist_emails', '')
        original = self._original_whitelist
        if original is not None:
            # Browsers normalize textarea line endings. Preserve an unchanged
            # legacy list so unrelated settings edits do not require a cleanup.
            submitted_text = raw.replace('\r\n', '\n').replace('\r', '\n').strip()
            original_text = original.replace('\r\n', '\n').replace('\r', '\n').strip()
            if submitted_text == original_text:
                return original

        email_field = forms.EmailField(max_length=User._meta.get_field('email').max_length)
        emails, seen, invalid_lines = [], set(), []
        invalid_count = 0
        for number, line in enumerate(raw.splitlines(), 1):
            email = line.strip().lower()
            if not email:
                continue
            try:
                email = email_field.clean(email)
            except forms.ValidationError:
                invalid_count += 1
                if len(invalid_lines) < 5:
                    invalid_lines.append(str(number))
                continue
            if email not in seen:
                emails.append(email)
                seen.add(email)

        if invalid_count:
            extra = f' và {invalid_count - len(invalid_lines)} dòng khác' if invalid_count > len(invalid_lines) else ''
            raise forms.ValidationError(
                'Email không hợp lệ tại dòng %(lines)s%(extra)s. Mỗi dòng chỉ nhập một địa chỉ email.',
                code='invalid_whitelist',
                params={'lines': ', '.join(invalid_lines), 'extra': extra},
            )
        return '\n'.join(emails)

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('remove_password') and cleaned.get('password'):
            self.add_error('remove_password', 'Chỉ chọn gỡ mật khẩu hoặc nhập mật khẩu mới, không thực hiện cả hai.')
        now = timezone.now()
        messages = {
            'starts_at': 'Không được chọn thời gian bắt đầu trong quá khứ.',
            'expires_at': 'Không được chọn thời gian hết hạn trong quá khứ.',
        }
        for name, original in self._original_schedule.items():
            value = cleaned.get(name)
            if value is None:
                continue
            # datetime-local displays minutes; preserve the full saved timestamp
            # when the user submits that unchanged value.
            if original and value in (original, original.replace(second=0, microsecond=0)):
                cleaned[name] = original
            elif value < now:
                self.add_error(name, messages[name])

        starts_at = cleaned.get('starts_at')
        expires_at = cleaned.get('expires_at')
        if starts_at and expires_at and expires_at < starts_at:
            self.add_error('expires_at', 'Thời gian hết hạn phải sau thời gian bắt đầu.')

        return cleaned


class QuestionForm(forms.ModelForm):
    class Meta:
        model = Question
        fields = ['text', 'question_type', 'order', 'is_required']
        widgets = {
            'text': forms.Textarea(attrs={'class': 'form-control', 'rows': 2, 'placeholder': 'Nhập nội dung câu hỏi'}),
            'question_type': forms.Select(attrs={'class': 'form-select'}),
            'order': forms.NumberInput(attrs={'class': 'form-control'}),
            'is_required': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
        }
        labels = {
            'text': 'Nội dung câu hỏi',
            'question_type': 'Loại câu hỏi',
            'order': 'Thứ tự',
            'is_required': 'Bắt buộc',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        content_types = {'section', 'description', 'image', 'video'}
        # Keep each model value distinct and let BoundField select the saved type.
        self.fields['question_type'].choices = [
            ('', 'Chọn loại câu hỏi'),
            ('Câu hỏi', [
                (value, label) for value, label in Question.QUESTION_TYPES
                if value not in content_types
            ]),
            ('Nội dung', [
                (value, label) for value, label in Question.QUESTION_TYPES
                if value in content_types
            ]),
        ]


class ChoiceForm(forms.Form):
    text = forms.CharField(
        label='Nội dung lựa chọn',
        help_text='Lựa chọn mới sẽ được thêm vào cuối danh sách.',
        error_messages={'required': 'Vui lòng nhập nội dung lựa chọn không để trống.'},
        widget=forms.TextInput(attrs={
            'class': 'form-control', 'placeholder': 'Nhập nội dung lựa chọn',
        }),
    )

    def clean_text(self):
        try:
            return validate_choice_text(self.cleaned_data['text'])
        except BuilderValidationError as error:
            raise forms.ValidationError(str(error), code='invalid_choice_text') from error


class QuestionImageField(forms.ImageField):
    MAX_UPLOAD_SIZE = 20 * 1024 * 1024
    default_error_messages = {
        'required': 'Không có file ảnh',
        'invalid': 'Vui lòng chọn một tệp ảnh hợp lệ.',
        'missing': 'Không có file ảnh',
        'empty': 'Tệp ảnh trống. Vui lòng chọn ảnh khác.',
        'invalid_image': 'Tệp không phải ảnh hợp lệ hoặc ảnh đã hỏng. Vui lòng chọn ảnh khác.',
        'invalid_extension': 'Định dạng ảnh chưa được hỗ trợ. Vui lòng chọn ảnh khác.',
        'file_too_large': 'Ảnh vượt quá 20 MiB. Vui lòng chọn ảnh nhỏ hơn.',
    }

    def to_python(self, data):
        # Reject oversized files before ImageField reads or decodes their content.
        uploaded = forms.FileField.to_python(self, data)
        if uploaded is not None and uploaded.size > self.MAX_UPLOAD_SIZE:
            raise forms.ValidationError(
                self.error_messages['file_too_large'], code='file_too_large',
            )
        return super().to_python(uploaded)


class QuestionImageUploadForm(forms.Form):
    image = QuestionImageField()


class ResponseForm(forms.Form):
    MAX_UPLOAD_SIZE = 20 * 1024 * 1024
    MAX_FILE_NAME_LENGTH = 100
    UPLOAD_HELP_TEXT = "Tải lên 1 ảnh hoặc 1 video, tối đa 20 MiB."

    def __init__(self, *args, **kwargs):
        survey = kwargs.pop('survey')
        questions = kwargs.pop('questions', None)
        super().__init__(*args, **kwargs)

        self.questions = list(questions) if questions is not None else list(survey.questions.order_by('order', 'pk'))
        for question in self.questions:
            field_name = f'question_{question.id}'
            common = {
                'label': question.text,
                'required': question.is_required,
                'error_messages': {
                    'required': 'Vui lòng trả lời câu hỏi này.',
                    'invalid_choice': 'Lựa chọn không hợp lệ. Vui lòng chọn đáp án trong danh sách.',
                    'invalid_list': 'Vui lòng chọn các đáp án trong danh sách.',
                },
            }
            if question.question_type == 'text':
                self.fields[field_name] = forms.CharField(
                    **common,
                    widget=forms.Textarea(attrs={
                        'class': 'form-control',
                        'rows': 3,
                        'placeholder': 'Nhập câu trả lời của bạn...',
                    }),
                )
            elif question.question_type == 'single':
                options = question.options or []
                choices = [(str(idx), opt) for idx, opt in enumerate(options)]
                self.fields[field_name] = forms.ChoiceField(
                    **common,
                    choices=choices,
                    widget=forms.RadioSelect(attrs={'class': 'form-check-input'}),
                )
            elif question.question_type == 'multiple':
                options = question.options or []
                choices = [(str(idx), opt) for idx, opt in enumerate(options)]
                self.fields[field_name] = forms.MultipleChoiceField(
                    **common,
                    choices=choices,
                    widget=forms.CheckboxSelectMultiple(attrs={'class': 'form-check-input'}),
                )
            elif question.question_type == 'upload':
                self.fields[field_name] = forms.FileField(
                    label=question.text,
                    required=question.is_required,
                    max_length=self.MAX_FILE_NAME_LENGTH,
                    help_text=self.UPLOAD_HELP_TEXT,
                    validators=[self.validate_upload],
                    error_messages={
                        'required': 'Vui lòng tải lên tệp cho câu hỏi này.',
                        'invalid': 'Tệp tải lên không hợp lệ. Vui lòng chọn lại tệp.',
                        'empty': 'Tệp tải lên không được để trống.',
                        'max_length': 'Tên tệp không được dài quá %(max)d ký tự.',
                    },
                    widget=forms.FileInput(attrs={
                        'class': 'form-control',
                        'accept': 'image/*,video/*',
                    }),
                )

    def validate_upload(self, uploaded):
        declared_type = getattr(uploaded, 'content_type', '') or ''
        content_type = declared_type.split(';', 1)[0].strip().lower()
        media_type, separator, subtype = content_type.partition('/')
        if len(declared_type) > 100 or not separator or media_type not in {'image', 'video'} or not subtype:
            raise forms.ValidationError(
                'Chỉ chấp nhận tệp ảnh hoặc video.',
                code='invalid_content_type',
            )
        if uploaded.size > self.MAX_UPLOAD_SIZE:
            raise forms.ValidationError(
                'Tệp tải lên không được vượt quá 20 MiB.',
                code='file_too_large',
            )

    def clean(self):
        cleaned = super().clean()
        for question in self.questions:
            field_name = f'question_{question.id}'
            if question.question_type == 'multiple' and field_name in cleaned:
                cleaned[field_name] = list(dict.fromkeys(cleaned[field_name]))
        return cleaned

    def full_clean(self):
        super().full_clean()
        if not self.is_bound:
            return
        for field_name, field in self.fields.items():
            if field_name in self._errors:
                classes = field.widget.attrs.get('class', '').split()
                if 'is-invalid' not in classes:
                    classes.append('is-invalid')
                field.widget.attrs['class'] = ' '.join(classes)
                field.widget.attrs['aria-invalid'] = 'true'


class ResultFilterForm(forms.Form):
    date_from = forms.DateField(
        required=False, label='Từ ngày', input_formats=['%Y-%m-%d'],
        widget=forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date', 'class': 'form-control'}),
        error_messages={'invalid': 'Ngày không hợp lệ. Vui lòng dùng định dạng năm-tháng-ngày.'},
    )
    date_to = forms.DateField(
        required=False, label='Đến ngày', input_formats=['%Y-%m-%d'],
        widget=forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date', 'class': 'form-control'}),
        error_messages={'invalid': 'Ngày không hợp lệ. Vui lòng dùng định dạng năm-tháng-ngày.'},
    )
    respondent = forms.ChoiceField(
        required=False, label='Người trả lời', initial='all',
        choices=[('all', 'Tất cả'), ('authenticated', 'Có tài khoản'), ('anonymous', 'Không gắn tài khoản')],
        widget=forms.Select(attrs={'class': 'form-select'}),
        error_messages={'invalid_choice': 'Nhóm người trả lời không hợp lệ.'},
    )
    sort = forms.ChoiceField(
        required=False, label='Sắp xếp', initial='newest',
        choices=[('newest', 'Mới nhất'), ('oldest', 'Cũ nhất')],
        widget=forms.Select(attrs={'class': 'form-select'}),
        error_messages={'invalid_choice': 'Thứ tự sắp xếp không hợp lệ.'},
    )

    def clean(self):
        cleaned = super().clean()
        start, end = cleaned.get('date_from'), cleaned.get('date_to')
        if start and end and start > end:
            self.add_error('date_to', 'Ngày kết thúc phải cùng hoặc sau ngày bắt đầu.')
        return cleaned


class UserRegisterForm(UserCreationForm):
    email = forms.EmailField(
        required=True,
        widget=forms.EmailInput(attrs={'class': 'form-control', 'placeholder': 'Email của bạn'})
    )
    first_name = forms.CharField(
        max_length=30,
        required=False,
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Tên'})
    )
    last_name = forms.CharField(
        max_length=30,
        required=False,
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Họ'})
    )

    class Meta:
        model = User
        fields = ['username', 'email', 'first_name', 'last_name', 'password1', 'password2']
        widgets = {
            'username': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Tên đăng nhập'}),
        }
        labels = {
            'username': 'Tên đăng nhập',
            'email': 'Email',
            'first_name': 'Tên',
            'last_name': 'Họ',
            'password1': 'Mật khẩu',
            'password2': 'Xác nhận mật khẩu',
        }
        help_texts = {
            'username': '',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['password1'].widget.attrs.update({'class': 'form-control', 'placeholder': 'Mật khẩu'})
        self.fields['password2'].widget.attrs.update({'class': 'form-control', 'placeholder': 'Xác nhận mật khẩu'})
        self.fields['password1'].label = 'Mật khẩu'
        self.fields['password2'].label = 'Xác nhận mật khẩu'

    def clean_email(self):
        email = self.cleaned_data.get('email')
        if User.objects.filter(email=email).exists():
            raise forms.ValidationError("Email này đã được sử dụng!")
        return email


class UserProfileForm(forms.ModelForm):

    email = forms.EmailField(
        required=True,
        widget=forms.EmailInput(attrs={'class': 'form-control', 'placeholder': 'Email của bạn'})
    )
    first_name = forms.CharField(
        max_length=30,
        required=False,
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Tên'})
    )
    last_name = forms.CharField(
        max_length=30,
        required=False,
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Họ'})
    )
    avatar = forms.ImageField(
        required=False,
        widget=forms.FileInput(attrs={'class': 'form-control'}),
        label='Ảnh đại diện'
    )

    class Meta:
        model = User
        fields = ['username', 'email', 'first_name', 'last_name']
        widgets = {
            'username': forms.TextInput(attrs={'class': 'form-control', 'readonly': 'readonly'}),
        }
        labels = {
            'username': 'Tên đăng nhập',
            'email': 'Email',
            'first_name': 'Tên',
            'last_name': 'Họ',
        }
        help_texts = {
            'username': '',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and hasattr(self.instance, 'profile') and self.instance.profile.avatar:
            self.fields['avatar'].initial = self.instance.profile.avatar

    def clean_email(self):
        email = self.cleaned_data.get('email')
        qs = User.objects.filter(email=email).exclude(pk=self.instance.pk)
        if qs.exists():
            raise forms.ValidationError("Email này đã được sử dụng!")
        return email

    def save(self, commit=True):
        user = super().save(commit=commit)
        avatar = self.cleaned_data.get('avatar')
        profile, _ = UserProfile.objects.get_or_create(user=user)
        if avatar:
            profile.avatar = avatar
            profile.save()
        return user
