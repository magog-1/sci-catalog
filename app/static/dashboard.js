const dashboardDataElement = document.getElementById("dashboard-chart-data");

if (dashboardDataElement && window.Chart) {
    const data = JSON.parse(dashboardDataElement.textContent);
    const colors = {
        toxicity: "#a32929",
        volume: "#147d7e",
        components: ["#147d7e", "#b7791f", "#5267b0", "#8a4b8f"],
        diagnostics: "#5267b0"
    };
    const commonOptions = {
        responsive: true,
        maintainAspectRatio: false,
        animation: false,
        plugins: { legend: { display: false } }
    };

    function renderChart(id, config) {
        const canvas = document.getElementById(id);
        if (canvas) {
            new Chart(canvas, config);
        }
    }

    renderChart("components-chart", {
        type: "bar",
        data: {
            labels: data.components.labels,
            datasets: [{
                data: data.components.values,
                backgroundColor: colors.components
            }]
        },
        options: {
            ...commonOptions,
            scales: {
                x: { title: { display: true, text: "Группа метрик" } },
                y: {
                    min: 0,
                    max: 1,
                    title: { display: true, text: "Нормированное значение, доля" }
                }
            }
        }
    });

    renderChart("history-chart", {
        type: "line",
        data: {
            labels: data.history.labels,
            datasets: [
                {
                    label: "Токсичность T",
                    data: data.history.toxicity,
                    borderColor: colors.toxicity,
                    backgroundColor: colors.toxicity,
                    yAxisID: "toxicity",
                    spanGaps: false
                },
                {
                    label: "Объём, ГБ",
                    data: data.history.volume_gb,
                    borderColor: colors.volume,
                    backgroundColor: colors.volume,
                    yAxisID: "volume"
                }
            ]
        },
        options: {
            ...commonOptions,
            plugins: { legend: { display: true, position: "bottom" } },
            scales: {
                x: { title: { display: true, text: "Дата сохранённого снимка" } },
                toxicity: {
                    position: "left",
                    min: 0,
                    max: 1,
                    title: { display: true, text: "T, доля" }
                },
                volume: {
                    position: "right",
                    beginAtZero: true,
                    grid: { drawOnChartArea: false },
                    title: { display: true, text: "Объём, ГБ" }
                }
            }
        }
    });

    renderChart("departments-chart", {
        type: "bar",
        data: {
            labels: data.departments.labels,
            datasets: [{ data: data.departments.values, backgroundColor: colors.volume }]
        },
        options: {
            ...commonOptions,
            scales: {
                x: { title: { display: true, text: "Отдел" } },
                y: {
                    beginAtZero: true,
                    title: { display: true, text: "Объём активных данных, ГБ" }
                }
            }
        }
    });

    renderChart("diagnostics-chart", {
        type: "bar",
        data: {
            labels: data.diagnostics.labels,
            datasets: [{ data: data.diagnostics.values, backgroundColor: colors.diagnostics }]
        },
        options: {
            ...commonOptions,
            scales: {
                x: { title: { display: true, text: "Категория данных" } },
                y: {
                    beginAtZero: true,
                    title: { display: true, text: "Объём, байты" }
                }
            }
        }
    });
}
