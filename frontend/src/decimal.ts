export type Dec = { digits: bigint; scale: number }

/** 十进制文本 → 定点整数(可选允许负号);不接受科学计数 / Infinity。 */
export function parseDecimal(raw: string, allowNegative = false): Dec | null {
  const s = raw.trim()
  if (!(allowNegative ? /^-?(?:\d+(?:\.\d*)?|\.\d+)$/ : /^(?:\d+(?:\.\d*)?|\.\d+)$/).test(s)) return null
  const negative = s.startsWith('-')
  const [whole = '0', fraction = ''] = (negative ? s.slice(1) : s).split('.')
  const digits = BigInt(`${whole || '0'}${fraction}`)
  return { digits: negative ? -digits : digits, scale: fraction.length }
}

export function formatDecimal({ digits, scale }: Dec): string {
  const negative = digits < 0n
  const raw = (negative ? -digits : digits).toString().padStart(scale + 1, '0')
  const text = scale === 0 ? raw : `${raw.slice(0, -scale)}.${raw.slice(-scale)}`
  return negative ? `-${text}` : text
}


export function multiplyDecimal(a: Dec, b: Dec): Dec {
  return { digits: a.digits * b.digits, scale: a.scale + b.scale }
}


/** 默认与 Decimal.quantize 的 ROUND_HALF_EVEN 对齐，持有收益半分按 ROUND_HALF_UP。 */
export function roundDecimal(d: Dec, places: number, mode: 'halfEven' | 'halfUp' = 'halfEven'): Dec {
  if (d.scale <= places) return { digits: d.digits * 10n ** BigInt(places - d.scale), scale: places }
  const factor = 10n ** BigInt(d.scale - places)
  const negative = d.digits < 0n
  const abs = negative ? -d.digits : d.digits
  let q = abs / factor
  const remainder = abs % factor
  if (remainder * 2n > factor || (remainder * 2n === factor && (mode === 'halfUp' || q % 2n === 1n))) q += 1n
  return { digits: negative ? -q : q, scale: places }
}
