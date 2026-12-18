import { describe, expect, it } from 'vitest'
import { BASAR_ACCENT, onBrandTextColor } from './brand-workspace'

function relativeLuminance(hex: string): number {
  const c = hex.replace(/^#/, '')
  const channel = (i: number) => {
    const v = parseInt(c.slice(i, i + 2), 16) / 255
    return v <= 0.04045 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4)
  }
  return 0.2126 * channel(0) + 0.7152 * channel(2) + 0.0722 * channel(4)
}

function contrastRatio(a: string, b: string): number {
  const [hi, lo] = [relativeLuminance(a), relativeLuminance(b)].sort((x, y) => y - x)
  return (hi + 0.05) / (lo + 0.05)
}

describe('onBrandTextColor', () => {
  it.each([
    ['amber', '#F59E0B'],
    ['light amber', '#FBBF24'],
    ['orange', '#F97316'],
    ['deep orange', '#EA580C'],
    ['burnt orange', '#D45100'],
    ['yellow', '#EAB308'],
    ['green', '#22C55E'],
    ['deep green', '#16A34A'],
    ['emerald', '#10B981'],
    ['Basar petrol', BASAR_ACCENT],
    ['white', '#FFFFFF'],
    ['black', '#000000'],
  ])('text on %s (%s) reaches 4.5:1', (_name, brand) => {
    expect(contrastRatio(onBrandTextColor(brand), brand)).toBeGreaterThanOrEqual(4.5)
  })

  it('chooses darker text with at least 4.5:1 contrast across light RGB colors', () => {
    const channels = '0123456789ABCDEF'.split('').map((digit) => digit.repeat(2))
    const failures: string[] = []

    for (const red of channels) {
      for (const green of channels) {
        for (const blue of channels) {
          const background = `#${red}${green}${blue}`
          if (contrastRatio('#FFFFFF', background) >= 4.5) continue

          const text = onBrandTextColor(background)
          const ratio = contrastRatio(text, background)
          if (relativeLuminance(text) >= relativeLuminance(background) || ratio < 4.5) {
            failures.push(`${background} with ${text} (${ratio.toFixed(3)}:1)`)
          }
        }
      }
    }

    expect(failures).toEqual([])
  })
})
