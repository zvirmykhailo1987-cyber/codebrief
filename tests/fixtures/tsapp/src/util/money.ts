export function round2(x: number): number {
  return Math.round(x * 100) / 100;
}

export const withVat = (x: number, rate = 0.22): number => round2(x * (1 + rate));

function internalHelper(): number {
  return round2(1);
}

export default function formatEUR(x: number): string {
  return `${round2(x).toFixed(2)} EUR`;
}
