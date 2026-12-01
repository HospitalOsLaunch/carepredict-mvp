export function shiftTimestamps<T>(value: T, milliseconds: number): T {
  if (typeof value === "string" && /^\d{4}-\d{2}-\d{2}T/.test(value) && Number.isFinite(Date.parse(value))) {
    return new Date(Date.parse(value) + milliseconds).toISOString() as T;
  }
  if (Array.isArray(value)) return value.map(item => shiftTimestamps(item, milliseconds)) as T;
  if (value && typeof value === "object") {
    return Object.fromEntries(Object.entries(value).map(([k, v]) => [k, shiftTimestamps(v, milliseconds)])) as T;
  }
  return value;
}
