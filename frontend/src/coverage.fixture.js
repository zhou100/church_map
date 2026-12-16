// A public_numbers_v1 record with synthetic counts, shaped like GET /api/coverage,
// shared by the coverage helper and /status render tests.

export const funnelRow = (geo_scope, counts) => ({ geo_scope, ...counts })

export const SAMPLE_COVERAGE = {
  schema: 'public_numbers_v1',
  run_id: 'c7e3223fae9c4c3f94c0ac797dc8673a',
  revision: '1'.repeat(40),
  as_of_date: '2026-12-16',
  snapshot_taken_at: '2026-12-16T11:30:00+00:00',
  generated_at: '2026-12-16T11:33:12+00:00',
  visit_ready_coverage: 'national',
  funnel: [
    funnelRow('peninsula_pilot', {
      records: 77, in_scope: 67, verified_active: 35, verified_address: 36, coords_ok: 77, visit_ready: 25,
    }),
    funnelRow('national', {
      records: 135000, in_scope: 108000, verified_active: 7200, verified_address: 7400, coords_ok: 134900, visit_ready: 5953,
    }),
  ],
  metros: [
    { slug: 'new-york', name: 'New York-Newark-Jersey City, NY-NJ-PA', rank: 1,
      records: 1400, in_scope: 1250, verified_active: 140, verified_address: 145, coords_ok: 1400, visit_ready: 112 },
    { slug: 'los-angeles', name: 'Los Angeles-Long Beach-Anaheim, CA', rank: 2,
      records: 1100, in_scope: 1000, verified_active: 1, verified_address: 2, coords_ok: 1100, visit_ready: 0 },
    { slug: 'san-francisco', name: 'San Francisco-Oakland-Berkeley, CA', rank: 12,
      records: 625, in_scope: 550, verified_active: 140, verified_address: 147, coords_ok: 625, visit_ready: 68 },
  ],
  languages: [
    { language: 'Spanish', origin: 'directory', congregations: 23, active: 13, with_shown_service_times: 15, ready: 11 },
    { language: 'Spanish', origin: 'new_congregation', congregations: 349, active: 254, with_shown_service_times: 205, ready: 175 },
    { language: 'Other (unlisted)', origin: 'new_congregation', congregations: 900, active: 1, with_shown_service_times: 1, ready: 1 },
    { language: 'Korean', origin: 'new_congregation', congregations: 28, active: 21, with_shown_service_times: 18, ready: 17 },
  ],
  previous_week: { status: 'found', run_id: 'b'.repeat(32), as_of_date: '2026-12-09',
    snapshot_taken_at: '2026-12-09T11:30:00+00:00', visit_ready: 5800,
    visit_ready_coverage: 'national' },
}
