import { describe, expect, it } from 'vitest'

import { isSupersededBackendAttempt } from './superseded-backend-attempt'

describe('isSupersededBackendAttempt', () => {
  it.each([
    new Error('Hermes backend start was superseded by a newer connection attempt.'),
    new Error(
      "Error invoking remote method 'hermes:connection': Error: Hermes backend start was superseded by a newer connection attempt."
    ),
    'Hermes backend start was superseded by a newer connection attempt.'
  ])('classifies a superseded backend start as harmless (%s)', error => {
    expect(isSupersededBackendAttempt(error)).toBe(true)
  })

  it('keeps real boot failures fatal', () => {
    expect(isSupersededBackendAttempt(new Error('Hermes backend failed to start'))).toBe(false)
    expect(isSupersededBackendAttempt(null)).toBe(false)
  })
})
