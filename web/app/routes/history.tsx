// SPDX-License-Identifier: MIT
import { Form, useLoaderData, type LoaderFunctionArgs } from "react-router";
import { Link } from "../components/unit-link";
import plotStyles from "uplot/dist/uPlot.min.css?url";
import { HistoryPlot, historyRows, type HistoryRow } from "../components/history-plot";
import { PageHead } from "../components/common";
import { conversionAvailable, dateShift, humanize, localDate, localDayStart, localTime, metricLabel, metricValue, shortDateTime } from "../lib/format";
import { intervalSchema } from "../lib/contracts";
import { aggregatesRead, metricRegistryRead } from "../lib/public-api.server";
import { calendarDate, unitsFrom } from "../lib/route-params";
import type { MetricDefinition } from "../lib/weather-api";
export const meta = () => [{ title: "Measured weather history · Weather" }];
export const links = () => [{ rel: "stylesheet", href: plotStyles }];
const MINUTE = 60_000;
const DAY = 86_400_000;
const floorMinute = (instant: string) => Math.floor(Date.parse(instant) / MINUTE) * MINUTE;
/** The relative windows, named in links (`?range=7d`) so that a page never links a new instant. */
const RANGES: Record<string, { label: string; ms: number }> = { "24h": { label: "24 h", ms: DAY }, "7d": { label: "7 days", ms: 7 * DAY }, "31d": { label: "31 days", ms: 31 * DAY }, "90d": { label: "90 days", ms: 90 * DAY }, "365d": { label: "365 days", ms: 365 * DAY } };
/** The longest chart and raw export of a metric; station-report limits when the registry does not say. */
export function longestWindows(definition?: MetricDefinition): { chart: number; raw: number } {
  return { chart: (definition?.longest_aggregate_seconds ?? 366 * 86_400) * 1000, raw: (definition?.longest_raw_seconds ?? 31 * 86_400) * 1000 };
}
const dayCount = (ms: number) => { const days = Math.floor(ms / DAY); return days === 1 ? "1 day" : `${days} days`; };
/** The statistics charted for a metric: mean with its range, or the metric's own summary. */
export function chartStatistics(definition?: MetricDefinition): string[] {
  const statistics = definition?.statistics || ["observed", "mean", "min", "max"];
  if (statistics.includes("mean")) return ["mean", "min", "max"];
  const single = ["sum", "max", "min", "vector_mean"].find((statistic) => statistics.includes(statistic));
  return single ? [single] : [];
}
/** One aggregate request covers the whole window, so a 24 h view is never truncated. */
export function resolutionFor(spanMs: number): string {
  return spanMs <= 2 * DAY ? "300" : spanMs <= 7 * DAY ? "3600" : spanMs <= 31 * DAY ? "10800" : "day";
}
export async function loader({ request }: LoaderFunctionArgs) {
  const url = new URL(request.url);
  const now = Date.now();
  // A local date range (the date selector: first and last day, inclusive) or explicit UTC bounds.
  const from = url.searchParams.get("from"), to = url.searchParams.get("to");
  if ((from !== null || to !== null) && !(from && to && calendarDate(from) && calendarDate(to))) throw new Response("Invalid history dates", { status: 400 });
  // Dates in the wrong order are answered on the page, beside the form that can correct them.
  const reversed = Boolean(from && to && from > to);
  const [firstDay, lastDay] = reversed ? [to, from] : [from, to];
  const chosen = url.searchParams.get("range") || "24h";
  if (!Object.hasOwn(RANGES, chosen)) throw new Response("Invalid history range", { status: 400 });
  const givenStart = url.searchParams.get("start"), givenEnd = url.searchParams.get("end");
  const relative = !(from && to) && !givenStart && !givenEnd;
  let end = firstDay && lastDay ? localDayStart(dateShift(lastDay, 1)) : givenEnd || new Date(now).toISOString();
  let start = firstDay && lastDay ? localDayStart(firstDay) : givenStart || new Date(now - (relative ? RANGES[chosen].ms : DAY)).toISOString();
  const metric = url.searchParams.get("metric") || "temperature";
  if (!/^[a-z][a-z0-9_]{0,63}$/.test(metric) || !intervalSchema.safeParse({ start, end }).success) throw new Response("Invalid history range", { status: 400 });
  // Whole minutes: requests within one minute read the same window.
  const first = floorMinute(start);
  [start, end] = [new Date(first).toISOString(), new Date(Math.max(floorMinute(end), first + MINUTE)).toISOString()];
  let span = Date.parse(end) - Date.parse(start);
  // What this page's links repeat: the relative range (none for the default 24 h), the dates or the bounds.
  const selection: Record<string, string> = from && to ? { from, to } : !relative ? { start, end } : chosen === "24h" ? {} : { range: chosen };
  // 366 local days can hold the extra hour of the autumn clock change.
  if (span > 366 * DAY + 60 * MINUTE && !reversed) throw new Response("Select a history interval of a year (366 days) or less; older data remains available in successive intervals", { status: 400 });
  const registry = await metricRegistryRead(request);
  const definition = registry?.metrics.find((item) => item.metric === metric);
  if (registry && !definition) throw new Response("Unknown public metric", { status: 400 });
  const statistics = chartStatistics(definition);
  if (!statistics.length) throw new Response("This metric has no history; select a measured metric", { status: 400 });
  // A selection kept from another measurement can be longer than this one allows: its last part is shown.
  const longest = longestWindows(definition);
  const shortened = span > longest.chart;
  if (shortened) { span = longest.chart; start = new Date(Date.parse(end) - span).toISOString(); }
  const shown = !relative ? null : shortened ? Object.keys(RANGES).find((key) => RANGES[key].ms === span) ?? null : chosen;
  const resolution = resolutionFor(span);
  const parameters = new URLSearchParams({ start, end, resolution, metrics: metric });
  for (const statistic of statistics) parameters.append("statistics", statistic);
  const result = reversed ? null : await aggregatesRead(request, parameters);
  const raw = new URLSearchParams({ start, end, metrics: metric, limit: "5000" });
  // A view longer than one raw request allows has no export link.
  return { aggregates: result?.kind === "ok" ? result.data : null, issue: result?.kind === "invalid" ? result.issue : null, reversed, registry, start, end, metric, statistics, resolution, units: unitsFrom(url), range: shown, selection, shortened, longest, exportUrl: span <= longest.raw ? `/api/v1/weather/observations?${raw}` : null, from: from && to && (reversed || !shortened) ? from : localDate(start), to: from && to ? to : localDate(new Date(Date.parse(end) - 1).toISOString()) };
}
/** The mean over the observed time: an interval counts for the seconds that its observations cover. */
function coveredMean(rows: HistoryRow[]): number | null {
  const measured = rows.filter((row) => typeof row.values.mean === "number" && row.supportSeconds > 0);
  const seconds = measured.reduce((sum, row) => sum + row.supportSeconds, 0);
  return seconds > 0 ? measured.reduce((sum, row) => sum + row.values.mean! * row.supportSeconds, 0) / seconds : null;
}
/** The observed share of the window's time, with the same weights as the mean. */
export function coveredShare(rows: HistoryRow[]): number | null {
  const expected = rows.reduce((sum, row) => sum + row.expectedSeconds, 0);
  return expected > 0 ? rows.reduce((sum, row) => sum + row.supportSeconds, 0) / expected : null;
}
/** Low, mean, high (or total) over the window, from the interval statistics; gaps are skipped, never zero. */
export function summarize(rows: HistoryRow[], statistics: string[]): { label: string; value: number; at?: string }[] {
  const series = (statistic: string) => rows.flatMap((row) => row.values[statistic] === null || row.values[statistic] === undefined ? [] : [{ value: row.values[statistic]!, at: row.start }]);
  if (statistics[0] === "mean") {
    const means = series("mean"), lows = series("min"), highs = series("max");
    if (!means.length) return [];
    const low = (lows.length ? lows : means).reduce((a, b) => (b.value < a.value ? b : a));
    const high = (highs.length ? highs : means).reduce((a, b) => (b.value > a.value ? b : a));
    const mean = coveredMean(rows);
    return [{ label: "Low", value: low.value, at: low.at }, ...(mean === null ? [] : [{ label: "Mean", value: mean }]), { label: "High", value: high.value, at: high.at }];
  }
  const values = series(statistics[0]);
  if (!values.length) return [];
  if (statistics[0] === "sum") return [{ label: "Total", value: values.reduce((sum, item) => sum + item.value, 0) }];
  if (statistics[0] === "max") { const high = values.reduce((a, b) => (b.value > a.value ? b : a)); return [{ label: "Highest", value: high.value, at: high.at }]; }
  if (statistics[0] === "min") { const low = values.reduce((a, b) => (b.value < a.value ? b : a)); return [{ label: "Lowest", value: low.value, at: low.at }]; }
  return [];
}
export default function HistoryPage() {
  const { aggregates, issue, reversed, registry, start, end, metric, statistics, resolution, units, exportUrl, range, selection, shortened, longest, from, to } = useLoaderData<typeof loader>();
  const definition = registry?.metrics.find((row) => row.metric === metric);
  const rows = aggregates ? historyRows(aggregates, metric, statistics) : [];
  const hasValues = rows.some((row) => row.values[statistics[0]] !== null);
  const step = resolution === "day" ? "local day" : `${Number(resolution) / 60}-minute`;
  const query = (window: Record<string, string>, name = metric) => `?${new URLSearchParams({ ...window, metric: name, ...(units === "metric" ? { units } : {}) })}`;
  const summary = summarize(rows, statistics);
  const coverage = coveredShare(rows);
  const metrics = registry ? registry.metrics.filter((item) => chartStatistics(item).length > 0) : [];
  return <>
    <PageHead eyebrow="Station history · America/Denver" title={metricLabel(metric, definition)} lede={reversed ? "Select the first and last local day to show." : <><time dateTime={start}>{shortDateTime(start)}</time> → <time dateTime={end}>{shortDateTime(end)}</time> · one point per {step} interval; gaps stay empty, never zero.</>} />
    <div className="actions" role="group" aria-label="History selection">
      <ul className="chips" aria-label="Range">{Object.entries(RANGES).filter(([, { ms }]) => ms <= longest.chart).map(([key, { label }]) => <li key={key}><Link to={query(key === "24h" ? {} : { range: key })} rel="nofollow" aria-current={range === key ? "page" : undefined}>{label}</Link></li>)}</ul>
    </div>
    <Form key={`${from}|${to}|${metric}`} method="get" className="filters date-range" aria-label="Date range"><label>From<input type="date" name="from" defaultValue={from} required /></label><label>To<input type="date" name="to" defaultValue={to} required /></label><input type="hidden" name="metric" value={metric} />{units === "metric" && <input type="hidden" name="units" value="metric" />}<button type="submit">Show</button><span className="small">Local days, America/Denver; {longest.chart >= 365 * DAY ? "up to a year. Longer than 31 days shows one point per day." : `up to ${dayCount(longest.chart)} for this measurement.`}</span></Form>
    {reversed && <p className="fault" role="alert">From ({from}) is after To ({to}). Choose a From date on or before the To date.</p>}
    {metrics.length > 0 && <ul className="chips chips-sm" aria-label="Measurement">{metrics.map((item) => <li key={item.metric}><Link to={query(selection, item.metric)} rel="nofollow" aria-current={item.metric === metric ? "page" : undefined}>{item.label}</Link></li>)}</ul>}
    {shortened && !reversed && <p className="notice">This measurement is charted for up to {dayCount(longest.chart)} at a time. The last {dayCount(longest.chart)} of the selected period are shown.</p>}
    {!conversionAvailable(definition?.canonical_unit || "", units, definition) && <p className="notice">Display conversions unavailable; source units shown.</p>}
    {!reversed && <><section className="section" aria-labelledby="history-title"><h2 id="history-title" className="screen-reader">{metricLabel(metric, definition)} over the selected window</h2>
    {issue ? <p className="fault">The API rejected this history selection. Select a shorter interval or another metric.{issue.suggestedResolutionSeconds !== null && ` The suggested minimum resolution is ${issue.suggestedResolutionSeconds} seconds.`}</p> : !aggregates ? <p className="fault">History API unavailable. No substitute history or zero-filled series is displayed.</p> : rows.length === 0 ? <p>No intervals were returned for this source window.</p> : <>
      {summary.length > 0 && <dl className="summary-stats">{summary.map((item) => <div key={item.label}><dt>{item.label}</dt><dd>{metricValue(item.value, rows[0].unit, units, definition)}{item.at && <small><time dateTime={item.at}>{shortDateTime(item.at)}</time></small>}</dd></div>)}{coverage !== null && <div><dt>Coverage</dt><dd>{(coverage * 100).toFixed(0)}%<small>{rows.length} intervals</small></dd></div>}</dl>}
      <div className="card card-tight">{hasValues ? <HistoryPlot rows={rows} metric={metric} statistics={statistics} units={units} definition={definition} /> : <p>No valid measured values are available to plot.</p>}</div>
      <details><summary>Data table · {rows.length} intervals</summary>
      <div className="table-wrap" tabIndex={0} role="region" aria-label="Weather history table"><table><caption>Summarized intervals ({statistics.join(", ")}); coverage is the share of each interval with valid data</caption><thead><tr><th scope="col">Interval start · America/Denver</th>{statistics.map((statistic) => <th scope="col" key={statistic}>{statistic === "vector_mean" ? "direction" : statistic}</th>)}<th scope="col">Coverage</th></tr></thead><tbody>{rows.map((row) => <tr key={row.start}><th scope="row"><time dateTime={row.start}>{localTime(row.start)}</time></th>{statistics.map((statistic) => <td key={statistic}>{row.values[statistic] === null && row.notes[statistic] ? humanize(row.notes[statistic]) : metricValue(row.values[statistic], row.unit, units, definition)}</td>)}<td>{(row.coverage * 100).toFixed(0)}%</td></tr>)}</tbody></table></div>
      </details>
    </>}
    </section>
    {!aggregates ? <p className="muted">Export is unavailable until observations can be read.</p> : exportUrl ? <p className="actions"><a className="button-link" href={exportUrl} download>Export raw observations for this window as JSON</a></p> : <p className="small">Raw observations of this measurement export up to {dayCount(longest.raw)} at a time; choose a shorter range to export.</p>}
    <p className="small">JSON exports carry original source and receipt times, units and quality; follow next_cursor for later pages.</p></>}
  </>;
}
