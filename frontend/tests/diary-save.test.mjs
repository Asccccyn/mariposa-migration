import assert from 'node:assert/strict'
import test from 'node:test'
import { ApiError, diarySaveRejected } from '../src/api.ts'

test('首次明确拒绝可改草稿，确认期间只有该操作键的回滚证明能解锁', () => {
  for (const code of ['BODY_TOO_LARGE', 'RATE_LIMITED', 'FORBIDDEN']) {
    const refusedRequest = new ApiError(code, code)
    assert.equal(diarySaveRejected(refusedRequest, false), true)
    assert.equal(diarySaveRejected(refusedRequest, true), false)
  }
  const rollback = new ApiError('VERSION_CONFLICT', '版本冲突', { diary_operation_status: 'not_committed' })
  assert.equal(diarySaveRejected(rollback, true), true)
  assert.equal(diarySaveRejected(new TypeError('lost response'), false), false)
  assert.equal(diarySaveRejected(new ApiError('OUTCOME_UNKNOWN', '待核实'), true), false)
})
