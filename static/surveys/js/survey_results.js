(() => {
    'use strict';

    const filterErrors = document.getElementById('results-filter-errors');
    if (filterErrors) filterErrors.focus();

    // The server-rendered counts and progress bars remain available without charts.
    if (typeof window.Chart !== 'function') return;

    const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    const numberFormat = new Intl.NumberFormat('vi-VN', { maximumFractionDigits: 1 });
    const theme = getComputedStyle(document.documentElement);
    const colors = [
        theme.getPropertyValue('--primary-color').trim() || '#6366f1',
        theme.getPropertyValue('--secondary-color').trim() || '#8b5cf6',
        '#0f766e', '#b45309', '#be123c', '#2563eb', '#475569', '#047857',
    ];

    document.querySelectorAll('[data-question-chart]').forEach((container) => {
        const dataElement = container.querySelector('script[type="application/json"]');
        const canvas = container.querySelector('canvas');
        if (!dataElement || !canvas) return;

        let choices;
        try {
            choices = JSON.parse(dataElement.textContent);
        } catch (_error) {
            return;
        }
        if (!Array.isArray(choices) || choices.length === 0) return;

        const labels = choices.map((choice) => {
            const label = String(choice.label);
            return choice.is_historical ? `${label} (Ngoài lựa chọn hiện tại)` : label;
        });
        const counts = choices.map((choice) => Number(choice.count));
        if (counts.some((count) => !Number.isFinite(count) || count < 0)) return;
        const total = counts.reduce((sum, count) => sum + count, 0);
        if (total <= 0) return;

        const controls = container.querySelector('.results-chart-controls');
        const visual = container.querySelector('.results-chart-visual');
        const buttons = Array.from(controls.querySelectorAll('[data-chart-type]'));
        let instance;
        let currentType;

        const createChart = (type) => {
            if (type === currentType) return;
            if (instance) instance.destroy();
            visual.hidden = false;

            try {
                instance = new window.Chart(canvas, {
                    type,
                    data: {
                        labels,
                        datasets: [{
                            label: 'Lượt chọn',
                            data: counts,
                            backgroundColor: counts.map((_count, index) => colors[index % colors.length]),
                            borderColor: '#ffffff',
                            borderWidth: type === 'doughnut' ? 2 : 0,
                        }],
                    },
                    options: {
                        responsive: true,
                        maintainAspectRatio: false,
                        animation: reducedMotion ? false : { duration: 250 },
                        plugins: {
                            legend: { display: false },
                            tooltip: {
                                callbacks: {
                                    title: (items) => items.length ? labels[items[0].dataIndex] : '',
                                    label: (context) => {
                                        const count = counts[context.dataIndex];
                                        return `${numberFormat.format(count)} lượt chọn (${numberFormat.format(count / total * 100)}%)`;
                                    },
                                },
                            },
                        },
                        ...(type === 'bar' ? {
                            scales: {
                                y: { beginAtZero: true, ticks: { precision: 0 } },
                                // Full option labels and percentages are shown in the list below.
                                x: { ticks: { display: false }, grid: { display: false } },
                            },
                        } : {}),
                    },
                });
                currentType = type;
                controls.hidden = false;
                buttons.forEach((button) => {
                    const active = button.dataset.chartType === type;
                    button.classList.toggle('active', active);
                    button.setAttribute('aria-pressed', String(active));
                });
            } catch (_error) {
                visual.hidden = true;
                controls.hidden = true;
                currentType = undefined;
            }
        };

        buttons.forEach((button) => {
            button.addEventListener('click', () => createChart(button.dataset.chartType));
        });
        createChart('doughnut');
    });
})();
