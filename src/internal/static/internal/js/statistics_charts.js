/* Draws the charts on the internal statistics page. All the numbers are
   rendered into the page by Django as JSON; this file only turns them into
   Chart.js charts. Changing the time range reloads the page, so nothing here
   has to update a chart after it has been drawn. */

Chart.defaults.font.family = "Ubuntu";
Chart.defaults.font.weight = 500;
Chart.defaults.font.size = 12.5;

// The colours each bar chart fades between, as [red, green, blue]
const STOPS = {
    yellow: [[245, 161, 63], [248, 200, 17], [253, 224, 107]],
    blue: [[34, 43, 52], [12, 66, 106], [165, 187, 201]],
};

const CHART_KINDS = {
    hours: {
        yLabel: gettext("Hours reserved"),
        valueKey: "len",
        stops: STOPS.yellow,
        wholeNumbers: false,
    },
    counts: {
        yLabel: gettext("Number of reservations"),
        valueKey: "number_of_reservations",
        stops: STOPS.blue,
        wholeNumbers: true,
    },
};

/* Picks `count` colours spread evenly between the given stops, so that the
   bars look like a gradient no matter how many machines there are. */
function gradientPalette(stops, count) {
    if (count <= 0)
        return [];
    if (count === 1)
        return [`rgb(${stops[1].join(",")})`];

    const colors = [];
    for (let i = 0; i < count; i++) {
        // Where this bar sits between the first and the last stop, from 0 to 1
        const position = (i / (count - 1)) * (stops.length - 1);
        const stopIndex = Math.min(Math.floor(position), stops.length - 2);
        const fraction = position - stopIndex;
        const from = stops[stopIndex];
        const to = stops[stopIndex + 1];
        const channels = from.map((value, channel) =>
            Math.round(value + (to[channel] - value) * fraction),
        );
        colors.push(`rgb(${channels.join(",")})`);
    }
    return colors;
}

function drawBarChart(canvas) {
    const kind = CHART_KINDS[canvas.dataset.kind];
    const dataElement = document.getElementById(canvas.dataset.source);
    if (!kind || !dataElement)
        return;
    const machines = JSON.parse(dataElement.textContent);

    new Chart(canvas.getContext("2d"), {
        type: "bar",
        data: {
            labels: machines.map(machine => machine.name),
            datasets: [{
                data: machines.map(machine => machine[kind.valueKey] || 0),
                backgroundColor: gradientPalette(kind.stops, machines.length),
                borderWidth: 0,
                fill: true,
            }],
        },
        options: {
            events: [],
            responsive: true,
            maintainAspectRatio: false,
            scales: {
                y: {
                    beginAtZero: true,
                    title: {display: true, text: kind.yLabel},
                    ticks: kind.wholeNumbers ? {stepSize: 1, precision: 0} : {},
                },
            },
            plugins: {legend: {display: false}},
        },
    });
}

function drawHourOfDayChart() {
    const canvas = document.getElementById("timespan");
    const dataElement = document.getElementById("time");
    if (!canvas || !dataElement)
        return;
    const averagePerHour = JSON.parse(dataElement.textContent);

    new Chart(canvas.getContext("2d"), {
        type: "line",
        data: {
            labels: Object.keys(averagePerHour),
            datasets: [{
                label: gettext("Average reservations"),
                data: Object.values(averagePerHour),
                backgroundColor: "rgba(248, 200, 17, 0.3)",
                borderColor: "rgb(248, 200, 17)",
                borderWidth: 2,
                fill: true,
                tension: 0.3,
                pointBackgroundColor: "rgb(239, 184, 14)",
                pointBorderWidth: 0,
            }],
        },
        options: {
            events: [],
            responsive: true,
            maintainAspectRatio: false,
            scales: {
                y: {
                    beginAtZero: true,
                    title: {display: true, text: gettext("Average reservations per day")},
                },
                x: {
                    title: {display: true, text: gettext("Hour of day")},
                    ticks: {maxRotation: 0, minRotation: 0},
                },
            },
        },
    });
}

document.querySelectorAll("canvas.machine-chart").forEach(drawBarChart);
drawHourOfDayChart();
