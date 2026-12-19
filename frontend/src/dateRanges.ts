export type Range = "today" | "week" | "month" | "all";
export type DateSpan = { dateFrom: string; dateTo: string };

export const RANGE_LABELS: Record<Range, string> = { today: "اليوم", week: "آخر 7 أيام", month: "هذا الشهر", all: "الكل" };

export function isoDay(date: Date) {
  const pad = (value: number) => String(value).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

export function rangeDates(range: Range): DateSpan {
  const today = new Date();
  if (range === "all") return { dateFrom: "", dateTo: "" };
  if (range === "today") return { dateFrom: isoDay(today), dateTo: isoDay(today) };
  if (range === "week") {
    const start = new Date(today);
    start.setDate(today.getDate() - 6);
    return { dateFrom: isoDay(start), dateTo: isoDay(today) };
  }
  return { dateFrom: isoDay(new Date(today.getFullYear(), today.getMonth(), 1)), dateTo: isoDay(today) };
}

export function activeRange(span: DateSpan): Range | null {
  for (const range of Object.keys(RANGE_LABELS) as Range[]) {
    const dates = rangeDates(range);
    if (dates.dateFrom === span.dateFrom && dates.dateTo === span.dateTo) return range;
  }
  return null;
}
