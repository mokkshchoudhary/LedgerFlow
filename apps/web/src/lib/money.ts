const MAX_MINOR = BigInt("9223372036854775807");
const MIN_MINOR = -MAX_MINOR;

function toMinor(value: number | bigint): bigint {
  if (typeof value === "number" && !Number.isSafeInteger(value)) {
    throw new TypeError("Money must be an integer number of pence");
  }
  const amount = BigInt(value);
  if (amount < MIN_MINOR || amount > MAX_MINOR)
    throw new RangeError("Amount exceeds signed 64-bit range");
  return amount;
}

export function formatMoney(
  minor: number | bigint,
  options: { signed?: boolean; currency?: string } = {},
): string {
  const amount = toMinor(minor);
  const absolute = amount < BigInt(0) ? -amount : amount;
  const pounds = absolute / BigInt(100);
  const pence = (absolute % BigInt(100)).toString().padStart(2, "0");
  const grouped = pounds.toString().replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  const sign = amount < BigInt(0) ? "−" : options.signed && amount > BigInt(0) ? "+" : "";
  const currency = options.currency ?? "GBP";
  if (currency !== "GBP") throw new TypeError("Only GBP is supported");
  return `${sign}£${grouped}.${pence}`;
}

export function parseMoney(input: string): number {
  const value = input.trim();
  const match = /^(0|[1-9]\d*)(?:\.(\d{1,2}))?$/.exec(value);
  if (!match) throw new TypeError("Enter pounds with no more than two decimal places");
  const pence = BigInt(match[1]) * BigInt(100) + BigInt((match[2] ?? "").padEnd(2, "0") || "0");
  if (pence <= BigInt(0) || pence > MAX_MINOR)
    throw new RangeError("Amount must be positive and within the supported range");
  if (pence > BigInt(Number.MAX_SAFE_INTEGER))
    throw new RangeError("Amount cannot be represented safely in the browser");
  return Number(pence);
}
