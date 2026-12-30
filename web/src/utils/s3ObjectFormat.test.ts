import { describe, it, expect } from 'vitest'
import { isStyleKey } from './s3ObjectFormat'

describe('isStyleKey', () => {
  it("matches any of a layer's styles", () => {
    expect(isStyleKey('roads/styles/default.json')).toBe(true)
    expect(isStyleKey('maps/roads/styles/night.json')).toBe(true)
    expect(isStyleKey('styles/default.json')).toBe(true)
  })

  it('matches nothing else', () => {
    expect(isStyleKey('roads/collection.json')).toBe(false)
    expect(isStyleKey('roads/mystyles/night.json')).toBe(false)
    expect(isStyleKey('roads/styles/sprites/icons.json')).toBe(false)
    expect(isStyleKey('roads/styles/night.png')).toBe(false)
  })
})
