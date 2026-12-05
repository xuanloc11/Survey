(() => {
    'use strict';

    const container = document.getElementById('questions-container');
    if (!container) return;
    const survey = container.dataset.surveyId;
    const token = document.querySelector('[name="csrfmiddlewaretoken"]')?.value || csrfToken;
    const states = new Map();
    const duplicateCreates = new Map();
    const status = document.getElementById('builder-save-status');
    const retryButton = document.getElementById('builder-save-retry');
    const operationError = document.getElementById('builder-operation-error');
    const modalElement = document.getElementById('addQuestionModal');
    const modalError = document.getElementById('builder-add-error');
    const addSubmit = document.getElementById('builder-add-submit');
    const editableTypes = ['text', 'single', 'multiple', 'upload'];
    const typeLabels = { text: 'Tự luận', single: 'Chọn một', multiple: 'Chọn nhiều', upload: 'Tải tệp (ảnh/video)', section: 'Tiêu đề/Mô tả', description: 'Tiêu đề/Mô tả', image: 'Hình ảnh', video: 'Video' };
    const clone = (value) => JSON.parse(JSON.stringify(value));
    const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
    let structuralPromise = null;
    let structuralBusy = false;
    let previewNavigationPending = false;
    let failedOperation = null;
    let sortable = null;
    let savedOrder = [];
    let modalType = 'question';
    let modalEditor = null;
    let modalDirty = false;
    let acceptedNewQuestion = null;
    let pendingImage = null;
    let modalCreate = null;
    let uncertainCreate = null;

    function createRequestId() {
        if (typeof window.crypto?.randomUUID === 'function') return window.crypto.randomUUID();
        if (typeof window.crypto?.getRandomValues !== 'function') {
            throw new ApiError('Trình duyệt chưa hỗ trợ tạo mã yêu cầu. Vui lòng cập nhật trình duyệt rồi thử lại.');
        }
        const bytes = window.crypto.getRandomValues(new Uint8Array(16));
        bytes[6] = (bytes[6] & 0x0f) | 0x40;
        bytes[8] = (bytes[8] & 0x3f) | 0x80;
        const hex = Array.from(bytes, (byte) => byte.toString(16).padStart(2, '0')).join('');
        return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
    }

    function createOperation(payload) {
        const draft = clone(payload);
        return { draft, payload: { ...clone(draft), request_id: createRequestId() } };
    }

    function element(tag, className, text) {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined) node.textContent = text;
        return node;
    }

    function icon(name) {
        const node = element('i', `bi bi-${name}`);
        node.setAttribute('aria-hidden', 'true');
        return node;
    }

    function actionButton(action, name, label) {
        const button = element('button', 'btn-icon');
        button.type = 'button';
        button.dataset.builderAction = action;
        button.title = label;
        button.setAttribute('aria-label', label);
        button.append(icon(name));
        return button;
    }

    function changes(state) {
        return Object.fromEntries(Object.entries(state.desired).filter(([key, value]) => !same(value, state.saved[key])));
    }

    function dirty(state) {
        return Object.keys(changes(state)).length > 0;
    }

    function showError(node, message) {
        if (!node) return;
        node.textContent = message || '';
        node.hidden = !message;
    }

    function refreshStatus() {
        let hasError = Boolean(operationError.textContent || pendingImage || uncertainCreate || duplicateCreates.size);
        let hasDirty = modalDirty;
        let saving = structuralBusy;
        states.forEach((state) => {
            const pending = dirty(state);
            const value = state.error ? 'error' : state.inFlight ? 'saving' : pending ? 'dirty' : 'saved';
            state.item.dataset.saveState = value;
            state.saveLabel.textContent = { error: 'Chưa lưu được', saving: 'Đang lưu…', dirty: 'Chưa lưu', saved: 'Đã lưu' }[value];
            hasError ||= Boolean(state.error);
            hasDirty ||= pending;
            saving ||= Boolean(state.inFlight);
        });
        const value = saving ? 'saving' : hasError ? 'error' : hasDirty ? 'dirty' : 'saved';
        status.dataset.state = value;
        status.textContent = {
            error: 'Cần kiểm tra thay đổi. Nội dung bạn nhập vẫn được giữ tại đây.',
            saving: 'Đang lưu thay đổi…',
            dirty: 'Có thay đổi chưa lưu…',
            saved: 'Đã lưu tất cả thay đổi.',
        }[value];
        retryButton.hidden = !hasError;
        retryButton.disabled = structuralBusy;
    }

    class ApiError extends Error {
        constructor(message, errors = {}, uncertain = false, httpStatus = null) {
            super(message);
            this.errors = errors;
            this.uncertain = uncertain;
            this.httpStatus = httpStatus;
        }
    }

    async function request(url, body, file = false) {
        const controller = new AbortController();
        const timeout = setTimeout(() => controller.abort(), 20000);
        try {
            const response = await fetch(url, {
                method: 'POST',
                credentials: 'same-origin',
                headers: file ? { 'X-CSRFToken': token } : { 'Content-Type': 'application/json', 'X-CSRFToken': token },
                body: file ? body : JSON.stringify(body || {}),
                signal: controller.signal,
            });
            let data;
            try {
                data = await response.json();
            } catch (_error) {
                throw new ApiError(`Máy chủ trả về phản hồi không hợp lệ (HTTP ${response.status}). Vui lòng kiểm tra lại.`, {}, true, response.status);
            }
            if (!response.ok || data?.success !== true) {
                const details = data?.errors && typeof data.errors === 'object' ? data.errors : {};
                const messages = Object.values(details).flat().filter((value) => typeof value === 'string');
                const message = messages.length ? messages.join(' ') : typeof data?.error === 'string' ? data.error : `Không thể lưu thay đổi (HTTP ${response.status}).`;
                throw new ApiError(message.slice(0, 1000), details, response.status >= 500, response.status);
            }
            return data;
        } catch (error) {
            if (error instanceof ApiError) throw error;
            throw new ApiError(error.name === 'AbortError' ? 'Lưu quá thời gian chờ. Nội dung chưa được xác nhận, vui lòng kiểm tra lại.' : 'Không thể kết nối máy chủ. Kiểm tra kết nối rồi kiểm tra lại kết quả.', {}, true);
        } finally {
            clearTimeout(timeout);
        }
    }

    function setQuestionError(state, error) {
        state.error = error;
        showError(state.errorNode, error?.message);
        state.item.querySelectorAll('[data-save-invalid]').forEach((input) => {
            input.removeAttribute('aria-invalid');
            input.removeAttribute('data-save-invalid');
            input.removeAttribute('aria-describedby');
        });
        if (error) {
            state.item.setAttribute('aria-describedby', state.errorNode.id);
            const selectors = { text: '.question-text', question_type: '.question-type-select', is_required: '.required-toggle', choices: '.choice-input', options: '.choice-input', subtitle: '.ql-editor, .subtitle-editor-inline[contenteditable]' };
            Object.keys(error.errors || {}).forEach((key) => {
                if (!selectors[key]) return;
                state.item.querySelectorAll(selectors[key]).forEach((input) => {
                    input.setAttribute('aria-invalid', 'true');
                    input.setAttribute('aria-describedby', state.errorNode.id);
                    input.dataset.saveInvalid = 'true';
                });
            });
        } else {
            state.item.removeAttribute('aria-describedby');
        }
    }

    function queue(state, patch, immediate = false) {
        Object.assign(state.desired, patch);
        setQuestionError(state, null);
        clearTimeout(state.timer);
        state.timer = null;
        refreshStatus();
        if (immediate) return flushState(state);
        state.timer = setTimeout(() => { state.timer = null; flushState(state); }, 650);
        return Promise.resolve(true);
    }

    function flushState(state, retry = false) {
        clearTimeout(state.timer);
        state.timer = null;
        if (state.inFlight) return state.inFlight;
        if (state.error && !retry) return Promise.resolve(false);
        if (!dirty(state)) return Promise.resolve(true);
        if (retry) setQuestionError(state, null);

        const work = async () => {
            while (dirty(state)) {
                const patch = clone(changes(state));
                const previousType = state.saved.question_type;
                try {
                    await request(`/api/question/${state.id}/update/`, patch);
                    Object.assign(state.saved, patch);
                    setQuestionError(state, null);
                    // Only reflect a type change in the answer UI after the API accepted it.
                    if (previousType !== state.saved.question_type) renderType(state);
                } catch (error) {
                    setQuestionError(state, error);
                    return false;
                }
            }
            return true;
        };
        state.inFlight = work().finally(() => {
            state.inFlight = null;
            refreshStatus();
        });
        refreshStatus();
        return state.inFlight;
    }

    async function flushQuestions(retry = false) {
        const results = await Promise.all(Array.from(states.values(), (state) => flushState(state, retry)));
        // Recheck after awaiting: an input can arrive while a different question saves.
        if (results.some((value) => !value)) return false;
        if (Array.from(states.values()).some(dirty)) return flushQuestions(retry);
        refreshStatus();
        return true;
    }

    async function flushAll() {
        while (true) {
            if (structuralPromise) await structuralPromise;
            if (operationError.textContent || pendingImage || uncertainCreate || duplicateCreates.size) return false;
            if (!await flushQuestions()) return false;
            // Another action may have started while question saves were awaited.
            if (structuralPromise) continue;
            if (operationError.textContent || pendingImage || uncertainCreate || duplicateCreates.size) return false;
            if (Array.from(states.values()).some((state) => state.inFlight || dirty(state))) continue;
            return true;
        }
    }

    function lockControls() {
        const controls = Array.from(document.querySelectorAll('#questions-container input, #questions-container select, #questions-container button, .builder-toolbar button, #addQuestionModal input, #addQuestionModal select, #addQuestionModal button'));
        const disabled = controls.map((control) => control.disabled);
        const editable = Array.from(document.querySelectorAll('#questions-container [contenteditable="true"], #addQuestionModal [contenteditable="true"]'));
        editable.forEach((control) => { control.contentEditable = 'false'; });
        controls.forEach((control) => { control.disabled = true; });
        states.forEach((state) => state.editor?.enable(false));
        modalEditor?.enable(false);
        if (sortable) sortable.option('disabled', true);
        return () => {
            controls.forEach((control, index) => { if (control.isConnected) control.disabled = control.dataset.builderFrozen === 'true' || disabled[index]; });
            states.forEach((state) => state.editor?.enable(true));
            modalEditor?.enable(!acceptedNewQuestion && !uncertainCreate);
            editable.forEach((control) => {
                if (control.isConnected && (!control.closest('#addQuestionModal') || (!acceptedNewQuestion && !uncertainCreate))) control.contentEditable = 'true';
            });
            if (sortable) sortable.option('disabled', false);
        };
    }

    function structural(label, action, modal = false) {
        if (structuralBusy || previewNavigationPending) return Promise.resolve(false);
        structuralBusy = true;
        const unlock = lockControls();
        failedOperation = null;
        showError(operationError, '');
        if (modal) showError(modalError, '');
        refreshStatus();
        const work = async () => {
            if (!await flushQuestions()) {
                showError(operationError, 'Còn câu hỏi chưa lưu được. Hãy sửa nội dung hoặc thử lưu lại trước khi tiếp tục thao tác.');
                if (modal) showError(modalError, operationError.textContent);
                return false;
            }
            try {
                await action();
                showError(operationError, '');
                return true;
            } catch (error) {
                const message = `${label}: ${error.message}`;
                showError(operationError, message);
                if (modal) showError(modalError, message);
                // A question's queue already retains its latest values for retry.
                failedOperation = Array.from(states.values()).some((state) => state.error === error) ? null : { label, action, modal };
                return false;
            }
        };
        structuralPromise = work().finally(() => {
            structuralBusy = false;
            structuralPromise = null;
            unlock();
            refreshStatus();
        });
        return structuralPromise;
    }

    async function retryAll() {
        if (structuralBusy) return false;
        const failed = failedOperation;
        showError(operationError, '');
        const saved = await flushQuestions(true);
        if (!saved) return false;
        if (failed) return structural(failed.label, failed.action, failed.modal);
        if (uncertainCreate || pendingImage) return saveNewQuestion();
        if (duplicateCreates.size) return duplicateQuestion(duplicateCreates.keys().next().value);
        refreshStatus();
        return !pendingImage && !uncertainCreate;
    }

    function updateNumbers() {
        Array.from(container.children).filter((item) => item.matches('.question-item')).forEach((item, index) => {
            item.querySelector('.question-number').textContent = `${index + 1}.`;
            item.querySelector('.question-text').setAttribute('aria-label', `Nội dung câu ${index + 1}`);
            item.querySelector('.question-type-select')?.setAttribute('aria-label', `Loại câu ${index + 1}`);
        });
    }

    const currentOrder = () => Array.from(container.querySelectorAll(':scope > .question-item'), (item) => item.dataset.questionId);

    function restoreOrder(ids) {
        ids.forEach((id) => { const state = states.get(String(id)); if (state) container.append(state.item); });
        updateNumbers();
    }

    async function persistOrder(ids) {
        await request(`/api/survey/${survey}/question/reorder/`, { orders: ids.map((id, index) => ({ id: Number(id), order: index + 1 })) });
        restoreOrder(ids);
        ids.forEach((id, index) => { states.get(String(id)).item.dataset.order = String(index + 1); });
        savedOrder = ids.slice();
    }

    async function readServerQuestions() {
        let response;
        try { response = await fetch(window.location.href, { credentials: 'same-origin', cache: 'no-store' }); }
        catch (_error) { throw new ApiError('Chưa thể kiểm tra kết quả trên máy chủ. Nội dung hiện tại vẫn được giữ.'); }
        if (!response.ok) throw new ApiError('Không thể kiểm tra khảo sát trên máy chủ. Vui lòng mở lại khảo sát để kiểm tra.');
        const documentCopy = new DOMParser().parseFromString(await response.text(), 'text/html');
        const savedContainer = documentCopy.getElementById('questions-container');
        if (!savedContainer) throw new ApiError('Không thể xác nhận câu hỏi; kiểm tra phiên đăng nhập và mở lại khảo sát.');
        // Delete recovery only needs to confirm whether this exact ID still exists.
        return Array.from(savedContainer.querySelectorAll(':scope > .question-item'), (item) => ({ id: Number(item.dataset.questionId) }));
    }

    function freezeAcceptedFields() {
        modalElement.querySelectorAll('input:not([type="file"]), select, #choices-list button').forEach((control) => {
            control.dataset.builderFrozen = 'true';
            control.disabled = true;
        });
        modalEditor?.enable(false);
        if (!modalEditor) document.getElementById('subtitle-editor').contentEditable = 'false';
    }

    function reorder(ids) {
        const previous = savedOrder.slice();
        return structural('Không thể lưu thứ tự; thứ tự trước đó đã được khôi phục', async () => {
            try {
                await persistOrder(ids);
            } catch (error) {
                restoreOrder(previous);
                throw error;
            }
        }).then((success) => { if (!success) restoreOrder(previous); return success; });
    }

    function reindexChoices(state) {
        state.item.querySelectorAll('.choice-item').forEach((item, index) => {
            item.dataset.choiceId = String(index);
            item.dataset.choiceIndex = String(index);
            const input = item.querySelector('.choice-input');
            input.dataset.choiceId = String(index);
            input.setAttribute('aria-label', `Lựa chọn ${index + 1}`);
            item.querySelector('[data-builder-action="delete-choice"]')?.setAttribute('aria-label', `Xóa lựa chọn ${index + 1}`);
        });
    }

    function renderChoices(state) {
        let choices = state.item.querySelector('.choices-container');
        if (!choices) {
            choices = element('div', 'choices-container');
            choices.dataset.questionId = state.id;
            state.item.querySelector('.builder-question-feedback').before(choices);
        }
        choices.replaceChildren();
        state.desired.choices.forEach((text) => {
            const row = element('div', 'choice-item');
            row.append(icon(state.saved.question_type === 'single' ? 'circle' : 'square'));
            const input = element('input', 'choice-input');
            input.type = 'text';
            input.value = text;
            input.placeholder = 'Lựa chọn';
            row.append(input, actionButton('delete-choice', 'x', 'Xóa lựa chọn'));
            choices.append(row);
        });
        const add = element('button', 'btn btn-sm btn-link mt-2', 'Thêm lựa chọn');
        add.type = 'button';
        add.dataset.builderAction = 'add-choice';
        choices.append(add);
        reindexChoices(state);
    }

    function renderType(state) {
        const type = state.saved.question_type;
        const isChoice = type === 'single' || type === 'multiple';
        let choices = state.item.querySelector('.choices-container');
        if (isChoice && !choices) {
            renderChoices(state);
            choices = state.item.querySelector('.choices-container');
        }
        if (choices) {
            choices.hidden = !isChoice;
            choices.querySelectorAll('.choice-item > .bi').forEach((node) => { node.className = `bi bi-${type === 'single' ? 'circle' : 'square'}`; });
        }
        state.item.dataset.questionType = type;
    }

    function labelQuillEditor(editor, label) {
        editor.root.setAttribute('role', 'textbox');
        editor.root.setAttribute('aria-label', label);
        editor.root.setAttribute('aria-multiline', 'true');
        const toolbar = editor.getModule('toolbar')?.container;
        if (!toolbar) return;
        toolbar.setAttribute('role', 'group');
        toolbar.setAttribute('aria-label', 'Định dạng văn bản');
        const actions = {
            '.ql-bold': 'In đậm',
            '.ql-italic': 'In nghiêng',
            '.ql-underline': 'Gạch chân',
            '.ql-strike': 'Gạch ngang',
            '.ql-list[value="ordered"]': 'Danh sách đánh số',
            '.ql-list[value="bullet"]': 'Danh sách dấu đầu dòng',
            '.ql-link': 'Chèn liên kết',
            '.ql-clean': 'Xóa định dạng',
        };
        Object.entries(actions).forEach(([selector, name]) => {
            toolbar.querySelectorAll(`button${selector}`).forEach((button) => {
                button.type = 'button';
                button.setAttribute('aria-label', name);
                button.title = name;
            });
        });
    }

    function initSubtitle(state, source) {
        const editorNode = state.item.querySelector('.subtitle-editor-inline');
        if (!editorNode) return;
        if (typeof window.Quill === 'function') {
            state.editor = new window.Quill(editorNode, { theme: 'snow', modules: { toolbar: [['bold', 'italic', 'underline', 'strike'], [{ list: 'ordered' }, { list: 'bullet' }], ['link'], ['clean']] }, placeholder: 'Nhập mô tả…' });
            labelQuillEditor(state.editor, 'Mô tả câu hỏi');
            if (source !== undefined) state.editor.setContents(state.editor.clipboard.convert(source), 'silent');
            state.editor.on('text-change', (_delta, _old, origin) => {
                if (origin === 'user') queue(state, { subtitle: state.editor.root.innerHTML });
            });
        } else {
            if (source !== undefined) editorNode.textContent = new DOMParser().parseFromString(source, 'text/html').body.textContent;
            editorNode.contentEditable = 'true';
            editorNode.setAttribute('role', 'textbox');
            editorNode.setAttribute('aria-label', 'Mô tả câu hỏi');
            editorNode.setAttribute('aria-multiline', 'true');
            editorNode.addEventListener('input', () => queue(state, { subtitle: editorNode.innerHTML }));
        }
    }

    function registerQuestion(item, data) {
        const id = String(data.id);
        const model = { text: data.text, question_type: data.question_type, is_required: Boolean(data.is_required), choices: Array.isArray(data.options) ? data.options.slice() : [], subtitle: data.subtitle || '', media_url: data.media_url || '' };
        const feedback = element('div', 'builder-question-feedback');
        const saveLabel = element('span', 'builder-question-save', 'Đã lưu');
        const errorNode = element('p', 'builder-question-error');
        errorNode.id = `builder-question-error-${id}`;
        errorNode.hidden = true;
        feedback.append(saveLabel, errorNode);
        item.append(feedback);
        const state = { id, item, desired: clone(model), saved: clone(model), timer: null, inFlight: null, error: null, errorNode, saveLabel, editor: null };
        states.set(id, state);
        const actions = item.querySelector('.question-actions');
        actions.prepend(actionButton('move-up', 'arrow-up', 'Di chuyển câu hỏi lên'), actionButton('move-down', 'arrow-down', 'Di chuyển câu hỏi xuống'));
        initSubtitle(state, data.newlyCreated ? model.subtitle : undefined);
        renderType(state);
        reindexChoices(state);
        refreshStatus();
        return state;
    }

    function buildQuestion(question) {
        const item = element('div', 'question-item');
        item.dataset.questionId = String(question.id);
        item.dataset.order = String(question.order);
        const header = element('div', 'question-header');
        const drag = actionButton('drag', 'grip-vertical', 'Kéo để đổi thứ tự câu hỏi');
        drag.classList.add('drag-handle');
        header.append(drag, element('span', 'question-number'));
        const text = element('input', 'question-text');
        text.type = 'text';
        text.value = question.text;
        text.dataset.questionId = String(question.id);
        header.append(text);
        if (editableTypes.includes(question.question_type)) {
            const select = element('select', 'question-type-select');
            select.dataset.questionId = String(question.id);
            editableTypes.forEach((type) => {
                const option = element('option', '', typeLabels[type]);
                option.value = type;
                select.append(option);
            });
            select.value = question.question_type;
            header.append(select);
        } else header.append(element('span', 'badge bg-secondary', typeLabels[question.question_type]));
        const actions = element('div', 'question-actions d-flex align-items-center gap-2');
        if (editableTypes.includes(question.question_type)) {
            const group = element('div', 'form-check form-switch mb-0');
            const checkbox = element('input', 'form-check-input required-toggle');
            checkbox.type = 'checkbox';
            checkbox.id = `required_${question.id}`;
            checkbox.checked = question.is_required;
            checkbox.setAttribute('role', 'switch');
            const label = element('label', 'form-check-label small text-muted', 'Bắt buộc');
            label.htmlFor = checkbox.id;
            group.append(checkbox, label);
            actions.append(group);
        }
        actions.append(actionButton('duplicate-question', 'files', 'Nhân bản câu hỏi'), actionButton('delete-question', 'trash', 'Xóa câu hỏi'));
        header.append(actions);
        item.append(header);
        if (['section', 'description', 'image', 'video'].includes(question.question_type)) {
            if (question.media_url && question.question_type === 'image') {
                const image = element('img', 'img-fluid rounded mb-2');
                image.src = question.media_url;
                image.alt = question.text;
                item.append(image);
            }
            if (question.media_url && question.question_type === 'video') {
                const frame = element('div', 'ratio ratio-16x9 mb-2');
                const video = element('iframe');
                video.src = question.media_url;
                video.title = question.text;
                video.allowFullscreen = true;
                frame.append(video);
                item.append(frame);
            }
            const section = element('div', 'subtitle-editor-section mt-3');
            section.append(element('p', 'form-label small text-muted', 'Mô tả (không bắt buộc)'));
            const editor = element('div', 'subtitle-editor-inline');
            editor.id = `subtitle-editor-${question.id}`;
            section.append(editor);
            item.append(section);
        }
        container.append(item);
        const state = registerQuestion(item, { ...question, newlyCreated: true });
        updateNumbers();
        savedOrder = currentOrder();
        return state;
    }

    container.querySelectorAll(':scope > .question-item').forEach((item) => {
        let options = [];
        try { options = JSON.parse(item.querySelector('.builder-initial-options script').textContent); } catch (_error) { /* Draft questions may have no options. */ }
        registerQuestion(item, { id: item.dataset.questionId, text: item.querySelector('.question-text').value, question_type: item.dataset.questionType, is_required: item.dataset.required === 'true', options, subtitle: item.dataset.subtitle, media_url: item.dataset.mediaUrl });
    });
    savedOrder = currentOrder();

    container.addEventListener('input', (event) => {
        const item = event.target.closest('.question-item');
        const state = item && states.get(item.dataset.questionId);
        if (!state) return;
        if (event.target.matches('.question-text')) queue(state, { text: event.target.value });
        if (event.target.matches('.choice-input')) queue(state, { choices: Array.from(item.querySelectorAll('.choice-input'), (input) => input.value) });
    });

    container.addEventListener('change', (event) => {
        const item = event.target.closest('.question-item');
        const state = item && states.get(item.dataset.questionId);
        if (!state) return;
        if (event.target.matches('.question-type-select')) queue(state, { question_type: event.target.value }, true);
        if (event.target.matches('.required-toggle')) queue(state, { is_required: event.target.checked }, true);
    });

    function addChoice(questionId) {
        const state = states.get(String(questionId));
        if (!state) return Promise.resolve(false);
        let options = null;
        return structural('Không thể thêm lựa chọn', async () => {
            if (!options) {
                options = [...state.desired.choices, `Lựa chọn ${state.desired.choices.length + 1}`];
                state.desired.choices = options.slice();
                renderChoices(state);
            }
            // Replacing the complete list is safe to repeat after a lost response.
            if (!await flushState(state, true)) throw state.error;
            state.item.querySelector('.choice-item:last-of-type .choice-input')?.focus();
        });
    }

    function deleteChoice(questionId, index) {
        const state = states.get(String(questionId));
        if (!state || !Number.isInteger(index) || index < 0 || index >= state.desired.choices.length) return Promise.resolve(false);
        if (!window.confirm('Bạn có chắc muốn xóa lựa chọn này?')) return Promise.resolve(false);
        let options = null;
        return structural('Không thể xóa lựa chọn', async () => {
            if (!options) {
                options = state.desired.choices.filter((_choice, choiceIndex) => choiceIndex !== index);
                state.desired.choices = options.slice();
                renderChoices(state);
            }
            if (!await flushState(state, true)) throw state.error;
        });
    }

    function deleteQuestion(questionId) {
        const state = states.get(String(questionId));
        if (!state || !window.confirm('Bạn có chắc muốn xóa câu hỏi này?')) return Promise.resolve(false);
        let deleted = false;
        let uncertain = false;
        return structural('Không thể hoàn tất xóa câu hỏi', async () => {
            if (!deleted) {
                let exists = true;
                if (uncertain) exists = (await readServerQuestions()).some((question) => String(question.id) === state.id);
                if (exists) {
                    try { await request(`/api/question/${state.id}/delete/`); }
                    catch (error) { uncertain = error.uncertain || error.httpStatus === 404; throw error; }
                }
                state.item.remove();
                states.delete(state.id);
                deleted = true;
                updateNumbers();
            }
            await persistOrder(currentOrder());
        });
    }

    function duplicateQuestion(questionId) {
        const id = String(questionId);
        const state = states.get(id);
        let operation = duplicateCreates.get(id);
        if (structuralBusy || (!state && !operation)) return Promise.resolve(false);
        let created = false;
        // Capture this logical operation once; later draft edits must not change a retry.
        const payload = operation ? operation.draft : clone(state.desired);
        return structural('Không thể nhân bản câu hỏi', async () => {
            if (created) return;
            if (!operation) {
                operation = createOperation(payload);
                duplicateCreates.set(id, operation);
            }
            const question = (await request(`/api/survey/${survey}/question/add/`, operation.payload)).question;
            if (!states.has(String(question.id))) buildQuestion(question);
            created = true;
            duplicateCreates.delete(id);
        });
    }

    container.addEventListener('click', (event) => {
        const button = event.target.closest('[data-builder-action]');
        if (!button || structuralBusy) return;
        const item = button.closest('.question-item');
        if (!item) return;
        const id = item.dataset.questionId;
        const action = button.dataset.builderAction;
        if (action === 'add-choice') addChoice(id);
        if (action === 'delete-choice') deleteChoice(id, Number(button.closest('.choice-item').dataset.choiceIndex));
        if (action === 'delete-question') deleteQuestion(id);
        if (action === 'duplicate-question') duplicateQuestion(id);
        if (action === 'move-up' || action === 'move-down') {
            const ids = currentOrder();
            const index = ids.indexOf(id);
            const target = index + (action === 'move-up' ? -1 : 1);
            if (target >= 0 && target < ids.length) {
                [ids[index], ids[target]] = [ids[target], ids[index]];
                reorder(ids);
            }
        }
    });

    if (typeof window.Sortable === 'function' || window.Sortable?.create) {
        sortable = window.Sortable.create(container, { handle: '.drag-handle', animation: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 0 : 150, onEnd: () => reorder(currentOrder()) });
    }

    function addNewChoiceInput(value = '') {
        const list = document.getElementById('choices-list');
        const number = list.children.length + 1;
        const group = element('div', 'input-group mb-2');
        const input = element('input', 'form-control choice-input-new');
        input.type = 'text';
        input.value = value;
        input.placeholder = `Lựa chọn ${number}`;
        input.setAttribute('aria-label', `Lựa chọn ${number}`);
        const remove = actionButton('remove-new-choice', 'x', `Xóa lựa chọn ${number}`);
        remove.className = 'btn btn-outline-danger';
        remove.addEventListener('click', () => { group.remove(); modalDirty = true; refreshStatus(); });
        group.append(input, remove);
        list.append(group);
    }

    function showAddQuestionForm(defaultType) {
        if (structuralBusy || previewNavigationPending) return;
        if (pendingImage || uncertainCreate) {
            bootstrap.Modal.getOrCreateInstance(modalElement).show();
            return;
        }
        modalType = ['section', 'image', 'video'].includes(defaultType) ? defaultType : 'question';
        acceptedNewQuestion = null;
        modalCreate = null;
        modalElement.querySelectorAll('[data-builder-frozen]').forEach((control) => { control.removeAttribute('data-builder-frozen'); control.disabled = false; });
        modalEditor?.enable(true);
        modalDirty = false;
        showError(modalError, '');
        addSubmit.textContent = 'Thêm';
        document.getElementById('new-question-text').value = '';
        document.getElementById('new-question-media-link').value = '';
        document.getElementById('new-question-image-input').value = '';
        document.getElementById('choices-list').replaceChildren();
        addNewChoiceInput('Lựa chọn 1');
        addNewChoiceInput('Lựa chọn 2');
        const select = document.getElementById('new-question-type');
        select.value = defaultType && editableTypes.includes(defaultType) ? defaultType : 'single';
        document.getElementById('question-type-container').hidden = modalType !== 'question';
        document.getElementById('question-type-container').style.display = modalType === 'question' ? '' : 'none';
        document.getElementById('content-type-container').style.display = 'none';
        document.getElementById('modal-title').textContent = modalType === 'question' ? 'Thêm câu hỏi mới' : `Thêm ${typeLabels[modalType].toLowerCase()}`;
        document.getElementById('new-question-text-label').textContent = modalType === 'question' ? 'Nội dung câu hỏi' : 'Tiêu đề';
        const updateModalType = () => {
            document.getElementById('new-question-choices').style.display = modalType === 'question' && ['single', 'multiple'].includes(select.value) ? '' : 'none';
            document.getElementById('new-question-subtitle').style.display = modalType !== 'question' ? '' : 'none';
            document.getElementById('new-question-media').style.display = modalType === 'video' ? '' : 'none';
            document.getElementById('new-question-image-file').style.display = modalType === 'image' ? '' : 'none';
        };
        select.onchange = updateModalType;
        updateModalType();
        if (!modalEditor && typeof window.Quill === 'function') {
            modalEditor = new window.Quill('#subtitle-editor', { theme: 'snow', modules: { toolbar: [['bold', 'italic', 'underline', 'strike'], [{ list: 'ordered' }, { list: 'bullet' }], ['link'], ['clean']] }, placeholder: 'Nhập mô tả…' });
            labelQuillEditor(modalEditor, 'Mô tả hoặc phụ đề nội dung mới');
            modalEditor.on('text-change', (_delta, _old, origin) => {
                if (origin === 'user') { modalDirty = true; refreshStatus(); }
            });
        }
        if (modalEditor) modalEditor.setText('', 'silent');
        else {
            const editor = document.getElementById('subtitle-editor');
            editor.textContent = '';
            editor.contentEditable = 'true';
            editor.setAttribute('role', 'textbox');
            editor.setAttribute('aria-label', 'Mô tả hoặc phụ đề nội dung mới');
            editor.setAttribute('aria-multiline', 'true');
        }
        bootstrap.Modal.getOrCreateInstance(modalElement).show();
        refreshStatus();
    }

    function validateQuestionImageFile(file) {
        if (file && file.size > 20 * 1024 * 1024) {
            throw new ApiError('Ảnh vượt quá giới hạn 20 MiB. Vui lòng chọn tệp ảnh nhỏ hơn hoặc bằng 20 MiB.');
        }
    }

    function saveNewQuestion() {
        return structural(pendingImage ? 'Không thể tải ảnh; câu hỏi đã được tạo, chỉ cần thử tải lại ảnh' : 'Không thể thêm câu hỏi', async () => {
            if (!acceptedNewQuestion) {
                let operation = uncertainCreate;
                if (!operation) {
                    const text = document.getElementById('new-question-text').value;
                    if (!text.trim()) throw new ApiError('Vui lòng nhập nội dung câu hỏi hoặc tiêu đề.');
                    const type = modalType === 'question' ? document.getElementById('new-question-type').value : modalType;
                    if (type === 'image') validateQuestionImageFile(document.getElementById('new-question-image-input').files[0]);
                    const choices = ['single', 'multiple'].includes(type) ? Array.from(document.querySelectorAll('.choice-input-new'), (input) => input.value).filter((value) => value.trim()) : [];
                    const payload = { text, question_type: type, choices, is_required: true, subtitle: modalType === 'question' ? '' : modalEditor ? modalEditor.root.innerHTML : document.getElementById('subtitle-editor').innerHTML, media_url: document.getElementById('new-question-media-link').value };
                    // An unchanged retry keeps its key. Correcting a definite rejection
                    // starts a new logical request with the revised full payload.
                    if (!modalCreate || !same(modalCreate.draft, payload)) modalCreate = createOperation(payload);
                    operation = modalCreate;
                }
                try {
                    acceptedNewQuestion = (await request(`/api/survey/${survey}/question/add/`, operation.payload)).question;
                } catch (error) {
                    if (error.uncertain) {
                        uncertainCreate = operation;
                        freezeAcceptedFields();
                        throw new ApiError(`${error.message} Chưa xác nhận câu hỏi đã được tạo. Thử lưu lại sẽ gửi lại cùng mã yêu cầu và nội dung để máy chủ trả về đúng câu hỏi đó.`);
                    }
                    throw error;
                }
                uncertainCreate = null;
                buildQuestion(acceptedNewQuestion);
                const file = document.getElementById('new-question-image-input').files[0];
                if (operation.payload.question_type === 'image' && file) {
                    pendingImage = { questionId: acceptedNewQuestion.id, file };
                    freezeAcceptedFields();
                }
            }
            if (pendingImage) {
                const currentFile = document.getElementById('new-question-image-input').files[0];
                if (currentFile) pendingImage.file = currentFile;
                modalElement.setAttribute('aria-busy', 'true');
                addSubmit.textContent = 'Đang tải ảnh…';
                try {
                    validateQuestionImageFile(pendingImage.file);
                    const body = new FormData();
                    body.append('image', pendingImage.file);
                    const data = await request(`/api/question/${pendingImage.questionId}/upload-image/`, body, true);
                    if (typeof data.url !== 'string' || !data.url.trim()) {
                        throw new ApiError('Máy chủ chưa trả về đường dẫn ảnh hợp lệ. Ảnh xem trước chưa được thay đổi.');
                    }
                    const state = states.get(String(pendingImage.questionId));
                    state.saved.media_url = data.url;
                    state.desired.media_url = data.url;
                    const image = element('img', 'img-fluid rounded mb-2');
                    image.src = data.url;
                    image.alt = state.desired.text;
                    state.item.querySelector('.question-header').after(image);
                    pendingImage = null;
                } catch (error) {
                    throw new ApiError(`Câu hỏi đã được tạo. Tiêu đề và loại đã cố định; bạn có thể chọn ảnh khác rồi thử tải ảnh lại. ${error.message}`);
                } finally {
                    modalElement.setAttribute('aria-busy', 'false');
                    addSubmit.textContent = pendingImage ? 'Thử tải ảnh lại' : 'Thêm';
                }
            }
            modalDirty = false;
            acceptedNewQuestion = null;
            modalCreate = null;
            addSubmit.textContent = 'Thêm';
            bootstrap.Modal.getInstance(modalElement)?.hide();
        }, true);
    }

    modalElement.addEventListener('input', () => { modalDirty = true; refreshStatus(); });
    modalElement.addEventListener('hidden.bs.modal', () => { if (!pendingImage && !uncertainCreate) modalDirty = false; refreshStatus(); });
    retryButton.addEventListener('click', retryAll);
    window.addEventListener('beforeunload', (event) => {
        const pending = structuralBusy || operationError.textContent || pendingImage || uncertainCreate || duplicateCreates.size || modalDirty || Array.from(states.values()).some((state) => state.inFlight || state.error || dirty(state));
        if (pending) { event.preventDefault(); event.returnValue = ''; }
    });
    const settings = document.getElementById('builder-settings-form');
    settings?.addEventListener('submit', async (event) => {
        event.preventDefault();
        if (settings.dataset.saving) return;
        settings.dataset.saving = 'true';
        const submit = event.submitter;
        if (submit) submit.disabled = true;
        if (await flushAll()) {
            modalDirty = false;
            HTMLFormElement.prototype.submit.call(settings);
        } else {
            settings.removeAttribute('data-saving');
            if (submit) submit.disabled = false;
            document.getElementById('questions-tab')?.click();
            document.getElementById('builder-save-panel').scrollIntoView({ block: 'center' });
        }
    });

    const previewLinks = Array.from(document.querySelectorAll('[data-builder-preview]'));

    function focusBuilderStatus() {
        document.getElementById('questions-tab')?.click();
        document.getElementById('builder-save-panel')?.scrollIntoView({ block: 'center' });
        status.setAttribute('tabindex', '-1');
        status.focus({ preventScroll: true });
    }

    async function openPreview(event) {
        if (event.type === 'auxclick' ? event.button !== 1 : event.button !== 0) return;
        event.preventDefault();
        if (previewNavigationPending) return;
        previewNavigationPending = true;
        const link = event.currentTarget;
        const openSeparately = event.button === 1 || event.ctrlKey || event.metaKey || event.shiftKey;
        let previewWindow = null;
        if (openSeparately) {
            // Reserve the tab within the user gesture, before awaiting any saves.
            try {
                previewWindow = window.open('about:blank', '_blank');
                if (previewWindow) {
                    previewWindow.opener = null;
                    previewWindow.document.documentElement.lang = 'vi';
                    previewWindow.document.title = 'Đang chuẩn bị xem trước';
                    previewWindow.document.body.textContent = 'Đang lưu câu hỏi trước khi mở bản xem trước…';
                }
            } catch (_error) { /* A blocked tab is handled after saving. */ }
        }
        previewLinks.forEach((item) => {
            item.setAttribute('aria-busy', 'true');
            item.setAttribute('aria-disabled', 'true');
        });
        let unlockPreview = null;
        let navigatingInPlace = false;
        const finishPreview = () => {
            unlockPreview?.();
            unlockPreview = null;
            previewNavigationPending = false;
            previewLinks.forEach((item) => {
                item.removeAttribute('aria-busy');
                item.removeAttribute('aria-disabled');
            });
        };
        try {
            // Let an existing structural lock restore first, then prevent new
            // question actions from racing the save drain and navigation.
            if (structuralPromise) await structuralPromise;
            unlockPreview = lockControls();
            const saved = await flushAll();
            if (!saved || modalDirty) {
                if (previewWindow && !previewWindow.closed) previewWindow.close();
                if (modalDirty && saved) {
                    status.dataset.state = 'dirty';
                    status.textContent = 'Còn nội dung mới chưa được thêm. Hãy hoàn tất nội dung đó trước khi mở xem trước.';
                }
                window.focus();
                focusBuilderStatus();
                return;
            }
            if (openSeparately) {
                if (previewWindow) {
                    // Closing the reserved tab while saving cancels this navigation.
                    if (!previewWindow.closed) previewWindow.location.replace(link.href);
                } else {
                    status.textContent = 'Đã lưu câu hỏi. Trình duyệt đã chặn tab mới; hãy bấm Xem trước để mở trong tab này.';
                    focusBuilderStatus();
                }
            } else {
                // Keep controls locked until this document leaves. Restoring on
                // pagehide also leaves a usable builder in the back/forward cache.
                navigatingInPlace = true;
                window.addEventListener('pagehide', finishPreview, { once: true });
                window.location.assign(link.href);
            }
        } catch (_error) {
            navigatingInPlace = false;
            window.removeEventListener('pagehide', finishPreview);
            if (previewWindow && !previewWindow.closed) previewWindow.close();
            status.dataset.state = 'error';
            status.textContent = 'Chưa thể mở xem trước. Nội dung bạn nhập vẫn được giữ tại đây; hãy kiểm tra trạng thái lưu rồi thử lại.';
            window.focus();
            focusBuilderStatus();
        } finally {
            if (!navigatingInPlace) finishPreview();
        }
    }

    previewLinks.forEach((link) => {
        link.addEventListener('click', openPreview);
        link.addEventListener('auxclick', openPreview);
    });

    window.SurveyBuilder = { flushAll, retryAll, hasPendingChanges: () => structuralBusy || modalDirty || Boolean(operationError.textContent || pendingImage || uncertainCreate || duplicateCreates.size) || Array.from(states.values()).some((state) => state.inFlight || state.error || dirty(state)) };
    Object.assign(window, { showAddQuestionForm, saveNewQuestion, addNewChoiceInput, addChoice, deleteChoice, deleteQuestion, duplicateQuestion });
})();
