const units = ['kilobyte', 'megabyte', 'gigabyte', 'terabyte']
// Decimal units, as Finder shows them: "820 B", "3.8 kB", "2.1 GB".
export function size(bytes: number) {
  if (bytes < 1000) return `${bytes} B`
  const power = Math.min(Math.floor(Math.log10(bytes) / 3), units.length)
  return new Intl.NumberFormat(undefined, { style: 'unit', unit: units[power - 1], unitDisplay: 'short', maximumFractionDigits: 1 }).format(bytes / 1000 ** power)
}
