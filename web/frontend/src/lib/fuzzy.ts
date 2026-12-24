/** 模糊匹配：先按子串命中（越靠前越好），否则回退子序列命中（允许跳字符）。
 *  空格分隔的多个关键词是 AND 关系，每个词需至少命中一个字段。
 *  返回分数（越小越相关）或 null（不命中）。无 React 依赖，可单测。 */

/** 单关键词对单个字符串打分；不命中返回 null。 */
export function scoreTerm(term: string, text: string): number | null {
  if (!term) return 0
  const t = text.toLowerCase()
  // 1) 直接子串：最相关。起始位置越靠前分数越低。
  const idx = t.indexOf(term)
  if (idx === 0) return 0
  if (idx > 0) return 1 + idx * 0.01
  // 2) 子序列：字符按序出现即命中，首字符越靠前、跳过的字符越少则越好。
  let qi = 0
  let first = -1
  let last = -1
  let gaps = 0
  for (let ti = 0; ti < t.length && qi < term.length; ti++) {
    if (t[ti] === term[qi]) {
      if (first < 0) first = ti
      if (last >= 0) gaps += ti - last - 1
      last = ti
      qi++
    }
  }
  if (qi < term.length) return null
  return 10 + first * 0.1 + gaps
}

/** 对多字段打分：每个关键词取命中字段中的最小分，全部命中才算通过。 */
export function fuzzyMatch(query: string, fields: (string | number | null | undefined)[]): number | null {
  const terms = query.trim().toLowerCase().split(/\s+/).filter(Boolean)
  if (!terms.length) return 0
  const hay = fields
    .map((f) => (f == null ? '' : String(f).toLowerCase()))
    .filter((f) => f.length > 0)
  if (!hay.length) return null
  let total = 0
  for (const term of terms) {
    let best: number | null = null
    for (const h of hay) {
      const s = scoreTerm(term, h)
      if (s != null && (best == null || s < best)) best = s
    }
    if (best == null) return null
    total += best
  }
  return total
}

/** 过滤并按相关度排序（升序：越相关越靠前）。 */
export function fuzzyFilter<T>(
  query: string,
  items: readonly T[],
  fieldsOf: (item: T) => (string | number | null | undefined)[],
): T[] {
  const scored: { item: T; score: number }[] = []
  for (const item of items) {
    const score = fuzzyMatch(query, fieldsOf(item))
    if (score != null) scored.push({ item, score })
  }
  scored.sort((a, b) => a.score - b.score)
  return scored.map((s) => s.item)
}
