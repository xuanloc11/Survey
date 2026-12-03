from django import forms
from django.contrib.auth import get_user_model

from .models import SurveyCollaborator


class CollaboratorRoleForm(forms.Form):
    role = forms.ChoiceField(
        label='Vai trò', choices=SurveyCollaborator.ROLE_CHOICES,
        widget=forms.Select(attrs={'class': 'form-select'}),
        error_messages={
            'required': 'Vui lòng chọn vai trò.',
            'invalid_choice': 'Vai trò không hợp lệ.',
        },
    )


class CollaboratorAddForm(CollaboratorRoleForm):
    user = forms.CharField(
        label='Username hoặc email', max_length=254,
        widget=forms.TextInput(attrs={
            'class': 'form-control', 'autocomplete': 'off',
            'placeholder': 'Nhập username hoặc email chính xác',
        }),
        error_messages={
            'required': 'Vui lòng nhập username hoặc email.',
            'max_length': 'Username hoặc email không được dài quá 254 ký tự.',
        },
    )
    field_order = ['user', 'role']

    def __init__(self, *args, survey, **kwargs):
        super().__init__(*args, **kwargs)
        self.survey = survey
        self.fields['role'].initial = SurveyCollaborator.ROLE_VIEWER

    def clean_user(self):
        identifier = self.cleaned_data['user']
        users = get_user_model().objects
        target = users.filter(username=identifier).first()
        if target is None:
            matches = list(users.filter(email__iexact=identifier).order_by('pk')[:2])
            if len(matches) > 1:
                raise forms.ValidationError(
                    'Email này thuộc nhiều tài khoản. Vui lòng nhập username chính xác.'
                )
            target = matches[0] if matches else None
        if target is None:
            raise forms.ValidationError('Không tìm thấy tài khoản theo username hoặc email đã nhập.')
        if target.pk == self.survey.creator_id:
            raise forms.ValidationError('Người tạo khảo sát luôn là Owner và không cần cấp thêm quyền.')
        if not target.is_active:
            raise forms.ValidationError('Tài khoản này chưa hoạt động nên không thể cấp quyền.')
        if self.survey.collaborators.filter(user=target).exists():
            raise forms.ValidationError(
                'Tài khoản này đã là cộng tác viên. Hãy dùng Cập nhật trong danh sách để đổi vai trò.'
            )
        return target
